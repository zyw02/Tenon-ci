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

    def test_approved_contract_digests_include_an_entire_group(self):
        rows = (CONTROL / "contracts.sha256").read_text().splitlines()
        self.assertEqual([line.split("  ")[1] for line in rows], list(BOOT + EXTRA))
        groups = (CONTROL / "entrypoints.sha256").read_text().splitlines()
        self.assertEqual(len(groups) % len(BOOT), 0)
        self.assertIn(rows[:3], [groups[i:i+3] for i in range(0, len(groups), 3)])
