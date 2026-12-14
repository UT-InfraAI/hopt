"""A finding whose captures the replay cannot measure, or whose replay failed for reasons outside the change, gets no
verdict: reason_kind unmeasurable or infrastructure, never rejected/replay or rejected/saving. Offline: fake
provider, fake rerun, no paid call."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

from hopt import loop, measure, records, verification
from tests.test_loop_verification import LoopVerifyHarness
from tests.test_replay_recovery import captures, checked, report_for, save
from tests.test_verification import FINDING, PREPARED, VerificationHarness, body, write_package


def converse(text):
    return {"modelId": "anthropic.claude-haiku-4-5", "inferenceConfig": {"maxTokens": 100}, "toolConfig": {"tools": []},
            "system": [{"text": "sys"}], "messages": [{"role": "user", "content": [{"text": text}]}]}


class ReplayableTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)

    def write(self, make):
        for arm in ("bug", "fixed"):
            for i in range(1, 3):
                save(self.folder / f"{arm}-{i}.json", make(f"{arm} {i}"))
        return self.folder

    def test_anthropic_messages_captures_are_replayable(self):
        self.assertIsNone(verification.replayable(self.write(body), "anthropic-messages"))

    def test_a_wire_the_replay_does_not_speak_is_not_replayable(self):
        folder = self.write(body)
        for wire in ("openai-chat", "openai-responses", "none"):
            self.assertTrue(verification.replayable(folder, wire).startswith(f"wire: {wire}"))

    def test_bedrock_converse_bodies_are_not_replayable(self):
        why = verification.replayable(self.write(converse), "anthropic-messages")
        self.assertTrue(why.startswith("wire: bug-1.json is a Bedrock Converse request"), why)

    def test_a_body_without_model_and_messages_or_a_block_without_type_is_not_replayable(self):
        why = verification.replayable(self.write(lambda t: {"input": t}), "anthropic-messages")
        self.assertEqual(why, "wire: bug-1.json has no top-level model and messages")
        untyped = lambda t: {"model": "claude-haiku-4-5", "messages": [{"role": "user", "content": [{"text": t}]}]}
        why = verification.replayable(self.write(untyped), "anthropic-messages")
        self.assertEqual(why, "wire: bug-1.json messages[0].content[0] has no type")

    def test_settings_every_replay_generation_refuses_are_a_regime_reason(self):
        def prefilled(text):
            b = {**body(text, thinking=False), "thinking": {"type": "adaptive"}}
            b["messages"] = [*b["messages"], {"role": "assistant", "content": [{"type": "text", "text": "{"}]}]
            return b
        with patch.object(measure, "REPLAY_MODELS", ("claude-haiku-4-5", "claude-haiku-5-5")), \
                patch.object(measure, "REPLAY_FALLBACK", "claude-sonnet-4-6"):  # also refuses a prefill
            why = verification.replayable(self.write(prefilled), "anthropic-messages")
            self.assertTrue(why.startswith("regime: claude-haiku-4-5: adaptive thinking is unsupported"), why)
            self.assertIn("claude-sonnet-4-6: assistant message prefill is unsupported", why)
            adaptive = lambda t: {**body(t, thinking=False), "thinking": {"type": "adaptive"}}
            self.assertIsNone(verification.replayable(self.write(adaptive), "anthropic-messages"))  # 5.5 can


class UnreplayablePackageTests(VerificationHarness):
    """The replay gate runs before the rebuild and before any paid call."""

    def check(self, make=body, execution=PREPARED):
        package = self.tmp / "package"
        (package / "requests").mkdir(parents=True)
        write_package(package / "requests")
        for path in sorted((package / "requests").glob("*-*.json")):
            if path.stem.split("-")[-1].isdigit():
                save(path, make(path.stem))
        (package / "work").mkdir()
        (package / "requests" / "run.sh").rename(package / "work" / "run.sh")
        (package / "patch.diff").write_text(self.change_patch())
        with patch.object(verification, "ask", side_effect=self.fake_ask), \
                patch("hopt.verification.pairs.check", side_effect=AssertionError("paid replay")):
            return verification.check_package(7, FINDING, execution, package, self.repo, "h", self.out, key="k",
                                              post=lambda *a, **k: self.fail("paid call"),
                                              rerun=verification.rerun_spec(self.out, self.repo, "Python", "h"))

    def test_converse_captures_are_unmeasurable_before_the_rebuild_and_any_spend(self):
        report = self.check(converse)
        self.assertEqual((report["status"], report["reason_kind"]), ("rejected", "unmeasurable"))
        self.assertTrue(report["reasons"][0].startswith("wire: "), report["reasons"])
        self.assertEqual(self.reruns, [])
        self.containers["start"].assert_not_called()
        self.assertNotIn(verification.REVIEW_SCHEMA, self.asked)
        saved = json.loads((self.out / "07" / "report.json").read_text())
        self.assertEqual(saved["reason_kind"], "unmeasurable")
        self.assertEqual(verification._resume(self.out / "07", "k")[1], True)  # final: nothing reruns or replays

    def test_a_declared_wire_of_none_is_not_replayed_as_anthropic_messages(self):
        report = self.check(execution={**PREPARED, "captures": {**PREPARED["captures"], "wire_format": "none"}})
        self.assertEqual(report["reason_kind"], "unmeasurable")
        self.assertTrue(report["reasons"][0].startswith("wire: none"))


class ReplayFailureTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.folder = self.root / "verify"
        self.folder.mkdir()
        self.package = captures(self.root / "package")

    def replay(self, outcome):
        with patch("hopt.verification.pairs.check", side_effect=outcome), \
                patch("hopt.verification.ask", side_effect=AssertionError("no review")):
            return verification._measure_and_review(self.folder, report_for(self.package), "tok", None, "h",
                                                    self.root, None, None)

    def generations(self, **errors):
        error = RuntimeError("no model generation could be measured: " + "; ".join(errors.values()))
        error.replay_accounting = {"total": {"settled_usd": 0.01}, "generations": {
            m: {"model": m, "error": e} for m, e in errors.items()}}
        return error

    def test_an_overloaded_or_rate_limited_api_is_retried_in_a_later_round(self):
        for message in ("HTTP 529: overloaded", "HTTP 429: rate limited", "HTTP 503: unavailable"):
            report = self.replay(RuntimeError(message))
            self.assertEqual((report["status"], report["reason_kind"]), ("prepared", "replay-transient"), message)
            self.assertEqual(report["reasons"], [f"transient: {message}"])
            self.assertEqual(verification._resume(self.folder, "tok")[1], False)  # not final: the next round retries
            (self.folder / "report.json").unlink()

    def test_a_dropped_connection_is_retried(self):
        report = self.replay(urllib.error.URLError("connection reset"))
        self.assertEqual(report["reason_kind"], "replay-transient")

    def test_a_request_the_api_refuses_is_unmeasurable(self):
        report = self.replay(RuntimeError("HTTP 400: messages.0.content.0.type: Field required"))
        self.assertEqual((report["status"], report["reason_kind"]), ("rejected", "unmeasurable"))
        self.assertTrue(report["reasons"][0].startswith("replay-invalid: HTTP 400"), report["reasons"])

    def test_not_comparable_captures_are_unmeasurable(self):
        report = self.replay(measure.NotComparable("no comparable captures to measure"))
        self.assertEqual(report["reason_kind"], "unmeasurable")

    def test_a_replay_with_no_comparable_measurement_is_unmeasurable(self):
        report = self.replay(lambda *a, **k: {"isolation": {"comparable": False}, "replay_status": "not-comparable"})
        self.assertEqual((report["status"], report["reason_kind"]), ("rejected", "unmeasurable"))

    def test_every_generation_refusing_the_capture_is_unmeasurable_and_keeps_its_cost(self):
        report = self.replay(self.generations(a="ValueError: a: adaptive thinking is unsupported",
                                              b="RuntimeError: HTTP 400: prefill"))
        self.assertEqual(report["reason_kind"], "unmeasurable")
        self.assertEqual(report["reasons"][0], "regime: a: adaptive thinking is unsupported")
        self.assertAlmostEqual(report["partial_cost_usd"], 0.01)

    def test_one_transient_generation_makes_the_whole_failure_retryable(self):
        report = self.replay(self.generations(a="RuntimeError: HTTP 400: bad", b="RuntimeError: HTTP 529: overloaded"))
        self.assertEqual((report["status"], report["reason_kind"]), ("prepared", "replay-transient"))
        self.assertEqual(report["reasons"][0], "transient: HTTP 529: overloaded")

    def test_an_unexplained_failure_stays_a_replay_failure(self):
        self.assertEqual(self.replay(RuntimeError("boom"))["reason_kind"], "replay")


class PartialGenerationTests(unittest.TestCase):
    CHECKS = {"reproduced": "yes", "applied": True, "patch": {"ok": True, "detail": ""}, "requests": 12,
              "isolation": {"comparable": True, "counts": {"bug": 12, "fixed": 12}}}

    def test_a_small_saving_with_an_unmeasured_generation_is_not_a_saving_verdict(self):
        measurement = {"saving_pct": 0.1, "generations": {
            "claude-haiku-4-5": {"model": "claude-haiku-4-5", "error": "RuntimeError: HTTP 429: rate limited"},
            "claude-haiku-5-5": {"model": "claude-haiku-5-5", "saving_pct": 0.1}}}
        status, kind, reasons = verification.decide(self.CHECKS, measurement, None)
        self.assertEqual((status, kind), ("prepared", "replay-transient"))  # _measure_and_review replays it again
        self.assertEqual(reasons[0], "partial: claude-haiku-4-5: RuntimeError: HTTP 429: rate limited")

    def test_a_small_saving_on_every_planned_generation_is_rejected(self):
        measurement = {"saving_pct": 0.1, "generations": {m: {"model": m, "saving_pct": 0.1}
                                                          for m in ("claude-haiku-4-5", "claude-haiku-5-5")}}
        self.assertEqual(verification.decide(self.CHECKS, measurement, None)[:2], ("rejected", "saving"))

    def test_an_unreplayable_check_is_unmeasurable_not_prepared(self):
        checks = {**self.CHECKS, "replayable": {"ok": False, "detail": "wire: openai-chat captures cannot be replayed"}}
        self.assertEqual(verification.decide(checks, None, None),
                         ("rejected", "unmeasurable", ["wire: openai-chat captures cannot be replayed"]))


class OutcomeTests(unittest.TestCase):
    def test_unmeasurable_and_infrastructure_replications_were_not_run(self):
        for kind in ("unmeasurable", "infrastructure"):
            self.assertEqual(loop.replication_outcome({"status": "rejected", "reason_kind": kind}), "not run")
        self.assertEqual(loop.replication_outcome({"status": "rejected", "reason_kind": "saving"}), "contested")


class UnmeasurableLoopHarness(LoopVerifyHarness):
    """The replay gate refuses the packages whose captures folder self.unreplayable picks."""

    def setUp(self):
        super().setUp()
        gate = patch.object(verification, "replayable", side_effect=self.gate)
        gate.start()
        self.addCleanup(gate.stop)
        self.unreplayable = lambda captures: True

    def gate(self, captures, wire):
        return "wire: test captures cannot be replayed" if self.unreplayable(str(captures)) else None


class LoopUnmeasurableTests(UnmeasurableLoopHarness):
    def test_an_unmeasurable_followup_reads_as_not_judged_and_asks_nothing(self):
        self.run_loop()
        report = self.report()
        self.assertEqual((report["status"], report["reason_kind"]), ("rejected", "unmeasurable"))
        self.assertFalse(self.posts)
        recs = self.recs()
        [obs] = [r for r in recs if r["type"] == "observation" and r["body"].get("report")]
        self.assertTrue(obs["body"]["summary"].startswith("VERIFY not judged (unmeasurable): "), obs["body"]["summary"])
        [failure] = [r for r in recs if r["type"] == "failure"]
        self.assertEqual((failure["body"]["class"], failure["body"]["reason_kind"]), ("infrastructure", "unmeasurable"))
        self.assertFalse(records.obligations(recs))
        spawned = [r for r in recs if r["type"] == "question" and r["id"] != self.question["id"]]
        self.assertEqual(spawned, [])
        self.assertFalse(any(r["body"].get("verified") for r in recs))


class LoopUnmeasurableReplicationTests(UnmeasurableLoopHarness):
    replicate = True

    def test_an_unmeasurable_replication_was_not_run_and_contests_nothing(self):
        self.unreplayable = lambda captures: "replication" in captures
        self.run_loop()
        recs = self.recs()
        replications = [r["body"] for r in recs if "replication" in r["body"]]
        self.assertTrue(replications)
        self.assertEqual({b["replication"] for b in replications}, {"not run"})
        self.assertTrue(all(b["summary"].startswith("REPLICATION not run: ") for b in replications))
        self.assertFalse([r for r in recs if r["type"] == "failure" and r["body"]["class"] == "counterexample"])
        self.assertFalse([r for r in recs if r["type"] == "question" and r["body"]["summary"].startswith("Remove")])


class PartialCostBookkeepingTests(LoopVerifyHarness):
    def test_partial_replay_spend_is_charged_once_and_added_to_the_measurement(self):
        where, once = self.inv / "verification" / "followup" / "01", "followup:verify-01"
        report = {"partial_cost_usd": 0.03, "measurement": None}
        save(where / "report.json", report)
        loop._verification_cost(self.inv, once, where, report)
        self.assertAlmostEqual(loop.load_state(self.inv)["spent_usd"], 0.03)
        loop._verification_cost(self.inv, once, where, report)
        self.assertAlmostEqual(loop.load_state(self.inv)["spent_usd"], 0.03)
        report = {"partial_cost_usd": 0.05, "measurement": {"cost_usd": 0.02}}  # a second interruption, then success
        save(where / "report.json", report)
        loop._verification_cost(self.inv, once, where, report)
        loop._verification_cost(self.inv, once, where, report)
        self.assertAlmostEqual(loop.load_state(self.inv)["spent_usd"], 0.07)


if __name__ == "__main__":
    unittest.main()
