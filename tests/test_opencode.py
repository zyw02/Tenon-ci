"""Run the pinned OpenCode CLI against a local DeepSeek protocol fixture."""
import http.server
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import review as r
import opencode_review as oc


class FramesTest(unittest.TestCase):
    def test_text_coalescing_preserves_tool_boundaries(self):
        output = io.BytesIO()
        frames = oc.TextFrames(output)
        for _ in range(5000):
            frames.send({"choices":[{"delta":{"reasoning_content":"x"}}]})
        tool = {"choices":[{"delta":{"tool_calls":[{"index":0}]}}]}
        frames.send(tool)
        frames.send({"choices":[{"delta":{"content":"answer"}}]})
        frames.flush()
        rows = [json.loads(row[6:]) for row in output.getvalue().splitlines() if row]
        self.assertEqual(len(rows), 22)
        self.assertEqual("".join(row["choices"][0]["delta"]["reasoning_content"]
                                 for row in rows[:-2]), "x"*5000)
        self.assertEqual(rows[-2], tool)
        self.assertEqual(rows[-1]["choices"][0]["delta"]["content"], "answer")


class Fixture(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append(body)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        if len(self.server.calls) == 1:
            action = dict(name="read", arguments=json.dumps(dict(filePath="head/caller.rs.txt")))
            result = dict(tool_calls=[dict(index=0, type="function", id="call_1", function=action)])
            finish = "tool_calls"
        else:
            ref = dict(path="code.rs", version="head", line=1, detail="checked")
            result = dict(content=json.dumps(dict(verdict="pass", inspected=["code.rs"],
                          summary="checked", basis="caller", evidence=[ref], issues=[])))
            finish = "stop"
        for delta, reason in [(dict(role="assistant", reasoning_content="fixture"), None),
                              (result, None), ({}, finish)]:
            item = dict(id="chatcmpl-1", model=r.MODEL, created=1, object="chat.completion.chunk",
                        choices=[dict(index=0, delta=delta, finish_reason=reason)],
                        usage=dict(prompt_tokens=400, completion_tokens=20, total_tokens=420,
                                   completion_tokens_details=dict(reasoning_tokens=10)))
            self.wfile.write(("data: " + json.dumps(item) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")


@unittest.skipUnless(os.getenv("OPENCODE_BIN"), "set OPENCODE_BIN to test the real CLI")
class OpenCodeTest(unittest.TestCase):
    def test_read_git_source_and_complete(self):
        binary = Path(os.environ["OPENCODE_BIN"]).resolve()
        with tempfile.TemporaryDirectory() as folder, patch.object(r, "ROOT", Path(folder)), \
                http.server.HTTPServer(("127.0.0.1", 0), Fixture) as server:
            server.calls = []
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.shutdown)
            r.git("init", "-q")
            commits = []
            for name in ("caller.rs", "code.rs"):
                (r.ROOT / name).write_text(f"// {name} pinned evidence\n")
                r.git("add", ".")
                r.git("-c", "user.name=Tests", "-c", "user.email=test@example.invalid", "commit", "-qm", "test")
                commits.append(r.git("rev-parse", "HEAD").decode().strip())
            # A repository-supplied OpenCode configuration must remain inert.
            (r.ROOT / "opencode.json").write_text('{"permission":"allow"}')
            (r.ROOT / "link").symlink_to("/etc/hosts")
            r.git("add", ".")
            r.git("-c", "user.name=Tests", "-c", "user.email=test@example.invalid",
                  "commit", "-qm", "settings")
            extra = r.git("rev-parse", "HEAD").decode().strip()
            with tempfile.TemporaryDirectory() as source:
                oc.snapshots(r, r.Evidence(commits[-1], extra, ["opencode.json"]), Path(source))
                self.assertTrue((Path(source) / "head/opencode.json.txt").is_file())
                self.assertFalse((Path(source) / "head/opencode.json").exists())
                self.assertFalse((Path(source) / "head/link.txt").exists())
            evidence = r.Evidence(*commits)
            with patch.object(r, "ENDPOINT", f"http://127.0.0.1:{server.server_port}/chat/completions"), \
                    patch.dict(os.environ, DEEPSEEK_API_KEY="fixture-token-for-testing"):
                budget = r.Budget()
                row = oc.run(r, evidence, evidence.initial(), budget, "1", r.JUDGE, binary)
            evidence.verify(row)
            self.assertIn((1, 1), evidence.ranges["head", "caller.rs"])
            self.assertEqual(budget.calls, 2)
            self.assertEqual(budget.usage["prompt_tokens"], 800)
            first, second = server.calls
            self.assertEqual(first["reasoning_effort"], "low")
            self.assertEqual(first["thinking"], {"type":"enabled"})
            self.assertEqual({tool["function"]["name"] for tool in first["tools"]}, {"read","grep","glob"})
            self.assertIn("caller.rs pinned evidence", str(second["messages"][-1]))
            self.assertIn("reasoning_content", second["messages"][-2])
