"""The assessment replay classifies what it could not measure: no verdict on the package, and no paid call."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from hopt import three_arm, web

MESSAGES = {"model": "claude-haiku-4-5", "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]}
CONVERSE = {"modelId": "anthropic.claude", "inferenceConfig": {}, "messages": [{"role": "user", "content": [{"text": "hi"}]}]}


class AssessmentReplayTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name)
        (self.out / "replay").mkdir()

    def captures(self, body):
        for name in ("bug-1.json", "fixed-1.json"):
            (self.out / "replay" / name).write_text(json.dumps(body))

    def checks(self, checked=None, **patched):
        self.waits = []
        with patch("hopt.pairs.check", **patched) as paid:
            return three_arm._replay_checks(self.out, checked or {"identity": {}}, None, "key", self.waits.append), paid

    def test_captures_the_replay_cannot_send_are_unmeasurable_before_any_paid_call(self):
        self.captures(CONVERSE)
        checked, paid = self.checks(side_effect=AssertionError("paid replay of an unreplayable capture"))
        paid.assert_not_called()
        self.assertIn("Bedrock Converse", checked["unmeasurable"])
        self.assertNotIn("infrastructure", checked)
        self.assertFalse((self.out / "replay-started.json").exists())
        self.assertEqual(three_arm.assessment_outcome(checked, {"outcome": "refuted"}), "incomplete")

    def test_a_request_the_api_refuses_is_unmeasurable_and_an_overload_is_infrastructure(self):
        self.captures(MESSAGES)
        checked, _ = self.checks(side_effect=RuntimeError("HTTP 400: b'invalid_request_error'"))
        self.assertIn("HTTP 400", checked["unmeasurable"])
        with self.assertRaises(three_arm.InfrastructureDown):
            self.checks(side_effect=RuntimeError("HTTP 529: b'overloaded_error'"))
        saved = three_arm.read(self.out / "checks.json")  # a retryable checkpoint, never a final verdict
        self.assertIn("HTTP 529", saved["infrastructure"])
        self.assertTrue(saved["infrastructure_transient"])
        self.assertNotIn("unmeasurable", saved)

    def test_a_transient_failure_is_retried_in_the_run_a_bounded_number_of_times_and_never_cached(self):
        self.captures(MESSAGES)
        overload = RuntimeError("HTTP 529: b'overloaded_error'")
        checked, paid = self.checks(side_effect=[overload, overload, {"measurement": {"saving_pct": 30}}])
        self.assertEqual((paid.call_count, self.waits, checked["replay_attempts"]), (3, list(three_arm.REPLAY_WAITS), 3))
        self.assertEqual(checked["live"]["measurement"]["saving_pct"], 30)
        self.assertNotIn("infrastructure", checked)
        self.assertEqual(len(checked["replay_errors"]), 2)  # every paid retry stays visible
        # Spent retries never finalize the item: assess stops unfinished, and the next run resumes with a new budget.
        with self.assertRaises(three_arm.InfrastructureDown):
            self.checks(side_effect=overload)
        saved = three_arm.read(self.out / "checks.json")
        self.assertEqual(saved["replay_attempts"], 3)
        self.assertTrue(three_arm.transient(saved) and not three_arm._cacheable(saved))
        self.assertFalse((self.out / "replay-started.json").exists())
        checked, paid = self.checks(saved, side_effect=[overload, {"measurement": {"saving_pct": 30}}])
        self.assertEqual((paid.call_count, checked["replay_attempts"]), (2, 5))
        self.assertNotIn("infrastructure_transient", checked)
        # A deterministic replay failure and a refused request are never retried.
        with patch("hopt.verification.replay_failure", return_value=("replay", ["x"])):
            checked, paid = self.checks(side_effect=RuntimeError("bad pairs"))
        self.assertEqual((paid.call_count, self.waits), (1, []))
        self.assertNotIn("infrastructure_transient", checked)
        # The engine's structured kinds: anything but unmeasurable or replay is transient.
        with patch("hopt.verification.replay_failure", return_value={"kind": "retryable", "reasons": []}), \
                self.assertRaises(three_arm.InfrastructureDown):
            self.checks(side_effect=RuntimeError("reset"))

    def test_a_generation_lost_to_a_transient_failure_is_replayed_again_and_never_refuted(self):
        self.captures(MESSAGES)
        half = {"measurement": {"saving_pct": -3.0, "generations": {
            "claude-haiku-4-5": {"model": "claude-haiku-4-5", "error": "APIError: HTTP 529: b'overloaded'",
                                 "failure": "transient", "status": 529, "arm": "bug"},
            "claude-haiku-5-5": {"model": "claude-haiku-5-5", "saving_pct": -3.0}}}}
        full = {"measurement": {"saving_pct": 12.0, "generations": {
            "claude-haiku-4-5": {"model": "claude-haiku-4-5", "saving_pct": 12.0},
            "claude-haiku-5-5": {"model": "claude-haiku-5-5", "saving_pct": -3.0}}}}
        (self.out / "replay" / "pairs-report.json").write_text(json.dumps(half))  # the partial durable outcome
        checked, paid = self.checks({"identity": {"models": ["claude-haiku-4-5", "claude-haiku-5-5"]}},
                                    side_effect=[half, full])
        self.assertEqual((paid.call_count, self.waits), (2, [three_arm.REPLAY_WAITS[0]]))
        self.assertEqual(checked["live"], full)
        self.assertIn("claude-haiku-4-5", checked["replay_errors"][0])
        self.assertFalse((self.out / "replay" / "pairs-report.json").exists())  # archived, so the retry measures
        self.assertEqual(len(list((self.out / "replay" / "replay-outcomes").iterdir())), 1)
        with self.assertRaises(three_arm.InfrastructureDown):
            self.checks(side_effect=lambda *a: half)
        # Whatever the saved checks, a generation that failed for anything but a permanent refusal (or was never
        # replayed) keeps the item from a refutation: not judged.
        ok = {"workload": {"ok": True}, "patch": {"ok": True}, "required_files": dict.fromkeys("abcde", True),
              "rerun": {"ok": True}, "tests": {"returncode": 0},
              "identity": {"models": ["claude-haiku-4-5", "claude-haiku-5-5"]}}
        for gens in ({"claude-haiku-4-5": {"model": "claude-haiku-4-5", "error": "RuntimeError: KeyError: 'x'"},
                      "claude-haiku-5-5": {"model": "claude-haiku-5-5", "saving_pct": -3.0}},
                     {"claude-haiku-5-5": {"model": "claude-haiku-5-5", "saving_pct": -3.0}}):
            checks = {**ok, "live": {"measurement": {"saving_pct": -3.0, "generations": gens}}}
            self.assertTrue(three_arm.unjudged_generations(checks))
            self.assertEqual(three_arm.assessment_outcome(checks, {"outcome": "refuted"}), "incomplete")
        refused = {"claude-haiku-4-5": {"model": "claude-haiku-4-5", "error": "CapabilityError: unsupported",
                                        "failure": "refused"},
                   "claude-haiku-5-5": {"model": "claude-haiku-5-5", "saving_pct": -3.0}}
        checks = {**ok, "live": {"measurement": {"saving_pct": -3.0, "generations": refused}}}
        self.assertEqual(three_arm.assessment_outcome(checks, {"outcome": "refuted"}), "refuted")

    def test_a_patched_request_the_api_refuses_is_the_packages_own_failure_never_not_judged(self):
        from hopt import measure, study_results
        self.captures(MESSAGES)
        error = RuntimeError("no model generation could be measured: ...")
        gen = lambda m: {"model": m, "error": "APIError: HTTP 400: b'too many cache_control blocks'",  # noqa: E731
                         "failure": "refused", "status": 400, "arm": "fixed", "origin": "settled"}
        error.replay_accounting = {"total": {"settled_usd": 0.01},
                                   "generations": {m: gen(m) for m in ("claude-haiku-4-5", "claude-haiku-5-5")}}
        with patch.object(measure, "REPLAY_MODELS", ("claude-haiku-4-5", "claude-haiku-5-5")):
            checked, paid = self.checks(side_effect=error)
        self.assertEqual(paid.call_count, 1)
        self.assertIn("patched request is refused", checked["replay_refused"])
        self.assertNotIn("infrastructure", checked)
        full = {**checked, "workload": {"ok": True}, "patch": {"ok": True}, "rerun": {"ok": True},
                "required_files": dict.fromkeys("abcde", True), "tests": {"returncode": 0}}
        self.assertEqual(three_arm.assessment_outcome(full, {"outcome": "incomplete"}), "incomplete")
        unit = {"final": "incomplete", "package": True, "checks": full, "provenance": None}
        self.assertEqual(study_results.not_judged(unit), [])
        self.assertTrue(study_results.merit_failure(unit))
        self.assertFalse(study_results.widens(unit))

    def test_an_operator_stop_or_a_full_disk_aborts_and_a_zero_spend_attempt_can_start_over(self):
        import errno
        self.captures(MESSAGES)
        for error in (three_arm.production.OperatorStop("credit exhausted"), OSError(errno.ENOSPC, "No space left")):
            with self.subTest(error=type(error).__name__), self.assertRaises(type(error)):
                self.checks(side_effect=error)
            self.assertFalse((self.out / "replay-started.json").exists())


class PageWeightTests(unittest.TestCase):
    def test_the_page_weighs_one_hour_writes_like_the_measurement(self):
        from hopt import measure
        row = {"input": 10, "write": 1000, "write_1h": 400, "read": 50, "output": 3}
        self.assertAlmostEqual(web._weighted(row), measure.weighted(row))
        self.assertIn("unmeasurable", web.UNCHECKED)
