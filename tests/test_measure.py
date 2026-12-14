import json
from pathlib import Path
import tempfile
import unittest

from hopt.measure import strip_pad, prepare, measure, usage_of


class PrepareTests(unittest.TestCase):
    def test_anthropic_pad_is_the_first_tool_and_the_system_is_untouched(self):
        body = {"model": "x", "stream": True, "max_tokens": 4000, "thinking": {"type": "enabled"},
                "system": [{"type": "text", "text": "sys", "cache_control": {"type": "ephemeral"}}],
                "tools": [{"name": "read", "input_schema": {"type": "object"}, "cache_control": {"type": "ephemeral"}}],
                "messages": [{"role": "user", "content": "hi"}]}
        out = prepare({**body, "temperature": 0.2}, "n1")
        self.assertEqual(out["model"], "claude-haiku-5-5")
        self.assertNotIn("temperature", out)  # API version 2026-10-21 rejects sampling parameters
        self.assertEqual((out["stream"], out["max_tokens"]), (False, 16))
        self.assertNotIn("thinking", out)
        # Anthropic renders tools before the system, so only a leading tool puts the pad at position 0.
        self.assertIn("n1", out["tools"][0]["description"])
        self.assertNotIn("cache_control", out["tools"][0])
        self.assertEqual(out["tools"][1]["name"], "read")
        self.assertEqual(out["system"], body["system"])
        self.assertEqual(len(body["tools"]), 1)

    def test_usage_reads_the_anthropic_cache_fields(self):
        usage = usage_of({"usage": {"input_tokens": 10, "cache_creation_input_tokens": 30,
                                    "cache_read_input_tokens": None, "output_tokens": 3}})
        self.assertEqual(usage, {"input": 10, "write": 30, "read": 0, "output": 3})

    def test_requests_go_to_anthropic_with_its_auth_and_version_headers(self):
        from unittest import mock
        from hopt.measure import post_json
        response = mock.MagicMock()
        response.__enter__.return_value = response
        with mock.patch("hopt.measure.urllib.request.urlopen", return_value=response) as urlopen, \
                mock.patch("hopt.measure.json.load", return_value={}):
            post_json("https://api.anthropic.com/v1/messages", {"a": 1}, "sk-test")
        request = urlopen.call_args[0][0]
        self.assertEqual(request.get_header("X-api-key"), "sk-test")
        self.assertEqual(request.get_header("Anthropic-version"), "2026-10-21")
        self.assertIsNone(request.get_header("Authorization"))


class OrderTests(unittest.TestCase):
    def test_requests_replay_in_numeric_order(self):
        from hopt.measure import ordered
        names = [Path(f"r/bug-{i}.json") for i in (10, 2, 1, 12, 9)]
        self.assertEqual([p.name for p in ordered(names)],
                         ["bug-1.json", "bug-2.json", "bug-9.json", "bug-10.json", "bug-12.json"])

    def test_a_side_file_is_refused_with_a_clear_error_not_dropped(self):
        from hopt.measure import ordered
        with self.assertRaisesRegex(ValueError, r"bug-1\.headers\.json"):
            ordered([Path("r/bug-2.json"), Path("r/bug-1.headers.json")])

    def test_captures_are_exactly_the_numbered_request_files(self):
        from hopt.measure import captures
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            for name in ("bug-10", "bug-2", "bug-1", "bug-1.headers", "bug-betas", "bug-x-3", "fixed-1", "betas"):
                (folder / f"{name}.json").write_text("{}")
            self.assertEqual([p.name for p in captures(folder, "bug")], ["bug-1.json", "bug-2.json", "bug-10.json"])
            self.assertEqual([p.name for p in captures(folder, "fixed")], ["fixed-1.json"])


class MeasureTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.out = Path(temp.name)
        requests = self.out / "repro" / "candidate-1" / "requests"
        requests.mkdir(parents=True)
        for name in ("bug-1", "bug-2", "fixed-1", "fixed-2"):
            (requests / f"{name}.json").write_text(json.dumps({"system": name, "messages": []}))
        row = {"candidate": "c1", "folder": "repro/candidate-1", "reproduced": "yes",
               "wire_format": "anthropic-messages"}
        (self.out / "repro.json").write_text(json.dumps([row, {**row, "candidate": "c2", "reproduced": "no"}]))

    def fake_post(self, url, body, key):
        fixed = "fixed" in body.get("system", "")
        second = body.get("system", "").endswith("-2")
        usage = {"input_tokens": 5, "cache_creation_input_tokens": 100 if not second or not fixed else 10,
                 "cache_read_input_tokens": 1000 if second and fixed else 0, "output_tokens": 1}
        if second and not fixed:
            usage["input_tokens"] = 900
        return {"usage": usage}

    def test_measures_both_arms_and_skips_unreproduced(self):
        rows = measure(self.out, "k", post=self.fake_post)
        self.assertEqual([r["status"] for r in rows], ["measured", "skipped"])
        self.assertEqual(rows[0]["totals"]["fixed"]["read"], 1000)
        self.assertGreater(rows[0]["saving_pct"], 0)
        self.assertGreater(rows[0]["weighted_delta"], 0)
        self.assertTrue((self.out / "measure.json").exists())

    def test_side_files_next_to_the_captures_are_not_requests(self):
        # The canonical package layout (repro.py) keeps bug-N.headers.json next to each request, plus betas.json.
        # They must neither crash the whole stage nor be replayed as requests.
        requests = self.out / "repro" / "candidate-1" / "requests"
        for name in ("bug-1.headers", "bug-2.headers", "fixed-1.headers", "fixed-2.headers", "bug-betas"):
            (requests / f"{name}.json").write_text(json.dumps({"anthropic-beta": "x"}))
        (requests / "betas.json").write_text(json.dumps({"betas": []}))
        sent = []

        def post(url, body, key):
            sent.append(body.get("system"))
            return self.fake_post(url, body, key)
        rows = measure(self.out, "k", post=post)
        self.assertEqual([r["status"] for r in rows], ["measured", "skipped"])
        self.assertEqual({arm: len(r) for arm, r in rows[0]["requests"].items()}, {"bug": 2, "fixed": 2})
        self.assertEqual([s for s in sent if s], ["bug-1", "bug-2", "fixed-1", "fixed-2"])

    def test_one_odd_folder_does_not_abort_the_other_candidates(self):
        other = self.out / "repro" / "candidate-2" / "requests"
        other.mkdir(parents=True)
        for name in ("bug-1", "bug-1.headers", "fixed-1.headers"):  # no fixed-1.json: not a comparable pair
            (other / f"{name}.json").write_text(json.dumps({"system": name, "messages": []}))
        row = {"candidate": "c1", "folder": "repro/candidate-1", "reproduced": "yes",
               "wire_format": "anthropic-messages"}
        (self.out / "repro.json").write_text(json.dumps([{**row, "candidate": "c2", "folder": "repro/candidate-2"},
                                                         row]))
        rows = measure(self.out, "k", post=self.fake_post)
        self.assertEqual([r["status"] for r in rows], ["skipped", "measured"])

    def test_budget_stops_further_measurement(self):
        rows = measure(self.out, "k", post=self.fake_post, budget=0)
        self.assertEqual(rows[0]["status"], "skipped")

    def test_budget_is_enforced_inside_a_candidate(self):
        # Every request costs $0.01 (100k plain input tokens on Haiku 5.5). A candidate is two calibration requests
        # and four replays, so a $0.025 budget is spent after the third request and the fourth is never sent.
        sent = []

        def post(url, body, key):
            sent.append(body)
            return {"usage": {"input_tokens": 100_000, "output_tokens": 0}}
        rows = measure(self.out, "k", post=post, budget=0.025)
        self.assertEqual(len(sent), 3)
        self.assertEqual(rows[0]["status"], "skipped")
        self.assertIn("budget $0.025 reached", rows[0]["reason"])

    def test_calibration_and_long_context_requests_count_against_the_budget(self):
        # Above 100k prompt tokens Haiku 5.5 bills every rate five times over: the two calibration requests alone
        # are $0.10, which the per-candidate accounting used to leave out entirely.
        sent = []

        def post(url, body, key):
            sent.append(body)
            return {"usage": {"input_tokens": 100_001, "output_tokens": 0}}
        rows = measure(self.out, "k", post=post, budget=0.06)
        self.assertEqual(len(sent), 2)
        self.assertEqual(rows[0]["status"], "skipped")

    def test_reported_cost_includes_the_long_context_rate(self):
        post = lambda url, body, key: {"usage": {"input_tokens": 200_000, "output_tokens": 0}}
        row = measure(self.out, "k", post=post, budget=100)[0]
        self.assertEqual(row["cost_usd"], {"bug": 0.2, "fixed": 0.2})  # 2 requests x 200k x $0.1/M x 5


class PaddingTests(unittest.TestCase):
    def test_pad_is_removed_from_the_category_it_was_billed_in(self):
        u = lambda i, w, r: {"input": i, "write": w, "read": r, "output": 1}
        self.assertEqual(strip_pad(u(800, 0, 0), 500), u(300, 0, 0))
        self.assertEqual(strip_pad(u(5, 800, 0), 500), u(5, 300, 0))
        self.assertEqual(strip_pad(u(5, 40, 800), 500), u(5, 40, 300))

    def test_pad_billed_only_in_the_unmarked_arm_does_not_count_as_saving(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            req = out / "repro" / "candidate-1" / "requests"
            req.mkdir(parents=True)
            for name in ("bug-1", "bug-2", "fixed-1", "fixed-2"):
                (req / f"{name}.json").write_text(json.dumps({"system": name, "messages": []}))
            (out / "repro.json").write_text(json.dumps([{"candidate": "c1", "folder": "repro/candidate-1",
                                                         "reproduced": "yes", "wire_format": "anthropic-messages"}]))

            def post(url, body, key):
                system = body.get("system", "")
                if any(t["name"] == "noop" for t in body["tools"]):  # padding calibration
                    return {"usage": {"input_tokens": 510 if len(body["tools"]) == 2 else 10, "output_tokens": 1}}
                if "bug" in system:  # no cache markers: padding billed as plain input
                    return {"usage": {"input_tokens": 800, "output_tokens": 1}}
                first = system.endswith("-1")
                return {"usage": {"input_tokens": 0, "cache_creation_input_tokens": 800 if first else 0,
                                  "cache_read_input_tokens": 0 if first else 800, "output_tokens": 1}}
            row = measure(out, "k", post=post)[0]
            self.assertEqual(row["pad_tokens"], 500)
            self.assertEqual(row["weighted_raw"], {"bug": 1600.0, "fixed": 1080.0})
            self.assertEqual(row["weighted"], {"bug": 600.0, "fixed": 405.0})
            self.assertEqual(row["weighted_delta"], 195.0)
            self.assertEqual(row["saving_pct"], 32.5)


class BelowMinPrefixTests(unittest.TestCase):
    """D8: the padding lifts every prefix above the minimum cacheable size; the flag says when production would not
    have cached the request's own prefix. It never changes the saving."""

    def test_own_prefix_is_the_cached_span_minus_the_padding(self):
        from hopt.measure import prefix_check
        u = lambda w, r: {"input": 5, "write": w, "read": r, "output": 1}  # noqa: E731
        tools = {"tools": [{"name": "read"}]}
        raw = {"bug": [u(0, 0), u(1500, 0)], "fixed": [u(1500, 0), u(0, 1500)]}
        bodies = {"bug": [tools, tools], "fixed": [tools, tools]}
        check = prefix_check("claude-haiku-4-5", raw, 500, bodies)
        self.assertIs(check["below_min_prefix"], True)  # 1000 own tokens < 4096
        self.assertEqual(check["prefix_check"]["own_prefix_tokens"], {"bug": [None, 1000], "fixed": [1000, 1000]})
        self.assertEqual(check["prefix_check"]["below"], ["bug-2", "fixed-1", "fixed-2"])
        self.assertEqual(check["prefix_check"]["minimum_tokens"], 4096)
        self.assertTrue(check["prefix_check"]["minimum_confirmed"])
        self.assertIs(prefix_check("claude-haiku-5-5", raw, 500, bodies)["below_min_prefix"], False)  # 512
        none = {"bug": [u(0, 0)], "fixed": [u(0, 0)]}  # nothing cached: no prefix the padding could lift
        self.assertIs(prefix_check("claude-haiku-4-5", none, 500, {"bug": [{}], "fixed": [{}]})["below_min_prefix"],
                      False)

    def test_a_short_prefix_read_back_is_flagged_even_when_the_request_wrote_a_long_one(self):
        """Review finding, the register's own I-21 case: a 1,000-token stable prefix before a 9,000-token marked
        body. The cached span is far above the minimum; what is read back, and saves, is the 1,000 tokens."""
        from hopt.measure import prefix_check
        u = lambda w, r: {"input": 5, "write": w, "read": r, "output": 1}  # noqa: E731
        tools = {"tools": [{"name": "read"}]}
        raw = {"bug": [u(10500, 0), u(10500, 0)], "fixed": [u(10500, 0), u(9000, 1500)]}
        check = prefix_check("claude-haiku-4-5", raw, 500, {"bug": [tools] * 2, "fixed": [tools] * 2})
        self.assertIs(check["below_min_prefix"], True)
        self.assertEqual(check["prefix_check"]["below"], ["fixed-2"])
        long = {"bug": [u(10500, 0)] * 2, "fixed": [u(10500, 0), u(900, 9600)]}  # it read 9,100 of its own
        self.assertIs(prefix_check("claude-haiku-4-5", long, 500, {"bug": [tools] * 2, "fixed": [tools] * 2})[
            "below_min_prefix"], False)
        only_pad = {"bug": [u(10500, 0)], "fixed": [u(10000, 500)]}  # read the padding and nothing of its own
        self.assertIs(prefix_check("claude-haiku-4-5", only_pad, 500, {"bug": [tools], "fixed": [tools]})[
            "below_min_prefix"], False)

    def test_unknown_is_null_never_a_guessed_false(self):
        from hopt.measure import prefix_check

        def flag(model, cached, body, pad=500):
            usage = {"input": 0, "write": cached, "read": 0, "output": 1}
            return prefix_check(model, {"bug": [usage], "fixed": [usage]}, pad, {"bug": [body], "fixed": [body]})[
                "below_min_prefix"]
        # Without tools of its own the replay added the tool-use preamble: just above the minimum is undecided.
        self.assertIsNone(flag("claude-haiku-5-5", 500 + 700, {}))
        self.assertIs(flag("claude-haiku-5-5", 500 + 700, {"tools": [{}]}), False)
        self.assertIs(flag("claude-haiku-5-5", 500 + 2000, {}), False)
        self.assertIsNone(flag("claude-unknown-9", 9000, {}))
        self.assertIsNone(flag("claude-haiku-4-5", 400, {}))  # a cached span smaller than the padding
        self.assertIsNone(flag("claude-haiku-4-5", 9000, {}, pad=None))

    def test_every_generation_carries_the_flag_and_the_summary_is_the_headline(self):
        from hopt import measure as m
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            for arm in ("bug", "fixed"):
                for i in (1, 2):
                    (folder / f"{arm}-{i}.json").write_text(json.dumps({
                        "model": "claude-sonnet-4-5", "max_tokens": 10, "system": [{"type": "text", "text": "s"}],
                        "messages": [{"role": "user", "content": f"{arm}-{i}"}]}))

            def post(url, body, key, betas=()):
                if any(t["name"] == "noop" for t in body["tools"]):  # padding calibration: 500 tokens
                    return {"usage": {"input_tokens": 510 if len(body["tools"]) == 2 else 10, "output_tokens": 1}}
                if body["messages"][0]["content"] == "fixed-2":  # 2000 own tokens behind the padding, read
                    extra = 100 if body["model"] == "claude-haiku-5-5" else 0
                    return {"usage": {"input_tokens": 5 + extra, "cache_read_input_tokens": 2500, "output_tokens": 1}}
                return {"usage": {"input_tokens": 5, "cache_creation_input_tokens": 2500, "output_tokens": 1}}
            result = m.measure_pair(folder, "k", post, models=["claude-haiku-4-5", "claude-haiku-5-5"])
        gens = result["generations"]
        self.assertEqual(result["headline_model"], "claude-haiku-4-5")
        self.assertIs(gens["claude-haiku-4-5"]["below_min_prefix"], True)  # 2000 < 4096
        self.assertIs(gens["claude-haiku-5-5"]["below_min_prefix"], False)  # 2000 >= 512 + preamble slack
        self.assertIs(result["below_min_prefix"], True)
        self.assertEqual(gens["claude-haiku-4-5"]["prefix_check"]["own_prefix_tokens"]["fixed"], [2000, 2000])
        # weighted: bug 2 x (5 + 2000 x 1.25) = 5010; fixed 2505 + (5 + 200) = 2710: the saving ignores the flag
        self.assertEqual(gens["claude-haiku-4-5"]["saving_pct"], 45.9)

    def test_the_sweep_measurement_carries_the_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            req = out / "repro" / "c" / "requests"
            req.mkdir(parents=True)
            for name in ("bug-1", "fixed-1"):
                (req / f"{name}.json").write_text(json.dumps({"system": name, "messages": []}))
            (out / "repro.json").write_text(json.dumps([{"candidate": "c", "folder": "repro/c", "reproduced": "yes",
                                                         "wire_format": "anthropic-messages"}]))

            def post(url, body, key):
                if any(t["name"] == "noop" for t in body["tools"]):
                    return {"usage": {"input_tokens": 510 if len(body["tools"]) == 2 else 10, "output_tokens": 1}}
                return {"usage": {"input_tokens": 0, "cache_creation_input_tokens": 800, "output_tokens": 1}}
            row = measure(out, "k", post=post)[0]
        self.assertIs(row["below_min_prefix"], True)  # 300 own tokens < 512 on Haiku 5.5
        self.assertEqual(row["prefix_check"]["own_prefix_tokens"], {"bug": [300], "fixed": [300]})


class ThinkingReplayTests(unittest.TestCase):
    """Loop measurements keep the captured thinking settings: they are part of the cache key."""

    def body(self, budget, messages):
        return {"model": "claude-sonnet-4-5", "max_tokens": 64000, "temperature": 1,
                "thinking": {"type": "enabled", "budget_tokens": budget}, "system": "s", "messages": messages}

    def test_budgets_shrink_but_stay_distinct(self):
        from hopt.measure import budget_map
        bodies = [self.body(32000, []), self.body(19999, []), self.body(32000, [])]
        scaled = budget_map(bodies)
        self.assertEqual(set(scaled), {32000, 19999})
        self.assertNotEqual(scaled[32000], scaled[19999])
        self.assertTrue(all(1024 <= v < 32000 for v in scaled.values()))

    def test_budget_thinking_replays_on_a_model_that_accepts_it(self):
        from hopt.measure import BUDGET_MODEL, prepare_thinking
        out, model = prepare_thinking(self.body(32000, [{"role": "user", "content": "hi"}]), "n1", {32000: 2000})
        self.assertEqual(model, BUDGET_MODEL)
        self.assertEqual(out["thinking"], {"type": "enabled", "budget_tokens": 2000})
        self.assertGreater(out["max_tokens"], 2000)
        self.assertNotIn("temperature", out)
        self.assertIn("n1", out["tools"][0]["description"])

    def test_adaptive_thinking_keeps_its_settings_on_the_default_model(self):
        from hopt.measure import MODEL, prepare_thinking
        body = {"thinking": {"type": "adaptive", "display": "summarized"}, "output_config": {"effort": "low"},
                "messages": [{"role": "user", "content": "hi"}]}
        out, model = prepare_thinking(body, "n1", {})
        self.assertEqual((model, out["thinking"], out["output_config"]),
                         (MODEL, body["thinking"], {"effort": "low"}))

    def test_real_thinking_blocks_replace_captured_ones_at_the_same_point_of_the_conversation(self):
        from hopt.measure import run_arm_thinking
        fake = {"type": "thinking", "thinking": "", "signature": "fake"}
        call = {"type": "tool_use", "id": "t1", "name": "read", "input": {}}
        result = {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "x"}]}
        side = {"role": "user", "content": "summarize"}
        first = [{"role": "user", "content": "go"}]
        bodies = [self.body(32000, first),
                  self.body(19999, [*first, {"role": "assistant", "content": [fake, call]}, side]),  # a side request
                  self.body(32000, [*first, {"role": "assistant", "content": [fake, call]}, result])]
        sent, real = [], {"type": "thinking", "thinking": "real", "signature": "sig-1"}

        def post(url, body, key):
            sent.append(body)
            return {"content": [real, {"type": "text", "text": "ok"}],
                    "usage": {"input_tokens": 1, "output_tokens": 1}}
        with tempfile.TemporaryDirectory() as d:
            paths = []
            for i, b in enumerate(bodies, 1):
                (Path(d) / f"bug-{i}.json").write_text(json.dumps(b))
                paths.append(Path(d) / f"bug-{i}.json")
            rows, notes = run_arm_thinking(paths, "anthropic-messages", "k", post, budget_map_for=bodies)
        self.assertEqual(len(rows), 3)
        self.assertEqual(sent[2]["messages"][1]["content"][0], real)  # the first answer's real block
        self.assertEqual(sent[1]["messages"][1]["content"][0], real)
        self.assertEqual(notes["unresolved_thinking_dropped"], 0)
        self.assertEqual({b["thinking"]["budget_tokens"] for b in sent[::2]}, {sent[0]["thinking"]["budget_tokens"]})
        self.assertNotEqual(sent[1]["thinking"], sent[0]["thinking"])

    def test_captured_thinking_without_a_real_counterpart_is_dropped_and_counted(self):
        from hopt.measure import run_arm_thinking
        fake = {"type": "thinking", "thinking": "", "signature": "fake"}
        history = [{"role": "user", "content": "go"}, {"role": "assistant", "content": [fake, {"type": "text", "text": "a"}]},
                   {"role": "user", "content": "next"}]
        sent = []

        def post(url, body, key):
            sent.append(body)
            return {"content": [{"type": "text", "text": "ok"}], "usage": {"input_tokens": 1, "output_tokens": 1}}
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "bug-1.json").write_text(json.dumps(self.body(32000, history)))
            rows, notes = run_arm_thinking([Path(d) / "bug-1.json"], "anthropic-messages", "k", post)
        self.assertEqual(sent[0]["messages"][1]["content"], [{"type": "text", "text": "a"}])
        self.assertEqual(notes["unresolved_thinking_dropped"], 1)

if __name__ == "__main__":
    unittest.main()
