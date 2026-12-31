"""Run OpenCode against inert snapshots and pass its draft to the review pipeline."""
import http.server
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading

from opencode_provider import Gateway, Session
from review_session import EvidenceJournal, MissingReport, write_report


def snapshots(r, ev, root):
    """Never check out project settings, hooks, symlinks or executable files."""
    entries = [(version, path, oid, size)
               for version, tree in ev.trees.items() for path, (oid, size) in tree.items()]
    limit = 256 * 1024 * 1024
    r.require(sum(entry[-1] for entry in entries) <= limit, "input exceeds review limit")
    data = subprocess.run(["git", "cat-file", "--batch"], cwd=r.ROOT, env=r.git_env(),
                          input="".join(f"{entry[2]}\n" for entry in entries).encode(),
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=90, check=True).stdout
    offset = 0
    for version, path, oid, size in entries:
        header = f"{oid} blob {size}\n".encode()
        r.require(data.startswith(header, offset), "stale source")
        offset += len(header)
        raw = data[offset:offset + size]
        offset += size + 1
        if b"\0" in raw or any(p in ("", ".", "..") for p in path.split("/")):
            continue
        # Match the paths in Git and the diff, without activating any local
        # OpenCode instructions or configuration, even in nested directories.
        dest = root / version / path
        if any(part.startswith(".") for part in Path(path).parts):
            continue
        if dest.name.lower() in {"opencode.json", "opencode.jsonc", "agents.md", "claude.md", "context.md"}:
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw)


def config(port, token, model, window, output, adapter):
    provider = dict(npm=adapter.as_uri(),
                    options=dict(apiKey=token, baseURL=f"http://127.0.0.1:{port}"),
                    models={model:dict(name="Flash", reasoning=True, tool_call=True,
                                       limit=dict(context=window, output=output))})
    return dict(enabled_providers=["deepseek"], provider={"deepseek":provider},
                permission={"*":"deny", "external_directory":"deny",
                            "read":"allow", "grep":"allow", "glob":"allow"},
                autoupdate=False, share="disabled", lsp=False, snapshot=False,
                compaction=dict(auto=False))


def expand_coverage(report, paths):
    """Resolve only explicitly reported IDs against this exact patch, including on repair."""
    covered = set()
    known = set(paths)
    for value in report["inspected"]:
        if value in known:
            covered.add(value)
            continue
        match = re.fullmatch(r"@?([1-9][0-9]{0,3})(?:(?:-|\.\.)@?([1-9][0-9]{0,3}))?", value)
        if match:
            first, last = int(match[1]), int(match[2] or match[1])
            if 1 <= first <= last <= len(paths):
                covered.update(paths[first - 1:last])
    return {**report, "inspected":[name for name in paths if name in covered]}


def explore(r, ev, binary, session, journal):
    """Drain CLI events immediately, even if the model or the process later fails."""
    with tempfile.TemporaryDirectory(prefix="review-") as temp, http.server.HTTPServer(
            ("127.0.0.1", 0), Gateway) as server:
        root = Path(temp) / "source"
        root.mkdir()
        subprocess.run(["git", "init", "-q", "--template="], cwd=root, env=r.git_env(), check=True)
        snapshots(r, ev, root)
        # Supply the provider and ripgrep from the same verified lockfile.
        # The agent never needs to install packages while a review is running.
        packages = Path(__file__).resolve().parent / "agent/node_modules"
        adapter = packages / "@ai-sdk/deepseek/dist/index.js"
        rg = packages / "@vscode/ripgrep-linux-x64/bin/rg"
        r.require(adapter.is_file() and rg.is_file(), "missing OpenCode dependency")
        cache_bin = Path(temp) / ".cache/opencode/bin"
        cache_bin.mkdir(parents=True)
        shutil.copy(rg, cache_bin / "rg")
        settings = config(server.server_port, session.token, r.MODEL, r.CONTEXT_WINDOW, r.REPORT_TOKENS, adapter)
        # --pure still starts an npm install for the optional plugin SDK in
        # each fresh home. This runner uses only preinstalled tools. Avoid a
        # registry lookup (and version drift) while the model is responding.
        env = dict(HOME=temp, PATH="/usr/bin:/bin", OPENCODE_CONFIG_CONTENT=r.compact(settings),
                   npm_config_offline="true",
                   OPENCODE_DISABLE_MODELS_FETCH="1", OPENCODE_DISABLE_AUTOUPDATE="1",
                   OPENCODE_DISABLE_PROJECT_CONFIG="1", OPENCODE_DISABLE_DEFAULT_PLUGINS="1",
                   OPENCODE_EXPERIMENTAL_DISABLE_FILEWATCHER="true", OPENCODE_DISABLE_FFF="1")
        server.session = session
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        command = [binary, "run", "--pure", "--format", "json", "-m",
                   "deepseek/" + r.MODEL, "Review the assigned change."]
        cli_error = False
        try:
            with subprocess.Popen(command, env=env, cwd=root, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as child:
                deadline = threading.Timer(6600, child.kill)
                deadline.daemon = True
                deadline.start()
                try:
                    for line in child.stdout:
                        event = json.loads(line)
                        if event["type"] == "tool_use":
                            journal.observe(root, event["part"])
                        elif event["type"] == "error":
                            cli_error = True
                    code = child.wait()
                finally:
                    deadline.cancel()
                    if child.poll() is None:
                        child.kill()
        finally:
            server.shutdown()
            thread.join()
            session.contexts.clear()
        if session.error:
            raise session.error
        if code or cli_error or not session.finished:
            # A delivered verdict cannot be replaced even if the client fails at exit.
            if session.answer:
                raise ValueError("invalid review stream")
            if session.thinking_confirmed and journal.count:
                raise MissingReport("cli_exit")
            raise ValueError("incomplete review response")
        # Never discard a blocker because the CLI omitted a tool receipt.
        if journal.count != session.reads:
            journal.incomplete = True
            print(f"OpenCode receipts: observed={journal.count} expected={session.reads}", flush=True)
        return session.answer


def decode(r, raw, ev, budget, batch, checking, turn, repair_context):
    r.require(r.auth_header().removeprefix("Bearer ") not in raw, "invalid response")
    if checking:
        try:
            row = json.loads(unwrap(raw), object_pairs_hook=r.unique_object)
        except json.JSONDecodeError:
            raise r.MalformedReply("invalid model JSON") from None
        r.check_shape(row, r.CHECKS)
    else:
        row = expand_coverage(parse_report(r, raw, budget, batch, turn, repair_context), ev.changed)
    r.require(r.auth_header().removeprefix("Bearer ") not in r.compact(row), "invalid response")
    return row


def run(r, ev, material, budget, batch, role, binary, *, shown=None, owner=None):
    journal = EvidenceJournal(r, ev, budget, batch, shown, owner)
    checking = shown is not None
    row = None
    if journal.restored is None:
        session = Session(r, material, budget, batch, role, checking=checking)
        try:
            raw = explore(r, ev, binary, session, journal)
        except MissingReport as missing:
            journal.incomplete = journal.count != session.reads
            print(f"OpenCode handoff ({missing.reason}), {journal.count} tool results.", flush=True)
            r.progress.send("retry", request=session.last_request, turn=session.turn, retries=1,
                            finalizing=1, handoff=1, opencode=1, tool_results=journal.count)
        else:
            if session.handoff is None:
                budget.current.request = session.last_request
                print(f"OpenCode completion: {session.turn} turns, {journal.count} tool results, "
                      f"{len(journal.failed)} unresolved, {len(raw.encode())} report bytes.", flush=True)
                row = decode(r, raw, ev, budget, batch, checking, session.turn,
                             lambda: journal.material(material))
                journal.publish()
            else:
                r.require(raw is None, "invalid review stream")
    if row is None:
        row = write_report(r, ev, journal, role, material, batch, budget)
        if not checking:
            row = expand_coverage(row, ev.changed)
    if journal.failed or journal.incomplete:
        if checking:
            for check in row["checks"]:
                if check["status"] == "supported":
                    check["status"] = "unclear"
        elif row["verdict"] == "pass":
            row = {**row, "verdict":"uncertain", "summary":"部分源码工具调用失败，需要核实。",
                   "basis":"自动评审未能确认请求的全部源码，暂缓批准。"}
    return row


def unwrap(raw):
    wrapped = re.fullmatch(r"```(?:json)?\s*(\{.*\})\s*```", raw.strip(), re.DOTALL | re.I)
    return wrapped[1] if wrapped else raw


def parse_report(r, raw, budget, batch, turn, repair_context=None):
    raw = unwrap(raw)
    try:
        value = json.loads(raw, object_pairs_hook=r.unique_object)
    except json.JSONDecodeError:
        retry = budget.use_format_retry(r.MalformedReply("invalid model JSON"))
        r.progress.send("retry", opencode=1, request=budget.calls, turn=turn, retries=retry, invalid_json=1)
        packet = repair_context() if repair_context else {}
        fixed, _ = r.ask("Restore strictly valid JSON for the supplied report. Preserve all "
                         "issues and citations. Return uncertain if ambiguous. Review the supplied "
                         "diff and numbered sources, list the exact changed paths inspected and "
                         "cite evidence. Never approve a malformed report. No source requests.",
                         dict(**packet, report=raw), r.REPORT, r.CHECK_TOKENS,
                         batch="check", budget=budget, final_only=True)
        r.require(fixed.get("verdict") in ("block", "uncertain"), "conflicting verdict")
        return fixed
    # An integer unambiguously refers to the numeric index. Never interpret
    # a filename or a partial match as evidence for an unreported file.
    item = value
    if isinstance(value, dict) and len(value)==1 and next(iter(value)) in ("report", "review"):
        item = next(iter(value.values()))
    if isinstance(item, dict) and isinstance(item.get("inspected"), list):
        item["inspected"] = [f"@{v}" if type(v) is int and v > 0 else v for v in item["inspected"]]
    try:
        return r.report_shape(value, r.REPORT, dict(request=budget.calls, turn=turn))
    except r.ReportShapeError as error:
        retry = budget.use_format_retry(error)
        r.progress.send("retry", opencode=1, request=budget.calls, turn=turn, retries=retry, invalid_fields=1)
        # Repair syntax only, never permit a weaker verdict.
        correction = dict(repair_context() if repair_context else {}, report=value, error=error.diagnostic)
        fixed, _ = r.ask("Correct the JSON fields only. Keep all findings, paths and citations. "
                         "Do not change the verdict or request files.", correction, r.REPORT,
                         r.CHECK_TOKENS, batch="check", budget=budget, final_only=True)
        r.require(fixed.get("verdict") == item.get("verdict")
                  and r.SEVERITY[fixed["verdict"]] >= r.SEVERITY[error.floor], "conflicting verdict")
        return fixed
