import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from hopt.recheck import command_argv, compare_requests, normalize, recheck_one

CONTAINER = "hopt-h"
COMMAND = f"docker exec {CONTAINER} sh -lc 'cd /work && pytest test_cache.py'"


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", *args],
                          capture_output=True, text=True, check=True).stdout


class RecheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        origin = self.tmp / "origin"
        origin.mkdir()
        git(origin, "init", "-q")
        (origin / "agent.py").write_text("MARK = 'tail'\n")
        git(origin, "add", ".")
        git(origin, "commit", "-qm", "pinned")
        self.pinned = git(origin, "rev-parse", "HEAD").strip()
        (origin / "README").write_text("later\n")
        git(origin, "add", ".")
        git(origin, "commit", "-qm", "head")
        self.head = git(origin, "rev-parse", "HEAD").strip()
        self.repo = self.tmp / "repo"
        subprocess.run(["git", "clone", "-q", str(origin), str(self.repo)], check=True)
        git(self.repo, "checkout", "-q", "--detach", self.pinned)
        # The reproduction's saved artifacts: a patch (fix + test), a driver from the work dir, the measured requests.
        self.folder = self.tmp / "out" / "repro" / "candidate-1"
        (self.folder / "requests").mkdir(parents=True)
        (self.folder / "work").mkdir()
        (self.folder / "work" / "driver.py").write_text("print('scenario')\n")
        (self.folder / "requests" / "bug-1.json").write_text('{"system": "now 2026-11-12 04:55:00 +00:00"}')
        (self.repo / "agent.py").write_text("MARK = 'fixed'\n")
        (self.repo / "test_cache.py").write_text("assert True\n")
        git(self.repo, "add", "-A", "agent.py", "test_cache.py")
        (self.folder / "patch.diff").write_text(git(self.repo, "diff", "--cached"))
        git(self.repo, "reset", "-q", "--hard")
        self.row = {"candidate": "c1", "kind": "defect", "test_command": COMMAND, "test_files": ["test_cache.py"]}

    def fake_run(self, argv, timeout=None):
        """Fails while the defect is present; with the fix it passes and captures a request."""
        self.seen.append(((self.repo / "agent.py").read_text(), (self.repo / ".hopt-repro" / "driver.py").exists(),
                          (self.repo / "test_cache.py").exists()))
        if "fixed" not in (self.repo / "agent.py").read_text():
            return 1, "1 failed"
        (self.repo / ".hopt-repro" / "bug-1.json").write_text('{"system": "now 2026-11-12 07:01:13 +00:00"}')
        return 0, "1 passed"

    def test_reruns_on_head_red_then_green_and_restores_the_pin(self):
        self.seen = []
        result = recheck_one(self.repo, self.folder, self.row, CONTAINER, run=self.fake_run)
        self.assertEqual((result["pinned"], result["head"]), (self.pinned, self.head))
        self.assertEqual(self.seen, [("MARK = 'tail'\n", True, True), ("MARK = 'fixed'\n", True, True)])
        self.assertEqual((result["red_exit"], result["green_exit"]), (1, 0))
        self.assertEqual(result["requests"], {"identical": 1, "total": 1})
        self.assertEqual(result["verdict"], "still present")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD").strip(), self.pinned)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertFalse((self.repo / ".hopt-repro").exists())

    def test_a_patch_that_no_longer_applies_without_a_test_to_run_alone_is_reported(self):
        (self.folder / "patch.diff").write_text((self.folder / "patch.diff").read_text().replace("tail", "gone"))
        self.seen = []
        result = recheck_one(self.repo, self.folder, {**self.row, "test_files": []}, CONTAINER, run=self.fake_run)
        self.assertEqual(result["verdict"], "patch does not apply on head")
        self.assertEqual(self.seen, [])
        self.assertEqual(git(self.repo, "rev-parse", "HEAD").strip(), self.pinned)

    def drift_head(self, fixed_upstream=False):
        """Upstream refactors the line the fix touches; optionally it also fixes the defect."""
        origin = self.tmp / "origin"
        mark = "fixed" if fixed_upstream else "tail"
        (origin / "agent.py").write_text(f"MARK: str = '{mark}'\n")
        git(origin, "commit", "-qam", "refactor")
        self.head = git(origin, "rev-parse", "HEAD").strip()

    def test_a_refactor_near_the_patch_still_reports_the_defect(self):
        self.drift_head()
        self.seen = []
        result = recheck_one(self.repo, self.folder, self.row, CONTAINER, run=self.fake_run)
        self.assertEqual(result["verdict"], "still present; patch needs rebase")
        self.assertEqual(self.seen, [("MARK: str = 'tail'\n", True, True)])
        self.assertEqual(git(self.repo, "rev-parse", "HEAD").strip(), self.pinned)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_a_test_that_passes_without_the_fix_flags_a_possible_upstream_fix(self):
        self.drift_head(fixed_upstream=True)
        self.seen = []
        result = recheck_one(self.repo, self.folder, self.row, CONTAINER,
                             run=lambda argv, timeout=None: (0, "1 passed"))
        self.assertEqual(result["verdict"], "test passes without the fix on head; possibly fixed upstream")

    def test_opportunities_without_an_applicable_patch_are_only_reported(self):
        self.drift_head()
        self.seen = []
        result = recheck_one(self.repo, self.folder, {**self.row, "kind": "opportunity"}, CONTAINER,
                             run=self.fake_run)
        self.assertEqual(result["verdict"], "patch does not apply on head")
        self.assertEqual(self.seen, [])

    def test_only_docker_exec_into_the_sandbox_runs(self):
        self.assertEqual(command_argv(COMMAND, CONTAINER)[:3], ["docker", "exec", CONTAINER])
        self.assertIsNone(command_argv("pytest && rm -rf ~", CONTAINER))
        self.assertIsNone(command_argv("docker exec other sh -lc 'x'", CONTAINER))
        chained = command_argv(f"docker exec {CONTAINER} sh -lc 'x' && rm -rf ~", CONTAINER)
        self.assertIn("&&", chained)  # stays an argument of docker exec; no host shell runs it
        self.seen = []
        result = recheck_one(self.repo, self.folder, {**self.row, "test_command": "pytest"}, CONTAINER,
                             run=self.fake_run)
        self.assertEqual(result["verdict"], "test command is not a docker exec into the sandbox")
        self.assertEqual(self.seen, [])

    def test_volatile_values_are_ignored_when_comparing(self):
        self.assertEqual(normalize('<current-time>2026-11-12 04:55</current-time> /tmp/.tmpAB12 toolu_01X'),
                         normalize('<current-time>2026-11-12 06:58</current-time> /tmp/.tmpZZ99 toolu_09Y'))
        captured = self.tmp / "cap"
        captured.mkdir()
        (captured / "bug-1.json").write_text(json.dumps({"system": "different"}))
        self.assertEqual(compare_requests(captured, self.folder / "requests"), {"identical": 0, "total": 1})


if __name__ == "__main__":
    unittest.main()
