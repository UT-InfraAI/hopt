import json
from pathlib import Path
import tempfile
import unittest

from hopt import v1_eval


def report(root, arm, session, index, status, own=None, kind=None, title="t", **finding):
    folder = Path(root) / arm / session / f"{index:02d}"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "report.json").write_text(json.dumps({
        "index": index, "finding": {"title": title, "mechanism": f"mechanism of {title}", **finding},
        "status": status, "reason_kind": kind, "claims": {"own": own, "host": None, "basis_mismatch": False}}))
    return folder.parent


class ScoringTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        r = self.root
        # G: three sessions. A verified in two of them, B verified once, one false claim.
        g = {"s1": report(r, "G", "s1", 1, "verified", 30, title="A"),
             "s2": report(r, "G", "s2", 1, "verified", 25, title="A"),
             "s3": report(r, "G", "s3", 1, "rejected", 60, "saving", title="C")}
        report(r, "G", "s1", 2, "verified", 10, title="B")
        # V1a: three round-1 sessions plus a follow-up phase.
        v = {"s1": report(r, "V1a", "s1", 1, "verified", 20, title="A"),
             "s2": report(r, "V1a", "s2", 1, "verified", 15, title="D"),
             "s3": report(r, "V1a", "s3", 1, "verified", 12, title="E")}
        report(r, "V1a", "s3", 2, "rejected", None, "infrastructure", title="F")
        followup = report(r, "V1a", "followup", 1, "verified", None, title="G")
        self.arms = {"arms": {"G": {"kind": "baseline", "sessions": {k: str(p) for k, p in g.items()}},
                              "V1a": {"kind": "v1", "sessions": {k: str(p) for k, p in v.items()},
                                      "followup": str(followup)}}}
        (r / "arms.json").write_text(json.dumps(self.arms))
        listing, private = v1_eval.listing(r / "arms.json")
        self.listing, self.private = listing, private
        title_to_mechanism = {"A": "M-A", "B": "M-B", "C": "M-C", "D": "M-D", "E": "M-E", "F": "M-F", "G": "M-G"}
        self.mechanisms = {row["id"]: title_to_mechanism[row["title"]] for row in listing}

    def test_the_listing_hides_arms_and_sessions(self):
        self.assertEqual(len(self.listing), 9)
        for row in self.listing:
            self.assertEqual(set(row), {"id", "title", "mechanism"})
        self.assertNotIn("G/", json.dumps(self.listing))
        self.assertEqual(len(self.private), 9)

    def test_scores_follow_the_preregistered_rules(self):
        score = v1_eval.score(self.arms, self.private, self.mechanisms, interventions=[
            {"arm": "V1a", "session": "s3", "index": 2, "reason": "reran the capture by hand"}], known="M-A")
        g, v = score["arms"]["G"], score["arms"]["V1a"]
        self.assertEqual(g["verified_mechanisms"], ["M-A", "M-B"])
        self.assertEqual(g["false_claims"], 1)  # C claimed 60% and the replay found no saving
        self.assertEqual(v["false_claims"], 0)  # an infrastructure rejection is not a false claim
        self.assertEqual(g["expected_union"], {"1": 1.0, "2": 1.67, "3": 2.0})
        self.assertEqual(v["expected_union"]["3"], 3.0)
        self.assertEqual(g["known_found_in"], ["s1", "s2"])
        self.assertEqual(v["followup_added"], ["M-G"])
        self.assertEqual(v["interventions"], 1)
        self.assertEqual(v["auto_decided_share"], 0.8)  # 4 of 5 round-1 and follow-up findings without a human
        d1 = score["decisions"]["D1"]  # protocol v2: verified mechanisms per run, at the end of the pipeline
        self.assertEqual((d1["v1_mean"], d1["baseline_mean"], d1["lost"]), (4.0, 2.0, []))
        self.assertTrue(d1["keep"])  # +2 meets the registered +2, and nothing G verified twice was lost
        self.assertEqual(v["loop_added"], ["M-G"])  # its report names no Researcher origin
        self.assertFalse(score["decisions"]["D2"]["keep"])  # one loop-raised mechanism is below 2

    def test_a_mechanism_verified_by_two_baseline_sessions_and_missed_by_v1_is_a_loss(self):
        mechanisms = {k: ("M-X" if v == "M-A" else v) for k, v in self.mechanisms.items()}
        for row in self.listing:  # V1's A becomes a different mechanism, so V1 misses M-A entirely
            if self.private[row["id"]]["arm"] == "V1a" and row["title"] == "A":
                mechanisms[row["id"]] = "M-other"
        score = v1_eval.score(self.arms, self.private, mechanisms)
        self.assertEqual(score["decisions"]["D1"]["lost"], ["M-X"])


class ProtocolV2Tests(unittest.TestCase):
    """End-of-pipeline counting: Executor reports carry their origin, replications map to their mechanisms."""

    def test_reproduction_rejections_origins_and_replications_are_counted(self):
        r = Path(tempfile.mkdtemp())
        g = report(r, "G", "s1", 1, "rejected", 30, "reproduction", title="claimed but not reproduced")
        follow = report(r, "V1", "followup", 4, "verified", title="from a Researcher", origin="r01-explore-s2")
        report(r, "V1", "followup", 7, "verified", title="raised by Synthesis", origin="r02-synthesize-A")
        rep = r / "V1" / "replication"
        for index, source, status, kind in ((5, follow / "04" / "report.json", "verified", None),
                                            (8, follow / "07" / "report.json", "rejected", "saving")):
            (rep / f"{index:02d}").mkdir(parents=True)
            (rep / f"{index:02d}" / "report.json").write_text(json.dumps({
                "index": index, "finding": {"title": "x", "mechanism": "x", "source_report": str(source)},
                "status": status, "reason_kind": kind, "claims": {"own": None, "host": None,
                                                                   "basis_mismatch": False}}))
        arms = {"arms": {"G": {"kind": "baseline", "sessions": {"s1": str(g)}},
                         "V1": {"kind": "v1", "sessions": {}, "followup": str(follow), "replication": [str(rep)]}}}
        (r / "arms.json").write_text(json.dumps(arms))
        listing, private = v1_eval.listing(r / "arms.json")
        mechanisms = {row["id"]: {"claimed but not reproduced": "M1", "from a Researcher": "M2",
                                  "raised by Synthesis": "M3"}[row["title"]] for row in listing}
        score = v1_eval.score(arms, private, mechanisms)
        self.assertEqual(score["arms"]["G"]["false_claims"], 1)  # a 30% claim that did not even reproduce
        v = score["arms"]["V1"]
        self.assertEqual(v["loop_added"], ["M3"])
        self.assertEqual(v["replication"], {"contested": 1, "replicated": 1})
        self.assertEqual(v["replicated_mechanisms"], ["M2"])
        self.assertEqual(v["conversion"], 0.5)


if __name__ == "__main__":
    unittest.main()
