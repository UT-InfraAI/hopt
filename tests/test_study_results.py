import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import io
import hashlib
import os
import subprocess

from hopt import study_results


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value if isinstance(value, str) else json.dumps(value))


def diff(source_line, test_line="+x"):
    return (f"diff --git a/src/a.ts b/src/a.ts\n--- a/src/a.ts\n+++ b/src/a.ts\n@@ -1 +1 @@\n-old\n+{source_line}\n"
            f"diff --git a/test/a.test.ts b/test/a.test.ts\n--- a/test/a.test.ts\n+++ b/test/a.test.ts\n@@ -1 +1 @@\n{test_line}\n")


FORMAT_OK = {"workload": {"ok": True}, "patch": {"ok": True}, "required_files": {f"f{i}": True for i in range(5)}}


def stage(sub, api, **extra):
    return {"status": "closed", "spent": {"sub": sub, "api": api}, "elapsed_seconds": 100.0, "active_seconds": 90.0,
            "paused_seconds": 10.0, "cap_bound": False, "stop": "", **extra}


class StudyResultsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.root = self.tmp / "study"
        self.cfg = {"root": str(self.root), "harness": "h", "repo": str(self.tmp / "repo")}
        # C: two items with the same source change (they differ only in tests), one without a package.
        # A: one ready item. B: three items, one per mechanism.
        self.items = {
            "C": [("c1", "ready", "one", "+t1", 10.0), ("c2", "ready", "one", "+t2", 40.0), ("c3", "incomplete", None, "", None)],
            "A": [("finding-1", "ready", "two", "+t", 20.0)],
            "B": [("finding-1", "ready", "two", "+u", 25.0), ("loop:5", "incomplete", "three", "+t", None),
                  ("loop:6", "ready", "four", "+t", 30.0)]}
        for arm, items in self.items.items():
            rows = []
            for source, outcome, change, test, claim in items:
                package = f"work/{source.replace(':', '-')}" if change else ""
                if change:
                    save(self.root / arm / "production" / "submission" / package / "patch.diff", diff(change, test))
                rows.append({"source_id": source, "title": source, "mechanism": "m", "outcome": outcome,
                             "package": package, "scope": "", "limitations": "", "claimed_saving_pct": claim,
                             **({"provenance": {"kind": "loop-harvest"}} if source.startswith("loop") else {})})
            save(self.root / arm / "production" / "submission.json", {"items": rows})
        save(self.root / "C" / "stage.json", stage(100.0, 9.0, cap_bound=True))
        save(self.root / "discovery" / "stage.json", stage(5.0, 0.5))
        save(self.root / "A" / "stage.json", stage(2.0, 0.0))

    def close_b(self):
        save(self.root / "B" / "stage.json", stage(50.0, 4.0))

    def assess(self):
        # fid: (arm, index, outcome, checks, attribution kind, measured saving, generations)
        rows = {"F001": ("C", 1, "ready", {}, "end_to_end", 12.0, {"m4": 12.0, "m5": 3.0}),
                "F002": ("C", 2, "incomplete", {"infrastructure": "OSError: x"}, "end_to_end", None, None),
                "F003": ("C", 3, "incomplete", {}, "end_to_end", None, None),
                "F004": ("A", 1, "ready", {}, "inherited_discovery_exact", 18.0, None),
                "F005": ("B", 1, "ready", {}, "inherited_discovery_exact", 22.0, None),
                "F006": ("B", 2, "budget-unknown", {**FORMAT_OK, "budget_limited": "refused"}, "arm_produced", None, None),
                "F007": ("B", 3, "incomplete", {"rerun": {"ok": False, "detail": "x"}}, "arm_produced", None, None)}
        identity = {}
        for fid, (arm, index, outcome, checks, kind, saving, gens) in rows.items():
            source = self.items[arm][index - 1][0]
            identity[fid] = {"family": arm, "index": index, "source_id": source, "ready": outcome == "ready",
                             "outcome": outcome, "attribution": {"kind": kind, "discovery_ids": []}, "provenance": None}
            measurement = None if saving is None else {"saving_pct": saving, **({"generations": {
                m: {"saving_pct": s} for m, s in gens.items()}} if gens else {})}
            save(self.root / "anonymous-outputs" / fid / "report.json",
                 {"finding": {"title": fid, "mechanism": "m"}, "status": "prepared", "checks": checks,
                  "measurement": measurement})
        save(self.root / "assessment-private" / "identity.json", identity)
        save(self.root / "assessment-private" / "claim-accuracy.json", [
            {"fid": "F001", "family": "C", "claimed_saving_pct": 10.0, "measured_saving_pct": 12.0, "gap_points": -2.0},
            {"fid": "F002", "family": "C", "claimed_saving_pct": 40.0, "measured_saving_pct": None, "gap_points": None},
            {"fid": "F003", "family": "C", "claimed_saving_pct": None, "measured_saving_pct": None, "gap_points": None},
            {"fid": "F005", "family": "B", "claimed_saving_pct": 25.0, "measured_saving_pct": 15.0, "gap_points": 10.0}])
        save(self.root / "assessment-private" / "A" / "api-ledger.jsonl",
             json.dumps({"request_id": "r", "cost_usd": 0.25}) + "\n")
        save(self.root / "assessment-private" / "audit-key.json", {"A001": {"fid": "F007", "ready": False}})
        save(self.root / "anonymous-grouping" / "proposed-map.json",
             {"F001": "M1", "F002": "M1", "F003": "M2", "F004": "M3", "F005": "M3", "F006": "M4", "F007": "M5"})

    def run_harness(self, **kw):
        return study_results.harness(self.cfg, **kw)

    def packet(self, approved=True, corrections=None, mapping=None, required=("A001",)):
        value = {"mechanism_map": mapping if mapping is not None else str(self.root / "anonymous-grouping/proposed-map.json"),
                 "required_audit_ids": list(required), "approved_by_user": approved, "corrections": corrections or {}}
        save(self.root / "human-adjudication-packet.json", value)
        return value

    GROUPS = {"G1": ["F001", "F002", "F003"], "G2": ["F004", "F005"], "G3": ["F006"], "G4": ["F007"]}

    def gated(self, **kw):
        self.close_b()
        self.assess()
        return self.adjudicated(**kw)

    def adjudicated(self, **kw):
        return self.run_harness(adjudication={"approved_by_user": True, "mechanism_map": self.GROUPS,
                                              "corrections": {"A001": "ready"}, "required_audit_ids": ["A001"]}, **kw)

    def test_source_change_ignores_tests_and_reads_hunks(self):
        fallback = study_results._fallback_source_change
        self.assertEqual(fallback(diff("same", "+t1")), fallback(diff("same", "+t2")))
        self.assertNotEqual(fallback(diff("same")), fallback(diff("other")))
        # a removed line that starts with "-- " inside a hunk is content, not a header
        sql = "diff --git a/x.sql b/x.sql\n--- a/x.sql\n+++ b/x.sql\n@@ -1 +1 @@\n"
        self.assertNotEqual(fallback(sql + "--- comment\n+new\n"), fallback(sql + "+new\n"))
        self.assertIsNone(fallback("diff --git a/test/x.ts b/test/x.ts\n--- a/test/x.ts\n+++ b/test/x.ts\n@@ -1 +1 @@\n+t\n"))
        self.assertIsNone(study_results.source_change(self.tmp / "missing.diff"))

    def test_source_change_uses_the_study_definition(self):
        patch = self.tmp / "a.diff"
        patch.write_text(diff("same"))
        seen = []
        with mock.patch("hopt.study.source_change_sha256", create=True, new=lambda text: seen.append(text) or "S" * 64):
            self.assertEqual(study_results.source_change(patch), "S" * 64)
            self.assertEqual(study_results.source_change_definition(), "hopt.study.source_change_sha256")
            self.assertEqual(self.run_harness()["gates"]["source_change_definition"], "hopt.study.source_change_sha256")
        self.assertEqual(seen[0], diff("same"))

    def test_before_assessment_everything_judged_is_null_and_provisional(self):
        r = self.run_harness()
        self.assertEqual((r["status"], r["mode"]), ("provisional", "pre-gate"))
        self.assertIsNone(r["M1"]["value"])
        self.assertIn("assess has not run", r["M1"]["why"])
        self.assertIsNone(r["M2"]["value"])
        totals = r["blinded_totals"]
        # C's first two items share one source change; A's and B's finding-1 share another; no-package items stand alone
        self.assertEqual((totals["grouping"], totals["submitted_items"], totals["mechanisms"]), ("fallback", 7, 5))
        self.assertEqual(r["M8"]["A"]["sub_usd"], 7.0)
        self.assertEqual(r["M8"]["A"]["continuation_only"]["total_usd"], 2.0)
        self.assertIsNone(r["M8"]["B"]["value"])
        for flag in ("B_not_closed", "C_cap_bound", "version_unrecorded", "leak_scan_missing"):
            self.assertIn(flag, r["validity_flags"])
        self.assertIsNone(r["M6"]["value"])

    def test_pre_gate_shows_no_arm_outcome_until_an_approved_adjudication(self):
        self.close_b()
        self.assess()
        self.packet(approved=False, corrections={"A001": "ready"})
        for r in (self.run_harness(), self.run_harness(adjudication={"approved_by_user": True, "mechanism_map": self.GROUPS},
                                                       force_pre_gate=True)):
            self.assertEqual(r["mode"], "pre-gate")
            for name in ("M1", "M2", "M3", "M4", "M5", "M6", "M7"):
                self.assertIsNone(r[name]["value"], name)
                self.assertIn("pre-gate", r[name]["why"])
            self.assertNotIn("items", r)
            self.assertNotIn("map", r["mechanisms"])
            self.assertEqual(r["mechanisms"]["corrections_applied"], {})
            self.assertIsNone(r["M8"]["B"]["usd_per_ready_mechanism"]["value"])
            self.assertEqual(r["M8"]["B"]["total_usd"], 59.5)  # cost is not an outcome
            self.assertEqual(r["M9"]["B"]["value"], None)
            text = json.dumps(r)
            self.assertNotIn("finding-1", text)
            self.assertNotIn('"arm"', text)
            # counts only: budget-unknown ids beside per-arm cap_bound would let a reader infer an item's arm
            budget = r["validity"]["assessment_budget_unknown"]
            self.assertEqual((budget["value"], budget["ids"]), (1, None))
            self.assertNotIn("F006", text)
        totals = r["blinded_totals"]
        self.assertEqual((totals["grouping"], totals["assessed_items"], totals["mechanisms"], totals["ready_mechanisms"]),
                         ("proposed", 7, 5, 2))
        self.assertEqual(totals["assessed_outcomes"], {"budget-unknown": 1, "incomplete": 3, "ready": 3})
        self.assertIn("correction(s) present but not applied", " ".join(self.run_harness()["notes"]))

    def test_unblind_provisional_is_item_level_and_logged(self):
        self.close_b()
        self.assess()
        r = self.run_harness(unblind=True)
        self.assertEqual((r["mode"], r["status"]), ("unblinded-provisional", "provisional"))
        self.assertEqual(r["M2"]["C"]["precision"]["value"], 0.5)
        self.assertEqual(r["M6"]["C"]["all"]["mean_signed_gap"], -2.0)
        for name in ("M1", "M3", "M4", "M5", "M7"):
            self.assertIn("approved human mechanism map", r[name]["why"])
        self.assertIn("approved human mechanism map", r["M2"]["B"]["submitted_mechanisms"]["why"])
        self.assertIn("time", r["gates"]["unblind_provisional"])
        config, out = self.tmp / "c.json", self.tmp / "o"
        save(config, self.cfg)
        with mock.patch("sys.stderr", new=io.StringIO()) as err:
            self.assertEqual(study_results.main([str(config), "--out", str(out), "--unblind-provisional"]), 0)
        self.assertIn("UNBLINDED", err.getvalue())
        self.assertEqual(len((out / "unblind-log.jsonl").read_text().splitlines()), 1)
        self.assertIn("UNBLINDED BEFORE THE HUMAN GATES", (out / "results.md").read_text())
        with self.assertRaises(SystemExit), mock.patch("sys.stderr", new=io.StringIO()):
            study_results.main([str(config), "--pre-gate", "--unblind-provisional"])

    def test_gated_metrics(self):
        novelty = {"G4": {"status": "novel", "url": "https://example.invalid"}, "G1": "novel",
                   "F005": {"status": "known-upstream", "url": "https://example.invalid/1", "created_at": "2025-06-01"}}
        with mock.patch.object(study_results, "novelty_cutoff", return_value={"value": "2026-01-01T00:00:00+00:00"}):
            r = self.gated(novelty=novelty)
        self.assertEqual((r["mode"], r["mechanisms"]["source"]), ("gated", "human"))
        self.assertEqual(r["mechanisms"]["corrections_applied"], {"F007": "ready"})
        m1 = r["M1"]
        self.assertEqual((m1["C"]["ids"], m1["A"]["ids"], m1["B"]["ids"]), (["G1"], ["G2"], ["G2", "G4"]))
        self.assertEqual((m1["B_minus_A"]["ids"], m1["B_and_A"]["ids"], m1["C_minus_AB"]["ids"]), (["G4"], ["G2"], ["G1"]))
        precision = r["M2"]["C"]["precision"]
        self.assertEqual((precision["numerator"], precision["denominator"], precision["value"]), (1, 2, 0.5))
        self.assertEqual(r["M2"]["C"]["cells"]["ready->incomplete"]["ids"], ["F002"])
        self.assertEqual(r["M2"]["B"]["submitted_items"]["by_provenance"], {"agent": 1, "loop-harvest": 2})
        self.assertEqual(r["M2"]["B"]["submitted_mechanisms"]["value"], 3)
        m3 = r["M3"]
        self.assertEqual(m3["C"]["not_judged"]["ids"], ["F002"])
        self.assertEqual(sorted(m3["B"]["not_judged"]["reasons"]["F006"]), ["budget-unknown", "checks.budget_limited"])
        self.assertEqual(m3["B"]["m1_range"], {"lower": 2, "upper": 3, "upper_adds_mechanisms": ["G3"]})
        self.assertEqual(m3["C"]["m1_range"]["upper"], 1)
        m4 = r["M4"]
        self.assertEqual((m4["B"]["from_discovery"]["ids"], m4["B"]["new"]["ids"]), (["G2"], ["G4"]))
        self.assertEqual(m4["B"]["arm_increment"]["value"], 1)
        self.assertEqual((m4["A"]["from_discovery"]["ids"], m4["A"]["new"]["value"]), (["G2"], 0))
        self.assertEqual(m4["B_vs_A_from_discovery"]["both"]["ids"], ["G2"])
        self.assertEqual(m4["C"]["end_to_end"]["ids"], ["G1"])
        self.assertEqual(m4["B"]["ready_item_kinds"], {"arm_produced": 1, "inherited_discovery_exact": 1})
        self.assertEqual((r["M5"]["B"]["ids"], r["M5"]["A"]["value"], r["M5"]["C"]["ids"]), (["G4"], 0, ["G1"]))
        c = r["M6"]["C"]["all"]
        self.assertEqual((c["rows"], c["with_claim"], c["with_both"], c["coverage"]["value"]), (3, 2, 1, 0.5))
        self.assertEqual(c["within_5_points"]["ids"], ["F001"])
        self.assertEqual(r["M7"]["C"]["by_mechanism"]["G1"]["min_generation_saving_pct"], 3.0)
        self.assertEqual(r["M8"]["B"]["usd_per_ready_mechanism"]["value"], 29.75)
        self.assertEqual(r["M8"]["assessment_api_usd"]["A"]["value"], 0.25)
        self.assertIsNone(r["M8"]["assessment_api_usd"]["B"]["value"])
        self.assertIn("assessment_budget_unknown", r["validity_flags"])
        self.assertEqual(r["status"], "final")  # validity flags are not missing inputs
        self.assertEqual(r["items"][0]["mechanism"], "G1")
        with self.assertRaisesRegex(study_results.GateError, "neither an approved mechanism nor a fid: G9"):
            self.gated(novelty={"G9": "novel"})

    def test_mechanism_level_attribution_does_not_favor_a_resubmitted_variant(self):
        self.close_b()
        self.assess()
        identity = json.loads((self.root / "assessment-private/identity.json").read_text())
        identity["F004"]["attribution"]["kind"] = "inherited_discovery_same_patch"
        identity["F007"].update(outcome="ready", attribution={"kind": "arm_produced", "discovery_ids": []})
        identity["F005"].update(outcome="incomplete")
        save(self.root / "assessment-private/identity.json", identity)
        # B re-submitted the discovery mechanism with one added comment (F007) next to the inherited copy (F005)
        r = self.run_harness(adjudication={"approved_by_user": True, "required_audit_ids": [],
                                           "mechanism_map": {"G1": ["F001", "F002", "F003"], "G2": ["F004", "F005", "F007"],
                                                             "G3": ["F006"]}})
        self.assertEqual(r["M4"]["B"]["from_discovery"]["ids"], ["G2"])
        self.assertEqual((r["M4"]["B"]["arm_increment"]["value"], r["M4"]["A"]["arm_increment"]["value"]), (0, 0))

    def test_m3_upper_counts_only_well_formed_packages_blocked_by_a_not_judged_cause(self):
        units = [{"arm": "B", "mechanism": m, "final": f, "package": p, "checks": c, "provenance": None, "id": m}
                 for m, f, p, c in (("nopkg", "budget-unknown", False, {"budget_limited": "x"}),
                                    ("bad", "incomplete", True, {"infrastructure": "x", "required_files": {}}),
                                    ("merit", "budget-unknown", True, {**FORMAT_OK, "budget_limited": "x",
                                                                       "rerun": {"ok": False}}),
                                    ("judged", "incomplete", True, {**FORMAT_OK, "tests": {"returncode": 1}}),
                                    ("good", "budget-unknown", True, {**FORMAT_OK, "budget_limited": "x"}))]
        ready = {"C": set(), "A": set(), "B": set()}
        self.assertEqual(study_results.m3(units, ready)["B"]["m1_range"],
                         {"lower": 0, "upper": 1, "upper_adds_mechanisms": ["good"]})

    def test_approved_map_must_hold_every_fid_exactly_once(self):
        self.close_b()
        self.assess()
        bad = {"missing: F006, F007": {"G1": ["F001", "F002", "F003", "F004", "F005"]},
               "unknown: F999": {**self.GROUPS, "G9": ["F999"]},
               "in more than one group: F002": {**self.GROUPS, "G5": ["F002"]}}
        for message, mapping in bad.items():
            with self.assertRaisesRegex(study_results.GateError, message):
                self.run_harness(adjudication={"approved_by_user": True, "mechanism_map": mapping})
        path = self.tmp / "map.json"
        path.write_text('{"F001": "G1", "F001": "G2"}')
        with self.assertRaisesRegex(study_results.GateError, "duplicate key"):
            self.run_harness(adjudication={"approved_by_user": True, "mechanism_map": str(path)})
        config, adj = self.tmp / "c.json", self.tmp / "adj.json"
        save(config, self.cfg)
        save(adj, {"approved_by_user": True, "mechanism_map": {"G1": ["F001"]}})
        with mock.patch("sys.stderr", new=io.StringIO()) as err:
            self.assertEqual(study_results.main([str(config), "--adjudication", str(adj)]), 2)
        self.assertIn("missing: F002", err.getvalue())
        self.packet(approved=True, mapping={"G1": ["F001"]})  # the study's own packet is checked the same way
        with self.assertRaisesRegex(study_results.GateError, "missing"):
            self.run_harness()

    def test_corrections_only_for_required_audit_ids_with_valid_outcomes(self):
        self.close_b()
        self.assess()
        save(self.root / "assessment-private/audit-key.json", {"A001": {"fid": "F007"}, "A002": {"fid": "F003"}})
        cases = {"A999: not an audit id": {"A999": "refuted"}, "Fxyz: not an audit id": {"Fxyz": "ready"},
                 "A002 is not in required_audit_ids": {"F003": "ready"}, "is not one of": {"A001": "great"}}
        for message, corrections in cases.items():
            self.packet(corrections=corrections, mapping=self.GROUPS)
            with self.assertRaisesRegex(study_results.GateError, message):
                self.run_harness()
        self.packet(corrections={"F007": "ready"}, mapping=self.GROUPS)
        self.assertEqual(self.run_harness()["mechanisms"]["corrections_applied"], {"F007": "ready"})
        with self.assertRaisesRegex(study_results.GateError, "no required_audit_ids"):
            (self.root / "human-adjudication-packet.json").unlink()
            self.run_harness(adjudication={"approved_by_user": True, "mechanism_map": self.GROUPS,
                                           "corrections": {"A001": "ready"}})

    def test_gate_inputs_are_hashed_and_a_differing_packet_is_noted(self):
        self.close_b()
        self.assess()
        packet = self.packet(approved=False)
        config, adj, novelty = self.tmp / "c.json", self.tmp / "adj.json", self.tmp / "novelty.json"
        save(config, self.cfg)
        save(adj, {"approved_by_user": True, "mechanism_map": self.GROUPS, "corrections": {"A001": "ready"}})
        save(novelty, {"G4": "novel"})
        out = self.tmp / "o"
        self.assertEqual(study_results.main([str(config), "--adjudication", str(adj), "--novelty", str(novelty),
                                             "--out", str(out)]), 0)
        r = json.loads((out / "results.json").read_text())["harnesses"][0]
        sha = lambda p: hashlib.sha256(Path(p).read_bytes()).hexdigest()  # noqa: E731
        gates = r["gates"]
        self.assertEqual(gates["adjudication"]["sha256"], sha(adj))
        self.assertEqual(gates["novelty"]["sha256"], sha(novelty))
        self.assertEqual(gates["packet"]["sha256"], sha(self.root / "human-adjudication-packet.json"))
        self.assertEqual(gates["mechanism_map"]["source"], "inline")
        self.assertIn("computed_at", gates)
        self.assertIn("differs from --adjudication", " ".join(r["notes"]))
        self.assertEqual(r["M1"]["B"]["ids"], ["G2", "G4"])  # the explicit file was used
        save(self.root / "human-adjudication-packet.json", {**packet, "approved_by_user": True})
        r = self.run_harness()
        self.assertEqual(r["gates"]["mechanism_map"]["sha256"], sha(self.root / "anonymous-grouping/proposed-map.json"))

    def test_loop_internal_counts(self):
        inv = self.root / "B" / "inv"
        p1, p2 = inv / "assignments" / "x1" / "patch.diff", inv / "assignments" / "x2" / "patch.diff"
        save(p1, diff("one"))
        save(p2, diff("one", "+other test"))
        records = [
            {"id": "R1", "type": "variant", "assignment": "r01-execute-A1", "body": {"patch": str(p1)}, "links": {}},
            {"id": "R2", "type": "observation", "assignment": "followup", "links": {"about": ["R1"]},
             "body": {"status": "verified", "reason_kind": None, "report": ""}},
            {"id": "R3", "type": "variant", "assignment": "followup", "links": {},
             "body": {"patch": str(p1), "verified": True}},
            {"id": "R4", "type": "observation", "assignment": "replication", "links": {"about": ["R3"]},
             "body": {"status": "rejected", "replication": "inconclusive", "reason_kind": "patch"}},
            {"id": "R5", "type": "observation", "assignment": "replication-a2", "links": {"about": ["R3"]},
             "body": {"status": "verified", "replication": "conditional", "reason_kind": None}},
            {"id": "R6", "type": "question", "assignment": "replication-a2", "links": {},
             "body": {"summary": "Remove the loss under cold for: x", "rationale": ""}},
            {"id": "R7", "type": "variant", "assignment": "r02-execute-A1", "body": {"patch": str(p2)}, "links": {}},
            {"id": "R8", "type": "observation", "assignment": "followup", "links": {"about": ["R7"]},
             "body": {"status": "rejected", "reason_kind": "unmeasurable", "report": ""}},
            {"id": "R9", "type": "variant", "assignment": "followup", "links": {},
             "body": {"patch": str(p2), "verified": True}},
            {"id": "R10", "type": "question", "assignment": "followup", "links": {},
             "body": {"summary": "Measure on a second thinking regime: x", "rationale": ""}},
            {"id": "R11", "type": "failure", "assignment": "followup", "links": {},
             "body": {"summary": "x", "class": "infrastructure"}}]
        save(inv / "records.jsonl", "\n".join(json.dumps(r) for r in records) + "\n{partial")
        m = study_results.m9(self.root, "B")
        self.assertEqual((m["variant_records"], m["verified_variants"]), (4, 2))
        self.assertEqual((m["distinct_patches"], m["distinct_source_changes"]), (2, 1))
        self.assertEqual(m["verification_verdicts"]["raw"], {"rejected/unmeasurable": 1, "verified/-": 1})
        self.assertEqual(m["replication"]["raw_attempts"], 2)
        self.assertEqual(m["replication"]["per_verified_variant"], {"conditional": 1, "not run": 1})
        self.assertEqual(m["replication"]["per_distinct_patch"], {"conditional": 1, "not run": 1})
        self.assertEqual(m["followup_questions"]["remove_loss"]["ids"], ["R6"])
        self.assertEqual(m["followup_questions"]["second_regime"]["value"], 1)
        self.assertEqual(m["infrastructure_or_unmeasurable"]["ids"], ["R11", "R8"])
        self.assertIsNone(study_results.m9(self.root, "C")["value"])

    def test_validity_versions_leaks_and_stopped_arms(self):
        save(self.root / "B" / "stage.json", stage(50.0, 4.0, stopped_by="AgentProcessError", refusals={"accounting": 2},
                                                   version_drift_during_stage=["hopt.commit"],
                                                   rounds={"run": 8, "ceiling": 8, "exhausted": True}))
        save(self.root / "version.json", {})
        rows = [{"stage": "C", "hopt_commit": "a", "tree_sha256": "t", "differences": []},
                {"stage": "A", "hopt_commit": "b", "tree_sha256": "t", "differences": ["x"], "refused": True}]
        save(self.root / "stage-versions.jsonl", "\n".join(map(json.dumps, rows)) + "\n")
        out = self.tmp / "out"
        save(out / "leaks.json", {"arms": {"B": {"hits": [{"severity": "content"}]}, "A": {"hits": [{"severity": "suspect"}]}}})
        flags, detail = study_results.validity(self.root, out, [])
        self.assertNotIn("version_mixed", flags)  # the refused start ran nothing
        self.assertNotIn("version_changes_accepted", flags)
        for flag in ("leak_content", "leak_suspect", "B_stopped_AgentProcessError", "B_accounting_refusals",
                     "B_version_drift_during_stage", "B_rounds_exhausted"):
            self.assertIn(flag, flags)
        self.assertEqual(detail["leaks"]["content_hits_in"], ["B"])
        self.assertNotIn("B_rounds_exhausted", detail["voiding"])
        self.assertIn("B_stopped_AgentProcessError", detail["voiding"])
        rows[1].pop("refused")
        rows.append({"stage": "B", "hopt_commit": "a", "tree_sha256": "t", "accepted": True})
        save(self.root / "stage-versions.jsonl", "\n".join(map(json.dumps, rows)) + "\n")
        flags, _ = study_results.validity(self.root, out, [])
        self.assertIn("version_mixed", flags)
        self.assertIn("version_changes_accepted", flags)
        m8 = study_results.m8(self.root, None)
        self.assertEqual(m8["B"]["rounds"], {"run": 8, "ceiling": 8, "exhausted": True})
        self.assertEqual(m8["stages"]["B"]["stopped_by"], "AgentProcessError")

    def test_main_cross_harness_clean_only_and_keyed_inputs(self):
        self.close_b()
        self.assess()
        other = self.tmp / "other"
        cfg2 = {"root": str(other), "harness": "h2"}
        save(other / "C" / "stage.json", stage(1, 0))
        paths = [self.tmp / "c1.json", self.tmp / "c2.json"]
        save(paths[0], self.cfg)
        save(paths[1], cfg2)
        novelty = self.tmp / "novelty.json"
        save(novelty, {"F004": "novel"})
        with mock.patch("sys.stderr", new=io.StringIO()) as err:
            self.assertEqual(study_results.main([*map(str, paths), "--novelty", str(novelty)]), 2)
        self.assertIn("{'harnesses'", err.getvalue())
        save(novelty, {"harnesses": {"h": {"F004": "novel"}}})
        adj = self.tmp / "adj.json"
        save(adj, {"harnesses": {"h": {"approved_by_user": True, "mechanism_map": self.GROUPS}}})
        out = self.tmp / "o"
        self.assertEqual(study_results.main([*map(str, paths), "--novelty", str(novelty), "--adjudication", str(adj),
                                             "--out", str(out)]), 0)
        report = json.loads((out / "results.json").read_text())
        self.assertEqual(report["status"], "provisional")
        signs = report["cross_harness"]["sign_counts"]
        self.assertEqual(signs["all"]["B_vs_A"]["="]["ids"], ["h"])
        self.assertEqual(signs["all"]["B_vs_A"]["n/a"]["ids"], ["h2"])
        self.assertEqual(signs["clean_only"]["B_vs_A"]["="]["ids"], [])  # h has no leak scan and no version record
        self.assertIn("leak_scan_missing", report["cross_harness"]["excluded_from_clean"]["h"])
        self.assertEqual(report["harnesses"][0]["M5"]["A"]["ids"], ["G2"])
        self.assertIn("No p-values", (out / "results.md").read_text())
        self.assertIn("clean_only", (out / "results.md").read_text())
        self.assertEqual(report["cross_harness"]["validity_flags"], [])  # neither records a version: not mixed
        # Harnesses frozen on different HOpt versions: flagged and listed with the table, nothing excluded.
        save(self.root / "version.json", {"hopt": {"commit": "a" * 40, "tree_sha256": "t1"}})
        save(other / "version.json", {"hopt": {"commit": "b" * 40, "tree_sha256": "t2"}})
        self.assertEqual(study_results.main([*map(str, paths), "--out", str(out)]), 0)
        crossed = json.loads((out / "results.json").read_text())["cross_harness"]
        self.assertEqual(crossed["validity_flags"], ["cross_harness_version_mixed"])
        self.assertEqual(crossed["versions"]["h2"], {"hopt_commit": "b" * 40, "tree_sha256": "t2"})
        self.assertEqual(len(crossed["table"]), 2)
        self.assertIn("cross_harness_version_mixed", (out / "results.md").read_text())
        with mock.patch("sys.stdout", new=io.StringIO()) as stdout:
            study_results.main([str(paths[0])])
        self.assertEqual(json.loads(stdout.getvalue())["harnesses"][0]["harness"], "h")
        self.assertFalse((self.root / "results.json").exists())


    def measured(self, fid, head, flags):
        path = self.root / "anonymous-outputs" / fid / "report.json"
        report = json.loads(path.read_text())
        report["measurement"] = {"saving_pct": 10.0, "headline_model": head, "generations": {
            m: {"saving_pct": 10.0, **({} if f is None else {"below_min_prefix": f})} for m, f in flags.items()}}
        save(path, report)

    def test_below_min_prefix_mechanisms_are_reported_separately(self):
        self.close_b()
        self.assess()
        self.measured("F001", "m4", {"m4": True, "m5": False})  # C, G1: flagged on its headline generation
        self.measured("F004", "m5", {"m4": True, "m5": False})  # A, G2: its headline generation is not flagged
        self.measured("F005", "m4", {"m4": True, "m5": None})  # B, G2: flagged
        r = self.adjudicated()  # F007 (B, G4, ready by correction) has no measurement: unknown
        flags = r["M1"]["below_min_prefix"]
        self.assertEqual(flags["C"]["flagged"]["ids"], ["G1"])
        self.assertEqual((flags["A"]["flagged"]["value"], flags["A"]["unknown"]["value"]), (0, 0))
        self.assertEqual((flags["B"]["flagged"]["ids"], flags["B"]["unknown"]["ids"]), (["G2"], ["G4"]))
        self.assertEqual(flags["B"]["without_flagged"]["ids"], ["G4"])
        self.assertEqual(r["M1"]["B"]["value"], 2)  # the flag never changes the point value
        m7 = r["M7"]["B"]["by_mechanism"]["G2"]
        self.assertEqual(m7["below_min_prefix"], {"F005": {"m4": True, "m5": None}})
        self.assertEqual(m7["headline_below_min_prefix"], {"F005": True})
        self.assertEqual(r["cost_matched"]["B"]["M1_without_below_min_prefix"], 1)
        text = study_results.markdown([r], study_results.cross([r]))
        self.assertIn("| M1 below-min-prefix flagged | 1 | 0 | 1 |", text)
        # Every ready item of the arm must be flagged; a measurement without the field reads as unknown.
        unit = lambda mech, flag, final="ready": {"arm": "B", "mechanism": mech, "final": final,  # noqa: E731
                                                  "measurement": None if flag == "none" else {"below_min_prefix": flag}
                                                  if flag is not None else {"saving_pct": 1.0}}
        out, _ = study_results.m1([unit("X", True), unit("X", False), unit("Y", True), unit("Y", None),
                                   unit("Z", True), unit("Z", "none", "incomplete")])
        b = out["below_min_prefix"]["B"]
        self.assertEqual((b["flagged"]["ids"], b["unknown"]["ids"], b["without_flagged"]["ids"]),
                         (["Z"], ["Y"], ["X", "Y"]))

    def audit_files(self):
        save(self.root / "assessment-private" / "audit-key.json", {
            "A001": {"fid": "F007", "ready": False}, "A002": {"fid": "F001", "ready": True},
            "A003": {"fid": "F005", "ready": True}, "A004": {"fid": "F003", "ready": False},
            "A005": {"fid": "F004", "ready": True}, "A006": {"fid": "F006", "ready": False}})
        save(self.root / "anonymous-audit" / "independent-verdicts.json", {
            "A001": [{"by": "codex-astra", "verdict": "wrong"}], "A002": {"by": "codex-astra", "verdict": "correct"},
            "A003": [{"by": "user", "verdict": "correct"}, {"by": "codex-astra", "verdict": "wrong"}],
            "A004": {"by": "codex-astra", "verdict": "unsure"},
            "A005": {"by": "codex-astra", "verdict": "correct", "outcome": "ready"}})

    def test_judge_audit_agreement_per_arm_only_after_the_gates(self):
        self.close_b()
        self.assess()
        self.audit_files()
        r = self.adjudicated()
        m10 = r["M10"]
        b, c, a = m10["B"], m10["C"], m10["A"]
        self.assertEqual((b["audited"], b["agreed"]["value"], b["not_audited"]), (2, 0.0, 1))
        self.assertEqual((b["judge_ready_audit_not"]["ids"], b["audit_ready_judge_not"]["ids"]), (["A003"], ["A001"]))
        self.assertEqual((c["audited"], c["agreed"]["ids"], c["unsure"]["ids"]), (2, ["A002"], ["A004"]))
        self.assertEqual((a["agreed"]["value"], a["same_outcome"]["value"]), (1.0, 1.0))
        self.assertEqual(m10["total"]["audited"], 5)
        self.assertIn("| M10 judge ready, audit not | 0 | 0 | 1 |", study_results.markdown([r], study_results.cross([r])))
        # Before the gates: the total over all arms only, without ids.
        r = self.run_harness()
        self.assertEqual(r["mode"], "pre-gate")
        total = r["M10"]["total"]
        self.assertEqual((total["audited"], total["agreed"]["numerator"], total["judge_ready_audit_not"]["value"],
                          total["audit_ready_judge_not"]["value"], total["unsure"]["value"]), (5, 2, 1, 1, 1))
        self.assertIsNone(total["agreed"]["ids"])
        for arm in ("A", "B", "C"):
            self.assertIn("pre-gate", r["M10"][arm]["why"])
        self.assertNotIn("A003", json.dumps(r))
        self.assertIn("M10 judge/audit agreement, all arms: 2 of 5", study_results.markdown([r], study_results.cross([r])))
        (self.root / "anonymous-audit" / "independent-verdicts.json").unlink()
        self.assertIn("audit has not run", self.run_harness()["M10"]["why"])

    def pin(self, date="2026-03-04T10:00:00+00:00"):
        repo = self.tmp / "repo"
        repo.mkdir(exist_ok=True)
        env = {**os.environ, "GIT_COMMITTER_DATE": date, "GIT_AUTHOR_DATE": date, "GIT_CONFIG_GLOBAL": os.devnull,
               "GIT_CONFIG_NOSYSTEM": "1"}
        git = lambda *a: subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a],  # noqa: E731
                                        env=env, check=True, capture_output=True, text=True).stdout.strip()
        git("init", "-q")
        git("commit", "-q", "--allow-empty", "-m", "pinned")
        self.cfg.update(repo=str(repo), commit=git("rev-parse", "HEAD"))

    def test_novelty_cutoff_refuses_later_upstream_labels_and_lists_undated_ones(self):
        self.pin()
        self.assertEqual(study_results.novelty_cutoff(self.cfg)["value"], "2026-03-04T10:00:00+00:00")
        upstream = lambda when: {"G1": "novel", "G4": "novel",  # noqa: E731
                                 "F005": {"status": "known-upstream", "url": "https://x.invalid/9", "created_at": when}}
        for late in ("2026-03-05", "2026-03-04T10:00:01+00:00", "2026-03-04T10:00:01"):
            with self.assertRaisesRegex(study_results.GateError, "after the novelty cutoff"):
                self.gated(novelty=upstream(late))
        with self.assertRaisesRegex(study_results.GateError, "not an ISO 8601 date"):
            self.gated(novelty=upstream("last spring"))
        for fine in ("2026-03-04", "2026-03-04T11:00:00+02:00", "2025-12-31T23:59:59Z"):
            r = self.gated(novelty=upstream(fine))
            self.assertEqual((r["status"], r["novelty_dates"]["known-upstream (undated)"]), ("final", []), fine)
        self.assertEqual(r["novelty_cutoff"]["commit"], self.cfg["commit"])
        r = self.gated(novelty={"G1": "novel", "G4": "novel", "F005": "known-upstream",
                                "G3": {"status": "known-upstream", "url": "https://x.invalid/3"}})
        self.assertEqual(r["novelty_dates"]["known-upstream (undated)"], ["F005", "G3"])
        self.assertEqual(r["M5"]["known-upstream (undated)"], ["F005", "G3"])
        self.assertEqual(r["status"], "provisional")
        self.assertIn("2 known-upstream novelty label(s) have no created_at", " ".join(r["provisional_reasons"]))
        self.assertEqual(r["M5"]["B"]["ids"], ["G4"])  # an old novelty file still works
        self.assertIn("Novelty cutoff (pinned commit date): 2026-03-04T10:00:00+00:00",
                      study_results.markdown([r], study_results.cross([r])))
        # Before the gates the dates are checked too (exit 2), and the undated labels are only counted.
        config, novelty = self.tmp / "c.json", self.tmp / "novelty.json"
        save(config, self.cfg)
        save(novelty, upstream("2026-04-01"))
        with mock.patch("sys.stderr", new=io.StringIO()) as err:
            self.assertEqual(study_results.main([str(config), "--novelty", str(novelty), "--pre-gate"]), 2)
        self.assertIn("F005: known-upstream created_at 2026-04-01 is after", err.getvalue())
        r = self.run_harness(novelty={"F005": "known-upstream"}, force_pre_gate=True)
        self.assertEqual(r["novelty_dates"]["known-upstream (undated)"], 1)
        # No pinned commit: the cutoff is null with a reason and a dated label stays unchecked.
        self.cfg.pop("commit")
        r = self.gated(novelty=upstream("2030-01-01"))
        self.assertIn("names no repo or commit", r["novelty_cutoff"]["why"])
        self.assertEqual(r["novelty_dates"]["unchecked_without_cutoff"], ["F005"])
        self.assertIn("not checked: no novelty cutoff", " ".join(r["provisional_reasons"]))
        self.cfg["commit"] = "0" * 40
        self.assertIn("git show failed", study_results.novelty_cutoff(self.cfg)["why"])

    def test_cost_matched_numbers_sit_next_to_m1_after_the_gates(self):
        save(self.root / "C" / "stage.json", stage(100.0, 9.0, cap_bound=True, caps={"sub": 300.0, "api": 10.0}))
        save(self.root / "discovery" / "stage.json", stage(5.0, 0.5, caps={"sub": 300.0, "api": 10.0}))
        save(self.root / "A" / "stage.json", stage(2.0, 0.0, caps={"sub": 295.0, "api": 9.5}))
        self.cfg["ceiling"] = {"seconds": 3600}
        r = self.gated()
        share_a = r["M8"]["A"]["ceiling_share"]
        self.assertEqual((share_a["sub"], share_a["api"], share_a["seconds"], share_a["largest"]),
                         (0.0233, 0.05, 0.05, 0.05))
        self.assertEqual(share_a["caps"], {"sub_usd": 300.0, "api_usd": 10.0, "seconds": 3600})
        self.assertEqual(r["M8"]["B"]["ceiling_share"]["api"], 0.45)  # the discovery's caps are B's arm ceiling
        self.assertIn("no caps", study_results.ceiling_share(r["M8"]["B"], {}, None)["why"])
        cm = r["cost_matched"]["B"]
        self.assertEqual((cm["M1"], cm["M1_range"]["upper"], cm["total_usd"], cm["sub_usd"], cm["api_usd"]),
                         (2, 3, 59.5, 55.0, 4.5))
        self.assertEqual(cm["usd_per_ready_mechanism"]["value"], 29.75)
        self.assertEqual(r["cost_matched"]["A"]["ceiling_share"]["largest"], 0.05)
        text = study_results.markdown([r], study_results.cross([r]))
        self.assertLess(text.index("| M8 total USD | 109 | 7.5 | 59.5 |"), text.index("| M2 precision"))
        self.assertIn("| M8 share of sub / API ceiling | 0.3333 / 0.9 | 0.0233 / 0.05 | 0.1833 / 0.45 |", text)
        self.assertIsNone(self.run_harness(force_pre_gate=True)["cost_matched"]["value"])
        self.assertIn("| M8 total USD |", study_results.markdown([self.run_harness(force_pre_gate=True)], {}))

    def test_one_mechanism_differences_read_as_run_to_run_variation(self):
        r = self.gated()  # M1: C 1, A 1, B 2
        cmp = r["M1_comparisons"]
        self.assertEqual((cmp["B_vs_A"]["difference"], cmp["B_vs_A"]["reading"]), (1, study_results.RULE_8))
        self.assertEqual((cmp["C_vs_A"]["reading"], cmp["C_vs_B"]["difference"]), ("equal", -1))
        self.assertFalse(cmp["B_vs_A"]["unresolved"])
        self.assertIn("B_vs_A +1: within plausible run-to-run variation",
                      study_results.markdown([r], study_results.cross([r])))
        m1_ = {a: {"value": v} for a, v in (("C", 5), ("A", 1), ("B", 4))}
        m3_ = {a: {"m1_range": {"lower": lo, "upper": hi}} for a, lo, hi in (("C", 5, 5), ("A", 1, 4), ("B", 4, 4))}
        cmp = study_results.m1_comparisons(m1_, m3_)
        self.assertEqual(cmp["B_vs_A"]["reading"], "3 mechanisms (single run per arm)")
        self.assertTrue(cmp["B_vs_A"]["unresolved"])  # A's range reaches B's value
        self.assertFalse(cmp["C_vs_A"]["unresolved"])

    def test_assessment_spend_reads_the_cap_and_the_retried_replays(self):
        self.close_b()
        self.assess()
        for fid, cost in (("F006", 0.3), ("F007", 0.2)):
            path = self.root / "anonymous-outputs" / fid / "report.json"
            report = json.loads(path.read_text())
            report["checks"]["partial_cost_usd"] = cost
            save(path, report)
        self.cfg["assessment_api_usd"] = 2.5
        r = self.run_harness()
        spend = r["M8"]["assessment"]
        self.assertEqual((spend["B"]["retry_usd"], spend["B"]["retried_items"], spend["B"]["cap_usd"]), (0.5, 2, 2.5))
        self.assertEqual((spend["A"]["api_usd"]["value"], spend["A"]["retry_usd"]), (0.25, 0))
        self.assertEqual(r["M8"]["assessment_api_usd"]["A"]["value"], 0.25)
        self.assertNotIn("F006", json.dumps(r))  # totals only before the gates
        self.cfg.pop("assessment_api_usd")
        self.assertEqual(self.run_harness()["M8"]["assessment"]["B"]["cap_usd"], 5.0)  # hopt.study default

    def test_assessment_spend_prefers_the_assessments_own_budget_and_exemption_records(self):
        """Decisions D13 and D17: the per-arm cap and the retry spend the cap does not count."""
        self.close_b()
        self.assess()
        folder = self.root / "assessment-private" / "B"
        save(folder / "budget.json", {"cap_usd": 6.5, "floor_usd": 5.0, "per_item_usd": 0.5, "packages": 13,
                                      "bound_usd": 13.0})
        (folder / "retry-exemptions.jsonl").write_text("".join(json.dumps(row) + "\n" for row in (
            {"exemption_id": "F006:120", "exempt_usd": 0.3}, {"exemption_id": "F006:120", "exempt_usd": 0.3},
            {"exemption_id": "F006:480", "exempt_usd": 0.1}, {"exemption_id": "F007:0", "exempt_usd": 0.2})))
        spend = self.gated()["M8"]["assessment"]
        self.assertEqual((spend["B"]["cap_usd"], spend["B"]["bound_usd"], spend["B"]["packages"], spend["B"]["retry_usd"],
                          spend["B"]["retried_items"]), (6.5, 13.0, 13, 0.6, 2))
        self.assertEqual(spend["A"]["cap_usd"], 5.0)  # no budget.json: the configured floor
        blind = self.run_harness(force_pre_gate=True)["M8"]["assessment"]["B"]  # how much an arm submitted stays hidden
        self.assertEqual((blind["cap_usd"], blind["bound_usd"], blind["packages"], blind["retry_usd"]),
                         (None, None, None, 0.6))

    def test_loop_counts_skips_upstream_checks_and_infrastructure_stops_without_verdicts(self):
        inv = self.root / "B" / "inv"
        patch = inv / "assignments" / "x1" / "patch.diff"
        save(patch, diff("one"))
        records = [
            {"id": "R1", "type": "variant", "assignment": "r01-execute-A1", "body": {"patch": str(patch)}, "links": {}},
            {"id": "R2", "type": "observation", "assignment": "followup", "links": {"about": ["R1"]},
             "body": {"status": "skipped", "reason_kind": "duplicate", "reasons": ["same source change as R0"]}},
            {"id": "R3", "type": "observation", "assignment": "replication", "links": {"about": ["R1"]},
             "body": {"status": "skipped", "reason_kind": "duplicate", "replication": "skipped"}},
            {"id": "R4", "type": "observation", "assignment": "r02-select", "links": {},
             "body": {"status": "excluded", "reason_kind": "upstream"}},
            {"id": "R5", "type": "observation", "assignment": "r02-select", "links": {},
             "body": {"status": "held", "reason_kind": "upstream"}},
            {"id": "R6", "type": "observation", "assignment": "followup", "links": {"about": ["R1"]},
             "body": {"status": "rejected", "reason_kind": "infrastructure",
                      "reasons": ["transient: 3 replays failed for transient reasons", "HTTP 529"]}},
            {"id": "R7", "type": "failure", "assignment": "followup", "links": {"about": ["R1"], "consumed": ["R6"]},
             "body": {"summary": "x", "class": "infrastructure", "reason_kind": "infrastructure"}}]
        save(inv / "records.jsonl", "\n".join(json.dumps(r) for r in records) + "\n")
        m = study_results.m9(self.root, "B")
        self.assertEqual(m["verification_verdicts"]["raw"], {"rejected/infrastructure": 1})
        self.assertEqual(m["replication"]["raw_attempts"], 0)
        self.assertEqual(m["duplicate_skips"]["value"], 2)
        self.assertEqual({k: v["ids"] for k, v in m["duplicate_skips"]["by_kind"].items()},
                         {"verification": ["R2"], "replication": ["R3"]})
        self.assertEqual({k: v["ids"] for k, v in m["upstream_checks"]["by_status"].items()},
                         {"excluded": ["R4"], "exception": [], "held": ["R5"]})
        self.assertEqual(m["infrastructure_stops"]["ids"], ["R6"])
        self.assertEqual(m["infrastructure_stops"]["after_transient_retries"]["ids"], ["R6"])
        self.assertEqual(m["infrastructure_or_unmeasurable"]["ids"], ["R6"])  # its failure record is the same event
        self.close_b()
        self.assess()
        text = study_results.markdown([self.run_harness()], {})
        self.assertIn("infrastructure stops 1, duplicate skips 2, upstream checks exception 0, excluded 1, held 1", text)


if __name__ == "__main__":
    unittest.main()
