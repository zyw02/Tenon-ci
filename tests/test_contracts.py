"""Exercise source selection before a candidate can execute any verification code."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

CONTROL = Path(__file__).resolve().parents[1]
BOOT = ("verify", "verification/suites.sh", "verification/check_layout.py")
EXTRA = ("verification/acceptance.py", "verification/contracts.py",
         "verification/contracts.toml", "verification/evidence.py")


class SourcePolicy(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        directory = Path(temp.name)
        self.source = directory / "kernel"
        self.source.mkdir()
        (self.source / "verification").mkdir()
        self.script = directory / "source-policy.sh"
        shutil.copyfile(CONTROL / self.script.name, self.script)
        self.output = directory / "out"
        self.env = dict(PATH=os.environ["PATH"], RUNNER_TEMP=str(directory), GITHUB_OUTPUT=str(self.output),
                        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        self.git("init", "-q", "--template=", "-b", "main")
        for name in BOOT:
            (self.source / name).write_text("# legacy\n")
        (self.source / "verify").chmod(0o755)
        self.old = self.commit("old")
        old_hashes = self.digest(BOOT)
        (self.source / "verify").write_text("python3 -IB verification/acceptance.py\n")
        (self.source / "verification/suites.sh").write_text("# current\n")
        for name in EXTRA:
            (self.source / name).write_text("# contract policy\n")
        self.current = self.commit("current")
        (directory / "entrypoints.sha256").write_text(old_hashes + self.digest(BOOT))
        (directory / "contracts.sha256").write_text(self.digest(BOOT + EXTRA))

    def git(self, *args):
        return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                        *args], cwd=self.source, env=self.env, text=True).strip()

    def commit(self, name):
        self.git("add", "-A")
        self.git("commit", "-qm", name)
        return self.git("rev-parse", "HEAD")

    def digest(self, names):
        return "".join(hashlib.sha256((self.source / name).read_bytes()).hexdigest() + "  " + name + "\n"
                       for name in names)

    def inspect(self, expected, base=None):
        self.output.write_text("")
        result = subprocess.run(["bash", str(self.script)], env=dict(self.env, BASE=base or self.old),
                                cwd=self.source, text=True, capture_output=True)
        self.assertEqual(result.returncode == 0, expected is not None, result.stdout + result.stderr)
        self.assertEqual(self.output.read_text(), "" if expected is None else "contracts=" + expected + "\n")

    def test_legacy_transition_and_no_downgrade(self):
        self.inspect("true")
        self.git("checkout", "-q", self.old)
        self.inspect("false")
        self.inspect(None, base=self.current)
        (self.source / EXTRA[0]).touch()
        self.inspect(None)

    def test_incomplete_mixed_and_modified_dispatchers(self):
        for name in BOOT + EXTRA:
            with self.subTest(name=name):
                path = self.source / name
                body = path.read_bytes()
                path.write_bytes(body + b"# drift\n")
                self.inspect(None)
                path.write_bytes(body)
        self.git("checkout", self.old, "--", "verification/suites.sh")
        self.inspect(None)

    def test_same_bytes_through_link_are_rejected(self):
        path = self.source / EXTRA[0]
        path.unlink()
        path.symlink_to("contracts.py")
        self.inspect(None)

    def test_update_allows_both_versions_but_never_a_mixture(self):
        table = self.script.with_name("contracts.sha256")
        previous = table.read_text()
        first, last = self.source / EXTRA[0], self.source / EXTRA[-1]
        first.write_text("# new runner\n")
        last.write_text("# new results\n")
        table.write_text(previous + self.digest(BOOT + EXTRA))
        self.inspect("true")
        last.write_text("# contract policy\n")
        self.inspect(None)
        first.write_text("# contract policy\n")
        self.inspect("true")

    def test_approved_contract_digests_include_an_entire_group(self):
        rows = (CONTROL / "contracts.sha256").read_text().splitlines()
        names = BOOT + EXTRA
        groups = (CONTROL / "entrypoints.sha256").read_text().splitlines()
        self.assertEqual(len(groups) % len(BOOT), 0)
        self.assertTrue(rows)
        for start in range(0, len(rows), len(names)):
            revision = rows[start:start + len(names)]
            self.assertEqual([line.split("  ")[1] for line in revision], list(names))
            self.assertIn(revision[:3], [groups[i:i+3] for i in range(0, len(groups), 3)])


class OptionalVerification(unittest.TestCase):
    def test_no_default_proof_job_or_dependency(self):
        workflow = (CONTROL / ".github/workflows/ci.yml").read_text()
        regular, optional = workflow.split("\n  contracts:\n")
        self.assertIn("./verify check", regular)
        self.assertIn("./verify interop", regular)
        self.assertIn("./verify benchmark", regular)
        self.assertNotRegex(regular, r"(?m)^ +needs:.*contracts")
        self.assertNotIn("./verify pr", workflow)
        for suite in ("merge", "formal", "all"):
            self.assertNotIn("./verify " + suite, regular)
        guard = optional.split("if: >-", 1)[1].split("runs-on:", 1)[0].strip()
        self.assertTrue(guard.startswith("(inputs.mode == 'merge' || inputs.mode == 'formal')"))
        self.assertEqual(guard.count("inputs.mode"), 2)
        self.assertIn('./verify merge --base "$BASE"', optional)
        self.assertIn("./verify formal", optional)

    def test_normal_setup_does_not_fetch_proof_tools(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)

            def stub(name, body):
                path = directory / name
                path.write_text("#!/bin/sh\n" + body + "\n")
                path.chmod(0o755)

            stub("rustup", "exit 0")
            stub("npm", 'echo "$TEST_NODE"')
            stub("node", "echo v24.22.3")
            stub("curl", "exit 65")
            env = dict(PATH=tmp + os.pathsep + os.environ["PATH"], TEST_NODE=str(directory / "node"),
                       RUNNER_TEMP=tmp, GITHUB_ENV=str(directory / "output"))
            for mode in ("check", "interop"):
                subprocess.run(["bash", str(CONTROL / "setup.sh"), mode], cwd=tmp, env=env, check=True)
            values = (directory / "output").read_text().splitlines()
            self.assertEqual(values, ["RUSTUP_TOOLCHAIN=1.98.1", "PLUGIN_SDK_NODE=" + env["TEST_NODE"]] * 2)
            self.assertFalse(list(directory.glob("tools.*")))
