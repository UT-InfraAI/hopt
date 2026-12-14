"""Evaluator defects found in the 2026-11-14 pilot (work/evaluation-diagnosis-20261114/findings.json), each pinned:

1. The host copied a package's work/ files before applying a patch that adds the same file (an agent force-added its
   regression script), so `git apply` failed with "already exists" and every such package was scored incomplete.
2. Graders read "unknown paid usage" as the unknown dollar cost of subscription investigation and drafting.
3. Identical patch and capture sets under different finding ids were replayed again each time, exhausting the cap.
4. An item cut short by a production ceiling was scored incomplete instead of budget-unknown."""
import json
from pathlib import Path
import subprocess
from unittest.mock import patch

from hopt import repro, study, three_arm, verification
from tests.helpers import FakeCLITestCase, init_git_repo
from tests.rehearsal.fake_agent import RUN_SH

REGRESSION = "#!/bin/sh\ngrep -q request agent.py\n"


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout


def local_exec(container, command, clone):
    """The container's `sh -lc 'cd /work && ...'`, run on the host checkout instead (/work is the checkout)."""
    return subprocess.run(["sh", "-c", command.replace("/work/", f"{clone}/")], cwd=clone, capture_output=True,
                          text=True)


class PackageFixture(FakeCLITestCase):
    """A toy package like the pilot's: its patch force-adds .hopt-repro/regression.sh and ships it under work/."""

    def setUp(self):
        super().setUp()
        self.base = init_git_repo(self.tmp / "base")
        self.package = self.make_package(self.tmp / "package", REGRESSION)

    def make_package(self, folder, shipped_regression, force_add=True):
        """A package that ships regression.sh under work/; force_add also puts it in the patch, as pilot A did."""
        work_tree = self.tmp / f"tree-{folder.name}"
        subprocess.run(["git", "clone", "-q", str(self.base), str(work_tree)], check=True)
        repro.prepare(work_tree)
        driver = work_tree / repro.WORK
        (driver / "run.sh").write_text(RUN_SH)
        (driver / "regression.sh").write_text(REGRESSION)
        requests = folder / "requests"
        subprocess.run(["sh", str(driver / "run.sh"), "bug", str(requests)], cwd=work_tree, check=True)
        agent = work_tree / "agent.py"
        agent.write_text(agent.read_text().replace("clock()", '""'))
        subprocess.run(["sh", str(driver / "run.sh"), "fixed", str(requests)], cwd=work_tree, check=True)
        git(work_tree, "add", "agent.py")
        if force_add:
            git(work_tree, "add", "-f", f"{repro.WORK}/regression.sh")
        (folder / "work").mkdir(parents=True)
        (folder / "patch.diff").write_text(git(work_tree, "diff", "--cached"))
        (folder / "work" / "run.sh").write_text(RUN_SH)
        (folder / "work" / "regression.sh").write_text(shipped_regression)
        for name in ("PR.md", "README.md"):
            (folder / "work" / name).write_text("x\n")
        return folder

    def local_checks(self, out):
        """Patches that run the checks with each container replaced by its host checkout under out."""
        return (patch("hopt.containers.start", return_value="c"), patch("hopt.containers.stop"),
                patch.object(verification, "_exec", side_effect=local_exec),
                patch("hopt.deps._exec", side_effect=lambda name, command: subprocess.run(
                    ["sh", "-c", command], cwd=Path(out) / "tests" / self.base.name, capture_output=True, text=True)))


class StagingTests(PackageFixture):
    def staged_clone(self):
        clone = self.tmp / "clone"
        subprocess.run(["git", "clone", "-q", str(self.base), str(clone)], check=True)
        repro.prepare(clone)
        three_arm.shutil.copytree(self.package / "work", clone / repro.WORK, dirs_exist_ok=True)
        return clone

    def test_a_patch_that_adds_a_shipped_work_file_applies_over_the_copy(self):
        clone = self.staged_clone()
        result = verification.apply_over_work(clone, self.package / "patch.diff")
        self.assertEqual((result["ok"], result["conflicts"]), (True, []))
        self.assertEqual((clone / repro.WORK / "regression.sh").read_text(), REGRESSION)
        self.assertNotIn("clock()", (clone / "agent.py").read_text())

    def test_a_shipped_copy_that_differs_is_reported_and_the_patch_wins(self):
        self.package = self.make_package(self.tmp / "other", "#!/bin/sh\nexit 0\n")
        clone = self.staged_clone()
        result = verification.apply_over_work(clone, self.package / "patch.diff")
        self.assertEqual(result["conflicts"], [f"{repro.WORK}/regression.sh"])
        self.assertEqual((clone / repro.WORK / "regression.sh").read_text(), REGRESSION)

    def test_a_patch_that_does_not_apply_still_fails_and_restores_the_copies(self):
        clone = self.staged_clone()
        (clone / "agent.py").write_text("something else\n")
        result = verification.apply_over_work(clone, self.package / "patch.diff")
        self.assertFalse(result["ok"])
        self.assertEqual((clone / repro.WORK / "regression.sh").read_text(), REGRESSION)

    def test_the_host_rerun_reproduces_such_a_package(self):
        with patch("hopt.containers.start", return_value="c"), patch("hopt.containers.stop"), \
                patch.object(verification, "_exec", side_effect=local_exec):
            result = verification.rerun_package(self.package, self.base, self.tmp / "rerun", "Python", "t")
        self.assertTrue(result["ok"], result["detail"])

    def test_the_rerun_output_directory_is_an_absolute_path_below_work(self):
        # Pilot A packages check `case "$2" in /work/*)` and refused the relative path the host used to pass.
        commands = []
        def container_exec(name, command, clone):
            commands.append(command)
            return local_exec(name, command, clone)
        with patch("hopt.containers.start", return_value="c"), patch("hopt.containers.stop"), \
                patch.object(verification, "_exec", side_effect=container_exec):
            result = verification.rerun_package(self.package, self.base, self.tmp / "rerun", "Python", "t")
        self.assertEqual([c.split()[3] for c in commands],
                         [f"/work/{repro.WORK}/rerun/base", f"/work/{repro.WORK}/rerun/variant"])
        self.assertTrue(result["ok"], result["detail"])

    def test_the_assessment_runs_such_a_package_and_its_regression_tests(self):
        with patch("hopt.containers.start", return_value="c"), patch("hopt.containers.stop"), \
                patch.object(verification, "_exec", side_effect=local_exec), \
                patch("hopt.deps._exec", side_effect=lambda name, command: local_exec(name, command, Path.cwd())) as run, \
                patch("hopt.pairs.check", return_value={"measurement": {"saving_pct": 80.0}}):
            run.side_effect = lambda name, command: subprocess.run(
                ["sh", "-c", command], cwd=self.tmp / "assessment" / "tests" / "base", capture_output=True, text=True)
            checks = three_arm.assess_package(self.package, self.base, self.tmp / "assessment", None, "k", "Python")
        self.assertTrue(checks["patch"]["ok"], checks["patch"])
        self.assertTrue(checks["rerun"]["ok"], checks["rerun"]["detail"])
        self.assertEqual(checks["tests"]["returncode"], 0, checks["tests"])
        self.assertEqual(checks["live"]["measurement"]["saving_pct"], 80.0)

    def test_identical_evaluation_inputs_are_replayed_once(self):
        twin = self.tmp / "twin"
        three_arm.shutil.copytree(self.package, twin)
        self.assertEqual(three_arm.evaluation_key(self.package), three_arm.evaluation_key(twin))
        cache = {}
        with patch("hopt.containers.start", return_value="c"), patch("hopt.containers.stop"), \
                patch.object(verification, "_exec", side_effect=local_exec), \
                patch("hopt.deps._exec") as run, \
                patch("hopt.pairs.check", return_value={"measurement": {"saving_pct": 80.0}}) as replay:
            run.side_effect = lambda name, command: subprocess.run(["sh", "-c", "exit 0"], capture_output=True, text=True)
            first = three_arm.assess_package(self.package, self.base, self.tmp / "a1", None, "k", "Python", cache=cache)
            second = three_arm.assess_package(twin, self.base, self.tmp / "a2", None, "k", "Python", cache=cache)
        self.assertEqual(replay.call_count, 1)
        self.assertEqual(second["live"], first["live"])
        self.assertEqual(second["reused_from"], str(self.tmp / "a1"))

    def test_helper_changes_and_missing_docs_cannot_inherit_passing_checks(self):
        (self.package / "work" / "regression.sh").write_text("sh .hopt-repro/check.sh\n")
        (self.package / "work" / "check.sh").write_text("exit 0\n")
        # The legacy fixture's patch replaces regression.sh; use the same helper call in the patch too.
        patch_file = self.package / "patch.diff"
        patch_file.write_text(patch_file.read_text().replace("+grep -q request agent.py", "+sh .hopt-repro/check.sh"))
        cache = {}
        out = self.tmp / "first"
        a, b, c, d = self.local_checks(out)
        with a, b, c, d, patch("hopt.pairs.check", return_value={"measurement": {"saving_pct": 80}}):
            first = three_arm.assess_package(self.package, self.base, out, None, "k", "Python", cache)
        self.assertEqual(first["tests"]["returncode"], 0)
        (self.package / "work" / "check.sh").write_text("exit 1\n")
        out = self.tmp / "changed"
        a, b, c, d = self.local_checks(out)
        with a, b, c, d, patch("hopt.pairs.check") as replay:
            changed = three_arm.assess_package(self.package, self.base, out, None, "k", "Python", cache)
        self.assertEqual(changed["tests"]["returncode"], 1)
        replay.assert_not_called()
        (self.package / "work" / "PR.md").unlink()
        missing = three_arm.assess_package(self.package, self.base, self.tmp / "missing", None, "k", "Python", cache)
        self.assertFalse(missing["required_files"]["work/PR.md"])

    def test_restart_reuses_durable_checks_and_refuses_a_different_package(self):
        out = self.tmp / "restart"
        a, b, c, d = self.local_checks(out)
        with a, b, c, d, patch("hopt.pairs.check", return_value={"measurement": {"saving_pct": 80}}) as replay:
            first = three_arm.assess_package(self.package, self.base, out, None, "k", "Python", {})
            second = three_arm.assess_package(self.package, self.base, out, None, "k", "Python", {})
        self.assertEqual(replay.call_count, 1)
        self.assertEqual(first, second)
        (self.package / "work" / "README.md").write_text("changed")
        with self.assertRaisesRegex(ValueError, "identity differs"):
            three_arm.assess_package(self.package, self.base, out, None, "k", "Python", {})

    def test_interrupted_paid_replay_is_not_silently_repeated(self):
        out = self.tmp / "interrupted"
        a, b, c, d = self.local_checks(out)
        with a, b, c, d, patch("hopt.pairs.check", side_effect=KeyboardInterrupt) as replay:
            with self.assertRaises(KeyboardInterrupt):
                three_arm.assess_package(self.package, self.base, out, None, "k", "Python")
            with self.assertRaisesRegex(ValueError, "reconcile"):
                three_arm.assess_package(self.package, self.base, out, None, "k", "Python")
        self.assertEqual(replay.call_count, 1)

    def test_permission_only_change_cannot_reuse_passing_checks(self):
        self.package = self.make_package(self.tmp / "executable", "./.hopt-repro/helper.sh\n", force_add=False)
        helper = self.package / "work" / "helper.sh"
        helper.write_text("#!/bin/sh\nexit 0\n")
        helper.chmod(0o755)
        before = three_arm.hashes(self.package)
        cache = {}
        out = self.tmp / "exec-first"
        a, b, c, d = self.local_checks(out)
        with a, b, c, d, patch("hopt.pairs.check", return_value={"measurement": {"saving_pct": 80}}):
            first = three_arm.assess_package(self.package, self.base, out, None, "k", "Python", cache)
        self.assertEqual(first["tests"]["returncode"], 0)
        helper.chmod(0o644)
        out = self.tmp / "exec-changed"
        a, b, c, d = self.local_checks(out)
        with a, b, c, d, patch("hopt.pairs.check") as replay:
            changed = three_arm.assess_package(self.package, self.base, out, None, "k", "Python", cache)
        self.assertEqual(changed["tests"]["returncode"], 126)
        self.assertNotEqual(three_arm.hashes(self.package), before)
        replay.assert_not_called()

    def test_handled_replay_failure_is_reused_across_findings_and_assessment_restart(self):
        root = self.tmp / "study"
        for arm in ("A", "B", "C"):
            folder = root / arm / "production"
            three_arm.save(root / arm / "stage.json", {})
            items = []
            if arm == "A":
                for i in range(2):
                    three_arm.shutil.copytree(self.package, folder / "submission" / str(i))
                    items.append({"source_id": str(i), "title": "t", "mechanism": "m", "package": str(i),
                                  "scope": "default", "limitations": "", "claimed_saving_pct": None})
            three_arm.freeze_output(folder, {"items": items})
        out = root / "assessment-private" / "checks" / "F001"
        a, b, c, d = self.local_checks(out)
        cfg = {"root": str(root), "repo": str(self.base), "language": "Python"}
        with a, b, c, d, patch("hopt.pairs.check", side_effect=RuntimeError("provider replay failed")) as replay, \
                patch("hopt.agents.ask") as ask:
            study.assess(cfg, "fake-key")
            study.assess(cfg, "fake-key")
        self.assertEqual(replay.call_count, 1)
        ask.assert_not_called()
        for fid in ("F001", "F002"):
            checks = three_arm.read(root / "assessment-private" / "checks" / fid / "checks.json")
            self.assertIn("provider replay failed", checks["infrastructure"])
            report = three_arm.read(root / "anonymous-outputs" / fid / "report.json")
            self.assertEqual(report["outcome"], "incomplete")

    def test_unknown_spend_still_requires_reconciliation_after_replay_failure(self):
        ledger = self.tmp / "unknown-ledger.jsonl"
        ledger.write_text(json.dumps({"unknown_cost": True}) + "\n")
        def post(*args):
            raise AssertionError("no real API")
        post.ledger = ledger
        out = self.tmp / "unknown-spend"
        a, b, c, d = self.local_checks(out)
        with a, b, c, d, patch("hopt.pairs.check", side_effect=RuntimeError("connection lost")) as replay:
            for _ in range(2):
                with self.assertRaisesRegex(three_arm.AssessmentStateError, "reconcile"):
                    three_arm.assess_package(self.package, self.base, out, post, "k", "Python", {})
        self.assertEqual(replay.call_count, 1)


class ClassificationTests(FakeCLITestCase):
    def test_only_an_item_whose_own_replay_production_refused_is_budget_unknown(self):
        """D13: the arm reaching a ceiling labels no item; a package file that records the meter's budget refusal of
        this item's replay does, when the arm's ledger confirms such a refusal and the item has no fault of its own."""
        item = {"limitations": "ProductionStop: token-proxy admission ceiling reached: 10.2"}
        refused = {"cap_bound": True, "ceilings_hit": ["api", "api-refusal"], "refusals": {"budget": 1}}
        package = self.tmp / "refused-package"
        (package / "work/validation").mkdir(parents=True)
        three_arm.save(package / "work/validation/measurement.json", {"saving_pct": 15.7, "generations": {
            "claude-haiku-4-5": {"error": "RuntimeError: HTTP 403: b'{\"type\": \"error\", \"error\": {\"type\": "
                                          "\"budget_exceeded\", \"message\": \"this session\\'s API cap of $10 is spent\"}}'"},
            "claude-haiku-5-5": {"saving_pct": 15.7}}})
        unfinished = {"workload": {"ok": False}, "patch": {"ok": True}, "required_files": {"PR.md": False}}
        outcome = lambda checks, state, where=package: three_arm.assessment_outcome(  # noqa: E731
            three_arm.production_budget_checks(item, checks, state, where), {"outcome": "incomplete"})
        self.assertEqual(outcome({"required_files": {}}, refused, None), "incomplete")  # no package: its own outcome
        self.assertEqual(outcome(unfinished, refused), "budget-unknown")
        checked = three_arm.production_budget_checks(item, unfinished, refused, package)
        self.assertEqual(checked["production_refusal"], ["work/validation/measurement.json"])
        self.assertEqual(outcome(unfinished, {"cap_bound": True, "ceilings_hit": ["sub"], "refusals": {}}), "incomplete")
        self.assertEqual(outcome(unfinished, {"cap_bound": True}), "budget-unknown")  # a stage closed before refusals
        for own in ({"patch": {"ok": False}}, {"tests": {"returncode": 1}}, {"rerun": {"ok": False}},
                    {"unmeasurable": "wire: openai-chat"}, {"replay_refused": "patched request refused"}):
            with self.subTest(own=own):
                self.assertEqual(outcome({**unfinished, **own}, refused), "incomplete")
        self.assertEqual(outcome({**unfinished, "rerun": {"ok": False, "infrastructure": True}}, refused), "budget-unknown")
        (package / "work/validation/measurement.json").write_text(json.dumps({"generations": {
            "claude-haiku-4-5": {"error": "APIError: HTTP 529", "failure": "transient"}}}))
        self.assertEqual(outcome(unfinished, refused), "incomplete")  # an outage is no budget refusal
        three_arm.save(package / "work/pairs-report.json", {"replay_status": "deferred"})
        self.assertEqual(outcome(unfinished, refused), "budget-unknown")
        honest = three_arm.production_budget_checks({"limitations": "could not reproduce"}, {"required_files": {}})
        self.assertEqual(three_arm.assessment_outcome(honest, {"outcome": "ready"}), "incomplete")

    def test_the_rubric_keeps_production_cost_out_of_readiness(self):
        self.assertIn("not part of readiness", three_arm.RUBRIC)
        self.assertIn("this assessment's own", three_arm.RUBRIC)
