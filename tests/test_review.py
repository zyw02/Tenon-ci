"""Offline tests for whole-PR review, repository reads and provider accounting."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from threading import Barrier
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


def assessment(i=1, **changes):
    return {**citation("code.rs"), "issue":i, "status":"supported",
            "quote":"fn entry_point() {}", **changes}


def checked(**changes):
    return reply({"checks":[assessment(**changes)]})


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
        (self.root/r.TOOLCHAIN_MANIFEST).write_text('[toolchain]\nchannel = "1.98.1"\n')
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

    def checkpoint(self, attempt=1, binding=None):
        if not hasattr(self, "checkpoint_dir"):
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            self.checkpoint_dir = Path(tmp.name)
        if binding is None:
            binding = {"run": 28 + attempt, "head": self.head, "base": self.base}
        folder = self.checkpoint_dir / f"review-state-29-{attempt}"
        folder.mkdir()
        previous = self.checkpoint_dir / f"review-state-29-{attempt - 1}" / "review-checkpoint.json"
        return r.Checkpoint(binding, 1, folder / "review-checkpoint.json", previous,
                            resume_from=27 + attempt if attempt > 1 else None)

    def run_checkpoint(self, checkpoint, *responses):
        self.open.reset_mock()
        self.open.side_effect = list(responses)
        with contextlib.redirect_stdout(self.out):
            return r.review_change(self.base, self.head, checkpoint=checkpoint)

    def test_resume_joint_citation_repair_keeps_verified_parts_and_spent_budget(self):
        (self.root/"second.rs").write_text("fn second() {}\n")
        self.head = self.commit()

        def overflow():
            return urllib.error.HTTPError(r.ENDPOINT, 400, SENTINEL, {}, io.BytesIO(
                b'{"error":{"code":"context_length_exceeded"}}'))

        joint = report([self.path])
        del joint["inspected"]
        joint["evidence"] = [citation(self.path), {**citation("second.rs"), "line": 7}]
        def respond(req, **_):
            document = json.loads(json.loads(req.data)["messages"][-1]["content"])
            if "groups" in document:
                return reply(joint)
            if "changed_files" not in document:
                raise TimeoutError
            paths = document["changed_files"]
            if len(paths) > 1:
                raise overflow()
            return reply(report(paths))

        first = self.checkpoint()
        self.open.side_effect = respond
        with contextlib.redirect_stdout(self.out), self.assertRaises(TimeoutError):
            r.review_change(self.base, self.head, checkpoint=first)
        self.assertEqual(set(first.state["reports"]), {"10", "11"})
        self.assertEqual(set(first.state["drafts"]), {"joint"})
        payload = first.output.read_text()
        self.assertNotIn(HIDDEN, payload)
        self.assertNotIn(SENTINEL, payload)
        self.assertTrue(r.can_resume(json.loads(payload)))

        restored = self.checkpoint(2)
        fix = dict(version="head", path="second.rs", line=1, quote="fn second() {}")
        result = self.run_checkpoint(restored, reply({"citations": [fix]}))
        request, = self.payloads()
        self.assertEqual(request["max_tokens"], r.CITATION_TOKENS)
        self.assertEqual(result["review"]["verdict"], "pass")
        self.assertEqual(result["review"]["inspected"], [self.path, "second.rs"])
        self.assertEqual(result["cross_verdict"], "pass")
        self.assertEqual(result["usage"]["requests"], 7)
        self.assertEqual(set(restored.state["reports"]), {"10", "11", "joint"})

    def test_failed_parallel_section_can_resume_without_repeating_sibling(self):
        second_path = "second.rs"
        (self.root/second_path).write_text("fn second() {}\n")
        self.head = self.commit()
        first = self.checkpoint()
        both_started = Barrier(2)

        def fail_one(req, **_):
            document = json.loads(json.loads(req.data)["messages"][-1]["content"])
            paths = document["changed_files"]
            if len(paths) == 2:
                raise urllib.error.HTTPError(r.ENDPOINT, 400, SENTINEL, {}, io.BytesIO(
                    b'{"error":{"code":"context_length_exceeded"}}'))
            both_started.wait(timeout=5)
            if paths == [second_path]:
                raise TimeoutError
            return reply(report(paths))

        self.open.side_effect = fail_one
        with contextlib.redirect_stdout(self.out), self.assertRaises(TimeoutError):
            r.review_change(self.base, self.head, checkpoint=first)
        self.assertEqual(set(first.state["reports"]), {"10"})
        self.assertTrue(r.can_resume(json.loads(first.output.read_bytes())))
        joint = report([self.path])
        del joint["inspected"]
        joint["evidence"].append(citation(second_path))
        result = self.run_checkpoint(self.checkpoint(2), reply(report([second_path])), reply(joint))
        part, final = [json.loads(p["messages"][-1]["content"]) for p in self.payloads()]
        self.assertEqual(part["changed_files"], [second_path])
        self.assertEqual(len(final["groups"]), 2)
        self.assertEqual(result["review"]["verdict"], "pass")

    def test_resume_followup_rebuilds_the_same_conversation_from_git(self):
        from test_stream import THINK, ANSWER, stream

        first = self.checkpoint()
        with self.assertRaises(r.StreamInterrupted):
            self.run_checkpoint(first, reply(self.read), stream(THINK + ANSWER))
        self.assertIn("1", first.state["lookups"])
        lost = self.payloads()[-1]
        restored = self.checkpoint(2)
        result = self.run_checkpoint(restored, reply(report([self.path])))
        received, = self.payloads()
        self.assertEqual(received["messages"], lost["messages"])
        self.assertLess(received["max_tokens"], lost["max_tokens"])
        self.assertEqual(result["usage"]["requests"], 3)
        self.assertEqual(result["usage"]["lookups"], 1)

    def test_resume_keeps_valid_reads_and_unresolved_constraints_from_mixed_selection(self):
        from test_stream import THINK, ANSWER, stream

        read = {"files":[None, *self.read["files"], {"version":"invalid","path":"case.rs","anchor":""}]}
        first = self.checkpoint()
        with self.assertRaises(r.StreamInterrupted):
            self.run_checkpoint(first, reply(read), stream(THINK + ANSWER))
        prior = self.payloads()[-1]
        follow = json.loads(prior["messages"][-1]["content"])
        self.assertEqual(follow["unresolved"], {"fields":1,"version":1})
        self.assertIn("called_from_app", follow["additional_sources"][0]["lines"])

        restored = self.checkpoint(2)
        with self.assertRaisesRegex(ValueError, "invalid inspection plan"):
            self.run_checkpoint(restored, reply(report([self.path])))
        only, = self.payloads()
        self.assertEqual(only["messages"], prior["messages"])

    def test_resume_rejects_wrong_identity_and_missing_attempt(self):
        first = self.checkpoint()
        self.run_checkpoint(first, reply(report([self.path])))
        with self.assertRaisesRegex(ValueError, "invalid review checkpoint"):
            self.checkpoint(2, {**first.binding, "head":"different"})
        (self.checkpoint_dir / "review-state-29-2").rmdir()
        with self.assertRaisesRegex(ValueError, "missing review checkpoint"):
            r.Checkpoint({**first.binding, "run":31}, 1, first.output,
                         first.output.parent / "missing.json", resume_from=30)

    def test_cross_run_continuation_reads_only_the_requested_parent_artifact(self):
        first = self.checkpoint()
        original = self.run_checkpoint(first, reply(report([self.path])))
        binding = {**first.binding, "run": 30}
        second = r.Checkpoint(binding, 1, previous=first.output, resume_from=29)
        result = self.run_checkpoint(second)
        self.assertEqual(result, original)
        self.open.assert_not_called()
        with self.assertRaisesRegex(ValueError, "invalid review checkpoint"):
            r.Checkpoint(binding, 1, previous=first.output, resume_from=28)

    def test_pr27_split_sized_inputs_can_use_the_full_model_output(self):
        budget = r.Budget()
        for label, size, usage in (("10", 1_763_710, 554_957), ("11", 2_025_267, 579_098)):
            estimate = budget.estimate(label, size)
            self.assertGreaterEqual(r.CONTEXT_WINDOW - estimate - 1024, r.REPORT_TOKENS)
            self.assertGreaterEqual(r.CONTEXT_WINDOW - usage, r.REPORT_TOKENS)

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
        self.assertEqual(request["reasoning_effort"], "low")
        self.assertEqual(request["thinking"], {"type": "enabled"})
        data = json.loads(request["messages"][-1]["content"])
        raw = r.git("diff", "--no-ext-diff", "--no-textconv", "--no-renames", "-U6", self.base, self.head)
        self.assertEqual(data["patch"].encode(), raw)
        self.assertIn("LAST_LINE", data["patch"])
        self.assertEqual(result["batches"][0]["patch_sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(result["review"]["inspected"], paths)
        self.assertIsNone(result["cross_verdict"])

    def test_interrupted_followup_reuses_sources_and_never_replays_partial_text(self):
        from test_stream import THINK, stream
        decision = report([self.path])
        decision["evidence"].append(citation("caller.rs"))
        with patch.object(r,"time",monotonic=r.time.monotonic) as clock,patch.object(r.progress,"send") as progress:
            result = self.review(reply(self.read,inputs=91089,outputs=73121,thinking=73025),
                                 stream(THINK),reply(decision))
        first, lost, recovered = self.payloads()
        self.assertEqual(len(first["messages"]),2)
        self.assertEqual(len(lost["messages"]),4)
        self.assertEqual(lost["messages"],recovered["messages"])
        self.assertIn("called_from_app",lost["messages"][-1]["content"])
        self.assertNotIn(HIDDEN,json.dumps(recovered)+self.out.getvalue())
        self.assertEqual(lost["max_tokens"],r.REPORT_TOKENS)
        self.assertEqual(recovered["max_tokens"],r.MAX_COMPLETION_TOTAL-73121-r.REPORT_TOKENS-r.FINAL_RESERVE)
        self.assertEqual(result["review"]["verdict"],"pass")
        usage=result["usage"]
        self.assertEqual((usage["requests"],usage["responses"],usage["lookups"]),(3,2,1))
        self.assertEqual((usage["stream_retries"],usage["format_retries"]),(1,0))
        self.assertEqual(usage["prompt_tokens"],91089+5000)
        self.assertEqual(usage["completion_tokens"],73121+600)
        self.assertEqual(usage["reserved_prompt_tokens"],r.CONTEXT_WINDOW)
        self.assertEqual(usage["reserved_completion_tokens"],r.REPORT_TOKENS)
        clock.sleep.assert_called_once_with(7)
        retry,=[call.kwargs for call in progress.call_args_list if call.args[0]=="retry"]
        self.assertEqual((retry["turn"],retry["request"],retry["interrupted"],retry["eof"]),(2,2,1,1))
        self.assertEqual([metric["request"] for metric in self.metrics()],[1,3])

    def test_disconnect_during_corroboration_must_still_confirm_the_finding(self):
        from test_stream import THINK, stream
        with patch.object(r,"time",monotonic=r.time.monotonic):
            result=self.review(reply(report([self.path],"block")),stream(THINK),checked())
        self.assertEqual(result["review"]["verdict"],"block")
        self.assertEqual(result["usage"]["confirmed_findings"],1)
        _, before, after=self.payloads()
        self.assertEqual(before["messages"],after["messages"])

    def test_one_lookup_supplies_callers_and_tests_together_then_requires_a_report(self):
        follow = {"files": [*self.read["files"], {"version":"base", "path":"case.rs", "anchor":"regression_case"}]}
        decision = report([self.path])
        decision["evidence"].append(citation("caller.rs"))
        info = self.review(reply(follow), reply(decision))
        calls = self.payloads()
        self.assertEqual([len(p["messages"]) for p in calls], [2, 4])
        self.assertEqual(calls[1]["messages"][1], calls[0]["messages"][1])
        self.assertIn(r.READ_SOURCE, calls[0]["messages"][0]["content"])
        self.assertEqual(calls[0]["messages"], calls[1]["messages"][:2])
        self.assertIn(r.FINAL_ONLY, json.loads(calls[1]["messages"][-1]["content"])["notice"])
        self.assertEqual(json.loads(calls[1]["messages"][2]["content"]), follow)
        self.assertIn("regression_case", calls[1]["messages"][-1]["content"])
        self.assertIn("called_from_app", calls[1]["messages"][-1]["content"])
        self.assertEqual([m["turn"] for m in self.metrics()], [1, 2])
        self.assertEqual(info["review"], decision)
        for private in (HIDDEN, SENTINEL):
            self.assertNotIn(private, json.dumps([calls, info]))
        for private in (HIDDEN, SENTINEL, self.path, "called_from_app", "decision"):
            self.assertNotIn(private, self.out.getvalue())

    def previous(self):
        return dict(id=10, user={"login":"tenon-kernel-bot"}, state="COMMENT",
                    dismissed=False, commit_id=self.base,
                    body=f"<!-- kernel-review-v2 12 1 {self.base} -->\n**需修改** · model\n"
                         "\n**修改意见**\n- 本次 [caller.rs:1](https://example.invalid/)　P2 回归\n"
                         "\n**核对依据**\nold private rationale")

    def test_recheck_previous_finding_against_current_code_and_still_review_every_file(self):
        row = self.previous()
        self.open.return_value = io.BytesIO(json.dumps([row]).encode())
        hints = r.prior_findings(13, self.head)
        self.assertEqual(hints, [dict(path="caller.rs", previous_line=1, finding="P2 回归")])
        self.assertEqual(self.open.call_args.args, (r.REVIEWS.format(13),))
        self.assertEqual(self.open.call_args.kwargs, {"timeout":8})
        self.open.reset_mock()
        self.open.side_effect = [reply(report([self.path], "block")), checked()]
        with contextlib.redirect_stdout(self.out):
            result = r.review_change(self.base, self.head, prior=hints)
        self.assertEqual(result["review"]["verdict"], "block")
        payload, check = self.payloads()
        data = json.loads(payload["messages"][1]["content"])
        self.assertEqual(data["prior_findings"], hints)
        self.assertIn("called_from_app", json.dumps(data["sources"]))
        self.assertIn("entry_point", data["patch"])
        self.assertNotIn("old private rationale", json.dumps(payload))
        self.assertNotIn("回归", self.out.getvalue())

    def test_unavailable_spoofed_or_obsolete_history_has_no_effect(self):
        row = self.previous()
        for rows in ([], [{"id":1}], [{**row, "user":{"login":"outsider"}}],
                     [{**row, "dismissed":True}], [{**row, "commit_id":self.head}],
                     [{**row, "commit_id":"d"*40, "body":row["body"].replace(self.base, "d"*40)}],
                     [row, {**row, "id":11, "body":row["body"].replace("需修改","评审通过")}]):
            self.open.return_value = io.BytesIO(json.dumps(rows).encode())
            self.assertEqual(r.prior_findings(13, self.head), [])
        self.open.side_effect = TimeoutError()
        self.assertEqual(r.prior_findings(13, self.head), [])

    def test_feedback_on_an_earlier_candidate_is_only_a_hint(self):
        row = self.previous()
        row["body"] = (f"<!-- kernel-preview-v1 12 1 {self.base} -->\n**队列预评审发现问题** · model\n"
                       "\n**修改意见**\n- 本次 caller.rs:1　P2 回归\n\n**核对依据**\nignored")
        self.open.return_value = io.BytesIO(json.dumps([row]).encode())
        self.assertEqual(r.prior_findings(13, self.head),
                         [dict(path="caller.rs", previous_line=1, finding="P2 回归")])
        result = self.review(reply(self.read), reply(report([self.path])))
        self.assertEqual(result["usage"]["responses"], 2)
        self.assertEqual(result["usage"]["prompt_tokens"], 10000)
        self.assertEqual(result["usage"]["completion_tokens"], 1200)
        self.assertEqual(result["usage"]["reasoning_tokens"], 940)

    def test_same_head_recheck_gets_only_locations_without_repeating_the_old_claim(self):
        row = self.previous()
        row.update(commit_id=self.head, body=row["body"].replace(self.base, self.head))
        self.open.return_value = io.BytesIO(json.dumps([row]).encode())
        self.assertEqual(r.prior_findings(13, self.head), [dict(path="caller.rs",previous_line=1)])

    def test_cargo_argument_order_is_visible_in_both_views(self):
        src = ('// unrelated\n'*170 + 'let mut cmd = cargo("rustc");\n'
               + 'cmd.args(["--lib", "--crate-type=dylib"])\n' + '    .arg("other")\n'*16
               + '    .arg("--")\n    .args(extra);\n' + '// unrelated\n'*320)
        (self.root/self.path).write_text(src)
        self.head = self.commit()
        draft = report([self.path],"block")
        draft["issues"] = [{**citation(self.path),"line":191,"detail":"P0 suspect an argument order"}]
        draft["basis"] = "do not copy the first verdict"
        check = checked(status="contradicted", line=189, quote='.arg("--")')
        result = self.review(reply(draft),check)
        initial, follow = self.payloads()
        for call in (initial,follow):
            data = json.loads(call["messages"][-1]["content"])
            window, = data["command_windows"]
            lines = window["lines"]
            self.assertIn('172 cmd.args(["--lib", "--crate-type=dylib"])',lines)
            self.assertIn('189     .arg("--")',lines)
            self.assertLess(lines.index("--crate-type"), lines.index('.arg("--")'))
            fixture = data["controller_cargo_fixture"]
            self.assertEqual(fixture["cargo"],
                             r.channel_from_toml((self.root/r.TOOLCHAIN_MANIFEST).read_text()))
            plain, dylib, encoded, rendered = fixture["observations"]
            self.assertEqual(plain["crate_types"],["lib"])
            self.assertEqual(dylib["crate_types"],["dylib"])
            self.assertIn(".so",dylib["file_extensions"])
            self.assertFalse(encoded["error_in_stderr"])
            self.assertTrue(rendered["error_in_stderr"])
            self.assertFalse(rendered["error_in_stdout_json"])
            self.assertIn("--message-format=json-render-diagnostics",rendered["cargo_args"])
        self.assertEqual(len(follow["messages"]), 2)
        self.assertNotIn("do not copy", json.dumps(follow))
        self.assertNotIn("patch",data)
        self.assertNotIn("suspect", json.dumps(result))
        self.assertEqual(result["review"]["verdict"], "uncertain")
        self.assertEqual(result["batches"][0]["verdict"], "uncertain")
        self.assertEqual(result["review"]["issues"], [])
        self.assertEqual(result["usage"]["confirmed_findings"], 0)
        self.assertEqual([row["stage"] for row in self.metrics()],["review","check"])

    def test_confirmation_cannot_approve_or_cite_an_unseen_or_different_line(self):
        draft = report([self.path],"block")
        for change in ({"line":2}, {"quote":"fn different() {}"}, {"quote":" "},
                       {"path":"case.rs","quote":"fn regression_case() {}"},
                       {"version":"base"}, {"detail":" "}, {"status":"unclear"}):
            result = self.review(reply(draft), checked(**change))
            self.assertEqual(result["review"]["verdict"], "uncertain")
            self.assertEqual(result["review"]["issues"], [])
        with self.assertRaisesRegex(ValueError,"invalid response fields"):
            self.review(reply(draft),reply(report([self.path])),reply(self.read),reply({"checks":[]}))

    def test_verification_context_survives_a_documentation_claim(self):
        (self.root/"README.md").write_text("PR-controlled text\n")
        (self.root/"fixtures").mkdir()
        (self.root/"fixtures/toolchain.json").write_text("PR-controlled tool observations\n")
        (self.root/"verify").write_text("echo example\n")
        self.head = self.commit()
        paths = r.changed_paths(self.base, self.head)
        draft = report(paths, "block")
        draft["issues"] = draft["evidence"] = [citation("README.md")]
        result = self.review(reply(draft), checked(path="README.md", quote="PR-controlled text"))
        calls = self.payloads()
        first, second = [json.loads(call["messages"][-1]["content"]) for call in calls]
        context = first["controller_context"]
        self.assertEqual(context, second["controller_context"])
        self.assertNotIn("README.md", context)
        self.assertNotIn("PR-controlled", json.dumps(context))
        reference = json.loads(context["fixtures/toolchain.json"])
        self.assertIn("Comma-separated",reference["rustup toolchain install --help"])
        self.assertFalse(reference["installed_driver_toolchain"].startswith(reference["RUSTUP_TOOLCHAIN"]+"-"))
        self.assertIn("1 verified, 0 errors",reference["result"])
        self.assertNotIn("fixtures/probe_toolchain.py", context)
        self.assertNotIn("probe_toolchain.py", context[".github/workflows/ci.yml"])
        for call in calls:
            self.assertIn("./verify formal", call["messages"][0]["content"])
        self.assertIn("按需在源码目录运行 `./verify formal`", (Path(r.__file__).parent/"README.md").read_text())
        self.assertNotIn("./verify formal", context[".github/workflows/ci.yml"])
        self.assertIn("./verify check", context[".github/workflows/ci.yml"])
        self.assertIn("required-checks.sh", context)
        self.assertEqual(result["review"]["verdict"], "block")
        self.assertEqual(result["usage"]["requests"], 2)
        self.assertNotIn("patch", second)

    def test_verification_scoping_and_nonverification_cost(self):
        self.assertIn("required-checks.sh", r.controller_context(["native/dylib/verification/check.py"]))
        self.assertEqual(r.controller_context(["README.md", "src/verify.rs"]), {})
        self.review(reply(report([self.path], "block")), checked())
        for call in self.payloads():
            self.assertNotIn("controller_context", json.loads(call["messages"][-1]["content"]))

    def test_unconfirmed_counts_without_unsupported_text_or_an_approval(self):
        draft = report([self.path], "block")
        draft["issues"] = [dict(citation(self.path),detail="private candidate") for _ in range(3)]
        rows = [assessment(1,status="contradicted"), assessment(2,status="unclear"),
                assessment(3,quote="not the original source")]
        result = self.review(reply(draft),reply({"checks":rows}))
        self.assertEqual(result["review"]["verdict"], "uncertain")
        self.assertEqual(result["review"]["issues"], [])
        self.assertEqual(result["review"]["basis"].count("1 条"), 3)
        record, = [json.loads(line.removeprefix("Review verification "))
                   for line in self.out.getvalue().splitlines() if line.startswith("Review verification ")]
        self.assertEqual(record["reasons"], {"unclear":1,"contradicted":1,"invalid_evidence":1})
        self.assertEqual(record["confirmed"], 0)
        for value in ("not the original source", "private candidate"):
            self.assertNotIn(value, self.out.getvalue()+json.dumps(result))

    def test_mixed_findings_preserve_only_corroborated_feedback(self):
        draft = report([self.path],"block")
        draft["summary"] = draft["basis"] = "unsupported claim"
        draft["issues"] = [dict(citation(self.path),detail=d) for d in ("real issue","unsupported claim")]
        draft["evidence"][0]["detail"] = "unsupported claim"
        data = {"checks":[assessment(),assessment(2,status="contradicted")]}
        result = self.review(reply(draft),reply(data))
        self.assertEqual(result["review"]["verdict"], "block")
        self.assertEqual(result["review"]["issues"],draft["issues"][:1])
        self.assertNotIn("unsupported claim",json.dumps(result))
        self.assertEqual(result["usage"]["checked_findings"],2)
        self.assertEqual(result["usage"]["confirmed_findings"],1)
        self.assertEqual(result["usage"]["responses"],2)
        self.assertEqual(result["usage"]["completion_tokens"],1200)
        self.assertEqual(result["usage"]["elapsed_ms"],sum(x["elapsed_ms"] for x in self.metrics()))
        self.assertNotIn("unsupported claim",self.out.getvalue())

    def test_probe_is_bounded_by_the_original_budget_and_format_retry_limit(self):
        draft = report([self.path],"block")
        corrected = self.review(reply(draft),checked(issue=3),checked())
        self.assertEqual(corrected["review"]["verdict"],"block")
        self.assertEqual(corrected["usage"]["format_retries"],1)
        with patch.object(r,"MAX_COMPLETION_TOTAL",600),self.assertRaisesRegex(ValueError,"budget"):
            self.review(reply(draft))
        with self.assertRaisesRegex(ValueError,"invalid response fields"):
            self.review(reply(draft),checked(issue=2),raw_reply("bad"),checked(status="pass"))
        with self.assertRaisesRegex(ValueError,"manual review"):
            problem = urllib.error.HTTPError(r.ENDPOINT,400,SENTINEL,{},io.BytesIO(
                b'{"error":{"code":"context_length_exceeded"}}'))
            repeated = urllib.error.HTTPError(r.ENDPOINT,400,SENTINEL,{},io.BytesIO(
                b'{"error":{"code":"context_length_exceeded"}}'))
            self.review(reply(draft),problem,repeated)

    def test_uncertain_and_clean_reviews_never_pay_for_a_confirmation(self):
        for status in ("uncertain", "pass"):
            result = self.review(reply(report([self.path],status)))
            self.assertEqual(result["usage"]["responses"], 1)
            self.assertNotIn("checked_findings",result["usage"])
            self.assertEqual(result["review"]["verdict"],status)

    def test_fixture_is_never_read_from_the_pr_or_used_as_a_verdict(self):
        (self.root/self.path).write_text('let flag = "--message-format=json";\n')
        (self.root/"fixtures").mkdir()
        (self.root/"fixtures/cargo.json").write_text('{"cargo":"untrusted"}')
        self.head=self.commit()
        paths=r.changed_paths(self.base,self.head)
        result=self.review(reply(report(paths,"uncertain")))
        material=json.loads(self.payloads()[0]["messages"][-1]["content"])
        self.assertNotEqual(material["controller_cargo_fixture"]["cargo"],"untrusted")
        self.assertEqual(result["review"]["verdict"],"uncertain")

    def test_cargo_fixture_is_omitted_for_another_pinned_toolchain(self):
        (self.root/self.path).write_text('let flag = "--message-format=json";\n')
        (self.root/r.TOOLCHAIN_MANIFEST).write_text('[toolchain]\nchannel = "1.97.1"\n')
        self.head = self.commit()
        self.review(reply(report(r.changed_paths(self.base, self.head))))
        material = json.loads(self.payloads()[0]["messages"][-1]["content"])
        self.assertNotIn("controller_cargo_fixture", material)
        self.assertIn("toolchain.py", material["controller_context"])

    def test_confirmation_can_publish_a_verified_neighbor_without_copying_raw_source(self):
        (self.root/self.path).write_text("fn entry_point() {}\nfn is_reachable() {}\n")
        self.head = self.commit()
        result = self.review(reply(report([self.path],"block")),
                             checked(line=2,quote="fn is_reachable() {}",detail="confirmed at caller"))
        self.assertEqual(result["review"]["verdict"],"block")
        evidence = result["review"]["evidence"]
        self.assertEqual([i["line"] for i in evidence],[1,2])
        self.assertNotIn("is_reachable",json.dumps(result)+self.out.getvalue())

    def test_consolidated_lookup_recovery_preserves_sources_and_issues_without_replaying_bad_json(self):
        reads = []
        for i in range(5):
            path = f"dependency{i}.rs"
            (self.root/path).write_text(f"fn site_{i}() {{}}\n")
            reads.append({"version":"head", "path":path, "anchor":f"site_{i}"})
        self.base = self.commit()
        (self.root/self.path).write_text("fn entry_point() { site_4(); }\n")
        self.head = self.commit()
        decision = report(r.changed_paths(self.base, self.head), "block")
        decision["evidence"].append(citation("dependency4.rs"))
        invalid = '{"files":[{"path":"private-broken-answer", "anchor":"println!("abc")"}]}'
        info = self.review(reply({"files":reads}), raw_reply(invalid), reply(decision),
                           checked(quote="fn entry_point() { site_4(); }"))
        calls = self.payloads()
        self.assertEqual(len(calls), 4)
        before, after = [p["messages"] for p in calls[1:3]]
        self.assertEqual(before[:-1], after[:-1])
        last = json.loads(after[-1]["content"])
        self.assertEqual(last.pop("reply_format")["attempt"], 1)
        self.assertEqual(last, json.loads(before[-1]["content"]))
        self.assertEqual([m["turn"] for m in self.metrics()], [1, 2, 2, 1])
        self.assertEqual(self.metrics()[-1]["stage"], "check")
        self.assertEqual(info["review"], decision)
        self.assertEqual(len(info["batches"]), 1)
        for private in (SENTINEL, HIDDEN, "private-broken-answer"):
            self.assertNotIn(private, json.dumps(calls) + self.out.getvalue())

    def test_new_queries_do_not_restart_browsing_after_the_consolidated_read(self):
        second = {"files": [{"version":"head", "path":"case.rs", "anchor":"regression_case"}]}
        with self.assertRaisesRegex(ValueError, "invalid inspection plan"):
            self.review(reply(self.read), reply(second), reply(report([self.path])))
        self.assertNotIn("regression_case", json.dumps(self.payloads()))
        self.assertIn('"repeated":1', self.out.getvalue())
        self.assertEqual([m["turn"] for m in self.metrics()], [1, 2])

    def test_second_turn_wrong_fields_only_correct_the_report(self):
        decision = report([self.path], "block")
        decision["evidence"].append(citation("caller.rs"))
        wrong = report([self.path], "block")
        wrong["issues"] = [citation(self.path)]
        del wrong["issues"][0]["detail"]
        wrong["issues"][0]["private-field-name"] = "private-field-value"
        result = self.review(reply(self.read), reply(wrong), reply(decision), checked())
        self.assertEqual(result["review"], decision)
        self.assertEqual(result["usage"]["format_retries"], 1)
        self.assertEqual(result["usage"]["lookups"], 1)
        self.assertEqual([m["turn"] for m in self.metrics()], [1,2,2,1])
        _, original, retry, check = self.payloads()
        self.assertEqual(original["messages"][:-1], retry["messages"][:-1])
        fixed = json.loads(retry["messages"][-1]["content"])
        note = fixed.pop("reply_format")
        self.assertEqual(fixed, json.loads(original["messages"][-1]["content"]))
        self.assertEqual(note["error"], dict(path="$.issues[0]", expected="exact_keys",
                                             missing=["detail"], extra=1))
        self.assertEqual(note["permitted_verdicts"], ["block"])
        self.assertIn('"reason":"invalid_fields"', self.out.getvalue())
        for private in ("private-field-name", "private-field-value", HIDDEN, SENTINEL):
            self.assertNotIn(private, json.dumps(self.payloads()) + self.out.getvalue())

    def test_wrapped_report_and_severity_use_no_format_retry(self):
        decision = report([self.path], "block")
        decision["issues"] = [{**citation(self.path), "severity":"P1"}]
        info = self.review(reply(self.read), reply({"review":decision}), checked())
        self.assertEqual(self.open.call_count, 3)
        self.assertEqual(info["review"]["verdict"], "block")
        self.assertEqual(info["review"]["issues"], [{**citation(self.path),"detail":"P1 source"}])
        self.assertEqual(info["usage"]["format_retries"], 0)
        self.assertIn("Review normalized", self.out.getvalue())

    def test_bad_report_cannot_buy_a_pass_or_another_lookup(self):
        valid = report([self.path])
        for verdict in ("uncertain","block"):
            wrong = report([self.path], verdict)
            del wrong["basis"]
            with self.assertRaisesRegex(ValueError, "conflicting verdict"):
                self.review(reply(wrong), raw_reply("bad json"), reply(valid))
        with self.assertRaisesRegex(ValueError, "invalid inspection plan"):
            self.review(reply({**valid, "unknown":True}), reply(self.read))
        with self.assertRaisesRegex(ValueError, "conflicting verdict"):
            self.review(reply({**valid, "issues":[{"bad":1}]}), reply(valid))
        with self.assertRaisesRegex(ValueError, "conflicting verdict"):
            self.review(reply({**valid, "verdict":"reject"}), reply(valid))

    def test_overflow_during_field_correction_cannot_restart_with_a_clean_verdict(self):
        wrong = report([self.path], "block")
        del wrong["basis"]
        body=io.BytesIO(b'{"error":{"code":"context_length_exceeded"}}')
        with self.assertRaisesRegex(ValueError, "invalid response fields"):
            self.review(reply(wrong), urllib.error.HTTPError("local",400,"",{},body),
                        urllib.error.HTTPError("local",400,"",{},
                            io.BytesIO(b'{"error":{"code":"context_length_exceeded"}}')))
        self.assertEqual(self.open.call_count,3)

    def test_typed_field_retries_share_the_syntax_and_token_budgets(self):
        bad = report([self.path])
        bad["evidence"][0]["line"] = True
        with self.assertRaisesRegex(ValueError,"invalid response fields"):
            self.review(raw_reply("bad json"), reply(bad), reply(bad))
        self.assertEqual(self.open.call_count, 3)
        self.assertIn("$.evidence[0].line",self.out.getvalue())
        self.assertIn("positive_integer",self.out.getvalue())
        with patch.object(r,"MAX_COMPLETION_TOTAL",600), self.assertRaisesRegex(ValueError,"budget"):
            self.review(reply(bad))
        self.assertEqual(self.open.call_count, 4)

    def test_schema_repair_never_substitutes_for_evidence_checks(self):
        valid = report([self.path])
        wrong = {**valid,"extra":"sensitive"}
        with self.assertRaisesRegex(ValueError,"incomplete review"):
            self.review(reply(wrong),reply({**valid,"inspected":[]}))
        with self.assertRaisesRegex(ValueError,"citation outside"):
            self.review(reply(wrong),reply({**valid,"evidence":[citation("caller.rs")]}))
        with self.assertRaisesRegex(ValueError,"invalid inspection plan"):
            self.review(reply({"files":[{"version":"head","path":"absent","anchor":""}]}),
                        reply(wrong),reply(valid))
        with self.assertRaisesRegex(ValueError,"citation outside"):
            self.review(reply({"report":{**valid,"evidence":[{**citation(self.path),"line":2}]}}))
        self.assertNotIn("sensitive",self.out.getvalue())

    def test_joint_report_uses_the_same_field_protocol(self):
        joint = report([self.path])
        del joint["inspected"]
        malformed = {**joint,"inspected":[]}
        self.open.side_effect = [reply(malformed),reply(joint)]
        with contextlib.redirect_stdout(self.out):
            answer, _, _ = r.request_turn(None,r.JOINT_JUDGE,{},r.JOINT,[],"joint",r.Budget())
        self.assertEqual(answer,joint)
        self.assertEqual([m["stage"] for m in self.metrics()],["joint","joint"])
        self.assertIn('"extra":1',self.out.getvalue())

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
        self.assertEqual([p["max_tokens"] for p in self.payloads()], [613, 13])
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

    def test_bad_requests_are_classified_without_a_full_review_retry(self):
        ref = self.read["files"][0]
        cases = [
            ([], "invalid_count"), ([ref]*15, "over_limit"), (None, "fields"), ([None], "fields"),
            ([{**ref, "path":"../private-file"}], "path_not_in_tree"),
            ([{**ref, "anchor":"x"*161}], "anchor_too_long"),
            ([{**ref, "version":"future"}], "version"),
            ([{**ref, "path":[]}], "fields"), ([{**ref, "anchor":42}], "fields"),
        ]
        for items, reason in cases:
            with self.subTest(items=items):
                info = self.review(reply({"files":items}), reply(report([self.path],"uncertain")))
                self.assertEqual(info["review"]["verdict"], "uncertain")
                self.assertEqual(info["usage"]["lookup_counts"][reason], 1)
                self.assertEqual(info["usage"]["format_retries"], 0)
                self.assertEqual([m["turn"] for m in self.metrics()[-2:]], [1, 2])
                self.assertIn(reason, self.out.getvalue())
                follow = json.loads(self.payloads()[-1]["messages"][-1]["content"])
                self.assertEqual(follow["unresolved"], {reason:1})
                for private in ("../private-file", "future", "x"*161):
                    self.assertNotIn(private, json.dumps(self.payloads()) + self.out.getvalue())

    def test_absent_anchor_supplies_exact_pinned_file_without_an_extra_round(self):
        query = {"files":[*self.read["files"],
                          {"version":"base","path":"./case.rs","anchor":"missing-anchor"}]}
        decision = report([self.path])
        decision["evidence"].append({**citation("case.rs"), "version":"base"})
        info = self.review(reply(query), reply(decision))
        self.assertEqual(info["review"], decision)
        self.assertEqual(info["usage"]["lookup_counts"], {"matched":1,"whole_file":1})
        self.assertEqual([m["turn"] for m in self.metrics()], [1, 2])
        first, final = self.payloads()
        self.assertEqual(final["messages"][1], first["messages"][1])
        follow = json.loads(final["messages"][-1]["content"])
        self.assertIn("whole_files", follow)
        self.assertEqual(follow["additional_sources"], [
            {"version":"head","path":"caller.rs","lines":"1 fn called_from_app() {}"},
            {"version":"base","path":"case.rs","lines":"1 fn regression_case() {}"}])
        self.assertNotIn("missing-anchor", json.dumps(final) + self.out.getvalue())
        self.assertNotIn("Review retry", self.out.getvalue())

    def test_mixed_request_keeps_valid_evidence_and_blockers_but_never_passes(self):
        read = {"files":[None, *self.read["files"], {"version":"base","path":self.path,"anchor":""}]}
        decision = report([self.path],"block")
        decision["evidence"].append(citation("caller.rs"))
        info = self.review(reply(read), reply(decision), checked())
        self.assertEqual(info["review"], decision)
        self.assertEqual(info["usage"]["lookup_counts"], {"fields":1,"matched":1,"path_not_in_tree":1})
        follow = self.payloads()[1]["messages"]
        self.assertEqual(json.loads(follow[2]["content"]), self.read)
        self.assertIn("called_from_app", follow[-1]["content"])
        with self.assertRaisesRegex(ValueError, "invalid inspection plan"):
            self.review(reply(read), reply(report([self.path])))
        self.assertEqual(self.open.call_count, 5)

    def test_unused_space_is_reclaimed_for_early_requests_without_more_model_calls(self):
        (self.root/"case.rs").write_text("fn other() {}\n"*2100)
        self.base = self.commit()
        (self.root/self.path).write_text("fn latest() {}\n")
        self.head = self.commit()
        q = {"files":[{"version":"head","path":"case.rs","anchor":"missing"},*self.read["files"]]}
        answer = report([self.path])
        answer["evidence"].append({**citation("case.rs"),"line":2100})
        info = self.review(reply(q),reply(answer))
        self.assertEqual(info["usage"]["lookup_counts"], {"matched":1,"whole_file":1})
        self.assertEqual(self.open.call_count,2)
        extra = json.loads(self.payloads()[-1]["messages"][-1]["content"])["additional_sources"]
        self.assertLessEqual(sum(len(s["lines"]) for s in extra),r.MAX_CONTEXT)
        self.assertIn("2100 fn other", str(extra))

    def test_no_file_fallback_if_text_would_be_truncated_or_empty_without_headroom(self):
        for blob in ["a"*1500+"\n", "long source\n"*7000, ""]:
            with self.subTest(size=len(blob)):
                (self.root/"case.rs").write_text(blob)
                self.base = self.commit()
                (self.root/self.path).write_text(f"fn entry{len(blob)}() {{}}\n")
                self.head = self.commit()
                query = {"files":[{"version":"head","path":"case.rs","anchor":"not-here"}]}
                info = self.review(reply(query,inputs=r.CONTEXT_WINDOW-r.REPORT_TOKENS),
                                   reply(report([self.path],"uncertain")))
                self.assertNotIn("case.rs",info["files_read"])
                reason = "anchor_not_found" if blob else "empty_file"
                self.assertEqual(info["usage"]["lookup_counts"], {reason:1})
                self.assertEqual(json.loads(self.payloads()[-1]["messages"][-1]["content"])["additional_sources"],[])

    def test_twelve_matches_and_two_large_missing_literals_fit_the_same_followup(self):
        query = []
        for i in range(12):
            path = f"helper{i}.rs"
            (self.root/path).write_text("fn helper() {}\n"*1100)
            query.append(dict(version="head",path=path,anchor="fn helper"))
        full = {"large.rs":"fn location() {}\n"*6800, "wide.rs":"// "+"非"+"a"*1620+"\nfn other() {}\n"}
        for name, body in full.items():
            (self.root/name).write_text(body)
            query.insert(0, dict(version="head",path=name,anchor="not_a_literal"))
        self.base = self.commit()
        (self.root/self.path).write_text("fn altered() {}\n")
        self.head = self.commit()
        answer = report([self.path])
        answer["evidence"].append({**citation("large.rs"),"line":6800})
        result = self.review(reply({"files":query},inputs=164512),reply(answer))
        self.assertEqual(result["usage"]["lookup_counts"],{"matched":12,"whole_file":2})
        self.assertEqual(result["usage"]["responses"],2)
        self.assertIn("Review read budget", self.out.getvalue())
        rows = json.loads(self.payloads()[-1]["messages"][-1]["content"])["additional_sources"]
        for name, body in full.items():
            seen = [row["lines"] for row in rows if row["path"] == name]
            self.assertEqual(seen,["\n".join(f"{n} {line}" for n,line in enumerate(body.splitlines(),1))])

    def test_utf8_and_escaping_count_towards_total_extension_and_never_grant_partial_credit(self):
        ev = r.Evidence(self.base,self.head)
        line = '测"\\'*1500
        ev.files["head","case.rs"] = [line]
        q = {"version":"head","path":"case.rs","anchor":"absent"}
        self.assertEqual(ev.lookup([q], extra_bytes=len(line)+100)[2],{"anchor_not_found":1})
        _, sources, counts = ev.lookup([q,q], extra_bytes=12000)
        self.assertEqual(counts, {"whole_file":2})
        self.assertEqual(len(sources),1)
        self.assertEqual(sources[0]["lines"],"1 "+line)
        self.assertLessEqual(len(r.compact(sources).encode()),12000)
        self.assertEqual(ev.lookup([{**q, "path":"not-present.rs"}],extra_bytes=200000)[2],
                         {"path_not_in_tree":1})

    def test_extended_reads_never_consume_output_reserve_or_unmeasured_space(self):
        b = r.Budget()
        self.assertEqual(b.source_room("1"),0)
        b.prompts["1"] = (555843,164512)
        self.assertGreater(b.source_room("1"),550000)
        self.assertLess(b.source_room("1")+164512+r.DEFAULT_THINKING_TOKENS, r.CONTEXT_WINDOW)
        self.assertLess(b.estimate("1",555843+b.source_room("1"))+r.REPORT_TOKENS,r.CONTEXT_WINDOW)
        b.prompts["dense"] = (175000,164512)
        self.assertLess(b.source_room("dense")+164512+r.REPORT_TOKENS,r.CONTEXT_WINDOW)
        self.assertEqual(b.source_room("joint"),0)
        b.inputs = 164512
        self.assertEqual(b.source_room("1"),0)
        b.inputs = r.MAX_PROMPT_TOTAL
        b.prompts["1"] = (r.MAX_MATERIAL-32,100)
        self.assertEqual(b.source_room("1"),0)

    def test_whole_file_counts_only_exact_new_lines_of_the_same_file_and_revision(self):
        ev = r.Evidence(self.base, self.head)
        lines = ["fn start() {}", "fn middle() {}", "fn end() {}"]
        ev.files["head","case.rs"] = lines
        query = dict(version="head",path="case.rs",anchor="unknown_symbol")
        first = dict(version="head",path="case.rs",lines="1 fn start() {}\n3 fn end() {}")
        with patch.object(r, "MAX_CONTEXT", len("2 fn middle() {}\n")):
            _, delta, counts = ev.lookup([query], supplied=[first])
            self.assertEqual(counts, {"whole_file":1})
            self.assertEqual(delta, [{**first, "lines":"2 fn middle() {}"}])
            _, extra, counts = ev.lookup([query], supplied=[first,*delta])
            self.assertEqual((extra,counts), ([],{"whole_file":1}))
            for other in ({**first,"version":"base"}, {**first,"path":"other.rs"},
                          {**first,"lines":"1 wrong\n3 fn end() {}"}):
                self.assertEqual(ev.lookup([query], supplied=[other])[2], {"anchor_not_found":1})

    def test_identical_reads_never_double_count_the_source_budget(self):
        ev = r.Evidence(self.base,self.head)
        query = dict(version="head",path="caller.rs",anchor="missing")
        _, delta, counts = ev.lookup([*self.read["files"],query])
        self.assertEqual(counts,{"matched":1,"whole_file":1})
        self.assertEqual(len(delta),1)
        self.assertEqual(delta[0]["lines"],"1 fn called_from_app() {}")

    def test_unknown_or_repeated_request_never_authorizes_a_pass_or_loops(self):
        bad = {"files": [{"version":"head", "path":"../file", "anchor":""}]}
        for actions in ([bad, report([self.path])], [bad, bad], [self.read, self.read]):
            before = self.open.call_count
            with self.assertRaisesRegex(ValueError, "invalid inspection plan"):
                self.review(*[reply(a) for a in actions], reply(report([self.path])))
            self.assertEqual(self.open.call_count, before + len(actions))

    def test_invalid_request_cannot_make_unsent_line_citable(self):
        bad = {"files": [*self.read["files"], {"version":"future","path":"case.rs","anchor":""}]}
        decision = report([self.path],"block")
        decision["evidence"].append(citation("case.rs"))
        with self.assertRaisesRegex(ValueError, "citation outside"):
            self.review(reply(bad), reply(decision))

    def test_line_ranges_do_not_include_gaps_across_deduplicated_excerpts(self):
        ev = r.Evidence(self.base, self.head)
        ev.cite_sources([{"version":"head","path":"code.rs","lines":"1 line\n3 line\n4 line"}])
        self.assertEqual(ev.ranges["head","code.rs"], [(1,1),(3,4)])

    def test_last_file_and_anchor_are_present_even_with_long_lines_in_all_fourteen_files(self):
        requests = []
        for i in range(14):
            name = f"case{i:02}.rs"
            (self.root/name).write_text(("x"*250+"\n")*80 + f"fn check_{i}() {{}}\n")
            requests.append({"version":"head","path":name,"anchor":f"check_{i}()"})
        self.base = self.commit()
        (self.root/self.path).write_text("fn changed() {}\n")
        self.head = self.commit()
        self.review(reply({"files":requests}), reply(report([self.path])))
        extra = json.loads(self.payloads()[-1]["messages"][-1]["content"])["additional_sources"]
        self.assertEqual(len(extra), 14)
        self.assertTrue(all(f"81 fn check_{i}()" in src["lines"] for i,src in enumerate(extra)))
        self.assertLessEqual(sum(len(x["lines"]) for x in extra), r.MAX_CONTEXT)

    def test_sdk_build_selection_survives_exhausted_optional_prefetch(self):
        files = {
            "sdk/src/lib.rs": '#[cfg(plugin_image)]\ninclude!("image.rs");\n'
                              '#[cfg(not(plugin_image))]\ninclude!("resident.rs");\n',
            "sdk/src/image.rs":"pub use abi::event;\n",
            "sdk/src/resident.rs":"pub use plugin_entry::event;\n",
            "native/dylib/sdk/src/lib.rs":"pub use plugin_macros::image_event as event;\n",
            "host/src/cli/compiler.rs":"// setup\n"*160 + 'args(["--cfg","plugin_image"]);\n',
            "sdk/src/author.rs":"pub use sdk::event;\n",
        }
        for name, value in files.items():
            (self.root/name).parent.mkdir(parents=True,exist_ok=True)
            (self.root/name).write_text(value)
        self.base = self.commit()
        path = "sdk/src/author.rs"
        (self.root/path).write_text("pub use sdk::event as __event;\n")
        self.head = self.commit()
        decision = report([path])
        decision["evidence"].append({**citation("host/src/cli/compiler.rs"),"line":161})
        with patch.object(r,"PREFETCH_BYTES",0):
            self.review(reply(decision))
        payload = self.payloads()[0]["messages"]
        self.assertIn("--extern",payload[0]["content"])
        data = json.loads(payload[1]["content"])
        lines = [(s["path"],line) for s in data["sources"] if s["version"]=="head"
                 for line in s["lines"].splitlines()]
        self.assertEqual(len(lines),len(set(lines)))
        self.assertTrue(files.keys() <= {name for name,_ in lines})
        self.assertIn(("sdk/src/image.rs","1 pub use abi::event;"),lines)
        self.assertIn(("sdk/src/resident.rs","1 pub use plugin_entry::event;"),lines)
        self.assertIn(("host/src/cli/compiler.rs",'161 args(["--cfg","plugin_image"]);'),lines)
        decision["evidence"][-1]["line"] = 1
        with patch.object(r,"PREFETCH_BYTES",0), self.assertRaisesRegex(ValueError,"citation outside"):
            self.review(reply(decision))

    def test_initial_evidence_includes_both_touched_implementation_and_unchanged_callers(self):
        path = self.root/self.path
        path.write_text("pub fn target_method() {}\n" + "// old\n"*1200)
        (self.root/"case.rs").write_text("fn regression_case() { api.target_method(); }\n")
        (self.root/"caller.rs").write_text("fn call() { obj.target_method(); }\n")
        self.base = self.commit()
        path.write_text(path.read_text().replace("target_method()", "target_method(arg: usize)") + "// end\n")
        self.head = self.commit()
        (self.root/"caller.rs").write_text("fn local_only() {}\n")
        decision = report([self.path])
        decision["evidence"].append(citation("caller.rs"))
        self.review(reply(decision))
        payload, = self.payloads()
        material = json.loads(payload["messages"][-1]["content"])
        text = json.dumps(material["sources"])
        self.assertIn("1202 // end", text)
        self.assertIn("api.target_method()", text)
        self.assertIn("obj.target_method()", text)
        self.assertNotIn("local_only", text)
        self.assertLessEqual(len(r.compact(material).encode()), r.PREFETCH_BYTES)

    def test_optional_prefetch_never_removes_any_diff_or_authorizes_an_unsent_reference(self):
        with patch.object(r, "PREFETCH_BYTES", 0):
            self.review(reply(report([self.path])))
            material = json.loads(self.payloads()[0]["messages"][-1]["content"])
            self.assertIn("fn entry_point()", material["patch"])
            self.assertNotIn("called_from_app", json.dumps(material["sources"]))
            decision = report([self.path])
            decision["evidence"].append(citation("caller.rs"))
            with self.assertRaisesRegex(ValueError, "citation outside"):
                self.review(reply(decision))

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
        (self.root/self.path).write_text("line\n"*450_000)
        self.head = self.commit()
        cut = reply({}, reason="length", inputs=320_000, outputs=100_000, thinking=99_999)
        self.review(cut, reply(report([self.path])))
        first, second = self.payloads()
        self.assertLess(first["max_tokens"], second["max_tokens"])
        self.assertEqual(second["max_tokens"], r.REPORT_TOKENS)
        self.assertEqual(first["messages"], second["messages"])

    def test_cache_hits_are_observations_not_extra_review_budget(self):
        def cached(answer, hit, miss):
            data = json.loads(reply(answer).read())
            data["usage"].update(prompt_cache_hit_tokens=hit, prompt_cache_miss_tokens=miss)
            return io.BytesIO(json.dumps(data).encode())
        info = self.review(cached(self.read,0,5000),cached(report([self.path]),4800,200))
        self.assertEqual(info["usage"]["prompt_cache_hit_tokens"],4800)
        self.assertEqual(info["usage"]["prompt_cache_miss_tokens"],5200)
        self.assertEqual(info["usage"]["prompt_tokens"],10000)
        for hit, miss in ((True,4999), (5001,0), (None,0)):
            info = self.review(cached(report([self.path]),hit,miss))
            self.assertIsNone(info["usage"]["prompt_cache_hit_tokens"])
            self.assertIsNone(info["usage"]["prompt_cache_miss_tokens"])
        with patch.object(r,"MAX_PROMPT_TOTAL",9000), self.assertRaisesRegex(ValueError,"budget"):
            self.review(cached(self.read,5000,0),cached(report([self.path]),5000,0))

    def test_budget_is_shared_and_unused_capacity_is_not_billed_twice(self):
        with patch.object(r,"MAX_COMPLETION_TOTAL",999):
            self.review(reply(self.read, outputs=600), reply(report([self.path]), outputs=300))
        self.assertEqual([p["max_tokens"] for p in self.payloads()], [875,275])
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
        initial = iter((error, again))
        simultaneous = Barrier(2)

        def respond(req, **_):
            payload = json.loads(req.data)
            document = json.loads(payload["messages"][-1]["content"])
            if "groups" in document:
                self.assertEqual(len(document["groups"]), 2)
                return reply(agg)
            if "changed_files" not in document:
                return checked()
            paths = document["changed_files"]
            if len(paths) > 1:
                raise next(initial)
            simultaneous.wait(timeout=5)
            return reply(report(paths, "block" if paths == [self.path] else "pass"))

        self.open.reset_mock()
        self.open.side_effect = respond
        with contextlib.redirect_stdout(self.out):
            result = r.review_change(self.base, self.head)
        wide, narrow, left, right, *_ = self.payloads()
        self.assertLessEqual(left["max_tokens"] + right["max_tokens"],
                             r.MAX_COMPLETION_TOTAL - r.FINAL_RESERVE)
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

    def test_corroboration_gets_same_file_public_caller_outside_the_claim_window(self):
        path = self.root / self.path
        path.write_text("fn helper() {}\n" + "\n" * 180 + "pub fn prepare() { helper(); }\n")
        self.head = self.commit()
        ev = r.Evidence(self.base, self.head)
        material = r.check_material(ev, report([self.path], "block"))
        self.assertTrue(any("pub fn prepare() { helper(); }" in row["lines"]
                            for row in material["sources"] if row["path"] == self.path))

    def test_typo_in_coverage_reviews_only_the_missing_file(self):
        (self.root/"proof_mutations.py").write_text("print('marker')\n")
        self.head = self.commit()
        paths = [self.path, "proof_mutations.py"]
        draft = report([self.path, "proof_mutations.rs"])
        result = self.review(reply(draft), reply(report([paths[1]], "uncertain")))
        self.assertEqual(result["review"]["inspected"], paths)
        self.assertEqual(result["review"]["verdict"], "uncertain")
        first, second = [json.loads(p["messages"][-1]["content"]) for p in self.payloads()]
        self.assertEqual(first["changed_files"], paths)
        self.assertEqual(second["changed_files"], [paths[1]])
        self.assertIn("proof_mutations.py", second["patch"])
        self.assertNotIn("diff --git a/code.rs", second["patch"])

    def test_large_coverage_gap_reuses_original_review_and_checks_remaining_paths(self):
        for i in range(89):
            (self.root/f"plugin_{i:02}.rs").write_text(f"fn plugin_{i:02}() {{}}\n")
        self.head = self.commit()
        paths = r.changed_paths(self.base, self.head)
        inspected, missing = paths[:36], paths[36:]
        draft = reply(report(inspected))
        supplement = reply(report(missing, "uncertain"))
        result = self.review(draft, supplement)
        self.assertEqual(result["review"]["inspected"], paths)
        self.assertEqual(result["review"]["verdict"], "uncertain")
        first, second = [json.loads(p["messages"][-1]["content"]) for p in self.payloads()]
        self.assertEqual(first["changed_files"], paths)
        self.assertEqual(second["changed_files"], missing)
        self.assertNotIn("diff --git a/code.rs", second["patch"])
        self.assertIn('"matched":36,"missing":54', self.out.getvalue())

    def test_incomplete_gap_report_cannot_approve(self):
        for name in ("first.rs", "second.rs"):
            (self.root/name).write_text("fn example() {}\n")
        self.head = self.commit()
        with self.assertRaisesRegex(ValueError, "incomplete review"):
            self.review(reply(report([self.path])), reply(report(["first.rs"])))
        self.assertEqual(self.open.call_count, 2)

    def test_nondecision_or_partial_coverage_fails_without_retries(self):
        with self.assertRaises(ValueError):
            self.review(reply(report(["unrelated.rs"])))
        with self.assertRaises(ValueError):
            self.review(reply({"verdict":"pass"}))
        self.assertEqual(self.open.call_count,2)


if __name__ == "__main__":
    unittest.main()
