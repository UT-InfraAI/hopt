import json
from pathlib import Path
import tempfile
import unittest

from tests.helpers import make_finding
from hopt.pilot import arm_reports, audit_rows, blind, score_case, verdicts


def cand(cid, rung=0, confidence="high", sessions=("session-1",)):
    return {"id": cid, "rung": rung, "sessions": list(sessions), "finding": make_finding(title=cid) | {"confidence": confidence}}


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


class PilotTests(unittest.TestCase):
    def setUp(self):
        self.runs = Path(tempfile.mkdtemp())

    def test_each_arm_reports_by_its_own_rule_with_its_detection_cost(self):
        wide = self.runs / "rq2-wide-a" / "cl-x"
        write(wide / "status.json", {"modes": {"wide+deep": "done"}})
        write(wide / "wide+deep" / "candidates.json",
              [cand("h1"), cand("h2", confidence="medium"), cand("h3", rung=2)])
        for f, usd in (("wide/session-1", 1.0), ("wide/moderator", 0.2), ("wide+deep/trace-1", 0.5)):
            write(wide / f / "usage.json", {"total_cost_usd": usd})
        plain = self.runs / "rq2-cachelint-plain" / "pl-cl-x"
        write(plain / "plain" / "candidates.json", [cand("p1"), cand("p2", sessions=("session-2",))])
        write(plain / "plain" / "session-1" / "usage.json", {"total_cost_usd": 0.9})
        write(wide / "wide" / "candidates.json", [cand("w1") | {"group": "g1"}, cand("w2") | {"group": "g2"}])
        self.assertIsNone(arm_reports("H", "cl-x", self.runs))  # one of two groups traced
        write(wide / "wide+deep" / "trace-1" / "result.json", {})
        write(wide / "wide+deep" / "trace-2" / "result.json", {})
        rows, cost = arm_reports("H", "cl-x", self.runs)
        self.assertEqual(([c["id"] for c in rows], cost), (["h1"], 1.7))
        rows, cost = arm_reports("B1", "cl-x", self.runs)
        self.assertEqual(([c["id"] for c in rows], cost), (["p1"], 0.9))
        self.assertIsNone(arm_reports("B2", "cl-x", self.runs))

    def test_blinding_hides_the_arm_and_keeps_the_key_apart(self):
        reports, arms = blind("cl-x", {"H": [cand("cl-x:wide+deep:1")], "B2": [cand("cl-x:plain-review:1")]})
        self.assertEqual({r["mode"] for r in reports}, {"report"})
        self.assertTrue(all("wide" not in r["id"] and "plain" not in r["id"] for r in reports))
        self.assertEqual(sorted(a["arm"] for a in arms.values()), ["B2", "H"])

    def test_scoring_counts_distinct_confirmed_causes_per_dollar_with_three_way_verdicts(self):
        out = self.runs / "rq2-pilot" / "cl-x"
        reports = [{"id": f"cl-x:report:{i}", "finding": make_finding()} for i in range(1, 6)]
        write(out / "report" / "candidates.json", reports)
        write(out / "arms.json", {"cl-x:report:1": {"arm": "H"}, "cl-x:report:2": {"arm": "H"},
                                  "cl-x:report:3": {"arm": "B2"}, "cl-x:report:4": {"arm": "B2"},
                                  "cl-x:report:5": {"arm": "B1"}})
        write(out / "detection_costs.json", {"H": 4.0, "B1": 1.0, "B2": 1.0})
        write(out / "verify.json", [{"candidate": "cl-x:report:1", "verdict": "keep"},
                                    {"candidate": "cl-x:report:2", "verdict": "keep"},
                                    {"candidate": "cl-x:report:3", "verdict": "keep"},
                                    {"candidate": "cl-x:report:4", "verdict": "reject"}])
        for i in range(1, 5):
            write(out / "verify" / f"candidate-{i}" / "usage.json", {"total_cost_usd": 0.25})
        write(out / "grouped.json", [{"id": "cl-x:report:1", "group": "g1"}, {"id": "cl-x:report:2", "group": "g1"},
                                     {"id": "cl-x:report:3", "group": "g1"}, {"id": "cl-x:report:4", "group": "g2"},
                                     {"id": "cl-x:report:5", "group": "g3"}])
        self.assertEqual(verdicts(out)["cl-x:report:5"], "unresolved")
        rows = score_case(out)
        self.assertEqual((rows["H"]["confirmed"], rows["H"]["distinct_confirmed"], rows["H"]["total_cost"]), (2, 1, 4.5))
        self.assertEqual(rows["H"]["per_dollar"], round(1 / 4.5, 4))
        self.assertEqual((rows["B2"]["distinct_confirmed"], rows["B2"]["wasted_screening"]), (1, 0.25))
        self.assertEqual((rows["B1"]["unresolved"], rows["B1"]["distinct_confirmed"]), (1, 0))
        audit = audit_rows(out)
        self.assertEqual(sorted(r["id"] for r in audit), [f"cl-x:report:{i}" for i in range(1, 5)])
        self.assertTrue(all(set(r) == {"id", "title", "mechanism", "evidence"} for r in audit))


if __name__ == "__main__":
    unittest.main()
