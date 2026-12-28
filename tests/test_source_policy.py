import os
from pathlib import Path
import subprocess
import tempfile
import unittest


POLICY = Path(__file__).resolve().parents[1] / "source-policy.sh"


class SourcePolicyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "kernel"
        self.root.mkdir()
        self.env = dict(os.environ, RUNNER_TEMP=temp.name)
        self.git("init", "--quiet")
        (self.root / "verification").mkdir()
        (self.root / "verification/check_layout.py").write_text("print('layout')\n")
        (self.root / "verification/suites.sh").write_text("# New contributor regression\n")
        entry = self.root / "verify"
        entry.write_text("#!/bin/bash\necho verify\n")
        entry.chmod(0o755)
        self.git("add", ".")

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.root, check=True)

    def policy(self):
        return subprocess.run(
            ["bash", POLICY], cwd=self.root, env=self.env, capture_output=True, text=True
        )

    def test_changed_verification_files_can_enter_ci(self):
        result = self.policy()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_platform_workflow_is_still_rejected(self):
        workflow = self.root / ".github/workflows/ci.yml"
        workflow.parent.mkdir(parents=True)
        workflow.write_text("name: CI\n")
        self.git("add", ".")
        result = self.policy()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Keep platform workflow files", result.stderr)
