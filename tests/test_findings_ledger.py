import argparse
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from hopt import sweep


class LedgerTests(unittest.TestCase):
    def test_findings_include_the_standalone_ledger_before_the_first_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "evidence").mkdir()
            (root / "evidence" / "ledger.json").write_text(json.dumps([
                {"id": "lead-1", "harness": "demo__fixture", "repo": "demo/fixture", "title": "t",
                 "status": "confirmed", "kind": "defect", "source": "standalone", "weighted_delta": 5.0},
                {"id": "lead-2", "harness": "x", "repo": "o/x", "title": "u", "status": "rejected", "kind": "defect"}]))
            out = io.StringIO()
            with mock.patch.object(sweep, "ROOT", root), contextlib.redirect_stdout(out):
                sweep._findings(argparse.Namespace(json=True, all=False))
            items = json.loads(out.getvalue())
            self.assertEqual([i["id"] for i in items], ["lead-1"])
            self.assertEqual(items[0]["source"], "standalone")


    def test_newest_evidence_is_judged_per_harness_not_per_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for run, names in (("old", ["m", "p"]), ("new", ["m"])):
                d = root / "runs" / run
                d.mkdir(parents=True)
                (d / "sweep.json").write_text("{}")
                (d / "harnesses.json").write_text(json.dumps([{"name": n, "repo": f"o/{n}"} for n in names] +
                                                             [{"name": "e", "repo": "o/e", "eval": {"case_id": "X"}}]))
                for n in names:
                    (d / n).mkdir()
                    (d / n / "status.json").write_text("{}")
            import os, time
            now = time.time()
            os.utime(root / "runs/old/m/status.json", (now - 300, now - 300))
            os.utime(root / "runs/new/m/status.json", (now - 200, now - 200))
            os.utime(root / "runs/old/p/status.json", (now - 100, now - 100))  # re-measuring p touches the old run
            outcomes = {("old", "m"): "confirmed", ("new", "m"): "rejected", ("old", "p"): "confirmed"}

            def fake(out):
                return [{"title": "lead", "status": outcomes[(out.parent.name, out.name)], "weighted_delta": 1}]
            out = io.StringIO()
            with mock.patch.object(sweep, "ROOT", root), mock.patch.object(sweep, "harness_outcomes", fake), \
                    contextlib.redirect_stdout(out):
                sweep._findings(argparse.Namespace(json=True, all=True))
            status = {i["harness"]: i["status"] for i in json.loads(out.getvalue())}
            self.assertEqual(status, {"m": "rejected", "p": "confirmed"})

    def test_remeasuring_one_lead_does_not_revive_an_older_verdict_for_another(self):
        import os, time
        with tempfile.TemporaryDirectory() as tmp:
            root, now = Path(tmp), time.time()
            for run in ("old", "new"):
                d = root / "runs" / run / "h"
                d.mkdir(parents=True)
                (d.parent / "sweep.json").write_text("{}")
                (d.parent / "harnesses.json").write_text(json.dumps([{"name": "h", "repo": "o/h"}]))
            (root / "runs/old/h/verify.json").write_text(json.dumps([{"candidate": "c4"}, {"candidate": "c2"}]))
            (root / "runs/old/h/measure.json").write_text(json.dumps([{"candidate": "c2"}]))
            (root / "runs/new/h/measure.json").write_text(json.dumps([{"candidate": "c4"}]))
            os.utime(root / "runs/old/h/verify.json", (now - 300, now - 300))
            os.utime(root / "runs/new/h/measure.json", (now - 200, now - 200))
            os.utime(root / "runs/old/h/measure.json", (now - 100, now - 100))  # c2 re-measured last
            outcomes = {"old": [{"id": "c4", "title": "compaction", "status": "rejected"},
                                {"id": "c2", "title": "lookback", "status": "confirmed"}],
                        "new": [{"id": "c4", "title": "compaction", "status": "confirmed"}]}
            out = io.StringIO()
            with mock.patch.object(sweep, "ROOT", root), \
                    mock.patch.object(sweep, "harness_outcomes", lambda o: outcomes[o.parent.name]), \
                    contextlib.redirect_stdout(out):
                sweep._findings(argparse.Namespace(json=True, all=True))
            status = {i["title"]: i["status"] for i in json.loads(out.getvalue())}
            self.assertEqual(status, {"compaction": "confirmed", "lookback": "confirmed"})

if __name__ == "__main__":
    unittest.main()
