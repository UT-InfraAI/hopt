import json
import subprocess
import sys
import tempfile
from pathlib import Path
import unittest

from tests.helpers import make_finding
from hopt.report import build_report, collect_sweep


def candidate(i, rung=0, title="t", mode="single"):
    return {"id": f"a:{mode}:{i}", "harness": "a", "mode": mode, "finding": make_finding(title=title),
            "rung": rung, "rung_reason": None if rung == 0 else "Quote does not match",
            "citation_adjustments": [], "sessions": ["session-1"], "debate": None, "group": None}


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def fake_sweep(root, title="t", errors=None):
    sweep = root / "s1"
    write(sweep / "sweep.json", {"modes": ["single"], "started_at": 0})
    write(sweep / "harnesses.json", [{"name": "a", "repo": "o/a", "stars": 5, "language": "Python",
                                      "case_source": False}])
    write(sweep / "a" / "status.json", {"modes": {"single": "done"}, "errors": errors or {}})
    write(sweep / "a" / "single" / "candidates.json", [candidate(1, title=title), candidate(2, rung=None)])
    write(sweep / "a" / "single" / "session-1" / "usage.json", {"total_cost_usd": 0.4, "usage": {}})
    write(sweep / "a" / "single" / "moderator" / "usage.json", {"total_cost_usd": 0.1, "usage": {}})
    write(sweep / "a" / "single" / "gate-x" / "usage.json", {"usage": {"input_tokens": 7, "output_tokens": 3}})
    return sweep


class ReportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_collect_counts_and_costs(self):
        data = collect_sweep(fake_sweep(self.root))
        [harness] = data["harnesses"]
        single = harness["modes"]["single"]
        self.assertEqual([c["rung"] for c in single["candidates"]], [0, None])
        self.assertAlmostEqual(single["cost_usd"], 0.5)
        self.assertEqual((single["codex_tokens"], single["sessions"]), (10, 3))
        self.assertEqual(harness["repo"], "o/a")

    def test_script_breakout_is_escaped(self):
        html = build_report(fake_sweep(self.root, title="</script><img src=x onerror=alert(1)>")).read_text()
        self.assertNotIn("</script><img", html)
        self.assertIn("\\u003c/script", html)
        self.assertNotIn("innerHTML", html)

    def test_errors_appear_in_summary_data(self):
        sweep = fake_sweep(self.root, errors={"checkout": "boom"})
        build_report(sweep)
        data = json.loads((sweep / "sweep-report.json").read_text())
        self.assertEqual(data["harnesses"][0]["status"]["errors"], {"checkout": "boom"})

    def test_deep_modes_are_collected(self):
        sweep = fake_sweep(self.root)
        write(sweep / "a" / "single+deep" / "candidates.json", [candidate(1, mode="single+deep")])
        data = collect_sweep(sweep)
        self.assertEqual(list(data["harnesses"][0]["modes"]), ["single", "single+deep"])
        self.assertEqual(data["modes"], ["single", "single+deep"])

    def test_stage_rows_are_attached_per_candidate(self):
        sweep = fake_sweep(self.root)
        write(sweep / "a" / "verify.json", [{"candidate": "a:single:1", "verdict": "keep", "upstream": "new"}])
        write(sweep / "a" / "measure.json", [{"candidate": "a:single:1", "status": "measured", "weighted_delta": 9}])
        stages = collect_sweep(sweep)["harnesses"][0]["stages"]
        self.assertEqual(stages["a:single:1"]["verify"]["verdict"], "keep")
        self.assertEqual(stages["a:single:1"]["measure"]["weighted_delta"], 9)
        html = build_report(sweep).read_text()
        self.assertIn("measureSection", html)
        self.assertIn("savings exclude measurement padding", html)
        self.assertNotIn("incl. shared measurement padding", html)

    def test_missing_mode_dir_is_tolerated(self):
        sweep = fake_sweep(self.root)
        write(sweep / "harnesses.json", [{"name": "a"}, {"name": "b"}])
        data = collect_sweep(sweep)
        self.assertEqual(data["harnesses"][1]["modes"], {})

    def test_report_cli_writes_html(self):
        from hopt.sweep import main
        sweep = fake_sweep(self.root)
        self.assertEqual(main(["report", "s1", "--runs", str(self.root)]), 0)
        self.assertTrue((sweep / "report.html").exists())


if __name__ == "__main__":
    unittest.main()
