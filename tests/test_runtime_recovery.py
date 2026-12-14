"""Runtime recovery: completed answers behind a transport error, bounded schema recovery, capability preflight and
paid accounting of a failed replay generation. Offline: fake streams, fake ledger, no CLI process and no paid call."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from hopt import agents, measure, meter, opencode


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value) + "\n")


def read(path):
    return json.loads(Path(path).read_text())


def rows(folder, values):
    (Path(folder) / "events.jsonl").write_text("\n".join(json.dumps(v) for v in values) + "\n")


ANSWER = {"mechanism": "x", "evidence": "y", "suggested_change": "z"}
SCHEMA = {"type": "object", "properties": {name: {"type": "string"} for name in ANSWER}, "required": list(ANSWER)}


def stream(text, reason="stop", message="m1", completed=True, error=None):
    events = [{"type": "step_start", "part": {"messageID": message}},
              {"type": "text", "part": {"messageID": message, "text": text}},
              {"type": "step_finish", "part": {"messageID": message, "reason": reason, "cost": 0.001}}]
    if error:
        events.append({"type": "error", "error": {"type": "unknown", "message": error}})
    return events


class OpenCodeCompletionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        save(self.folder / "usage.json", {"total_cost_usd": 0.001})

    def result(self, events, exported=None):
        rows(self.folder, events)
        with patch.object(opencode, "messages", return_value=exported or []):
            return opencode.result(self.folder)

    def test_a_completed_answer_behind_a_trailing_transport_error_is_accepted(self):
        answer, usage = self.result(stream(json.dumps(ANSWER), error="Transport: ECONNRESET"))
        self.assertEqual(answer, ANSWER)
        self.assertEqual(usage["total_cost_usd"], 0.001)
        self.assertFalse((self.folder / "answer-rejected.json").exists())

    def test_a_started_message_without_settlement_is_still_a_failure_and_keeps_its_text(self):
        events = stream(json.dumps(ANSWER), error="Transport: ECONNRESET")
        events.append({"type": "step_start", "part": {"messageID": "m2"}})
        events.append({"type": "text", "part": {"messageID": "m2", "text": "partial"}})
        with self.assertRaisesRegex(ValueError, "no settlement"):
            self.result(events)
        kept = read(self.folder / "answer-rejected.json")
        self.assertIn("partial", kept["text"])
        self.assertEqual(len(kept["errors"]), 1)

    def test_an_unfinished_answer_is_not_accepted_and_the_raw_text_is_retained(self):
        with self.assertRaises(ValueError):
            self.result(stream(json.dumps(ANSWER), reason="length"))
        self.assertTrue((self.folder / "answer-rejected.json").exists())
        self.assertIn("mechanism", read(self.folder / "answer-rejected.json")["text"])

    def test_invalid_json_behind_an_error_is_rejected_and_retained(self):
        with self.assertRaises(ValueError):
            self.result(stream("{not json", error="Transport: ECONNRESET"))
        self.assertEqual(read(self.folder / "answer-rejected.json")["text"], "{not json")

    def test_an_exported_message_must_be_completed_and_stopped(self):
        exported = [{"id": "m1", "type": "assistant", "finish": "stop", "time": {"completed": 1},
                     "content": [{"type": "text", "text": json.dumps(ANSWER)}]}]
        answer, _ = self.result(stream("", error="Transport: ECONNRESET"), exported)
        self.assertEqual(answer, ANSWER)
        exported[0]["time"] = {}
        rows(self.folder, stream("", error="Transport: ECONNRESET"))
        with patch.object(opencode, "messages", return_value=exported):
            with self.assertRaises(ValueError):
                opencode.result(self.folder)


class CachedSchemaRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.folder = self.root / "r01-select-B"
        self.folder.mkdir()
        save(self.folder / "session.json", {"cli": "opencode", "model": opencode.GO_MODEL, "effort": "default"})
        simple = {"type": "object", "properties": {"done": {"type": "boolean"}, "why": {"type": "string"}},
                  "required": ["done", "why"]}
        self.schema = simple
        save(self.folder / "result.json", {"done": "yes", "why": "x"})  # wrong type: not format-repairable

    def ask(self, answer, runs=None):
        runs = runs if runs is not None else []

        def fake_run(*args, **kwargs):
            save(self.folder / "process.json", {"elapsed_seconds": 1.0})
            runs.append(1)

        with patch("hopt.opencode.prepare", return_value=(["true"], {}, "")), \
                patch("hopt.agents.run_agent", side_effect=fake_run), \
                patch("hopt.opencode.result", return_value=(answer, {"total_cost_usd": 0.01})):
            return agents.ask("opencode", "p", self.schema, self.folder, self.root, 10, model=opencode.GO_MODEL), runs

    def test_cached_invalid_answer_is_archived_and_one_bounded_reask_runs(self):
        result, runs = self.ask({"done": True, "why": "ok"})
        self.assertEqual(result, {"done": True, "why": "ok"})
        self.assertEqual(len(runs), 1)
        archived = sorted(p.name for p in self.folder.glob("invalid-*.json"))
        self.assertEqual(archived, ["invalid-result-001.json"])
        self.assertEqual(read(self.folder / "invalid-result-001.json"), {"done": "yes", "why": "x"})
        self.assertEqual(read(self.folder / "schema-recovery.json")["status"], "recovered")
        self.assertTrue((self.folder / "result.json").exists())

    def test_a_second_invalid_answer_exhausts_the_allowance_without_deleting_evidence(self):
        with self.assertRaises(agents.SchemaRecoveryError):
            self.ask({"done": "yes", "why": "still wrong"})
        names = sorted(p.name for p in self.folder.glob("invalid-*.json"))
        self.assertIn("invalid-result-001.json", names)
        self.assertIn("invalid-answer-001.json", names)
        self.assertEqual(read(self.folder / "invalid-result-001.json"), {"done": "yes", "why": "x"})
        self.assertEqual(read(self.folder / "schema-recovery.json")["status"], "exhausted")
        runs = []
        with patch("hopt.agents.run_agent") as paid:
            with self.assertRaises(agents.SchemaRecoveryError):
                self.ask({"done": True, "why": "late"}, runs)
            paid.assert_not_called()

    def test_a_fresh_unrepairable_answer_is_archived_and_recorded_as_a_stop(self):
        (self.folder / "result.json").unlink()
        with self.assertRaises(agents.SchemaRecoveryError):
            self.ask({"done": "yes", "why": "fresh wrong"})
        self.assertEqual(read(self.folder / "schema-recovery.json")["status"], "exhausted")
        self.assertEqual(read(self.folder / "invalid-answer-001.json"), {"done": "yes", "why": "fresh wrong"})


class CapabilityPreflightTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def capture(self, value):
        save(self.root / "bug-1.json", value)
        save(self.root / "fixed-1.json", value)

    def test_budget_thinking_on_haiku_5_5_is_refused_before_any_paid_call(self):
        self.capture({"model": "claude-haiku-5-5", "thinking": {"type": "enabled", "budget_tokens": 2048},
                      "messages": [{"role": "user", "content": "hi"}]})
        with patch("hopt.measure.pad_tokens") as paid, patch("hopt.measure.post_json") as post:
            with self.assertRaisesRegex(RuntimeError, "generation"):
                measure.measure_pair(self.root, "k", post, models=["claude-haiku-5-5"])
            paid.assert_not_called()
            post.assert_not_called()

    def test_adaptive_thinking_on_45_and_prefill_on_55_are_still_refused(self):
        self.capture({"model": "claude-haiku-4-5", "thinking": {"type": "adaptive"},
                      "messages": [{"role": "user", "content": "hi"}]})
        with patch("hopt.measure.pad_tokens") as paid:
            with self.assertRaisesRegex(RuntimeError, "generation"):
                measure.measure_pair(self.root, "k", lambda *a, **k: None, models=["claude-haiku-4-5"])
            paid.assert_not_called()
        self.capture({"model": "claude-haiku-5-5", "max_tokens": 10,
                      "messages": [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "prefill"}]})
        with patch("hopt.measure.pad_tokens") as paid:
            with self.assertRaisesRegex(RuntimeError, "generation"):
                measure.measure_pair(self.root, "k", lambda *a, **k: None, models=["claude-haiku-5-5"])
            paid.assert_not_called()

    def test_a_prompt_over_the_45_context_window_is_refused_before_padding(self):
        self.capture({"model": "claude-haiku-4-5", "max_tokens": 10,
                      "messages": [{"role": "user", "content": "x" * 700_000}]})
        with patch("hopt.measure.pad_tokens") as paid:
            with self.assertRaisesRegex(RuntimeError, "generation"):
                measure.measure_pair(self.root, "k", lambda *a, **k: None, models=["claude-haiku-4-5"])
            paid.assert_not_called()


class FailedGenerationAccountingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for arm in ("bug", "fixed"):
            save(self.root / f"{arm}-1.json", {"model": "claude-haiku-4-5", "max_tokens": 10,
                                               "messages": [{"role": "user", "content": "hi"}]})
        self.ledger = self.root / "ledger.jsonl"

    def post(self):
        class Post:
            ledger = self.ledger

            def __call__(self, *args, **kwargs):
                return None
        return Post()

    def test_a_failed_generation_still_contributes_its_ledger_cost(self):
        def fake(folder, key, post, wire, model):
            if model == "claude-haiku-4-5":
                with open(self.ledger, "a") as handle:
                    handle.write(json.dumps({"request_id": "a", "cost_usd": 0.2}) + "\n")
                return {"saving_pct": 10.0, "cost_usd": 0.2, "bound": None, "rows": {"bug": [], "fixed": []},
                        "model": "claude-haiku-4-5", "thinking": None}
            with open(self.ledger, "a") as handle:
                handle.write(json.dumps({"request_id": "b", "cost_usd": 0.3}) + "\n")
            raise OSError("provider failed after a forwarded request")

        with patch("hopt.measure._measure_on", side_effect=fake):
            head = measure.measure_pair(self.root, "k", self.post(), models=["claude-haiku-4-5", "claude-haiku-5-5"])
        self.assertAlmostEqual(head["cost_usd"], 0.5)
        self.assertAlmostEqual(head["known_subtotal_usd"], 0.5)
        self.assertEqual(head["generation_cost_usd"]["claude-haiku-5-5"], 0.3)
        self.assertIn("provider failed", head["generations"]["claude-haiku-5-5"]["error"])

    def test_unknown_generation_spend_is_unknown_not_zero(self):
        def fake(folder, key, post, wire, model):
            if model == "claude-haiku-4-5":
                with open(self.ledger, "a") as handle:
                    handle.write(json.dumps({"request_id": "a", "cost_usd": 0.2}) + "\n")
                return {"saving_pct": 10.0, "cost_usd": 0.2, "bound": None, "rows": {"bug": [], "fixed": []},
                        "model": "claude-haiku-4-5", "thinking": None}
            with open(self.ledger, "a") as handle:
                handle.write(json.dumps({"request_id": "b", "unknown_cost": True}) + "\n")
            raise OSError("incomplete response")

        with patch("hopt.measure._measure_on", side_effect=fake):
            head = measure.measure_pair(self.root, "k", self.post(), models=["claude-haiku-4-5", "claude-haiku-5-5"])
        self.assertIsNone(head["cost_usd"])
        self.assertEqual(head["known_subtotal_usd"], 0.2)
        self.assertIn("unknown", head["unknown_cost"])


class DeferralProofTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.ledger = Path(temp.name) / "ledger.jsonl"

    def post(self):
        class Post:
            ledger = self.ledger

            def __call__(self, *args, **kwargs):
                return None
        return Post()

    def test_budget_deferred_alone_is_not_zero_forward(self):
        state = {"ledger": str(self.ledger), "offset": 0, "transport": "meter"}
        with open(self.ledger, "a") as handle:
            handle.write(json.dumps({"request_id": "r", "cost_usd": 0.1}) + "\n")
        self.assertEqual(measure.deferral_state(state)["state"], "partial")
        no_transport = {"ledger": None, "offset": None, "transport": "none"}
        self.assertEqual(measure.deferral_state(no_transport)["state"], "zero-forward")
        unknown = {"ledger": None, "offset": None, "transport": "unknown"}
        self.assertEqual(measure.deferral_state(unknown)["state"], "unknown")

    def test_a_refusal_row_is_zero_forward_and_a_reservation_without_settlement_is_unknown(self):
        state = measure.ledger_state(self.post())
        with open(self.ledger, "a") as handle:
            handle.write(json.dumps({"refused": True}) + "\n")
        self.assertEqual(measure.deferral_state(state)["state"], "zero-forward")
        state = measure.ledger_state(self.post())
        with open(self.ledger, "a") as handle:
            handle.write(json.dumps({"type": "reservation", "request_id": "r"}) + "\n")
        proof = measure.deferral_state(state)
        self.assertEqual(proof["state"], "unknown")
        self.assertIn("reservation", proof["unknown"])

    def test_a_truncated_ledger_cannot_prove_zero_forward(self):
        state = measure.ledger_state(self.post())
        self.ledger.write_text("")
        proof = measure.deferral_state({**state, "offset": 100})
        self.assertEqual(proof["state"], "unknown")
        self.assertIn("shorter", proof["unknown"])


if __name__ == "__main__":
    unittest.main()
