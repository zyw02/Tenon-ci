"""Offline tests for whole-PR review, repository reads and provider accounting."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import review as r

SENTINEL = "private-placeholder-no-real-key"
HIDDEN = "must-never-appear-in-a-log-or-next-turn"


def reply(answer, *, reason="stop", inputs=5000, outputs=600, thinking=470):
    return io.BytesIO(json.dumps({
        "model": r.MODEL,
        "choices": [{"finish_reason": reason, "message": {
            "role": "assistant", "content": json.dumps(answer), "reasoning_content": HIDDEN}}],
        "usage": {"prompt_tokens": inputs, "completion_tokens": outputs,
                  "completion_tokens_details": {"reasoning_tokens": thinking}},
    }).encode())


def raw_reply(content, **kwargs):
    data = json.loads(reply(None, **kwargs).read())
    data["choices"][0]["message"]["content"] = content
    return io.BytesIO(json.dumps(data).encode())


def citation(path):
    return {"version": "head", "path": path, "line": 1, "detail": "source"}


def report(paths, outcome="pass"):
    ref = citation(paths[0])
    return {"inspected": paths, "verdict": outcome, "summary": "decision", "basis": "source",
            "evidence": [ref], "issues": [ref] if outcome == "block" else []}


class ConversationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for m in (patch.object(r, "ROOT", self.root),
                  patch.dict(os.environ, {"DEEPSEEK_API_KEY": SENTINEL})):
            m.start()
            self.addCleanup(m.stop)
        opener = patch.object(r.urllib.request, "build_opener")
        self.open = opener.start().return_value.open
        self.addCleanup(opener.stop)
        r.git("init", "-b", "main", "-q")
        (self.root/"caller.rs").write_text("fn called_from_app() {}\n")
        (self.root/"case.rs").write_text("fn regression_case() {}\n")
        self.base = self.commit()
        self.path = "code.rs"
        (self.root/self.path).write_text("fn entry_point() {}\n")
        self.head = self.commit()
        self.out = io.StringIO()
        self.read = {"files": [{"version": "head", "path": "caller.rs", "anchor": "called_from_app"}]}

    def commit(self):
        r.git("add", ".")
        r.git("-c", "user.name=Tests", "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture")
        return r.git("rev-parse", "HEAD").decode().strip()

    def review(self, *responses):
        self.open.side_effect = list(responses)
        with contextlib.redirect_stdout(self.out):
            return r.review_change(self.base, self.head)

    def payloads(self):
        return [json.loads(call.args[0].data) for call in self.open.call_args_list]

    def metrics(self):
        return [json.loads(line.removeprefix("Review usage ")) for line in self.out.getvalue().splitlines()
                if line.startswith("Review usage ")]

    def test_one_request_contains_entire_large_change(self):
        for n in range(87):
            (self.root/f"part{n:02}.rs").write_text("fn extra() {}\n")
        (self.root/self.path).write_text("a long source line\n"*45_000 + "LAST_LINE\n")
        self.head = self.commit()
        paths = r.changed_paths(self.base, self.head)
        result = self.review(reply(report(paths)))
        request, = self.payloads()
        self.assertEqual(len(paths), 88)
        self.assertEqual(request["max_tokens"], 393216)
        self.assertEqual(request["reasoning_effort"], "high")
        self.assertEqual(request["thinking"], {"type": "enabled"})
        data = json.loads(request["messages"][-1]["content"])
        raw = r.git("diff", "--no-ext-diff", "--no-textconv", "--no-renames", "-U6", self.base, self.head)
        self.assertEqual(data["patch"].encode(), raw)
        self.assertIn("LAST_LINE", data["patch"])
        self.assertEqual(result["batches"][0]["patch_sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(result["review"]["inspected"], paths)
        self.assertIsNone(result["cross_verdict"])

    def test_followups_only_supply_new_evidence_and_omit_thinking(self):
        follow = {"files": [{"version":"base", "path":"case.rs", "anchor":"regression_case"}]}
        decision = report([self.path])
        decision["evidence"].append(citation("caller.rs"))
        info = self.review(reply(self.read), reply(follow), reply(decision))
        calls = self.payloads()
        self.assertEqual([len(p["messages"]) for p in calls], [2, 4, 6])
        self.assertEqual(calls[2]["messages"][:4], calls[1]["messages"])
        self.assertEqual(json.loads(calls[2]["messages"][2]["content"]), self.read)
        self.assertIn("regression_case", calls[2]["messages"][-1]["content"])
        self.assertIn("called_from_app", calls[1]["messages"][-1]["content"])
        self.assertNotIn("called_from_app", calls[2]["messages"][-1]["content"])
        self.assertEqual([m["turn"] for m in self.metrics()], [1, 2, 3])
        self.assertEqual(info["review"], decision)
        for private in (HIDDEN, SENTINEL):
            self.assertNotIn(private, json.dumps([calls, info]))
        for private in (HIDDEN, SENTINEL, self.path, "called_from_app", "decision"):
            self.assertNotIn(private, self.out.getvalue())

    def test_turn_six_recovery_preserves_evidence_and_issues_without_replaying_bad_json(self):
        reads = []
        for i in range(5):
            path = f"dependency{i}.rs"
            (self.root/path).write_text(f"fn site_{i}() {{}}\n")
            reads.append({"files": [{"version":"head", "path":path, "anchor":f"site_{i}"}]})
        self.base = self.commit()
        (self.root/self.path).write_text("fn entry_point() { site_4(); }\n")
        self.head = self.commit()
        decision = report(r.changed_paths(self.base, self.head), "block")
        decision["evidence"].append(citation("dependency4.rs"))
        invalid = '{"files":[{"path":"private-broken-answer", "anchor":"println!("abc")"}]}'
        info = self.review(*(reply(req) for req in reads), raw_reply(invalid), reply(decision))
        calls = self.payloads()
        self.assertEqual(len(calls), 7)
        before, after = [p["messages"] for p in calls[-2:]]
        self.assertEqual(before[:-1], after[:-1])
        last = json.loads(after[-1]["content"])
        self.assertEqual(last.pop("reply_format")["attempt"], 1)
        self.assertEqual(last, json.loads(before[-1]["content"]))
        self.assertEqual([m["turn"] for m in self.metrics()], [1, 2, 3, 4, 5, 6, 6])
        self.assertEqual(info["review"], decision)
        self.assertEqual(len(info["batches"]), 1)
        for private in (SENTINEL, HIDDEN, "private-broken-answer"):
            self.assertNotIn(private, json.dumps(calls) + self.out.getvalue())

    def test_retry_can_supply_another_valid_read_before_the_verdict(self):
        second = {"files": [{"version":"head", "path":"case.rs", "anchor":"regression_case"}]}
        info = self.review(reply(self.read), raw_reply('{"files":'), reply(second),
                           reply(report([self.path])))
        prev, final = [p["messages"] for p in self.payloads()[-2:]]
        self.assertEqual(final[:-2], prev)
        self.assertEqual(json.loads(final[-2]["content"]), second)
        self.assertIn("regression_case", final[-1]["content"])
        self.assertEqual(info["review"]["verdict"], "pass")

    def test_invalid_syntax_uses_one_shared_retry_budget_across_turns(self):
        bad = '{"verdict":"pass",'
        with self.assertRaisesRegex(ValueError, "invalid model JSON"):
            self.review(raw_reply(bad), reply(self.read), raw_reply(bad), raw_reply(bad),
                        reply(report([self.path])))
        self.assertEqual(self.open.call_count, 4)
        self.assertEqual([m["turn"] for m in self.metrics()], [1, 1, 2, 2])
        self.assertNotIn(bad, self.out.getvalue())

    def test_format_retry_obeys_the_shared_token_budget(self):
        with patch.object(r,"MAX_COMPLETION_TOTAL",700):
            self.review(raw_reply("bad syntax", outputs=600), reply(report([self.path]), outputs=100))
        self.assertEqual([p["max_tokens"] for p in self.payloads()], [700, 100])
        with patch.object(r,"MAX_COMPLETION_TOTAL",600), self.assertRaisesRegex(ValueError,"budget"):
            self.review(raw_reply("bad syntax", outputs=600))
        self.assertEqual(self.open.call_count, 3)

    def test_format_retry_does_not_relax_verdict_evidence_or_envelope_checks(self):
        valid = report([self.path])
        for failed in (reply({**valid, "inspected":[]}), reply({**valid,"issues":[citation(self.path)]}),
                       reply({**valid, "evidence":[{**citation(self.path), "line":101}]})):
            n = self.open.call_count
            with self.assertRaises(ValueError):
                self.review(raw_reply("bad syntax"), failed, reply(valid))
            self.assertEqual(self.open.call_count, n + 2)
        for failed in (raw_reply('{"files":[],"files":[]}'), io.BytesIO(b'invalid envelope'),
                       raw_reply('{"bad":"' + SENTINEL), raw_reply("bad syntax", reason="length")):
            n = self.open.call_count
            with self.assertRaises(ValueError):
                self.review(failed, reply(valid))
            self.assertEqual(self.open.call_count, n + 1)

    def test_unknown_path_or_repetition_does_not_authorize_or_loop(self):
        bad = {"files": [{"version":"head", "path":"../file", "anchor":""}]}
        with self.assertRaises(ValueError):
            self.review(reply(bad))
        with self.assertRaisesRegex(ValueError, "no new source"):
            self.review(reply(self.read), reply(self.read), reply(report([self.path])))
        self.assertEqual(self.open.call_count, 3)

    def test_truncation_logs_only_counts_and_respects_the_model_ceiling(self):
        cut = reply(report([self.path]), reason="length", outputs=393216, thinking=393210)
        with self.assertRaisesRegex(ValueError, "token limit"):
            self.review(cut)
        self.assertEqual(self.open.call_count, 1)
        usage, = self.metrics()
        self.assertEqual(usage["stage"], "review")
        self.assertEqual(usage["prompt_tokens"], 5000)
        self.assertEqual(usage["completion_tokens"], 393216)
        self.assertEqual(usage["reasoning_tokens"], 393210)
        self.assertEqual(usage["finish_reason"], "length")
        self.assertNotIn(HIDDEN, self.out.getvalue())

    def test_widen_only_once_if_actual_input_leaves_room(self):
        (self.root/self.path).write_text("line\n"*243_000)
        self.head = self.commit()
        cut = reply({}, reason="length", inputs=320_000, outputs=304_000, thinking=303_999)
        self.review(cut, reply(report([self.path])))
        first, second = self.payloads()
        self.assertLess(first["max_tokens"], second["max_tokens"])
        self.assertEqual(second["max_tokens"], r.REPORT_TOKENS)
        self.assertEqual(first["messages"], second["messages"])

    def test_budget_is_shared_and_unused_capacity_is_not_billed_twice(self):
        with patch.object(r,"MAX_COMPLETION_TOTAL",999):
            self.review(reply(self.read, outputs=600), reply(report([self.path]), outputs=300))
        self.assertEqual([p["max_tokens"] for p in self.payloads()], [999,399])
        with patch.object(r,"MAX_COMPLETION_TOTAL",600), self.assertRaisesRegex(ValueError,"budget"):
            self.review(reply(self.read, outputs=600))
        self.assertEqual(self.open.call_count,3)

    def test_only_a_confirmed_context_error_justifies_more_than_one_part(self):
        for status in (400, 402):
            error = urllib.error.HTTPError(r.ENDPOINT,status,SENTINEL,{},io.BytesIO(b'{"error":{"code":"other"}}'))
            with self.assertRaises(ValueError):
                self.review(error)
        self.assertEqual(self.open.call_count,2)
        self.assertNotIn(SENTINEL, self.out.getvalue())
        (self.root/"second.rs").write_text("fn second() {}\n")
        self.head = self.commit()
        error = urllib.error.HTTPError(r.ENDPOINT,400,SENTINEL,{},io.BytesIO(
            b'{"error":{"code":"context_length_exceeded"}}'))
        agg = report([self.path])
        del agg["inspected"]
        agg["evidence"].append(citation("second.rs"))
        again = urllib.error.HTTPError(r.ENDPOINT,400,SENTINEL,{},io.BytesIO(
            b'{"error":{"code":"context_length_exceeded"}}'))
        result = self.review(error,again,reply(report([self.path],"block")),reply(report(["second.rs"])),reply(agg))
        wide, narrow = self.payloads()[2:4]
        self.assertEqual(wide["messages"], narrow["messages"])
        self.assertGreater(wide["max_tokens"], narrow["max_tokens"])
        self.assertEqual(result["review"]["verdict"],"block")
        self.assertEqual(result["cross_verdict"],"pass")
        self.assertEqual(len(result["batches"]),2)

    def test_provider_context_rejection_reduces_reservation_before_dividing_input(self):
        error = urllib.error.HTTPError(r.ENDPOINT, 400, SENTINEL, {}, io.BytesIO(
            b'{"error":{"code":"context_length_exceeded"}}'))
        self.review(error, reply(report([self.path])))
        first, second = self.payloads()
        self.assertEqual(first["messages"], second["messages"])
        self.assertEqual(second["max_tokens"], r.DEFAULT_THINKING_TOKENS)

    def test_new_turn_uses_measured_prompt_size(self):
        b = r.Budget()
        b.prompts["1"] = (800000, 103000)
        self.assertEqual(b.estimate("1", 806000), 106000)
        self.assertNotEqual(b.estimate("10", 806000), 106000)

    def test_nondecision_or_partial_coverage_fails_without_retries(self):
        with self.assertRaises(ValueError):
            self.review(reply(report(["unrelated.rs"])))
        with self.assertRaises(ValueError):
            self.review(reply({"verdict":"pass"}))
        self.assertEqual(self.open.call_count,2)


if __name__ == "__main__":
    unittest.main()
