"""Offline session recovery, policy and real CLI to local provider tests."""
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from http.server import HTTPServer
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import review as r
import opencode_review as oc
import review_session as flow
from test_opencode import Fixture
from test_review import report, reply, SENTINEL


class SessionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.file = self.dir / "state.json"
        self.cp = r.Checkpoint(dict(run=100), output=self.file)
        self.budget = r.Budget(self.cp)
        self.budget.allow(100,100)
        self.budget.settle("1",100,100,100,(93,10,1,10,0,93))
        self.ev = SimpleNamespace(patch="diff", trees={"head":{"a.rs":("oid",300)}},
                                  changed=["a.rs"], ranges={}, read=lambda *_:["a","b","c"])
        self.ev.cite_sources = lambda sources:r.Evidence.cite_sources(self.ev,sources)
        self.material = {"changed_files":["a.rs"],"patch":"diff","sources":[]}
        self.log = flow.EvidenceJournal(r, self.ev, self.budget, "1")

    def read(self, offset=1, status="completed"):
        self.log.observe(self.dir, dict(tool="read", state=dict(status=status,
            input=dict(filePath="head/a.rs",offset=offset),
            output="1: a\n2: wrong\n3: c\n4: invented")))

    def resume(self):
        return r.Checkpoint(dict(run=101),previous=self.file,resume_from=100)

    def test_receipt_only_exact_lines_without_raw_content_or_private_state(self):
        self.read()
        doc=json.loads(self.file.read_bytes())
        self.assertTrue(r.can_resume(doc))
        self.assertEqual(doc["state"]["sessions"]["1"]["reads"],
                         [["head","a.rs","oid",[[1,1],[3,3]]]])
        self.assertNotIn("invented", self.file.read_text())
        self.assertNotIn("wrong", self.file.read_text())
        self.assertNotIn("reasoning_content", self.file.read_text())

    def test_resume_uses_pinned_evidence_without_starting_cli(self):
        self.read()
        budget = r.Budget(self.resume())
        with patch.object(oc,"explore", side_effect=AssertionError), \
             patch.dict(os.environ, DEEPSEEK_API_KEY=SENTINEL), \
             patch.object(r.urllib.request,"build_opener") as opener:
            opener.return_value.open.return_value=reply(report(["a.rs"]))
            row=oc.run(r,self.ev,self.material,budget,"1",r.JUDGE,"not-available")
            payload=json.loads(opener.return_value.open.call_args.args[0].data)
        self.assertNotIn("tools",payload)
        self.assertNotIn(r.READ_SOURCE,payload["messages"][0]["content"])
        self.assertEqual(json.loads(payload["messages"][1]["content"])["additional_sources"][0]["lines"],
                         "1 a\n3 c")
        self.assertEqual(row["verdict"],"pass")
        self.assertEqual(budget.calls,2)
        self.assertEqual(budget.inputs,r.MAX_PROMPT_TOTAL-93-5000)
        self.assertEqual(self.ev.ranges["head","a.rs"],[(1,1),(3,3)])

    def test_restart_rejects_changed_blob_or_patch(self):
        self.read()
        for field, value in [("patch","other"),("trees",{"head":{"a.rs":("moved",1)}})]:
            with patch.object(self.ev,field,value),self.assertRaisesRegex(ValueError,"invalid review checkpoint"):
                flow.EvidenceJournal(r,self.ev,r.Budget(self.resume()),"1")

    def test_unresolved_failure_prevents_pass_even_after_restart(self):
        self.read(status="error")
        self.read(offset=3)
        with patch.object(r,"request_turn",return_value=(report(["a.rs"]),None,None)):
            row=oc.run(r,self.ev,self.material,r.Budget(self.resume()),"1",r.JUDGE,"no")
            self.assertEqual(row["verdict"], "uncertain")
        self.read()
        self.assertFalse(self.log.failed)

    def test_independent_checker_does_not_reuse_initial_review_or_other_lane(self):
        self.read()
        check = flow.EvidenceJournal(r,self.ev,self.budget,"check",{},owner="1")
        self.assertIsNone(check.restored)
        check.save("report")
        self.assertIsNone(flow.EvidenceJournal(r,self.ev,self.budget,"check",{},owner="11").restored)
        self.cp.complete("1",{})
        self.assertFalse(self.cp.state["sessions"])

    def test_no_new_vote_on_report_or_provider_error(self):
        for error in (ValueError("invalid review stream"),r.MalformedReply("invalid model JSON")):
            with patch.object(oc,"explore",side_effect=error),patch.object(oc,"write_report") as writer:
                with self.assertRaises(ValueError):
                    oc.run(r,self.ev,self.material,self.budget,"1",r.JUDGE,"no")
                writer.assert_not_called()

    def test_soft_limit_accounts_for_context_cost(self):
        heavy = flow.Exploration(r,r.Budget())
        light = flow.Exploration(r,r.Budget())
        for _ in range(11):
            heavy.account(180000)
            light.account(1000)
        self.assertEqual(heavy.stop_reason(180000,False),"inspection_share")
        self.assertIsNone(light.stop_reason(1000,False))
        self.assertEqual(light.stop_reason(1000,True),"repeated_query")

    def test_malformed_return_keeps_diff_and_line_evidence_without_a_new_vote(self):
        def fragment(_r, _ev, _binary, session, journal):
            session.turn = 2
            journal.observe(self.dir, dict(tool="read", state=dict(status="completed",
                input=dict(filePath="head/a.rs"), output="1: a\n2: not an exact line")))
            return '{"tool_calls":['
        with patch.object(oc, "explore", side_effect=fragment), \
             patch.dict(os.environ, DEEPSEEK_API_KEY=SENTINEL), \
             patch.object(r.urllib.request, "build_opener") as opener:
            send = opener.return_value.open
            send.return_value = reply(report(["a.rs"], "uncertain"))
            row = oc.run(r,self.ev,self.material,self.budget,"1",r.JUDGE,"no")
            self.assertEqual(row["verdict"], "uncertain")
            self.assertEqual(send.call_count, 1)
            body = json.loads(send.call_args.args[0].data)
            self.assertNotIn("tools", body)
            self.assertNotIn(r.READ_SOURCE,body["messages"][0]["content"])
            packet = json.loads(body["messages"][1]["content"])
            self.assertEqual(packet["patch"], "diff")
            self.assertEqual(packet["changed_files"], ["a.rs"])
            self.assertEqual(packet["additional_sources"][0]["lines"], "1 a")
            self.assertEqual(packet["report"], '{"tool_calls":[')

    def test_stop_before_first_tool_uses_original_material(self):
        with patch.object(flow.Exploration,"stop_reason",return_value="report_reserve"), \
             patch.object(r.urllib.request, "build_opener", side_effect=AssertionError):
            session = oc.Session(r,self.material,self.budget,"1",r.JUDGE)
            handler = SimpleNamespace(wfile=io.BytesIO(),start_stream=lambda:None)
            tools = [dict(function=dict(name=name,parameters=dict(properties={
                "filePath" if name=="read" else "path":{}}))) for name in ("read","grep","glob")]
            before = self.budget.calls
            session.forward(handler, dict(tools=tools,messages=[dict(role="user",content="go")]))
            self.assertEqual(session.handoff, "report_reserve")
            self.assertTrue(session.finished)
            self.assertIsNone(session.answer)
            self.assertEqual(self.budget.calls, before)

    def test_writer_rejects_more_reads(self):
        self.read()
        with patch.dict(os.environ, DEEPSEEK_API_KEY=SENTINEL), \
             patch.object(r.urllib.request,"build_opener") as opener:
            opener.return_value.open.return_value=reply(dict(files=[]))
            with self.assertRaisesRegex(ValueError,"invalid inspection plan"):
                oc.run(r,self.ev,self.material,r.Budget(self.resume()),"1",r.JUDGE,"no")
        self.assertEqual(opener.return_value.open.call_count,1)


class EmptyStop(Fixture):
    def do_POST(self):
        if not self.server.calls:
            return super().do_POST()
        packet=json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append(packet)
        self.send_response(200)
        if "tools" in packet:
            self.send_header("Content-Type","text/event-stream")
            self.end_headers()
            self.server.saved_at_final=json.loads(self.server.checkpoint.read_bytes())
            event=dict(model=r.MODEL, id="end", object="chat.completion.chunk",
                       choices=[dict(index=0,delta=dict(content="    "),finish_reason="stop")],
                       usage=dict(prompt_tokens=167494,completion_tokens=277))
            self.wfile.write(("data: "+json.dumps(event)+"\n\ndata: [DONE]\n\n").encode())
        else:
            self.send_header("Content-Type","application/json")
            self.end_headers()
            self.wfile.write(reply(self.server.report).read())


@unittest.skipUnless(os.getenv("OPENCODE_BIN"), "real CLI required")
class InterruptedReportTest(unittest.TestCase):
    def test_receipt_before_last_turn_and_single_tool_free_handoff(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(r,"ROOT",Path(folder)), \
                HTTPServer(("127.0.0.1",0), EmptyStop) as server:
            server.calls=[]
            server.checkpoint=Path(folder)/"checkpoint.json"
            server.report=report(["code.rs"])
            threading.Thread(target=server.serve_forever,daemon=True).start()
            self.addCleanup(server.shutdown)
            r.git("init","-q")
            commits=[]
            for name in ("caller.rs","code.rs"):
                (r.ROOT/name).write_text("// pinned test line\n")
                r.git("add",".")
                r.git("-c","user.name=Tests","-c","user.email=test@example.invalid","commit","-qm","test")
                commits.append(r.git("rev-parse","HEAD").decode().strip())
            cp=r.Checkpoint(output=server.checkpoint)
            with patch.object(r,"ENDPOINT",f"http://127.0.0.1:{server.server_port}/chat/completions"), \
                 patch.object(r,"AGENT_BINARY",Path(os.environ["OPENCODE_BIN"]).resolve()), \
                 patch.dict(os.environ,DEEPSEEK_API_KEY=SENTINEL):
                result=r.review_change(*commits,checkpoint=cp)
            self.assertEqual(result["review"]["verdict"],"pass")
            self.assertEqual(len(server.calls),3)
            self.assertNotIn("tools",server.calls[-1])
            saved=server.saved_at_final["state"]["sessions"]["1"]
            self.assertEqual(saved["count"],1)
            self.assertEqual(saved["reads"][0][1],"caller.rs")
            self.assertIn("// pinned test line",str(server.calls[-1]))
            self.assertFalse(cp.state["sessions"])
