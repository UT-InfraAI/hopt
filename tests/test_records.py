import json
from pathlib import Path
import tempfile
import unittest

from hopt import records


class RecordTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.path = self.tmp / "records.jsonl"

    def test_ids_are_sequential_and_records_persist(self):
        first = records.append(self.path, "observation", {"summary": "marker on reminder"}, round=1,
                               assignment="r01-execute-A", scope={"harness": "h", "scenario": "s"})
        second = records.append(self.path, "hypothesis", {"summary": "tail marker never read"},
                                links={"supports": [first["id"]]})
        self.assertEqual((first["id"], second["id"]), ("R1", "R2"))
        loaded = records.load(self.path)
        self.assertEqual([r["id"] for r in loaded], ["R1", "R2"])
        self.assertEqual(loaded[0]["scope"]["scenario"], "s")
        self.assertEqual(loaded[1]["links"]["supports"], ["R1"])

    def test_invalid_records_are_refused(self):
        with self.assertRaises(ValueError):
            records.append(self.path, "opinion", {"summary": "x"})
        with self.assertRaises(ValueError):  # a link must name an existing record
            records.append(self.path, "hypothesis", {"summary": "x"}, links={"supports": ["R9"]})
        with self.assertRaises(ValueError):
            records.append(self.path, "failure", {"summary": "x", "class": "bad luck"})
        with self.assertRaises(ValueError):  # a correction must say what it supersedes
            records.append(self.path, "correction", {"summary": "x"})
        self.assertEqual(records.load(self.path), [])

    def test_a_correction_never_rewrites_the_record_it_supersedes(self):
        old = records.append(self.path, "observation", {"summary": "assertion passed"})
        records.append(self.path, "correction", {"summary": "assertion checked the wrong block"},
                       links={"supersedes": [old["id"]]})
        loaded = records.load(self.path)
        self.assertEqual(loaded[0]["body"]["summary"], "assertion passed")
        self.assertEqual(records.superseded(loaded), {"R1": "R2"})
        self.assertIn("superseded by R2", records.digest(loaded))

    def test_digest_is_bounded_and_marks_transferred_evidence(self):
        for i in range(10):
            records.append(self.path, "observation", {"summary": f"obs {i}"}, origin="nanobot" if i == 9 else None)
        text = records.digest(records.load(self.path), limit=3)
        self.assertNotIn("obs 6", text)
        self.assertIn("obs 7", text)
        self.assertIn("from nanobot", text)
        self.assertIn("7 earlier records omitted", text)

    def test_counterexample_obligates_sibling_variants_until_one_answers_it(self):
        parent = records.append(self.path, "hypothesis", {"summary": "move marker"})
        v1 = records.append(self.path, "variant", {"summary": "V1"}, links={"parent": [parent["id"]]})
        v2 = records.append(self.path, "variant", {"summary": "V2"}, links={"parent": [parent["id"]]})
        loss = records.append(self.path, "failure", {"summary": "loses on short loops", "class": "counterexample"},
                              links={"about": [v1["id"]]})
        records.append(self.path, "failure", {"summary": "container died", "class": "infrastructure"},
                       links={"about": [v2["id"]]})
        self.assertEqual(records.obligations(records.load(self.path)),
                         [{"variant": v2["id"], "counterexample": loss["id"]}])
        records.append(self.path, "observation", {"summary": "V2 holds on short loops"},
                       links={"about": [v2["id"]], "consumed": [loss["id"]]})
        self.assertEqual(records.obligations(records.load(self.path)), [])


class SeedTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.run_dir = Path(temp.name) / "run" / "h"
        (self.run_dir / "single+deep").mkdir(parents=True)
        (self.run_dir / "repro" / "candidate-1" / "requests").mkdir(parents=True)
        (self.run_dir / "repro" / "candidate-1" / "patch.diff").write_text("diff")
        finding = {"title": "Marker lands before the carrier", "mechanism": "m", "kind": "defect"}
        (self.run_dir / "single+deep" / "candidates.json").write_text(json.dumps(
            [{"id": "h:1", "finding": finding}, {"id": "h:2", "finding": {**finding, "title": "Other"}}]))
        (self.run_dir / "verify.json").write_text(json.dumps(
            [{"candidate": "h:1", "verdict": "keep", "reason": "reachable"},
             {"candidate": "h:2", "verdict": "reject", "reason": "dead code"}]))
        (self.run_dir / "repro.json").write_text(json.dumps(
            [{"candidate": "h:1", "folder": "repro/candidate-1", "reproduced": "yes",
              "wire_format": "anthropic-messages", "fix_summary": "mark the tail", "scenario": "3 requests",
              "prefix_check": {"verdict": "fix removes signals"}}]))
        (self.run_dir / "measure.json").write_text(json.dumps(
            [{"candidate": "h:1", "status": "measured", "saving_pct": 6.0, "weighted": {"bug": 100, "fixed": 94},
              "requests": {"bug": [{}, {}, {}], "fixed": [{}, {}, {}]}}]))
        self.path = Path(temp.name) / "records.jsonl"

    def test_a_saved_run_becomes_a_linked_chain(self):
        added = records.seed(self.path, self.run_dir, "h")
        kinds = [(r["type"], r["body"]["summary"][:20]) for r in added]
        self.assertEqual([k for k, _ in kinds], ["hypothesis", "hypothesis", "observation", "variant", "observation"])
        hyp, rejected, repro_obs, variant, measured = added
        self.assertEqual(rejected["body"]["verdict"], "reject")
        self.assertIn("verdict=reject", records.digest(added))  # investigators must not mistake it for a live lead
        self.assertEqual(repro_obs["links"]["supports"], [hyp["id"]])
        self.assertEqual(variant["links"]["parent"], [hyp["id"]])
        self.assertTrue(variant["body"]["patch"].endswith("repro/candidate-1/patch.diff"))
        self.assertEqual(measured["links"]["about"], [variant["id"]])
        self.assertEqual(measured["body"]["saving_pct"], 6.0)
        self.assertEqual(measured["body"]["request_count"], 3)
        self.assertTrue(all(r["origin"] is None for r in added))

    def test_seeded_paths_are_absolute_and_listed_plainly(self):
        import os
        cwd = os.getcwd()
        os.chdir(self.run_dir.parent.parent)
        self.addCleanup(os.chdir, cwd)
        added = records.seed(self.path, Path("run") / "h", "h")
        self.assertTrue(Path(added[0]["scope"]["run"]).is_absolute())
        self.assertNotIn("['", records.digest(added))

    def test_seeding_another_harness_marks_its_records_as_transferred(self):
        added = records.seed(self.path, self.run_dir, "h", origin="pi")
        self.assertTrue(all(r["origin"] == "pi" for r in added))
        self.assertIn("from pi", records.digest(records.load(self.path)))


class DigestAnchorTests(unittest.TestCase):
    def test_hypotheses_variants_and_failures_survive_the_limit(self):
        path = Path(tempfile.mkdtemp()) / "records.jsonl"
        first = records.append(path, "hypothesis", {"summary": "the initial finding"})
        for i in range(30):
            records.append(path, "observation", {"summary": f"noise {i}"})
        text = records.digest(records.load(path), limit=5)
        self.assertIn("the initial finding", text)
        self.assertIn(first["id"], text)
        self.assertNotIn("R2 observation", text)  # the oldest noise record (R2) is trimmed
        self.assertIn("noise 29", text)
