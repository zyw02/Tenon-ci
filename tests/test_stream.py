"""Synthetic SSE responses, including a lost connection after the last text fragment."""
import contextlib
from email.message import Message
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
import review as r
import review_stream as s
from test_review import SENTINEL, HIDDEN, report

USAGE = {"prompt_tokens": 7200, "completion_tokens": 133,
         "completion_tokens_details":{"reasoning_tokens":102},
         "prompt_cache_hit_tokens":6000, "prompt_cache_miss_tokens":1200}


def event(delta, finish=None, *, model=r.MODEL, usage=None, index=0):
    value={"model":model,"choices":[{"index":index,"delta":delta,"finish_reason":finish}],"usage":usage}
    return b"data: "+json.dumps(value,ensure_ascii=False).encode()+b"\r\n\r\n"


DONE=b"data: [DONE]\n\n"
END=event({},"stop",usage=USAGE)
THINK=event({"role":"assistant","reasoning_content":HIDDEN})
ANSWER=event({"content":"{}"})


def stream(data):
    source=io.BytesIO(data)
    source.headers=Message()
    source.headers["Content-Type"]="text/event-stream; charset=UTF-8"
    return source


class Stream(unittest.TestCase):
    def parse(self, raw):
        return s.read_stream(stream(raw),r.MODEL,dict(request=1,turn=1),r.unique_object)

    def test_progress_before_finish_no_raw_payload(self):
        output=io.StringIO()
        data=(b": keep-alive\r\n\n"+event({"role":"assistant"})+THINK
              +event({"content":"中文"})+event({"content":"回复"})+END+DONE)
        with patch.object(s.progress,"active",True),patch.object(s.os,"write") as pipe, \
                contextlib.redirect_stdout(output):
            result=self.parse(data)
        self.assertNotIn(HIDDEN,json.dumps(result))
        self.assertEqual(result["choices"][0]["message"]["content"],"中文回复")
        self.assertEqual(result["usage"],USAGE)
        rows=[json.loads(c.args[1]) for c in pipe.call_args_list]
        self.assertEqual([e["phase"] for e in rows],["waiting","thinking","writing","received"])
        self.assertNotIn("first_ms",rows[0])
        self.assertEqual(rows[-1]["chunks"],3)
        self.assertEqual(rows[-1]["answer_bytes"],12)
        self.assertEqual(rows[-1]["reasoning_bytes"],len(HIDDEN))
        for private in (HIDDEN,"中文","回复",SENTINEL):
            self.assertNotIn(private, output.getvalue()+str(pipe.call_args_list))

    def test_first_packet_includes_header_wait_and_ignores_keepalive(self):
        rows=[]
        with patch.object(s.time,"monotonic",side_effect=[20.,21.,21.,40.,40.]), \
                patch.object(s.progress,"send",side_effect=lambda phase,**kw:rows.append((phase,kw))):
            s.read_stream(stream(b": keep-alive\n"+THINK+THINK+END+DONE),r.MODEL,{},r.unique_object,start=5.)
        self.assertEqual(rows[1][1]["first_ms"],16000)
        self.assertEqual([phase for phase,_ in rows],["waiting","thinking","thinking","received"])

    def test_missing_end_or_corrupt_stream_never_passes(self):
        for broken in (b"",THINK,ANSWER+END,ANSWER+DONE,THINK+END+END+DONE,
                       ANSWER+END+event({"content":"bad"})+DONE,ANSWER+event({},"stop")+DONE,
                       b'data: {"choices": [], "choices":[]}\n',b'data: {"error":"failure"}\n',
                       b"data: not-json\n",b"event: stray\n",b"X"*4_000_001,
                       event({"content":"x"},model="unexpected"),event({"role":"user"}),
                       event({"content":True}),event({"tool_calls":[1]}),event({"refusal":"no"}),
                       event({"reasoning_content":123}),event({},index=1)):
            with self.subTest(size=len(broken)),self.assertRaises(ValueError):
                self.parse(broken)

    def test_request_stream_round_trip_and_no_replay_when_interrupted(self):
        answer=report(["src/demo.rs"])
        raw=json.dumps(answer)
        data=THINK+event({"content":raw[:12]})+event({"content":raw[12:]})+END
        with patch.dict(os.environ,DEEPSEEK_API_KEY=SENTINEL), \
                patch.object(r.urllib.request,"build_opener") as b, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            op=b.return_value.open
            op.side_effect=[stream(data+DONE),stream(data)]
            budget=r.Budget()
            self.assertEqual(r.ask("judge",{},r.REPORT,None,budget=budget)[0],answer)
            self.assertEqual(budget.usage["reasoning_tokens"],102)
            self.assertEqual(budget.usage["prompt_cache_hit_tokens"],6000)
            sent=json.loads(op.call_args.args[0].data)
            self.assertTrue(sent["stream"])
            self.assertTrue(sent["stream_options"]["include_usage"])
            with self.assertRaisesRegex(ValueError,"stream interrupted"):
                r.ask("judge",{},r.REPORT,None)
            self.assertEqual(op.call_count,2)
        self.assertNotIn(HIDDEN,out.getvalue())

    def test_observer_outage_cannot_change_assessment(self):
        with patch.object(s.progress,"active",True), patch.object(s.os,"write",side_effect=BrokenPipeError), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.parse(THINK+ANSWER+END+DONE)["usage"],USAGE)

    def test_streaming_truncation_or_unconfirmed_reasoning_stays_blocking(self):
        with patch.dict(os.environ,DEEPSEEK_API_KEY=SENTINEL), \
                patch.object(r.urllib.request,"build_opener") as b,contextlib.redirect_stdout(io.StringIO()):
            b.return_value.open.side_effect=[
                stream(THINK+ANSWER+event({},"length",usage=USAGE)+DONE),
                stream(ANSWER+event({},"stop",usage={})+DONE)]
            with self.assertRaises(r.Truncated):
                r.ask("judge",{},r.REPORT,None)
            with self.assertRaisesRegex(ValueError,"unconfirmed thinking"):
                r.ask("judge",{},r.REPORT,None)

    def test_publisher_rejects_non_metrics_and_separates_processes(self):
        code="""
const assert=require('node:assert/strict')
const {parse,reviewerEnv}=require('./.github/actions/review/run.cjs')
for (const sample of [{phase:'thought'}, {phase:'thinking',line:'not metrics'},
                       {phase:'thinking',reasoning_bytes:'text'}, {phase:'waiting',request:-1},
                       {phase:'response',prompt_tokens:3.2}, {phase:'response',request:true}])
    assert.equal(parse(JSON.stringify(sample)),undefined)
assert.deepEqual(parse('{"phase":"waiting","request":2}'),{phase:'waiting',request:2})
const e=reviewerEnv({DEEPSEEK_API_KEY:'sentinel',ACTIONS_RUNTIME_TOKEN:'hidden',GITHUB_TOKEN:'hidden'})
assert.equal(e.DEEPSEEK_API_KEY,'sentinel')
assert(!JSON.stringify(e).includes('hidden'))
"""
        subprocess.run(["node","-e",code],cwd=ROOT,check=True,capture_output=True)
