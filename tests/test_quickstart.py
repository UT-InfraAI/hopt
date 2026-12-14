import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from hopt import ROOT


class QuickstartTests(unittest.TestCase):
    def test_readme_command_from_a_clean_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            command = [sys.executable, "-I", "-B", str(ROOT / "examples/quickstart.py")]
            env = {"HOME": tmp, "PATH": "", "ANTHROPIC_API_KEY": "offline-sentinel"}
            result = subprocess.run(command, cwd=tmp, env=env, capture_output=True, text=True, check=True)
            self.assertIn("bug: request 2 diverges at system[0]", result.stdout)
            self.assertIn("fixed: the previous request is still a prefix", result.stdout)
            self.assertNotIn("offline-sentinel", result.stdout + result.stderr)
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_export_has_only_one_difference_and_never_replaces_a_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "captures"
            cmd = [sys.executable, "-I", "-B", str(ROOT / "examples/quickstart.py"), "--out", str(out)]
            subprocess.run(cmd, capture_output=True, check=True)
            report = json.loads((out / "pairs-report.json").read_text())
            self.assertEqual(report["replay_status"], "not-paid")
            self.assertNotIn("measurement", report)
            self.assertEqual(report["isolation"]["identical"], 1)
            [change] = report["isolation"]["differing"]
            self.assertEqual(change["request"], 2)
            self.assertEqual([b["where"] for b in change["blocks"]], ["system[0]"])
            saved = out / "bug-1.json"
            saved.write_text("keep me")
            self.assertNotEqual(subprocess.run(cmd, capture_output=True).returncode, 0)
            self.assertEqual(saved.read_text(), "keep me")
