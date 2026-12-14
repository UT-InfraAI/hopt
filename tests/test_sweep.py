import json
from pathlib import Path
import subprocess
import unittest

from tests.helpers import (BINARIES, RULEBOOK, FakeCLITestCase, init_git_repo, make_finding,
                           make_result)
from hopt.sweep import checkout, main, prepare_sweep, run_sweep


def head(repo):
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True,
                          text=True, check=True).stdout.strip()


class SweepTests(FakeCLITestCase):
    def setUp(self):
        super().setUp()
        self.work = self.tmp / "work"
        self.cases = self.tmp / "cases"
        self.cases.mkdir()
        self.sweep_dir = self.tmp / "runs" / "s1"

    def entry(self, name, commit=None):
        source = init_git_repo(self.tmp / "src" / name)
        return {"name": name, "url": str(source), "commit": commit or head(source)}

    def sweep(self, entries, modes=("single",), deep=False):
        return run_sweep(entries, self.sweep_dir, list(modes), self.work, RULEBOOK, self.cases, BINARIES, deep=deep)

    def test_checkout_pins_commit(self):
        entry = self.entry("a")
        path = checkout(entry, self.work)
        self.assertEqual(path, self.work / "repos" / "a")
        self.assertEqual(head(path), entry["commit"])
        self.assertEqual(checkout(entry, self.work), path)

    def test_checkout_fetches_only_the_pinned_commit(self):
        entry = self.entry("a")
        entry["url"] = "file://" + entry["url"]
        path = checkout(entry, self.work)
        shallow = subprocess.run(["git", "-C", str(path), "rev-parse", "--is-shallow-repository"],
                                 capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(shallow, "true")
        self.assertEqual(head(path), entry["commit"])

    def test_checkout_waits_for_lock_held_by_another_sweep(self):
        import fcntl
        import threading
        entry = self.entry("a")
        checkout(entry, self.work)
        lock_path = self.work / "repos" / "a.lock"
        with open(lock_path, "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            done = threading.Event()
            worker = threading.Thread(target=lambda: (checkout(entry, self.work), done.set()))
            worker.start()
            self.assertFalse(done.wait(0.5))
            fcntl.flock(held, fcntl.LOCK_UN)
        worker.join(10)
        self.assertTrue(done.is_set())

    def test_bad_commit_is_recorded_and_sweep_continues(self):
        self.set_script(result=make_result(make_finding()))
        status = self.sweep([self.entry("a", commit="0" * 40), self.entry("b")])
        self.assertIn("checkout", status["a"]["errors"])
        self.assertEqual(status["b"]["modes"], {"single": "done"})
        stored = json.loads((self.sweep_dir / "a" / "status.json").read_text())
        self.assertIn("checkout", stored["errors"])

    def test_cli_failure_records_error_and_resume_skips_done(self):
        a, b = self.entry("a"), self.entry("b")
        self.set_script(result=make_result(make_finding()))
        self.sweep([a])
        self.set_script(exit=1)
        status = self.sweep([a, b])
        self.assertEqual(len(self.calls()), 2)
        self.assertEqual(status["b"]["modes"]["single"], "error")
        self.assertIn("single", status["b"]["errors"])
        self.set_script(result=make_result(make_finding()))
        status = self.sweep([a, b])
        self.assertEqual(status["b"], {"modes": {"single": "done"}, "errors": {}})
        self.assertEqual(len(self.calls()), 3)

    def test_changed_harness_list_refuses_resume(self):
        harnesses = self.tmp / "harnesses.json"
        rulebook = self.tmp / "rulebook.json"
        rulebook.write_text(json.dumps(RULEBOOK))
        harnesses.write_text(json.dumps([{"name": "a"}]))
        prepare_sweep(self.sweep_dir, harnesses, rulebook, ["single"])
        prepare_sweep(self.sweep_dir, harnesses, rulebook, ["single"])
        harnesses.write_text(json.dumps([{"name": "b"}]))
        with self.assertRaises(ValueError):
            prepare_sweep(self.sweep_dir, harnesses, rulebook, ["single"])

    def test_harness_list_already_inside_the_run_folder(self):
        self.sweep_dir.mkdir(parents=True, exist_ok=True)
        harnesses = self.sweep_dir / "harnesses.json"
        rulebook = self.tmp / "rulebook.json"
        rulebook.write_text(json.dumps(RULEBOOK))
        harnesses.write_text(json.dumps([{"name": "a"}]))
        prepare_sweep(self.sweep_dir, harnesses, rulebook, ["single"])
        self.assertEqual(json.loads(harnesses.read_text()), [{"name": "a"}])

    def test_cli_rejects_duplicate_or_unsafe_names(self):
        harnesses = self.tmp / "harnesses.json"
        for entries in ([{"name": "a", "url": "u", "commit": "c"}, {"name": "a", "url": "v", "commit": "c"}],
                        [{"name": "../x", "url": "u", "commit": "c"}]):
            harnesses.write_text(json.dumps(entries))
            with self.assertRaises(SystemExit):
                main(["run", str(harnesses), "--id", "x", "--mode", "single"])

    def test_sweep_hides_target_cases_from_session(self):
        folder = self.cases / "CASE-009"
        folder.mkdir()
        (folder / "meta.json").write_text(json.dumps({"case_id": "CASE-009", "repo": "o/a", "url": "u9"}))
        entry = {**self.entry("a"), "repo": "o/a"}
        self.set_script(result=make_result(make_finding()))
        self.sweep([entry])
        argv = self.calls()[0]["argv"]
        view_cases = argv[argv.index("--add-dir") + 1]
        self.assertTrue(view_cases.startswith(str(self.sweep_dir / "a")))
        self.assertFalse((Path(view_cases) / "CASE-009").exists())
        self.assertIn("u9", self.calls()[0]["prompt"])

    def test_deep_runs_after_each_mode_and_resumes(self):
        a = self.entry("a")
        self.set_script(result=make_result(make_finding()))
        status = self.sweep([a], deep=True)
        self.assertEqual(status["a"]["modes"], {"single": "done", "single+deep": "done"})
        self.assertEqual(len(self.calls()), 2)
        self.sweep([a], deep=True)
        self.assertEqual(len(self.calls()), 2)
        self.assertTrue((self.sweep_dir / "a" / "single+deep" / "candidates.json").exists())

    def test_deep_skipped_when_mode_failed(self):
        self.set_script(exit=1)
        status = self.sweep([self.entry("a")], deep=True)
        self.assertNotIn("single+deep", status["a"]["modes"])

    def test_verification_steps_follow_deep_in_order_then_checkout_is_removed(self):
        import unittest.mock
        order = []
        stages = {name: unittest.mock.patch(f"hopt.sweep.{name}_stage.{name}",
                                            side_effect=lambda *a, n=name, **k: order.append(n))
                  for name in ("triage", "verify", "repro", "measure", "recheck")}
        for patcher in stages.values():
            patcher.start()
            self.addCleanup(patcher.stop)
        self.set_script(result=make_result(make_finding()))
        a = self.entry("a")
        status = run_sweep([a], self.sweep_dir, ["single"], self.work, RULEBOOK, self.cases, BINARIES,
                           deep=True, verify=True, api_key="k", keep_checkout=False)
        self.assertEqual(order, ["triage", "verify", "repro", "measure", "recheck"])
        self.assertEqual(status["a"]["modes"]["recheck"], "done")
        self.assertFalse((self.work / "repos" / "a").exists())

    def test_evaluation_entry_can_stop_after_verify(self):
        import unittest.mock
        order = []
        for name in ("triage", "verify", "repro", "measure"):
            patcher = unittest.mock.patch(f"hopt.sweep.{name}_stage.{name}",
                                          side_effect=lambda *a, n=name, **k: order.append(n))
            patcher.start()
            self.addCleanup(patcher.stop)
        self.set_script(result=make_result(make_finding()))
        a = {**self.entry("a"), "eval": {"before": "2026-01-01", "through": "verify"}}
        status = run_sweep([a], self.sweep_dir, ["single"], self.work, RULEBOOK, self.cases, BINARIES,
                           deep=True, verify=True, api_key="k")
        self.assertEqual(order, ["triage", "verify"])
        self.assertNotIn("repro", status["a"]["modes"])
        self.assertNotIn("recheck", status["a"]["modes"])

    def test_measure_is_skipped_without_a_key(self):
        import unittest.mock
        for name in ("triage", "verify", "repro"):
            patcher = unittest.mock.patch(f"hopt.sweep.{name}_stage.{name}")
            patcher.start()
            self.addCleanup(patcher.stop)
        self.set_script(result=make_result(make_finding()))
        status = run_sweep([self.entry("a")], self.sweep_dir, ["single"], self.work, RULEBOOK, self.cases,
                           BINARIES, deep=True, verify=True)
        self.assertNotIn("measure", status["a"]["modes"])
        self.assertTrue((self.work / "repos" / "a").exists())

    def test_cli_defaults_to_linear_single_plus_deep(self):
        from hopt.sweep import build_parser
        args = build_parser().parse_args(["run", "h.json", "--id", "x"])
        self.assertEqual((args.mode, args.deep), ("single", True))
        self.assertFalse(build_parser().parse_args(["run", "h.json", "--id", "x", "--no-deep"]).deep)

    def test_concurrent_runs_can_keep_checkouts_in_their_own_folder(self):
        from pathlib import Path
        from hopt import ROOT
        from hopt.sweep import build_parser
        self.assertEqual(build_parser().parse_args(["run", "h.json", "--id", "x"]).work, ROOT / "work")
        self.assertEqual(build_parser().parse_args(["run", "h.json", "--id", "x", "--work", "/tmp/w"]).work, Path("/tmp/w"))

    def test_plain_baseline_is_selectable_but_not_part_of_all(self):
        from hopt.sweep import build_parser, MODES
        self.assertEqual(build_parser().parse_args(["run", "h.json", "--id", "x", "--mode", "plain"]).mode, "plain")
        self.assertNotIn("plain", MODES)

    def test_probe_mode_runs_with_the_entry_language(self):
        import unittest.mock
        with unittest.mock.patch("hopt.sweep.probe_stage.run_probe_mode", return_value=[]) as probe:
            status = run_sweep([{**self.entry("a"), "language": "Python"}], self.sweep_dir, ["probe"], self.work,
                               RULEBOOK, self.cases, BINARIES)
        self.assertEqual(status["a"]["modes"]["probe"], "done")
        self.assertEqual(probe.call_args.args[-1], "Python")

    def test_cli_rejects_unknown_only_name(self):
        harnesses = self.tmp / "harnesses.json"
        harnesses.write_text(json.dumps([{"name": "a", "url": "u", "commit": "c"}]))
        with self.assertRaises(SystemExit):
            main(["run", str(harnesses), "--id", "x", "--mode", "single", "--only", "zzz"])


if __name__ == "__main__":
    unittest.main()
