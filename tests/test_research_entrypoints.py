import importlib
import subprocess
import sys
import unittest


class ResearchEntrypointTests(unittest.TestCase):
    def test_existing_imports_and_both_command_paths_still_work(self):
        for name in ("pilot", "recall", "shakedown", "preflight", "study_run", "study_results"):
            with self.subTest(name=name):
                old, new = f"hopt.{name}", f"hopt.research.{name}"
                self.assertIs(importlib.import_module(old), importlib.import_module(new))
                for module in (old, new):
                    result = subprocess.run([sys.executable, "-m", module, "--help"], text=True,
                                            capture_output=True, timeout=30)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("--help", result.stdout)
