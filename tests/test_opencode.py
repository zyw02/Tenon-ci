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
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import review as r
import opencode_review as oc
import opencode_provider as provider
from review_session import tool_key


class FramesTest(unittest.TestCase):
    def test_restores_each_complete_tool_turn_and_only_that_session(self):
        session = provider.Session(r, {"changed_files":["code.rs"]}, r.Budget(), "1", r.JUDGE)
        history = [dict(role="user", content="go")]
        original = [("id-1","id-2"), ("id-1",), ("id-3",)]
        for turn, ids in enumerate(original):
            # Calls can be interleaved in the stream, and tools may finish
            # in a different order. Bind by the turn and the complete ID set.
            actions = [dict(id=cid, type="function", function=dict(name="read", arguments="{}")) for cid in ids]
            events = [dict(reasoning_content="fixture-"), dict(reasoning_content=str(turn)),
                      dict(tool_calls=[dict(index=i,**a) for i,a in reversed(list(enumerate(actions)))])]
            frames = [dict(model=r.MODEL, choices=[dict(index=0, delta=d)]) for d in events]
            frames.append(dict(model=r.MODEL, choices=[dict(index=0, delta={},finish_reason="tool_calls")],
                               usage=dict(prompt_tokens=200, completion_tokens=4)))
            source = io.BytesIO(("".join("data: "+json.dumps(f)+"\n\n" for f in frames)+"data: [DONE]\n\n").encode())
            dest = io.BytesIO()
            ceiling = session.budget.allow(200, 100)
            session.stream(source,SimpleNamespace(wfile=dest),{},500,ceiling,provider.time.monotonic())
            self.assertNotIn(b"fixture-",dest.getvalue())
            self.assertNotIn(b"reasoning_content",dest.getvalue())
            history.append(dict(role="assistant", tool_calls=actions, reasoning_content=""))
            history.extend(dict(role="tool", tool_call_id=cid, content="done") for cid in reversed(ids))
            restored = session.history(history)
            self.assertEqual([m["reasoning_content"] for m in restored if m["role"]=="assistant"],
                             [f"fixture-{n}" for n in range(turn+1)])
            self.assertNotIn("fixture-",str(history))
        for variant in (history[:-1],history+[dict(role="user")],
                        history[:-1]+[dict(role="tool", tool_call_id="wrong")],
                        history[:1]+[history[-2]]+history[2:]):
            with self.assertRaisesRegex(ValueError, "invalid inspection plan"):
                session.history(variant)
        other = provider.Session(r, {}, r.Budget(), "check", r.CHECK_ROLE, checking=True)
        with self.assertRaisesRegex(ValueError, "invalid inspection plan"):
            other.history(history)
        self.assertEqual(other.history(history[:1]),[])

    def test_stuck_loop_requires_no_new_operation_across_all_prior_turns(self):
        def read(args):
            return {"function":{"name":"read","arguments":json.dumps(args)}}
        a = read({"filePath":"head/code.rs","offset":1})
        b = read({"filePath":"head/lib.rs"})
        c = read({"offset":1,"filePath":"head/code.rs"})
        d = read({"filePath":"head/code.rs","offset":100})
        self.assertFalse(provider.repeated_queries([[a]]))
        self.assertTrue(provider.repeated_queries([[a],[b],[c]]))
        self.assertTrue(provider.repeated_queries([[a],[b],[c,b]]))
        self.assertFalse(provider.repeated_queries([[a],[b],[c,d]]))

    def test_compact_correction_does_not_reuse_large_diff_estimate(self):
        budget = r.Budget()
        budget.prompts["1"] = (1_330_000, 378000)
        budget.inputs = 80_000
        self.assertTrue(budget.has_room(budget.estimate("1", 3000)))
        self.assertEqual(budget.estimate("1", 1_332_000), 379000)
        self.assertFalse(budget.agent_can_explore(378000))

    def test_numeric_files_and_strict_json_wrapper(self):
        value = dict(verdict="pass", inspected=[1,"@3"], summary="checked", basis="caller",
                     evidence=[dict(path="code.rs", version="head", line=1, detail="checked")], issues=[])
        with patch.object(r, "ask", side_effect=AssertionError("unnecessary correction")):
            row = oc.parse_report(r, "```JSON\r\n"+json.dumps(value)+"\r\n```", r.Budget(), "1", 1)
            self.assertEqual(oc.expand_coverage(row, ["code.rs","gap.md","lib.rs"])["inspected"],
                             ["code.rs","lib.rs"])

    def test_malformed_reports_cannot_be_repaired_into_approval(self):
        for raw in ('{"verdict":"block"', '{"verdict":"pass","issues":[{}],"summary":"x"}',
                    '{"verdict":"block","summary":"x"}'):
            budget = r.Budget()
            with patch.object(r, "ask", return_value=({"verdict":"pass"},r.MODEL)) as ask:
                with self.assertRaisesRegex(ValueError, "conflicting verdict"):
                    oc.parse_report(r, raw, budget, "1", 1)
                self.assertEqual(ask.call_args.kwargs["batch"], "check")
                self.assertEqual(budget.usage["format_retries"],1)

    def test_corrected_read_requires_same_tool_path_version_and_range(self):
        root = Path("/tmp/fixture")
        def key(name, line=12):
            return tool_key({"tool":"read","state":{"input":{"filePath":name,"offset":line}}}, root)
        self.assertEqual(key("head/src/lib.rs"), key("/tmp/fixture/head/src/lib.rs"))
        self.assertNotEqual(key("base/src/lib.rs"), key("head/src/lib.rs"))
        self.assertNotEqual(key("head/src/lib.rs", 4), key("head/src/lib.rs"))

    def test_transport_retry_delivers_one_answer_in_the_same_conversation(self):
        session = provider.Session(r, {"changed_files":["code.rs"]}, r.Budget(), "1", r.JUDGE)
        event = dict(model=r.MODEL,
                     choices=[dict(index=0, delta={"reasoning_content":"fixture","content":"{}"}, finish_reason="stop")],
                     usage=dict(prompt_tokens=20,completion_tokens=3))
        response = io.BytesIO(("data: " + json.dumps(event) + "\n\ndata: [DONE]\n\n").encode())
        body = dict(messages=[dict(role="user",content="start")],
                    tools=[dict(function=dict(name=name,parameters=dict(properties=dict(filePath={},path={}))))
                           for name in ("read","grep","glob")])
        handler = SimpleNamespace(wfile=io.BytesIO(),start_stream=lambda:None)
        with patch.object(provider.urllib.request, "build_opener") as opener, patch.object(provider.time, "sleep"), \
                patch.object(r, "auth_header", return_value="Bearer local-test-credential"):
            opener.return_value.open.side_effect = [ConnectionError(), response]
            session.forward(handler, body)
        self.assertEqual(session.budget.usage["stream_retries"], 1)
        self.assertEqual(session.budget.calls, 2)
        self.assertEqual(session.turn, 1)
        self.assertEqual(handler.wfile.getvalue().count(b"[DONE]"), 1)
        self.assertEqual(session.answer, "{}")

    def test_report_ranges_never_fill_an_unreported_gap(self):
        files = ["code.rs", "README.md", "notes.md", "test.rs", "lib.rs"]
        draft = {"inspected":["@1-2", "@4-4", "lib.rs", "@3-6", "other", "@2-1"]}
        self.assertEqual(oc.expand_coverage(draft, files)["inspected"],
                         ["code.rs", "README.md", "test.rs", "lib.rs"])

    def test_only_exact_ids_in_the_pinned_scope_count(self):
        files = ["a", "b", "c", "d", "1", "4-5"]
        row = {"inspected":["1", "4-5", "@2-@3", "code 1-4", "0-3", "5..8"]}
        self.assertEqual(oc.expand_coverage(row, files)["inspected"], ["b", "c", "1", "4-5"])
        self.assertEqual(oc.expand_coverage({"inspected":["@1..2", "4"]}, files)["inspected"],
                         ["a","b","d"])

    def test_invalid_roles_and_refusals_never_become_an_answer(self):
        for extra in ({"role":"user"},{"refusal":"refused"},{"function_call":{"name":"read"}}):
            session = provider.Session(r, {"changed_files":["code.rs"]}, r.Budget(), "1", r.JUDGE)
            event = dict(model=r.MODEL, choices=[dict(index=0,delta=dict(content="{}",**extra),finish_reason="stop")])
            source = io.BytesIO(("data: " + json.dumps(event)+"\n\ndata: [DONE]\n\n").encode())
            with self.assertRaisesRegex(ValueError,"invalid review stream"):
                session.stream(source,SimpleNamespace(wfile=io.BytesIO()),{},100,100,0)
            self.assertIsNone(session.answer)

    def test_no_implicit_confirmation_of_thinking(self):
        session = provider.Session(r, {"changed_files":["code.rs"]}, r.Budget(), "1", r.JUDGE)
        final = io.BytesIO()
        event = dict(model=r.MODEL, choices=[dict(index=0, delta={"content":"{}"}, finish_reason="stop")],
                     usage=dict(prompt_tokens=20, completion_tokens=3))
        response = io.BytesIO(("data: " + json.dumps(event) + "\n\ndata: [DONE]\n\n").encode())
        ceiling = session.budget.allow(20, 100)
        with self.assertRaisesRegex(ValueError, "unconfirmed thinking mode"):
            session.stream(response, SimpleNamespace(wfile=final), {}, 100, ceiling, 0)
        self.assertNotIn(b"data:", final.getvalue())

    def test_read_limit_accounts_for_next_prompt_and_other_lanes(self):
        budget = r.Budget()
        self.assertTrue(budget.agent_can_explore(370000))
        budget.inputs = 810000
        self.assertFalse(budget.agent_can_explore(370000))
        self.assertTrue(budget.agent_can_explore(200000))
        budget.parts = 2
        budget.leaves = 2
        self.assertFalse(budget.agent_can_explore(200000))

    def test_interruption_does_not_deliver_partial_tool_call(self):
        session = provider.Session(r, {"changed_files":["code.rs"]}, r.Budget(), "1", r.JUDGE)
        event = dict(model=r.MODEL, choices=[dict(index=0, delta=dict(tool_calls=[{"index":0}]))])
        src = io.BytesIO(("data: " + json.dumps(event) + "\n\n").encode())
        dest = io.BytesIO()
        with self.assertRaises(r.StreamInterrupted) as caught:
            session.stream(src, SimpleNamespace(wfile=dest), {}, 100, 100, 0)
        self.assertFalse(caught.exception.retryable)
        self.assertNotIn(b"data:", dest.getvalue())
        self.assertEqual(session.contexts, [])

    def test_text_coalescing_preserves_tool_boundaries(self):
        output = io.BytesIO()
        frames = provider.TextFrames(output)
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
    def do_GET(self):
        self.server.unexpected_gets += 1
        self.send_error(403)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append(body)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        if len(self.server.calls) == 1:
            action = dict(name="read", arguments=json.dumps(dict(filePath="head/caller.rs")))
            result = dict(tool_calls=[dict(index=0, type="function", id="call_1", function=action)])
            finish = "tool_calls"
        else:
            ref = dict(path="code.rs", version="head", line=1, detail="checked")
            if getattr(self.server,"checking",False):
                decision = dict(checks=[dict(issue=1,status="supported",version="head",path="caller.rs",
                                             line=1,quote="// caller.rs pinned evidence",detail="verified caller")])
            else:
                decision = dict(verdict="pass", inspected=["@1-1"],
                                summary="checked", basis="caller", evidence=[ref], issues=[])
            result = dict(content=json.dumps(decision))
            finish = "stop"
        reasoning = "fixture" if finish == "tool_calls" or "tools" not in body else ""
        for delta, reason in [(dict(role="assistant", reasoning_content=reasoning), None),
                              (result, None), ({}, finish)]:
            item = dict(id="chatcmpl-1", model=r.MODEL, created=1, object="chat.completion.chunk",
                        choices=[dict(index=0, delta=delta, finish_reason=reason)],
                        usage=dict(prompt_tokens=400, completion_tokens=20, total_tokens=420,
                                   completion_tokens_details=dict(reasoning_tokens=10 if reasoning else 0)))
            self.wfile.write(("data: " + json.dumps(item) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")


@unittest.skipUnless(os.getenv("OPENCODE_BIN"), "set OPENCODE_BIN to test the real CLI")
class OpenCodeTest(unittest.TestCase):
    def test_read_git_source_and_complete(self):
        binary = Path(os.environ["OPENCODE_BIN"]).resolve()
        with tempfile.TemporaryDirectory() as folder, patch.object(r, "ROOT", Path(folder)), \
                http.server.HTTPServer(("127.0.0.1", 0), Fixture) as server:
            server.calls = []
            server.unexpected_gets = 0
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
                self.assertTrue((Path(source) / "head/caller.rs").is_file())
                self.assertFalse((Path(source) / "head/opencode.json").exists())
                self.assertFalse((Path(source) / "head/link").is_symlink())
            evidence = r.Evidence(*commits)
            # Check the actual pinned CLI, including any background npm work.
            launch = oc.subprocess.Popen
            def observe(argv, **kwargs):
                if argv[0] == binary:
                    env = kwargs["env"]
                    self.assertNotIn("DEEPSEEK_API_KEY", env)
                    self.assertEqual(env.get("npm_config_offline"), "true")
                    env["npm_config_registry"] = f"http://127.0.0.1:{server.server_port}/"
                return launch(argv, **kwargs)

            with patch.object(oc.subprocess, "Popen", side_effect=observe), \
                    patch.object(r, "ENDPOINT", f"http://127.0.0.1:{server.server_port}/chat/completions"), \
                    patch.dict(os.environ, DEEPSEEK_API_KEY="fixture-token-for-testing"):
                budget = r.Budget()
                budget.calls = 2*r.MAX_BATCHES - 2
                row = oc.run(r, evidence, evidence.initial(), budget, "1", r.JUDGE, binary)
            evidence.verify(row)
            self.assertEqual(server.unexpected_gets, 0)
            self.assertIn((1, 1), evidence.ranges["head", "caller.rs"])
            self.assertEqual(budget.calls, 2*r.MAX_BATCHES)
            self.assertEqual(budget.usage["prompt_tokens"], 800)
            first, second = server.calls
            self.assertEqual(first["reasoning_effort"], "low")
            self.assertEqual(first["thinking"], {"type":"enabled"})
            self.assertEqual({tool["function"]["name"] for tool in first["tools"]}, {"read","grep","glob"})
            # At the exploration limit a tool-bearing conversation can still
            # produce a tool fragment. Finish with the complete Git packet.
            self.assertNotIn("tools", second)
            self.assertNotIn("tool_choice", second)
            self.assertEqual([m["role"] for m in second["messages"]], ["system","user"])
            self.assertIn(r.FINAL_ONLY, second["messages"][0]["content"])
            packet = json.loads(second["messages"][1]["content"])
            self.assertEqual(packet["patch"], evidence.patch)
            self.assertEqual(packet["changed_files"], ["code.rs"])
            self.assertIn("caller.rs pinned evidence", str(packet["additional_sources"]))
            self.assertNotIn("reasoning_content", str(second))
            self.assertEqual(budget.usage["format_retries"], 0)
            # Exercise the same high-level entry point used by the runner,
            # including the real CLI, report and checkpoint bindings.
            server.calls.clear()
            with patch.object(r, "ENDPOINT", f"http://127.0.0.1:{server.server_port}/chat/completions"), \
                    patch.object(r, "AGENT_BINARY", binary), \
                    patch.dict(os.environ, DEEPSEEK_API_KEY="fixture-token-for-testing"):
                checkpoint = r.Checkpoint(output=Path(folder)/"fixture-checkpoint.json")
                report = r.review_change(*commits, checkpoint=checkpoint)
                self.assertEqual(report["review"]["verdict"], "pass")
                self.assertEqual(report["review"]["inspected"], ["code.rs"])
                self.assertEqual(report["usage"]["requests"], 2)
                self.assertEqual(server.calls[1]["messages"][-2]["reasoning_content"], "fixture")
                self.assertNotIn("reasoning_content", str(checkpoint.state))
                self.assertIn("1", checkpoint.state["reports"])
                self.assertFalse(checkpoint.state["drafts"])
                # The independent checker gets only the claims and numbered
                # windows. It can look up a missing caller, but cannot approve.
                server.calls.clear()
                server.checking = True
                issue = dict(path="code.rs", version="head", line=1, detail="P1 check caller")
                proposed = {**report["review"], "verdict":"block","issues":[issue],
                            "basis":"do not send the first reviewer's reasoning"}
                independent = r.Evidence(*commits)
                independent.initial()
                checked = r.corroborate(independent, proposed, r.Budget())
                independent.verify(checked)
                self.assertEqual(checked["verdict"],"block")
                self.assertEqual(checked["issues"],[issue])
                self.assertEqual(checked["evidence"][-1]["path"],"caller.rs")
                self.assertNotIn(proposed["basis"], str(server.calls))
                self.assertNotIn("pinned evidence",server.calls[0]["messages"][0]["content"])
                self.assertNotIn("caller.rs pinned evidence",str(server.calls[0]))
                self.assertIn("caller.rs pinned evidence",str(server.calls[1]))
                self.assertEqual(server.calls[1]["messages"][-2]["reasoning_content"], "fixture")
                self.assertEqual(server.calls[0]["max_tokens"], r.CHECK_TOKENS)
