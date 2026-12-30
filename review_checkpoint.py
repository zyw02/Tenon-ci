"""Carry verified work into a protected continuation workflow."""

import json
from threading import RLock
from pathlib import Path

MAX_BYTES = 4 * 1024 * 1024
CHECKPOINT_FILE = Path("review-checkpoint.json")


def can_resume(document):
    state = document["state"]
    budget = state["budget"]
    if not budget or not any(state[key] for key in ("lookups", "drafts", "reports", "sessions")):
        return False
    # No fresh budget on restart. An interrupted request may already be billed.
    inputs, outputs = budget["pending"] or (0, 0)
    return budget["inputs"] > inputs and budget["outputs"] - outputs >= 16384


class Checkpoint:
    def __init__(self, binding=None, attempt=1, output=None, previous=None, *, resume_from=None):
        self.lock = RLock()
        self.binding, self.attempt, self.output = binding, attempt, output
        self.state = {"budget": None, "splits": {}, "reports": {}, "drafts": {}, "lookups": {}, "formats": {}, "sessions": {}}
        if resume_from is None:
            return
        expected = (1, {**binding, "run":resume_from}, 1)
        if previous is None or not previous.is_file():
            raise ValueError("missing review checkpoint")
        if previous.is_symlink() or not 0 < previous.stat().st_size <= MAX_BYTES:
            raise ValueError("invalid review checkpoint")
        saved = json.loads(previous.read_bytes())
        if ((saved["schema"], saved["binding"], saved["attempt"]) != expected
                or saved["state"].keys() != self.state.keys()
                or not all(isinstance(saved["state"][k], dict) for k in ("splits", "reports", "drafts", "lookups", "formats", "sessions"))):
            raise ValueError("invalid review checkpoint")
        self.state = saved["state"]

    def save(self):
        if self.output is None:
            return
        payload = json.dumps(dict(schema=1, binding=self.binding, attempt=self.attempt,
                                  state=self.state), ensure_ascii=False, separators=(",", ":")).encode()
        if len(payload) > MAX_BYTES:
            raise ValueError("oversize review checkpoint")
        temporary = self.output.with_suffix(".tmp")
        temporary.write_bytes(payload)
        temporary.replace(self.output)

    def record(self, section, key, value):
        with self.lock:
            self.state[section][key] = value
            self.save()

    def get(self, section, key):
        with self.lock:
            return self.state[section].get(key)

    def set_budget(self, budget):
        with self.lock:
            self.state["budget"] = budget
            self.save()

    def complete(self, key, report):
        with self.lock:
            for section in ("drafts", "lookups"):
                self.state[section].pop(key, None)
            self.state["sessions"].pop(key, None)
            self.state["sessions"].pop("check:" + key, None)
            self.record("reports", key, report)
