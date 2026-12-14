import json
import subprocess
import unittest.mock

from tests.helpers import BINARIES, FakeCLITestCase, init_git_repo, make_finding
from hopt.repro import default_check, prefix_check, repro

RESULT = {"reproduced": "yes", "test_files": ["test_cache.py"], "test_command": "pytest", "test_output": "1 failed",
          "wire_format": "anthropic-messages", "bug_requests": [".hopt-repro/bug-1.json"],
          "fixed_requests": [".hopt-repro/fixed-1.json"], "fix_summary": "f", "scenario": "",
          "preconditions": [], "default_requests": [], "premise_checks": [], "notes": ""}


class ReproTests(FakeCLITestCase):
    def setUp(self):
        super().setUp()
        self.repo = init_git_repo(self.tmp / "repo")
        self.out = self.tmp / "out"
        (self.out / "single").mkdir(parents=True)
        cands = [{"id": f"s{i}", "rung": 0, "finding": make_finding(title=f"T{i}")} for i in (1, 2)]
        (self.out / "single" / "candidates.json").write_text(json.dumps(cands))
        (self.out / "verify.json").write_text(json.dumps([
            {"candidate": "s1", "verdict": "keep", "entry_point": "e", "entry_path": [], "trigger": "t",
             "frequency": "f", "exaggerations": []},
            {"candidate": "s2", "verdict": "reject", "unconfirmed_premises": []}]))
        patcher = unittest.mock.patch.multiple("hopt.containers", start=unittest.mock.DEFAULT,
                                               stop=unittest.mock.DEFAULT)
        self.docker = patcher.start()
        self.docker["start"].return_value = "hopt-h"
        self.addCleanup(patcher.stop)

    def run_repro(self):
        return repro(self.out, self.repo, "h", "Python", BINARIES)

    def test_only_kept_candidates_run_and_checkout_is_restored(self):
        self.set_script(result=RESULT, touch=[str(self.repo / "test_cache.py"), str(self.repo / "agent.py"),
                                              str(self.repo / ".hopt-repro" / "bug-1.json")])
        rows = self.run_repro()
        self.assertEqual([r["candidate"] for r in rows], ["s1"])
        folder = self.out / "repro" / "candidate-1"
        patch = (folder / "patch.diff").read_text()
        self.assertIn("test_cache.py", patch)
        self.assertIn("agent.py", patch)
        self.assertNotIn(".hopt-repro", patch)
        self.assertTrue((folder / "requests" / "bug-1.json").exists())
        status = subprocess.run(["git", "-C", str(self.repo), "status", "--porcelain"], capture_output=True,
                                text=True).stdout
        self.assertEqual(status, "")
        self.assertFalse((self.repo / ".hopt-repro").exists())
        self.docker["stop"].assert_called_once_with("h")
        self.assertEqual(rows[0]["kind"], "opportunity")

    def test_scenario_scripts_in_the_work_dir_are_kept(self):
        work = self.repo / ".hopt-repro"
        self.set_script(result=RESULT, touch=[str(work / "bug-1.json"), str(work / "driver.py"),
                                              str(work / "data" / "turns.json"), str(work / "data" / "fixture.png")])
        self.run_repro()
        kept = self.out / "repro" / "candidate-1" / "work"
        self.assertTrue((kept / "driver.py").exists())
        self.assertTrue((kept / "data" / "turns.json").exists())
        self.assertTrue((kept / "data" / "fixture.png").exists())
        self.assertFalse((kept / "bug-1.json").exists())
        self.assertFalse((kept / "fixture.png").exists())

    def test_a_reject_on_an_unconfirmed_premise_is_reproduced(self):
        verdicts = json.loads((self.out / "verify.json").read_text())
        verdicts[1]["unconfirmed_premises"] = [{"claim": "hourly timestamp", "quote_found": True,
                                                "reaches_request": "unclear"}]
        (self.out / "verify.json").write_text(json.dumps(verdicts))
        self.set_script(result=RESULT)
        rows = self.run_repro()
        self.assertEqual([(r["candidate"], r["via"]) for r in rows], [("s1", "keep"), ("s2", "unconfirmed premise")])

    def test_permissions_limit_bash_to_the_container(self):
        self.set_script(result=RESULT)
        self.run_repro()
        argv = self.calls()[0]["argv"]
        allowed = argv[argv.index("--allowedTools") + 1]
        self.assertEqual(allowed, "Read,Grep,Glob,Edit(./**),Bash(docker exec hopt-h *)")

    def test_resume_skips_finished_and_no_container(self):
        self.set_script(result=RESULT)
        self.run_repro()
        self.run_repro()
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.docker["start"].call_count, 1)


class DefaultCheckTests(unittest.TestCase):
    def write(self, folder, name, bodies):
        for old in folder.glob(f"{name}-*.json"):
            old.unlink()
        for i, body in enumerate(bodies, 1):
            (folder / f"{name}-{i}.json").write_text(json.dumps(body))

    def folder(self):
        import tempfile
        from pathlib import Path
        return Path(tempfile.mkdtemp())

    def test_the_default_arm_must_show_the_defect_the_fix_removes(self):
        from tests.test_prefix import anthropic, assistant, user
        folder = self.folder()
        rewritten = [anthropic("sys", user("big write", marker=True)),
                     anthropic("sys", user("trunc"), assistant("ok"), user("next", marker=True))]
        appended = [anthropic("sys", user("big write", marker=True)),
                    anthropic("sys", user("big write"), assistant("ok"), user("next", marker=True))]
        new_system = [anthropic("sys", user("big write", marker=True)),
                      anthropic("sys v2", user("big write"), assistant("ok"), user("next", marker=True))]
        self.write(folder, "bug", rewritten)
        self.write(folder, "fixed", appended)
        self.assertIsNone(default_check(folder, "anthropic-messages"))
        self.write(folder, "default", appended)
        self.assertEqual(default_check(folder, "anthropic-messages")["verdict"], "absent under defaults")
        self.write(folder, "default", rewritten)
        self.assertEqual(default_check(folder, "anthropic-messages")["verdict"], "present under defaults")
        self.write(folder, "default", new_system)  # a different signal is not the defect
        self.assertEqual(default_check(folder, "anthropic-messages")["verdict"], "absent under defaults")

    def test_a_fix_that_only_makes_the_signal_rarer_still_defines_the_defect(self):
        from tests.test_prefix import anthropic, assistant, user
        folder = self.folder()
        turn = lambda *msgs: anthropic("sys", *msgs)
        self.write(folder, "bug", [turn(user("a")), turn(user("A"), assistant("1"), user("b")),
                                   turn(user("A"), assistant("1"), user("B"), assistant("2"), user("c"))])
        self.write(folder, "fixed", [turn(user("a")), turn(user("A"), assistant("1"), user("b")),
                                     turn(user("A"), assistant("1"), user("b"), assistant("2"), user("c"))])
        self.write(folder, "default", [turn(user("a")), turn(user("A"), assistant("1"), user("b"))])
        result = default_check(folder, "anthropic-messages")
        self.assertEqual(result["defect_signals"], [("break", "messages")])
        self.assertEqual(result["verdict"], "present under defaults")

    def test_an_openai_system_or_developer_message_counts_as_the_system_region(self):
        from hopt.repro import _region
        self.assertEqual(_region("messages[0] (developer)"), "system")
        self.assertEqual(_region("messages[0].content[0] (system)"), "system")
        self.assertEqual(_region("system[1]"), "system")
        self.assertEqual(_region("tools[3]"), "tools")
        self.assertEqual(_region("messages[4].content[0] (user)"), "messages")

    def test_no_signal_in_either_arm_is_reported_as_such(self):
        from tests.test_prefix import anthropic, assistant, user
        folder = self.folder()
        same = [anthropic("sys", user("a", marker=True)), anthropic("sys", user("a"), assistant("b"), user("c", marker=True))]
        for arm in ("bug", "fixed", "default"):
            self.write(folder, arm, same)
        self.assertEqual(default_check(folder, "anthropic-messages")["verdict"], "no defect signal")


class SideFileTests(unittest.TestCase):
    def test_side_files_next_to_the_captures_do_not_hide_the_prefix_check(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d:
            body = {"system": "s", "messages": [{"role": "user", "content": "hi"}]}
            for name in ("bug-1", "fixed-1"):
                (Path(d) / f"{name}.json").write_text(json.dumps(body))
            (Path(d) / "bug-betas.json").write_text(json.dumps({"betas": []}))
            self.assertIsNotNone(prefix_check(d, "anthropic-messages"))



class ExportRootTests(unittest.TestCase):
    """snapshot_and_revert keeps every top-level json in requests/ and the kit's own json also in work/, where a
    rebuild from a fresh clone finds it."""

    def setUp(self):
        import tempfile
        from pathlib import Path
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = init_git_repo(self.root / "repo")
        self.folder = self.root / "package"
        self.folder.mkdir()

    def workspace(self):
        from hopt import repro as repro_mod
        repro_mod.prepare(self.repo)
        work = self.repo / repro_mod.WORK
        (self.repo / "agent.py").write_text('system = "stable"\n')
        (work / "kit").mkdir(exist_ok=True)
        for name, value in (("expected.json", {"turns": 12}), ("opencode.json", {"provider": "mock"}),
                            ("bug-1.json", {"model": "m", "messages": []}), ("bug-1.headers.json", {"x": "1"}),
                            ("kit/nested.json", {"deep": True})):
            (work / name).write_text(json.dumps(value))
        (work / "run.sh").write_text("node kit/driver.js\n")

    def test_kit_json_is_exported_to_requests_and_work_and_captures_only_to_requests(self):
        from hopt.repro import snapshot_and_revert
        self.workspace()
        snapshot_and_revert(self.repo, self.folder)
        requests, work = self.folder / "requests", self.folder / "work"
        self.assertEqual(sorted(p.name for p in requests.iterdir()),
                         ["bug-1.headers.json", "bug-1.json", "expected.json", "opencode.json"])
        self.assertEqual(sorted(str(p.relative_to(work)) for p in work.rglob("*") if p.is_file()),
                         ["expected.json", "kit/nested.json", "opencode.json", "run.sh"])
        self.assertEqual(json.loads((work / "opencode.json").read_text()), {"provider": "mock"})
        self.assertEqual(json.loads((work / "kit" / "nested.json").read_text()), {"deep": True})
        self.assertIn("agent.py", (self.folder / "patch.diff").read_text())

    def resume(self):
        """A crash after the snapshot but before the reset: the same workspace is snapshotted again."""
        from hopt.repro import snapshot_and_revert
        self.workspace()
        snapshot_and_revert(self.repo, self.folder)

    def test_a_second_call_on_the_same_workspace_resumes(self):
        self.resume()
        self.resume()
        self.assertFalse((self.repo / ".hopt-repro").exists())

    def test_a_snapshot_taken_before_kit_json_was_kept_in_work_still_resumes(self):
        from hopt import three_arm
        from hopt.repro import snapshot_and_revert
        self.resume()
        for name in ("expected.json", "opencode.json"):  # the old layout: kit json only in requests/
            (self.folder / "work" / name).unlink()
        marker = self.folder / "snapshot-manifest.json"
        saved = json.loads(marker.read_text())
        saved["artifacts"] = {n: v for n, v in three_arm.hashes(self.folder).items()
                              if n.split("/")[0] in ("patch.diff", "requests", "work")}
        three_arm.save(marker, saved)
        self.workspace()
        snapshot_and_revert(self.repo, self.folder)
        self.assertFalse((self.folder / "work" / "opencode.json").exists())  # evidence is never rewritten

    def test_a_changed_kit_file_after_the_snapshot_is_still_caught(self):
        from hopt.repro import snapshot_and_revert
        self.resume()
        self.workspace()
        (self.repo / ".hopt-repro" / "opencode.json").write_text('{"provider": "other"}')
        with self.assertRaisesRegex(ValueError, "workspace evidence changed"):
            snapshot_and_revert(self.repo, self.folder)
