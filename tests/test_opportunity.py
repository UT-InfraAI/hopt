import json
from pathlib import Path
import tempfile
import unittest

from tests.helpers import make_finding
from hopt.measure import measure, quality_probe, value
from hopt.outcomes import outcome
from hopt.prompts import repro_prompt, verify_prompt

U = lambda read=0, write=0, inp=0: {"input": inp, "write": write, "read": read, "output": 1}


class ValueTests(unittest.TestCase):
    def test_net_win_conditional_loss_and_noise(self):
        win = value({"bug": [U(inp=1000)] * 4, "fixed": [U(write=1000), U(read=1000), U(read=1000), U(read=1000)]})
        self.assertEqual((win["verdict"], win["breakeven_request"]), ("net_win", 2))
        late = value({"bug": [U(inp=100)] * 6, "fixed": [U(write=150)] * 2 + [U(read=100)] * 4})
        self.assertEqual(late["verdict"], "conditional")
        self.assertEqual(late["breakeven_request"], 4)
        loss = value({"bug": [U(read=1000)] * 3, "fixed": [U(write=1000)] * 3})
        self.assertEqual(loss["verdict"], "net_loss")
        noise = value({"bug": [U(inp=10000)] * 3, "fixed": [U(inp=9990)] * 3})
        self.assertEqual(noise["verdict"], "negligible")

    def test_both_breakeven_reports_use_one_definition(self):
        from hopt.measure import breakeven
        cases = {"identical arms never break even": ([U(inp=100)] * 3, [U(inp=100)] * 3, None),
                 "a tie is not yet ahead": ([U(inp=100)] * 3, [U(inp=150), U(inp=50), U(inp=50)], 3),
                 "ahead from the start": ([U(inp=100)] * 2, [U(read=100)] * 2, 1),
                 "float noise in the sums is not a saving": ([U(read=1)] * 3, [U(read=3), U(), U()], None)}
        for name, (bug, fixed, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(breakeven(bug, fixed), expected)
                self.assertEqual(value({"bug": bug, "fixed": fixed})["breakeven_request"], expected)


class OutcomeMappingTests(unittest.TestCase):
    def rows(self, value_verdict, equivalent=None):
        m = {"status": "measured", "totals": {}, "weighted_delta": 5, "model": "m",
             "value": {"verdict": value_verdict, "breakeven_request": 2}}
        if equivalent is not None:
            m["quality"] = {"equivalent": equivalent, "why": "differs"}
        return {"verify": {"verdict": "keep", "reason": "r", "upstream": "new", "upstream_ref": "", "reachable": "yes",
                           "intended": "yes", "mechanism_holds": "yes"},
                "repro": {"reproduced": "yes", "test_files": []}, "measure": m}

    def test_opportunity_outcomes_follow_value_and_quality(self):
        c = {"id": "c", "finding": make_finding(kind="opportunity")}
        self.assertEqual(outcome(c, self.rows("net_win", True))["status"], "confirmed")
        self.assertEqual(outcome(c, self.rows("conditional"))["status"], "confirmed")
        self.assertEqual(outcome(c, self.rows("negligible"))["reason"], "measured negligible")
        self.assertEqual(outcome(c, self.rows("net_loss"))["status"], "rejected")
        self.assertTrue(outcome(c, self.rows("net_win", False))["reason"].startswith("changes answers"))

    def test_outcome_carries_the_defaults_and_head_checks(self):
        c = {"id": "c", "finding": make_finding(kind="opportunity")}
        rows = self.rows("net_win", True)
        rows["repro"]["default_check"] = {"verdict": "absent under defaults", "bug_signals": 7, "default_signals": 0}
        rows["recheck"] = {"verdict": "still present", "head": "abc"}
        item = outcome(c, rows)
        self.assertEqual((item["defaults"], item["recheck"], item["head"]), ("absent under defaults", "still present", "abc"))

    def test_inconclusive_answer_check_does_not_confirm(self):
        rows = self.rows("net_win")
        rows["measure"]["quality"] = {"equivalent": None, "why": "baseline itself varies"}
        item = outcome({"id": "c", "finding": make_finding(kind="opportunity")}, rows)
        self.assertEqual(item["status"], "reproduced")
        self.assertIn("inconclusive", item["measure_note"])


class PromptBranchTests(unittest.TestCase):
    def test_verify_and_repro_branch_on_kind(self):
        row = {"upstream_hits": [], "pinning_tests": []}
        defect = {"id": "d", "finding": make_finding(kind="defect")}
        opp = {"id": "o", "finding": make_finding(kind="opportunity")}
        self.assertIn("deliberate and defensible", verify_prompt(defect, row, "/r"))
        self.assertNotIn("deliberate and defensible", verify_prompt(opp, row, "/r"))
        self.assertIn("wins_when", verify_prompt(opp, row, "/r"))
        v = {"entry_point": "e", "entry_path": [], "trigger": "t", "frequency": "f", "exaggerations": [],
             "tradeoffs": ["quality"], "wins_when": "long sessions", "changes_content": "yes"}
        self.assertIn("fails on the current code", repro_prompt(defect, v, "/r", "c"))
        o = repro_prompt(opp, v, "/r", "c")
        self.assertIn("at least 12", o)
        self.assertIn("long sessions", o)
        for prompt in (o, repro_prompt(defect, v, "/r", "c")):
            self.assertIn("capture through the\nharness's Anthropic provider whenever it has one", prompt)


class QualityProbeTests(unittest.TestCase):
    def test_opportunity_that_changes_content_gets_a_judged_probe(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            req = out / "repro" / "candidate-1" / "requests"
            req.mkdir(parents=True)
            for name in ("bug-1", "bug-2", "fixed-1", "fixed-2"):
                (req / f"{name}.json").write_text(json.dumps({"system": name, "messages": []}))
            (out / "repro.json").write_text(json.dumps([{"candidate": "c1", "kind": "opportunity",
                "folder": "repro/candidate-1", "reproduced": "yes", "wire_format": "anthropic-messages"}]))
            (out / "verify.json").write_text(json.dumps([{"candidate": "c1", "changes_content": "yes"}]))
            calls = []

            def post(url, body, key):
                calls.append(body)
                if "REPLY B:" in str(body.get("messages")):
                    return {"content": [{"type": "text", "text": '{"equivalent": true, "why": "same facts"}'}]}
                if body.get("max_tokens") == 400:
                    return {"content": [{"type": "text", "text": "Lisbon"}], "usage": {}}
                fixed = "fixed" in body.get("system", "")
                return {"usage": {"input_tokens": 1000 if not fixed else 0,
                                  "cache_read_input_tokens": 1000 if fixed else 0}}
            row = measure(out, "k", post=post)[0]
            self.assertEqual(row["value"]["verdict"], "net_win")
            self.assertTrue(row["quality"]["equivalent"])
            self.assertEqual(row["quality"]["replies"], ["Lisbon", "Lisbon"])

    def probe(self, answers, verdict):
        """Run the probe with scripted answers (bug, bug again, fixed) and a scripted judge verdict."""
        with tempfile.TemporaryDirectory() as tmp:
            bug, fixed = Path(tmp) / "bug-1.json", Path(tmp) / "fixed-1.json"
            for path in (bug, fixed):
                path.write_text(json.dumps({"system": "s", "messages": [{"role": "user", "content": "Order no?"}]}))
            queue, prompts = list(answers), []

            def post(url, body, key):
                if "REPLY B:" in str(body.get("messages")):
                    prompts.append(body["messages"][0]["content"])
                    return {"content": [{"type": "text", "text": json.dumps(verdict)}]}
                return {"content": [{"type": "text", "text": queue.pop(0)}]}
            return quality_probe(bug, fixed, "anthropic-messages", "k", post), prompts

    def test_judge_sees_both_baseline_answers_and_the_fixed_one(self):
        q, prompts = self.probe(["LO-51907, wrong color", "LO-51907", "I don't know"],
                                {"stable_facts": "LO-51907", "baseline_consistent": True, "equivalent": False,
                                 "why": "B drops the order number"})
        self.assertIs(q["equivalent"], False)
        self.assertEqual(q["replies"], ["LO-51907, wrong color", "I don't know"])
        self.assertEqual(q["baseline_reply"], "LO-51907")
        self.assertIn("REPLY A2:\nLO-51907\n", prompts[0])

    def test_inconsistent_baseline_makes_the_probe_inconclusive(self):
        q, _ = self.probe(["1,470 euros", "2,870 euros", "1,140 euros"],
                          {"baseline_consistent": False, "equivalent": False, "why": "budgets differ"})
        self.assertIsNone(q["equivalent"])
        self.assertIn("baseline", q["why"])

if __name__ == "__main__":
    unittest.main()
