import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from hopt import measure, meter

OLD, NEW = "claude-haiku-4-5", "claude-haiku-5-5"


def body(text, model="claude-sonnet-4-5"):
    return {"model": model, "max_tokens": 100, "system": [{"type": "text", "text": "sys"}],
            "messages": [{"role": "user", "content": [{"type": "text", "text": text}]}]}


class GenerationTests(unittest.TestCase):
    """Protocol 2026-11-14-five-harness-three-arm section 7: every measurement on Haiku 4.5 and Haiku 5.5."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        for arm in ("bug", "fixed"):
            for i in (1, 2):
                (self.dir / f"{arm}-{i}.json").write_text(json.dumps(body(f"{arm}-{i}")))
        self.sent = []
        self.fail = set()

    def post(self, url, b, key, betas=()):
        self.sent.append(b["model"])
        if b["model"] in self.fail:
            raise RuntimeError("HTTP 400: prompt is too long")
        text = b["messages"][0]["content"]
        text = text if isinstance(text, str) else text[0]["text"]
        # The fixed arm's second request reads the cache, only on the old generation.
        cached = text == "fixed-2" and b["model"] == OLD
        return {"content": [], "usage": {"input_tokens": 0 if cached else 1000, "output_tokens": 1,
                                         "cache_read_input_tokens": 1000 if cached else 0,
                                         "cache_creation_input_tokens": 0}}

    def test_both_generations_are_replayed_on_their_own_model_not_the_captured_one(self):
        result = measure.measure_pair(self.dir, "k", self.post, models=[OLD, NEW])
        self.assertEqual(set(self.sent), {OLD, NEW})
        self.assertEqual(set(result["generations"]), {OLD, NEW})
        self.assertEqual(result["reproduced_on"], [OLD])
        self.assertEqual(result["model"], OLD)  # the headline is the generation where it reproduced
        self.assertGreater(result["saving_pct"], 0)
        self.assertEqual(result["generations"][NEW]["saving_pct"], 0.0)
        self.assertAlmostEqual(result["cost_usd"], sum(g["cost_usd"] for g in result["generations"].values()))

    def test_a_generation_that_cannot_replay_is_recorded_and_the_other_still_counts(self):
        self.fail = {OLD}
        result = measure.measure_pair(self.dir, "k", self.post, models=[OLD, NEW])
        self.assertIn("HTTP 400", result["generations"][OLD]["error"])
        self.assertEqual(result["model"], NEW)
        self.assertEqual(result["reproduced_on"], [])

    def test_no_generation_replayed_is_an_error(self):
        self.fail = {OLD, NEW}
        with self.assertRaises(RuntimeError):
            measure.measure_pair(self.dir, "k", self.post, models=[OLD, NEW])

    def test_a_refused_spend_is_never_swallowed_as_a_generation_error(self):
        def refuse(url, b, key, betas=()):
            raise meter.BudgetDeferred("cap reached")
        with self.assertRaises(meter.BudgetDeferred):
            measure.measure_pair(self.dir, "k", refuse, models=[OLD, NEW])

    def test_the_module_default_applies_to_callers_that_pass_no_models(self):
        with patch.object(measure, "REPLAY_MODELS", (OLD, NEW)):
            result = measure.measure_pair(self.dir, "k", self.post)
        self.assertEqual(set(result["generations"]), {OLD, NEW})

    def test_the_environment_sets_the_default_for_the_agents_copy_of_the_tool(self):
        import importlib, os
        with patch.dict(os.environ, {"HOPT_REPLAY_MODELS": f"{OLD},{NEW}"}):
            fresh = importlib.reload(measure)
            self.assertEqual(fresh.REPLAY_MODELS, (OLD, NEW))
        importlib.reload(measure)
        self.assertIsNone(measure.REPLAY_MODELS)

    def test_without_models_the_legacy_single_replay_is_unchanged(self):
        result = measure.measure_pair(self.dir, "k", self.post)
        self.assertNotIn("generations", result)
        self.assertEqual(set(self.sent), {"claude-sonnet-4-5"})


class LongContextPriceTests(unittest.TestCase):
    def test_haiku_5_5_above_100k_prompt_tokens_costs_five_times(self):
        short = {"input": 50_000, "write": 0, "read": 0, "output": 10}
        long = {"input": 150_000, "write": 0, "read": 0, "output": 10}
        p = measure.price_of(NEW)
        self.assertAlmostEqual(meter.price(NEW, short, {}), 50_000 * p["input"] + 10 * p["output"])
        self.assertAlmostEqual(meter.price(NEW, long, {}), 5 * (150_000 * p["input"] + 10 * p["output"]))

    def test_other_models_keep_one_price(self):
        long = {"input": 150_000, "write": 0, "read": 0, "output": 0}
        self.assertAlmostEqual(meter.price(OLD, long, {}), 150_000 * measure.price_of(OLD)["input"])


if __name__ == "__main__":
    unittest.main()


class FallbackTests(GenerationTests.__base__):
    """I-53: a third generation replays only captures that every pinned generation refuses before paying."""
    FB = "claude-sonnet-4-6"

    def setUp(self):
        GenerationTests.setUp(self)
        self.post = lambda *a, **k: GenerationTests.post(self, *a, **k)
        self.addCleanup(patch.stopall)
        patch.object(measure, "REPLAY_FALLBACK", self.FB).start()

    def test_the_fallback_measures_what_both_pinned_generations_refuse(self):
        with patch.dict(measure.CONTEXT_WINDOW, {OLD: 10, NEW: 10}):
            result = measure.measure_pair(self.dir, "k", self.post, models=[OLD, NEW])
        self.assertEqual(set(self.sent), {self.FB})  # nothing paid on the refusing generations
        self.assertEqual(result["generations"][OLD]["failure"], "refused")
        self.assertEqual(result["generations"][NEW]["failure"], "refused")
        self.assertEqual((result["model"], result["fallback_model"]), (self.FB, self.FB))

    def test_no_fallback_when_a_pinned_generation_measured(self):
        with patch.dict(measure.CONTEXT_WINDOW, {OLD: 10}):
            result = measure.measure_pair(self.dir, "k", self.post, models=[OLD, NEW])
        self.assertNotIn(self.FB, self.sent)
        self.assertNotIn("fallback_model", result)

    def test_no_fallback_when_a_pinned_generation_failed_for_another_reason(self):
        self.fail = {NEW}  # an HTTP error, not a capability refusal
        with patch.dict(measure.CONTEXT_WINDOW, {OLD: 10}), self.assertRaises(RuntimeError):
            measure.measure_pair(self.dir, "k", self.post, models=[OLD, NEW])
        self.assertNotIn(self.FB, self.sent)

    def test_the_preflight_helper_offers_the_fallback_only_after_every_refusal(self):
        self.assertEqual(measure.fallback_for({OLD: "too long", NEW: "budget_tokens"}), self.FB)
        self.assertIsNone(measure.fallback_for({OLD: "too long", NEW: None}))
        self.assertIsNone(measure.fallback_for({}))
        with patch.object(measure, "REPLAY_FALLBACK", None):
            self.assertIsNone(measure.fallback_for({OLD: "too long", NEW: "budget_tokens"}))
