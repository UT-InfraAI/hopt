"""An assessment stopped during a paid replay resumes at that item; it never becomes a permanent dead end."""
import json
from pathlib import Path
import secrets
import subprocess
from unittest.mock import patch

from hopt import measure, meter, study, three_arm, verification
from tests.helpers import init_git_repo
from tests.test_staging import PackageFixture
from tests.test_study_stage_stops import StudyCase

MODELS = ("claude-haiku-4-5", "claude-haiku-5-5")
GOOD = {"measurement": {"saving_pct": 40.0, "model": MODELS[1],
                        "generations": {m: {"model": m, "saving_pct": 40.0} for m in MODELS}}}


def forwarded(ledger, cost=None, settled=True):
    """What the meter writes for one forwarded request: a reservation, then its settlement."""
    rid = secrets.token_hex(6)
    with Path(ledger).open("a") as stream:
        stream.write(json.dumps({"type": "reservation", "request_id": rid, "reservation_usd": 0.5}) + "\n")
        if settled:
            stream.write(json.dumps({"request_id": rid, "status": 200, "cost_usd": cost, "unknown_cost": False}) + "\n")


class KilledReplayTests(PackageFixture):
    def assess(self, out, post, **paid):
        a, b, c, d = self.local_checks(out)
        with a, b, c, d, patch.object(measure, "REPLAY_MODELS", MODELS), patch("hopt.pairs.check", **paid) as check, \
                patch.object(verification, "replayable", return_value=None):
            try:
                return three_arm.assess_package(self.package, self.base, out, post, "k", "Python",
                                                sleep=lambda seconds: None), check.call_count
            except BaseException as error:  # noqa: BLE001 - SystemExit stands in for the kill
                return error, check.call_count

    def killed(self, name, in_flight):
        out, ledger = self.tmp / name / "F001", self.tmp / f"{name}.jsonl"
        post = lambda *a, **k: None  # noqa: E731
        post.ledger, post.hard_cap, post.upstream = ledger, True, "http://127.0.0.1:1"

        def die(*unused, **unused_too):
            forwarded(ledger, cost=0.05)  # answered and paid before the process died
            if in_flight:
                forwarded(ledger, settled=False)
            raise SystemExit(-15)
        error, _ = self.assess(out, post, side_effect=die)
        self.assertIsInstance(error, SystemExit)
        self.assertTrue((out / "replay-started.json").exists())
        self.assertFalse((out / "checks.json").exists())
        return out, ledger, post

    def test_a_replay_killed_between_requests_keeps_its_spend_and_is_replayed(self):
        out, ledger, post = self.killed("between", in_flight=False)
        checked, paid = self.assess(out, post, return_value=GOOD)
        self.assertEqual(paid, 1)
        self.assertEqual(checked["live"], GOOD)
        self.assertEqual(checked["partial_cost_usd"], 0.05)  # the killed attempt, once
        self.assertEqual(checked["replay_attempts"], 2)
        self.assertIn("interrupted replay", checked["replay_errors"][0])
        self.assertNotIn("infrastructure", checked)
        again, paid = self.assess(out, post, side_effect=AssertionError("a finished item is never replayed"))
        self.assertEqual((again["live"], paid), (GOOD, 0))

    def test_a_replay_killed_mid_request_waits_for_reconcile_and_then_resumes(self):
        out, ledger, post = self.killed("mid", in_flight=True)
        error, paid = self.assess(out, post, return_value=GOOD)
        self.assertIsInstance(error, three_arm.AssessmentStateError)
        self.assertIn("hopt.meter reconcile", str(error))
        self.assertEqual(paid, 0)  # spend the meter cannot price is never replayed over
        self.assertEqual(len(meter.reconcile(ledger, force=True)["added"]), 1)  # the operator settles it at its bound
        checked, paid = self.assess(out, post, return_value=GOOD)
        self.assertEqual((checked["live"], paid), (GOOD, 1))
        self.assertEqual(checked["partial_cost_usd"], 0.55)  # 0.05 settled + the 0.5 bound

    def test_a_reconciled_unknown_cost_no_longer_blocks_a_transient_checkpoint(self):
        out, ledger, post = self.killed("unknown", in_flight=False)
        checked, _ = self.assess(out, post, return_value=GOOD)  # leaves final checks; rewrite them as the stuck state
        three_arm.save(out / "checks.json", {**{k: v for k, v in checked.items() if k != "live"},
                                             "infrastructure": "transient: HTTP 529", "infrastructure_transient": True,
                                             "unknown_cost": "a reservation was never settled"})
        forwarded(ledger, settled=False)
        error, paid = self.assess(out, post, return_value=GOOD)
        self.assertIsInstance(error, three_arm.AssessmentStateError)
        self.assertEqual(paid, 0)
        meter.reconcile(ledger, force=True)
        checked, paid = self.assess(out, post, return_value=GOOD)
        self.assertEqual((checked["live"], paid), (GOOD, 1))
        self.assertEqual(checked["reconciled_unknown_cost"], "a reservation was never settled")
        self.assertNotIn("unknown_cost", checked)

    def test_a_reconciled_unknown_cost_unblocks_final_checks_too(self):
        out, ledger, post = self.killed("final", in_flight=False)
        checked, _ = self.assess(out, post, return_value=GOOD)
        three_arm.save(out / "checks.json", {**checked, "unknown_cost": "a truncated response"})
        forwarded(ledger, settled=False)
        error, _ = self.assess(out, post, side_effect=AssertionError("never replayed"))
        self.assertIsInstance(error, three_arm.AssessmentStateError)
        meter.reconcile(ledger, force=True)
        again, paid = self.assess(out, post, side_effect=AssertionError("a measured item is not replayed"))
        self.assertEqual((again["live"], paid, again["reconciled_unknown_cost"]), (GOOD, 0, "a truncated response"))


class ClassifierOrderTests(PackageFixture):
    def test_an_outage_on_one_generation_outranks_anothers_refusal_of_the_patched_request(self):
        error = RuntimeError("no model generation could be measured")
        error.replay_accounting = {"generations": {
            MODELS[0]: {"model": MODELS[0], "error": "APIError: HTTP 400: b'too many cache_control blocks'",
                        "failure": "refused", "status": 400, "arm": "fixed", "origin": "settled"},
            MODELS[1]: {"model": MODELS[1], "error": "APIError: HTTP 529: b'overloaded'", "failure": "transient",
                        "status": 529, "arm": "bug", "origin": "settled"}}}
        kind, reasons = verification.replay_failure(error)
        self.assertEqual(kind, "replay-transient", reasons)
        error.replay_accounting["generations"][MODELS[1]].update(failure="refused", status=400, arm="fixed",
                                                                 error="APIError: HTTP 400: b'too many'")
        self.assertEqual(verification.replay_failure(error)[0], "replay")  # refused by every generation: the patch


class ItemErrorTests(StudyCase):
    def test_an_item_that_ended_by_an_error_is_final_and_never_assessed_afresh(self):
        self.frozen_evidence_fixture()
        init_git_repo(Path(self.cfg["repo"]))  # the pinned target: the saved checks are bound to its commit
        with patch("hopt.three_arm.assess_package", side_effect=ValueError("regression.sh timed out")), \
                patch("hopt.three_arm.docker_up", return_value=True), \
                patch("hopt.agents.ask", side_effect=AssertionError("no judge")):
            study.assess(self.cfg, "unused")
        saved = study.read(self.root / "assessment-private/checks/F001/checks.json")
        self.assertIn("regression.sh timed out", saved["infrastructure"])
        package = next((self.root / "anonymous-outputs/F001").glob("package"), None)
        self.assertIsNotNone(package)
        with patch("hopt.pairs.check", side_effect=AssertionError("published evidence is never replayed over")), \
                patch("hopt.verification.rerun_package", side_effect=AssertionError("nor rebuilt")):
            family = study.read(self.root / "assessment-private/identity.json")["F001"]["family"]
            item = study.read(self.root / family / "production/submission.json")["items"][0]
            source = three_arm.contained(self.root / family / "production/submission", item["package"])
            again = three_arm.assess_package(source, self.cfg["repo"], self.root / "assessment-private/checks/F001",
                                             None, saved["identity"]["paid"] and "key", self.cfg["language"],
                                             retry_deferred=False)
        self.assertEqual(again["infrastructure"], saved["infrastructure"])


def partial(out, ledger, lost=MODELS[0], kept=MODELS[1]):
    """One replay attempt that measured `kept` ($0.10) and lost `lost` to an outage ($0.20): its ledger rows and the
    pairs report pairs.check leaves."""
    forwarded(ledger, cost=0.1)
    forwarded(ledger, cost=0.2)
    report = {"replay_status": "measured", "measurement": {"saving_pct": 40.0, "model": kept, "generations": {
        kept: {"model": kept, "saving_pct": 40.0, "cost_usd": 0.1},
        lost: {"model": lost, "error": "APIError: HTTP 529: overloaded", "failure": "transient", "status": 529,
               "cost_usd": 0.2}}}}
    three_arm.save(out / "replay/pairs-report.json", report)
    return report


class RetrySpendTests(PackageFixture):
    """D17: a retry measures only the lost generation, keeps the measured one, and what failed attempts cost is
    exempted from the arm's cap once (meter exempt log); the ledger keeps every dollar."""
    assess = KilledReplayTests.assess

    def metered(self, name):
        out, ledger = self.tmp / name / "F001", self.tmp / name / "api-ledger.jsonl"
        ledger.parent.mkdir(parents=True)
        log = self.tmp / name / "retry-exemptions.jsonl"
        post = lambda *a, **k: None  # noqa: E731
        post.ledger, post.hard_cap, post.upstream = ledger, True, "http://127.0.0.1:1"
        post.exempt = meter.Meter("k", 5, ledger, exempt_log=log).exempt
        return out, ledger, post, log

    def test_only_the_lost_generation_is_replayed_and_only_its_cost_is_exempt(self):
        out, ledger, post, log = self.metered("lost")
        calls = []

        def check(folder, key, post_, kept=None):
            calls.append(sorted(kept or {}))
            if not kept:
                return partial(out, ledger)
            forwarded(ledger, cost=0.25)
            return {"measurement": {"saving_pct": 40.0, "generations": {
                **{m: {**g, "kept": True} for m, g in kept.items()}, MODELS[0]: {"model": MODELS[0], "saving_pct": 30.0}}}}
        checked, paid = self.assess(out, post, side_effect=check)
        self.assertEqual((paid, calls), (2, [[], [MODELS[1]]]))
        kept = checked["kept_generations"]
        archived = out / kept["report"]
        self.assertEqual(study.read(archived)["measurement"]["generations"][MODELS[1]]["saving_pct"], 40.0)
        self.assertEqual(kept["models"], [MODELS[1]])
        self.assertTrue(checked["live"]["measurement"]["generations"][MODELS[1]]["kept"])
        self.assertNotIn("infrastructure", checked)
        self.assertEqual(checked["retry_exempt_usd"], 0.2)  # the lost generation's cost; the kept $0.10 counts
        self.assertEqual(checked["partial_cost_usd"], 0.3)  # the failed attempt's whole spend, as before
        self.assertEqual(meter.exempted(log), 0.2)
        self.assertEqual(meter.spent(ledger), 0.55)  # every dollar stays in the ledger

    def test_a_kept_generation_whose_archived_bytes_changed_is_measured_again(self):
        out, ledger, post, _ = self.metered("changed")
        calls = []

        def check(folder, key, post_, kept=None):
            calls.append(sorted(kept or {}))
            if len(calls) == 1:
                return partial(out, ledger)
            return GOOD
        original = three_arm._kept_generations

        def tampered(o, checked):
            if checked.get("kept_generations"):
                (o / checked["kept_generations"]["report"]).write_text("{}")
            return original(o, checked)
        with patch.object(three_arm, "_kept_generations", side_effect=tampered):
            checked, paid = self.assess(out, post, side_effect=check)
        self.assertEqual(calls, [[], []])
        self.assertEqual(checked["live"], GOOD)

    def test_a_whole_failed_attempt_is_exempt_and_the_kept_generation_survives_the_next_run(self):
        out, ledger, post, log = self.metered("runs")
        calls = []

        def outage(folder, key, post_, kept=None):
            calls.append(sorted(kept or {}))
            if not calls[1:]:
                return partial(out, ledger)
            forwarded(ledger, cost=0.05)
            raise RuntimeError("HTTP 529: overloaded")
        with patch.object(verification, "replay_failure", return_value=("replay-transient", [])):
            error, paid = self.assess(out, post, side_effect=outage)
        self.assertIsInstance(error, three_arm.InfrastructureDown)
        self.assertEqual(calls, [[], [MODELS[1]], [MODELS[1]]])
        saved = study.read(out / "checks.json")
        self.assertEqual(saved["kept_generations"]["models"], [MODELS[1]])
        self.assertEqual(meter.exempted(log), 0.3)  # 0.2 lost + two whole failed attempts of 0.05
        self.assertEqual(saved["retry_exempt_usd"], 0.3)

        def recovered(folder, key, post_, kept=None):
            calls.append(sorted(kept or {}))
            return {"measurement": {"saving_pct": 40.0, "generations": {
                **{m: {**g, "kept": True} for m, g in kept.items()}, MODELS[0]: {"model": MODELS[0], "saving_pct": 1.0}}}}
        checked, paid = self.assess(out, post, side_effect=recovered)
        self.assertEqual((paid, calls[-1]), (1, [MODELS[1]]))
        self.assertTrue(checked["live"]["measurement"]["generations"][MODELS[1]]["kept"])
        self.assertEqual(meter.exempted(log), 0.3)  # the success is not exempt

    def test_a_killed_attempt_is_exempted_once_however_often_its_recovery_is_repeated(self):
        out, ledger, post, log = self.metered("killed")

        def die(*unused, **unused_too):
            forwarded(ledger, cost=0.05)
            raise SystemExit(-15)
        error, _ = self.assess(out, post, side_effect=die)
        self.assertIsInstance(error, SystemExit)
        marker = study.read(out / "replay-started.json")
        error, _ = self.assess(out, post, side_effect=SystemExit(-15))  # killed again before any new request
        self.assertIsInstance(error, SystemExit)
        self.assertEqual(meter.exempted(log), 0.05)
        self.assertEqual(list(meter.exemptions(log)), [f"F001:{marker['accounting']['offset']}"])
        checked, paid = self.assess(out, post, return_value=GOOD)
        self.assertEqual((checked["live"], paid), (GOOD, 1))
        self.assertEqual(meter.exempted(log), 0.05)
        self.assertEqual(checked["partial_cost_usd"], 0.05)  # I-44: no double counting

    def test_a_durable_partial_outcome_left_by_a_kill_keeps_its_measured_generation(self):
        out, ledger, post, log = self.metered("durable")

        def die(*unused, **unused_too):
            partial(out, ledger)
            raise SystemExit(-15)
        self.assertIsInstance(self.assess(out, post, side_effect=die)[0], SystemExit)
        seen = []

        def check(folder, key, post_, kept=None):
            seen.append(sorted(kept or {}))
            return GOOD
        with patch("hopt.pairs.saved_outcome", side_effect=lambda *a, **k: (
                study.read(out / "replay/pairs-report.json"), {"state": "match"})):
            checked, paid = self.assess(out, post, side_effect=check)
        self.assertEqual((paid, seen), (1, [[MODELS[1]]]))
        self.assertEqual(meter.exempted(log), 0.2)
        self.assertEqual(checked["live"], GOOD)


class HostRetryTests(PackageFixture):
    """D17d: a rebuild or regression run that failed on a host error is retried once before the checks are final; the
    package's own failure is not."""

    def assess(self, out, **patches):
        a, b, c, d = self.local_checks(out)
        with a, b, c, d, patch.object(measure, "REPLAY_MODELS", MODELS), \
                patch("hopt.pairs.check", return_value=GOOD) as check, \
                patch.object(verification, "replayable", return_value=None), \
                patch("hopt.three_arm.docker_up", return_value=True):
            stack = [patch(target, **kw) for target, kw in patches.items()]
            for p in stack:
                p.start()
            try:
                return three_arm.assess_package(self.package, self.base, out, None, None, "Python",
                                                sleep=lambda seconds: None), check
            finally:
                for p in stack:
                    p.stop()

    def test_a_rebuild_that_timed_out_under_load_runs_once_more(self):
        timed_out = {"ok": False, "infrastructure": True, "detail": "run.sh timed out on the bug arm"}
        failed = {"ok": False, "infrastructure": False, "detail": "bug-1: differs"}
        checked, _ = self.assess(self.tmp / "load" / "F001",
                                 **{"hopt.verification.rerun_package": {"side_effect": [timed_out, failed]}})
        self.assertEqual(checked["rerun"], failed)
        self.assertEqual(checked["host_retries"], [{"step": "rebuild", "error": "run.sh timed out on the bug arm"}])
        checked, _ = self.assess(self.tmp / "own" / "F001",
                                 **{"hopt.verification.rerun_package": {"side_effect": [failed, AssertionError("no")]}})
        self.assertNotIn("host_retries", checked)  # captures that do not reproduce are the package's own failure
        checked, _ = self.assess(self.tmp / "twice" / "F001",
                                 **{"hopt.verification.rerun_package": {"side_effect": [timed_out, timed_out]}})
        self.assertTrue(checked["rerun"]["infrastructure"])  # final as not judged after one retry
        self.assertEqual(len(checked["host_retries"]), 1)

    def test_a_regression_run_that_timed_out_is_retried_and_twice_is_final_not_judged(self):
        out = self.tmp / "regression" / "F001"
        real, runs = subprocess.run, []

        def flaky(name, command):
            runs.append(command)
            if len(runs) == 1:
                raise subprocess.TimeoutExpired(command, 1)
            return real(["sh", "-c", command], cwd=out / "tests" / self.base.name, capture_output=True, text=True)
        checked, check = self.assess(out, **{"hopt.deps._exec": {"side_effect": flaky}})
        self.assertEqual((checked["tests"]["returncode"], len(runs), check.call_count), (0, 2, 1))
        self.assertEqual(checked["host_retries"][0]["step"], "regression")
        self.assertEqual(checked["live"], GOOD)
        out = self.tmp / "twice" / "F001"
        checked, check = self.assess(out, **{"hopt.deps._exec": {
            "side_effect": subprocess.TimeoutExpired("regression.sh", 1)}})
        self.assertIn("host regression failed on a host error twice", checked["infrastructure"])
        self.assertEqual(check.call_count, 0)
        self.assertEqual(three_arm.assessment_outcome(checked, {"outcome": "refuted"}), "incomplete")
        again, check = self.assess(out, **{"hopt.verification.rerun_package": {"side_effect": AssertionError("final")}})
        self.assertEqual((again["infrastructure"], check.call_count), (checked["infrastructure"], 0))

    def test_failing_tests_are_the_packages_own_result_and_not_retried(self):
        out, runs = self.tmp / "fails" / "F001", []

        def failing(name, command):
            runs.append(command)
            return subprocess.CompletedProcess(command, 1, "", "AssertionError")
        checked, _ = self.assess(out, **{"hopt.deps._exec": {"side_effect": failing}})
        self.assertEqual((checked["tests"]["returncode"], len(runs)), (1, 1))
        self.assertNotIn("host_retries", checked)

    def test_a_host_that_cannot_work_stops_at_once_instead_of_retrying(self):
        with patch("hopt.three_arm.infrastructure_down", return_value="the docker daemon does not answer"):
            with self.assertRaises(three_arm.InfrastructureDown):
                self.assess(self.tmp / "down" / "F001", **{"hopt.verification.rerun_package": {
                    "side_effect": [{"ok": False, "infrastructure": True, "detail": "container did not start"},
                                    AssertionError("not retried")]}})


class RecordingMeter:
    made = []

    def __init__(self, key, cap, log, **options):
        self.token, self.cap, self.options = "offline-token", cap, options
        RecordingMeter.made.append((Path(log).parent.name, cap, options))

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def measured_post(self):
        return None


class AssessmentBudgetTests(StudyCase):
    def test_each_arm_gets_the_per_package_budget_with_the_floor_and_a_hard_bound(self):
        """D13: max(assessment_api_usd, assessment_api_usd_per_item x packages); D17: bound = RETRY_BOUND x cap."""
        self.frozen_evidence_fixture()  # arm A submits one package, B and C none
        for per_item, cap_a in ((None, 5.0), (6.0, 6.0)):
            with self.subTest(per_item=per_item):
                cfg = {**self.cfg, **({} if per_item is None else {"assessment_api_usd_per_item": per_item})}
                RecordingMeter.made = []
                with patch.object(study.meter, "Meter", RecordingMeter), \
                        patch("hopt.three_arm.assess_package", return_value={"required_files": {}}), \
                        patch("hopt.agents.ask", side_effect=AssertionError("no judge")):
                    study.assess(cfg, "unused")
                budgets = {arm: study.read(self.root / "assessment-private" / arm / "budget.json") for arm in "ABC"}
                self.assertEqual([budgets[a]["packages"] for a in "ABC"], [1, 0, 0])
                self.assertEqual([budgets[a]["cap_usd"] for a in "ABC"], [cap_a, 5.0, 5.0])
                self.assertEqual(budgets["A"]["bound_usd"], study.RETRY_BOUND * cap_a)
                made = {arm: (cap, options) for arm, cap, options in RecordingMeter.made}
                self.assertEqual(made["A"][0], cap_a)
                self.assertEqual(made["A"][1]["bound_usd"], budgets["A"]["bound_usd"])
                self.assertEqual(made["A"][1]["exempt_log"], budgets["A"]["exempt_log"])
                self.assertTrue(budgets["A"]["exempt_log"].endswith("assessment-private/A/retry-exemptions.jsonl"))


class NotJudgedTests(StudyCase):
    """D17c: an item the assessment stopped on in N runs (its own count) may be recorded as not judged by the
    operator, logged, final as an infrastructure check, without revealing its arm."""

    def setUp(self):
        super().setUp()
        self.frozen_evidence_fixture()
        init_git_repo(Path(self.cfg["repo"]))
        self.out = self.root / "assessment-private/checks/F001"

    def run_assess(self, side_effect, **kwargs):
        with patch.object(study.meter, "Meter", RecordingMeter), \
                patch("hopt.three_arm.assess_package", side_effect=side_effect) as assessed, \
                patch("hopt.three_arm.docker_up", return_value=True), \
                patch("hopt.agents.ask", side_effect=AssertionError("no judge")):
            study.assess(self.cfg, "unused", **kwargs)
        return assessed

    def stop(self):
        with self.assertRaises(three_arm.InfrastructureDown):
            self.run_assess(three_arm.InfrastructureDown("replay of F001 failed for transient reasons 3 times"))

    def test_a_stop_that_was_the_hosts_is_not_counted_against_the_item(self):
        """Review finding: two runs stopped by a dead Docker daemon made whichever item was current eligible."""
        for _ in range(2):
            with self.assertRaises(three_arm.InfrastructureDown):
                self.run_assess(three_arm._host_down("host rerun hit infrastructure (the docker daemon does not answer)"))
        self.assertEqual(three_arm.stop_runs(self.out), [])
        self.assertEqual(len(meter.rows(self.out / three_arm.STOPS)), 2)  # written down all the same
        with self.assertRaisesRegex(ValueError, "stopped on it in 0 run"):
            self.run_assess(AssertionError("refused before any work"), not_judged=("F001", "docker was down"))

    def test_the_completion_turns_measure_tool_records_a_replay_the_meter_refused_outright(self):
        """Review finding: no measurement.json was left, so such an item could never be budget-unknown."""
        text = three_arm.validate_tool("http://127.0.0.1:1")
        compile(text, "validate.py", "exec")
        folder = self.tmp / "captures"
        folder.mkdir()
        (self.tmp / "key").write_text("k")

        class BudgetDeferred(RuntimeError):
            pass

        def refused(*args, **kwargs):
            raise BudgetDeferred("stage meter refused: budget_exceeded")
        fake = type("M", (), {"measure_pair": staticmethod(refused), "post_json": None})
        with patch.dict("sys.modules", {"hopt.measure": fake}), patch("hopt.measure", fake, create=True), \
                patch("sys.argv", ["validate.py", str(folder), str(self.tmp / "key")]), self.assertRaises(BudgetDeferred):
            exec(compile(text, "validate.py", "exec"), {})
        package = self.tmp / "package"
        (package / "work").mkdir(parents=True)
        (package / "work" / "measurement.json").write_text((folder / "measurement.json").read_text())
        self.assertEqual(three_arm.production_refusals(package), ["work/measurement.json"])

    def test_the_option_needs_n_stops_counted_by_the_assessment_then_finalizes_the_item(self):
        with self.assertRaisesRegex(ValueError, "stopped on it in 0 run"):
            self.run_assess(AssertionError("refused before any work"), not_judged=("F001", "outage"))
        self.stop()
        self.assertEqual(len(three_arm.stop_runs(self.out)), 1)
        with self.assertRaisesRegex(ValueError, r"1 run\(s\); 2 are required"):
            self.run_assess(AssertionError("refused before any work"), not_judged=("F001", "outage"))
        with self.assertRaisesRegex(ValueError, "no such assessment item"):
            self.run_assess(AssertionError("refused"), not_judged=("F009", "outage"))
        self.stop()
        assessed = self.run_assess(AssertionError("a given-up item is not assessed"),
                                   not_judged=("F001", "provider outage since Monday"))
        assessed.assert_not_called()
        checks = study.read(self.out / "checks.json")
        self.assertEqual(checks["operator_not_judged"]["runs"], 2)
        self.assertIn("not judged", checks["infrastructure"])
        self.assertEqual(study.read(self.root / "assessment-private/identity.json")["F001"]["outcome"], "incomplete")
        log = meter.rows(self.root / "assessment-private/not-judged.jsonl")
        self.assertEqual(len(log), 1)
        self.assertEqual({k: log[0][k] for k in ("fid", "reason", "runs", "after")},
                         {"fid": "F001", "reason": "provider outage since Monday", "runs": 2, "after": 2})
        self.assertTrue(log[0]["who"])
        self.assertNotIn("family", log[0])
        public = (self.root / "anonymous-outputs/F001/report.json").read_text()
        self.assertNotIn("provider outage since Monday", public)
        self.assertNotIn("PRIVATE ARM A", public)
        self.assertEqual(three_arm.assessment_outcome({**checks, "live": {"measurement": {"saving_pct": 9}}},
                                                      {"outcome": "ready"}), "incomplete")
        with self.assertRaisesRegex(ValueError, "already has final checks"):  # a second decision is refused...
            meter.Path(self.root / "assessment-private/not-judged.jsonl").unlink()
            self.run_assess(AssertionError("refused"), not_judged=("F001", "again"))
        family = study.read(self.root / "assessment-private/identity.json")["F001"]["family"]
        item = study.read(self.root / family / "production/submission.json")["items"][0]
        source = three_arm.contained(self.root / family / "production/submission", item["package"])
        with patch("hopt.pairs.check", side_effect=AssertionError("never replayed")):
            again = three_arm.assess_package(source, self.cfg["repo"], self.out, None, "offline-token",
                                             self.cfg["language"], cache={})
        self.assertEqual(again, checks)  # ...and a later plain run keeps the final checks

    def test_a_decision_logged_before_a_kill_is_applied_by_the_next_run(self):
        self.stop()
        self.stop()
        study.request_not_judged(self.cfg, [None] * 3, "F001", "outage", who="operator")
        assessed = self.run_assess(AssertionError("a given-up item is not assessed"))
        assessed.assert_not_called()
        self.assertEqual(study.read(self.out / "checks.json")["operator_not_judged"]["runs"], 2)

    def test_the_command_line_needs_a_reason_and_the_assess_stage(self):
        for argv in (["assess", "c.json", "--not-judged", "F001"],
                     ["C", "c.json", "--not-judged", "F001", "--reason", "x"]):
            with self.subTest(argv=argv), self.assertRaises(SystemExit), \
                    patch("sys.stderr"):
                study.main(argv)
