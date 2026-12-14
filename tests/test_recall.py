import json
from pathlib import Path
import tempfile
import unittest

from tests.helpers import make_finding
from hopt.recall import score_harness, source_files


def cand(cid, finding, rung=0, deep_of=()):
    return {"id": cid, "finding": finding, "rung": rung, "deep_of": list(deep_of)}


class RecallTests(unittest.TestCase):
    def test_hits_follow_the_judge_and_track_how_far_the_lead_got(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            right = make_finding(title="Plugin hook splits the system prompt", path="./src/prompt.ts")
            wrong = make_finding(title="Tool order is random", path="src/tools.ts")
            (out / "single").mkdir()
            (out / "single" / "candidates.json").write_text(json.dumps(
                [cand("s:1", right), cand("s:2", wrong), cand("s:3", wrong, rung=2)]))
            (out / "verify.json").write_text(json.dumps([{"candidate": "s:1", "verdict": "keep"}]))
            case = {"title": "rejoin system prompt after plugin hook", "note": "", "diff": "d",
                    "fix_files": source_files(["src/prompt.ts", "test/prompt.test.ts"])}

            def post(url, body, key):
                same = "Plugin hook" in body["messages"][0]["content"].split("LEAD")[1]
                return {"content": [{"type": "text", "text": json.dumps({"why": "w", "same_cause": same})}]}
            cache = {}
            result = score_harness(out, case, "k", post, cache)
            self.assertEqual(result["leads"], 2)
            self.assertTrue(result["detected"] and result["after_triage"] and result["after_verify"])
            self.assertTrue(next(r for r in result["rows"] if r["candidate"] == "s:1")["cites_fix_file"])
            self.assertEqual({k.split("#")[0] for k in cache}, {"s:1", "s:2"})
            self.assertEqual(source_files(["a/test/x.ts", "b.py"]), {"b.py"})

    def test_one_session_of_a_baseline_is_scored_on_its_own(self):
        from hopt.recall import leads
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            (out / "plain").mkdir()
            rows = [{**cand(f"p:{i}", make_finding()), "sessions": [s]} for i, s in
                    enumerate(["session-1", "session-1", "session-2"], 1)]
            (out / "plain" / "candidates.json").write_text(json.dumps(rows))
            self.assertEqual(sorted(leads(out, "plain", "session-1")), ["p:1", "p:2"])
            self.assertEqual(len(leads(out, "plain")), 3)

    def test_cost_matching_takes_the_shortest_session_prefix_that_reaches_the_target(self):
        from hopt.recall import cost_matched, leads
        costs = [("session-1", 1.0), ("session-2", 1.5), ("session-3", 1.2)]
        self.assertEqual(cost_matched(costs, 2.0), ({"session-1", "session-2"}, 2.5))
        self.assertEqual(cost_matched(costs, 0.5), ({"session-1"}, 1.0))
        self.assertEqual(cost_matched(costs, 99), ({"session-1", "session-2", "session-3"}, 3.7))
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            (out / "plain").mkdir()
            rows = [{**cand(f"p:{i}", make_finding()), "sessions": [s]} for i, s in
                    enumerate(["session-1", "session-2", "session-3"], 1)]
            (out / "plain" / "candidates.json").write_text(json.dumps(rows))
            self.assertEqual(sorted(leads(out, "plain", {"session-1", "session-3"})), ["p:1", "p:3"])

    def test_a_rerun_that_reuses_an_id_for_another_finding_is_judged_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            (out / "single").mkdir()
            case = {"title": "t", "note": "", "diff": "d", "fix_files": set()}
            calls = []

            def post(url, body, key):
                calls.append(1)
                return {"content": [{"type": "text", "text": json.dumps({"why": "w", "same_cause": False})}]}
            cache = {}
            for title in ("Compaction helper re-reads context", "Plan reminder moves to the newest message"):
                (out / "single" / "candidates.json").write_text(json.dumps([cand("s:2", make_finding(title=title))]))
                score_harness(out, case, "k", post, cache)
            score_harness(out, case, "k", post, cache)
            self.assertEqual(len(calls), 2)
            self.assertEqual(len(cache), 2)

    def test_baseline_leads_are_scored_from_its_own_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            (out / "plain").mkdir()
            (out / "plain" / "candidates.json").write_text(json.dumps([cand("p:1", make_finding(title="Plugin hook"))]))
            case = {"title": "t", "note": "", "diff": "d", "fix_files": {"agent.py"}}
            post = lambda url, body, key: {"content": [{"type": "text", "text": '{"why": "w", "same_cause": true}'}]}
            (out / "plain" / "session-1").mkdir()
            (out / "plain" / "session-1" / "usage.json").write_text('{"total_cost_usd": 1.25}')
            result = score_harness(out, case, "k", post, {}, mode="plain")
            self.assertEqual(result["detect_cost_usd"], 1.25)
            self.assertTrue(result["detected"] and result["after_triage"])
            self.assertFalse(result["after_verify"])


if __name__ == "__main__":
    unittest.main()
