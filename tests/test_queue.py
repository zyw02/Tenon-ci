"""A real Git graph, local transport, no checkout in the review job or external API calls."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import review as r
from test_review import reply, report


class QueueReview(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        repo = root / "source"
        repo.mkdir()
        self.repo = repo
        self.wd = root / "runner"
        self.wd.mkdir()
        control = Path(r.__file__).resolve().parent
        shell = (control / "checkout.sh").read_text().replace(r.SOURCE, repo.as_uri())
        self.script = root / "checkout.sh"
        self.script.write_text(shell)
        env = dict(r.git_env(), GIT_ALLOW_PROTOCOL="file")
        before = Path.cwd()
        os.chdir(self.wd)
        self.addCleanup(os.chdir, before)
        for p in (patch.object(r, "__file__", str(root / "review.py")),
                  patch.object(r, "git_env", return_value=env),
                  patch.object(r, "prior_findings", return_value=[]),
                  patch.dict(os.environ, dict(DEEPSEEK_API_KEY="offline-placeholder-for-testing", PR="2", PLAN="", PROOF="",
                             CORRELATION="1"*24, GITHUB_SHA="b"*40, GITHUB_RUN_ID="123",
                             GITHUB_RUN_ATTEMPT="1", MODE="ci"), clear=True)):
            p.start()
            self.addCleanup(p.stop)
        self.net = patch.object(r.urllib.request, "build_opener")
        self.ask = self.net.start().return_value.open
        self.addCleanup(self.net.stop)
        self.git("init", "-q", "-b", "main")
        self.base = self.commit("base.rs", "fn base() {}")
        self.git("checkout", "-qb", "one")
        self.a = self.commit("one.rs", "fn previous() {}")
        self.git("update-ref", "refs/pull/1/head", self.a)
        self.git("checkout", "-qb", "two", self.base)
        self.b = self.commit("two.rs", "fn current() { previous(); }")
        self.git("update-ref", "refs/pull/2/head", self.b)
        self.old = self.git("rev-parse", self.a+"^{tree}")
        self.new = self.git("merge-tree", "--write-tree", self.b, self.a)
        os.environ.update(BASE=self.base, HEAD_SHA=self.b)
        self.bind(f"1:{self.a}|{self.old}|{self.new}")

    def bind(self, plan):
        os.environ.update(PLAN=plan, PROOF=hashlib.sha256(plan.encode()).hexdigest() if plan else "")

    def git(self, *args):
        cmd = ["git", "-c", "user.name=Tests", "-c", "user.email=test@example.invalid",
               "-c", "core.hooksPath=/dev/null", *args]
        return subprocess.check_output(cmd, cwd=self.repo, env=r.git_env(), text=True).strip()

    def commit(self, path, data):
        (self.repo/path).write_text(data + "\n")
        self.git("add", ".")
        self.git("commit", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    def test_incremental_review_and_ci_see_the_same_merged_tree(self):
        r.collect()
        self.assertEqual(r.git("rev-parse", "--is-bare-repository"), b"true\n")
        self.assertFalse((r.ROOT / "two.rs").exists())
        self.ask.return_value = reply(report(["two.rs"]))
        r.assess()
        doc = json.loads(Path("decision.json").read_text())
        self.assertEqual((doc["before_tree"], doc["after_tree"]), (self.old, self.new))
        self.assertEqual(doc["proof"], os.environ["PROOF"])
        self.assertEqual((doc["head"], doc["base"]), (self.b, self.base))
        self.assertEqual(doc["review"]["inspected"], ["two.rs"])
        self.assertEqual(doc["usage"]["completion_tokens"], 600)
        message = json.loads(self.ask.call_args.args[0].data)["messages"][-1]["content"]
        material = json.loads(message)
        self.assertEqual(material["index"], ["base.rs", "one.rs", "two.rs"])
        self.assertNotIn("diff --git a/one.rs", material["patch"])
        self.assertIn("diff --git a/two.rs", material["patch"])
        env = {**r.git_env(), **{k:os.environ[k] for k in ("PR","MODE","PLAN","PROOF","BASE","HEAD_SHA")}}
        subprocess.run(["/bin/bash", self.script], env=env, check=True, capture_output=True)
        tree = subprocess.check_output(["git", "rev-parse", "HEAD^{tree}"], env=env, text=True).strip()
        self.assertEqual(tree, doc["after_tree"])

    def test_direct_review_is_bare_with_no_queue_fields(self):
        self.bind("")
        r.collect()
        self.ask.return_value = reply(report(["two.rs"]))
        r.assess()
        doc = json.loads(Path("decision.json").read_text())
        self.assertTrue({"proof","before_tree","after_tree"}.isdisjoint(doc))
        self.assertEqual(r.git("rev-parse", "refs/ci/review-head").decode().strip(), self.b)
        self.assertFalse((r.ROOT / "two.rs").exists())

    def test_cannot_change_plan_after_collection(self):
        r.collect()
        self.bind(f"1:{self.a}|{self.new}|{self.old}")
        with self.assertRaises(ValueError):
            r.assess()
        self.ask.assert_not_called()

    def test_invalid_or_duplicate_predecessors_and_missing_digest(self):
        for prefix in ("1:"+self.a+",1:"+self.a, "2:"+self.b, "3:missing", "0:"+self.a):
            self.bind(f"{prefix}|{self.old}|{self.new}")
            with self.assertRaises(ValueError):
                r.collect()
        os.environ.update(PLAN="", PROOF="c"*64)
        with self.assertRaises(ValueError):
            r.collect()
        self.ask.assert_not_called()

    def test_incorrect_tree_stops_before_model(self):
        self.bind(f"1:{self.a}|{self.old}|{'a'*40}")
        with self.assertRaises(ValueError):
            r.collect()
        self.ask.assert_not_called()

    def test_new_patch_is_not_a_sync_merge(self):
        newer = self.commit("added.rs", "fn extra() {}")
        self.git("update-ref", "refs/pull/2/head", newer)
        with self.assertRaises(ValueError):
            r.collect()
        self.ask.assert_not_called()

    def test_updated_predecessor_stops_before_model(self):
        self.git("checkout", "-q", "one")
        newer = self.commit("added.rs", "fn different() {}")
        self.git("update-ref", "refs/pull/1/head", newer)
        with self.assertRaises(ValueError):
            r.collect()
        self.ask.assert_not_called()

    def test_slow_runner_after_approved_predecessor_and_branch_update(self):
        self.git("checkout", "-q", "main")
        self.git("merge", "--no-ff", "-qm", "landed", self.a)
        self.git("checkout", "-q", "two")
        self.git("merge", "--no-ff", "-qm", "refresh", "main")
        self.git("update-ref", "refs/pull/2/head", "HEAD")
        r.collect()
        self.assertEqual(r.git("rev-parse", "refs/ci/review-head^{tree}").decode().strip(), self.new)
        self.assertEqual(r.changed_paths(self.old, self.new), ["two.rs"])
