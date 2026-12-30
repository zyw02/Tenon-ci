"""Review lifecycle. Only Git coordinates cross the exploration/report boundary."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re


class MissingReport(ValueError):
    """No candidate was delivered. Never use this path to replace a real verdict."""
    def __init__(self, reason):
        super().__init__("missing review report")
        self.reason = reason


class Exploration:
    """Leave independent capacity for a report, a repair and corroboration."""
    def __init__(self, r, budget):
        self.budget = budget
        lanes = max(1, budget.parts)
        # Half of the remaining lane is for inspection. No fixed tool count:
        # small contexts can make more trips than expensive large contexts.
        self.input_share = budget.inputs // (2 * lanes)
        self.call_share = max(1, (2 * r.MAX_BATCHES + 2 - budget.calls) // (2 * lanes))
        self.spent = 0
        self.turns = 0

    def account(self, inputs):
        self.spent += inputs
        self.turns += 1

    def stop_reason(self, estimate, duplicate):
        if duplicate:
            return "repeated_query"
        if not self.budget.agent_can_explore(estimate):
            return "report_reserve"
        if self.turns and (self.turns >= self.call_share or self.spent + estimate > self.input_share):
            return "inspection_share"
        return None


def tool_key(part, root):
    args = dict(part["state"].get("input") or {})
    name = part["tool"]
    field = "filePath" if name == "read" else "path"
    if isinstance(args.get(field), str):
        path = (root / args[field]).resolve()
        if path.is_relative_to(root):
            args[field] = path.relative_to(root).as_posix()
    # Keep only a digest, never a search expression, source or model text.
    return hashlib.sha256(json.dumps([name, args], sort_keys=True).encode()).hexdigest()


class EvidenceJournal:
    """Index completed operations as the CLI emits them. Reconstruct only verified lines."""
    def __init__(self, r, ev, budget, batch, shown=None, owner=None):
        self.r, self.ev, self.shown = r, ev, shown
        self.store = budget.checkpoint
        self.key = "check:" + (owner or batch) if shown is not None else batch
        self.patch = hashlib.sha256(getattr(ev, "patch", "").encode()).hexdigest()
        self.failed = set()
        self.ranges = {}
        self.count = 0
        self.incomplete = False
        self.restored = self.store.get("sessions", self.key) if self.store else None
        if self.restored is not None:
            self.restore(self.restored)

    def restore(self, saved):
        valid = "invalid review checkpoint"
        self.r.require(saved["patch"] == self.patch and type(saved["count"]) is int
                       and saved["count"] >= 0 and saved["phase"] in ("exploring","report"), valid)
        self.count = saved["count"]
        self.incomplete = saved["incomplete"]
        self.failed = set(saved["failed"])
        for version, path, oid, spans in saved["reads"]:
            self.r.require(version in self.ev.trees and path in self.ev.trees[version]
                           and self.ev.trees[version][path][0] == oid, valid)
            lines = self.ev.read(version, path)
            for a,b in spans:
                self.r.require(type(a) is int and type(b) is int and 0 < a <= b <= len(lines), valid)
                self.add(version, path, a, b)

    def save(self, phase):
        if self.store:
            reads = [[v,p,self.ev.trees[v][p][0],spans] for (v,p),spans in self.ranges.items()]
            self.store.record("sessions", self.key, dict(phase=phase, patch=self.patch, reads=reads,
                                                        count=self.count, incomplete=self.incomplete, failed=sorted(self.failed)))

    def add(self, version, path, start, end):
        spans = self.ranges.setdefault((version, path), [])
        if spans and spans[-1][1]+1 == start:
            spans[-1] = spans[-1][0], end
        else:
            spans.append((start,end))

    def observe(self, root, part):
        state = part["state"]
        if state.get("status") not in ("completed", "error"):
            return
        key = tool_key(part,root)
        self.count += 1
        if state["status"] != "completed":
            self.failed.add(key)
        else:
            self.failed.discard(key)
            if part["tool"] == "read":
                self.record_read(root, state)
        self.save("exploring")

    def record_read(self, root, state):
        source = (root / state["input"]["filePath"]).resolve()
        if not source.is_relative_to(root):
            return
        version, _, path = source.relative_to(root).as_posix().partition("/")
        if path not in self.ev.trees.get(version, {}):
            return
        lines = self.ev.read(version,path)
        for line in state["output"].splitlines():
            match = re.fullmatch(r"([1-9][0-9]{0,8}): (.*)", line)
            if match:
                n = int(match[1])
                if n <= len(lines) and lines[n-1] == match[2]:
                    self.add(version,path,n,n)

    def publish(self):
        for (version,path), spans in self.ranges.items():
            self.ev.ranges.setdefault((version,path), []).extend(spans)
            if self.shown is not None:
                lines = self.ev.read(version,path)
                for a,b in spans:
                    for n in range(a,b+1):
                        self.shown[version,path,n] = lines[n-1].strip()

    def material(self, original):
        # Rebuild from the pinned Git tree, never from a tool transcript. Limit
        # the replay size and explicitly report any omitted context.
        samples = []
        room = self.r.PREFETCH_BYTES
        seen = set()
        incomplete = self.incomplete or bool(self.failed)
        for (version,path), spans in self.ranges.items():
            lines = self.ev.read(version,path)
            chunk = []
            for a,b in spans:
                for n in range(a,b+1):
                    key = version,path,n
                    if key in seen:
                        continue
                    seen.add(key)
                    line = f"{n} {lines[n-1]}"
                    size = len(line.encode()) + 1
                    if size > room:
                        incomplete = True
                        continue
                    room -= size
                    chunk.append(line)
            if chunk:
                samples.append(dict(version=version,path=path,lines="\n".join(chunk)))
        data = {**original, "additional_sources": samples, "incomplete_reads":incomplete}
        return data


def write_report(r, ev, journal, role, material, batch, budget):
    """When no draft exists, compose one from the diff and durable evidence only."""
    journal.save("report")
    data = journal.material(material)
    checking = journal.shown is not None
    print("Review report stage " + r.compact(dict(batch=batch, reads=journal.count,
          files=len(journal.ranges), restored=int(journal.restored is not None),
          incomplete=int(data["incomplete_reads"]))), flush=True)
    if checking:
        answer, _ = r.ask(role + "\nNo more tools. Use unclear for missing facts.", data,
                          r.CHECKS, None, batch=batch, budget=budget, final_only=True)
    else:
        answer, _, _ = r.request_turn(ev, role + r.FINAL_ONLY, data, r.REPORT, [], batch, budget,
                                      final_only=True)
    # A fresh writer can only cite what was actually included in its packet.
    journal.incomplete = data["incomplete_reads"]
    ev.cite_sources(data["additional_sources"])
    if checking:
        for src in data["additional_sources"]:
            for line in src["lines"].split("\n"):
                n, _, code = line.partition(" ")
                journal.shown[src["version"],src["path"],int(n)] = code.strip()
    return answer
