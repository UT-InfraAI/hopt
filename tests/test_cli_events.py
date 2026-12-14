import io
import json
import unittest
import unittest.mock

from tests.helpers import BINARIES, FakeCLITestCase, FakeGh, init_git_repo, make_finding, make_result, RULEBOOK
from hopt import events
from hopt.outcomes import harness_outcomes, step_detail
from hopt.sweep import run_sweep
from hopt.targets import parse_repo, resolve


class TargetTests(unittest.TestCase):
    def test_parse_repo_forms(self):
        for target in ("earendil-works/pi", "https://github.com/earendil-works/pi",
                       "https://github.com/earendil-works/pi.git",
                       "github.com/earendil-works/pi", "http://www.github.com/earendil-works/pi/"):
            self.assertEqual(parse_repo(target), "earendil-works/pi")
        with self.assertRaises(ValueError):
            parse_repo("not a repo")

    def test_unlisted_repo_is_looked_up_and_pinned_to_head(self):
        gh = FakeGh({("api", "repos/o/r"): {"full_name": "O/R", "default_branch": "dev", "language": "Rust",
                                             "stargazers_count": 5, "forks_count": 1, "description": "d"},
                     ("api", "repos/O/R/commits/dev"): {"sha": "abc"}})
        entry = resolve("o/r", gh)
        self.assertEqual((entry["name"], entry["commit"], entry["language"], entry["stars"]),
                         ("o__r", "abc", "Rust", 5))

    def test_only_a_benchmark_name_uses_the_catalog_pin(self):
        import tempfile, pathlib
        with tempfile.TemporaryDirectory() as tmp:
            listed = pathlib.Path(tmp) / "h.json"
            listed.write_text(json.dumps([{"name": "o__r", "repo": "o/r", "commit": "pinned"}]))
            gh = FakeGh({("api", "repos/o/r"): {"full_name": "o/r", "default_branch": "main"},
                         ("api", "repos/o/r/commits/main"): {"sha": "current"}})
            self.assertEqual(resolve("o__r", FakeGh({}), listed)["commit"], "pinned")
            for root in ["o/r", "https://github.com/o/r"]:
                self.assertEqual(resolve(root, gh, listed)["commit"], "current")
                self.assertEqual(resolve(root, gh, listed, commit="b" * 40)["commit"], "b" * 40)
            with self.assertRaisesRegex(ValueError, "40-character"):
                resolve("o/r", gh, listed, commit="main")

    def test_subpaths_never_silently_select_the_default_branch(self):
        for path in ["tree/main/x", "pull/10", "blob/main/README.md", "commit/abcdef"]:
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "--commit"):
                parse_repo("https://github.com/o/r/" + path)


class EventTests(FakeCLITestCase):
    def setUp(self):
        super().setUp()
        self.stream = io.StringIO()
        events.enable(self.stream)
        self.addCleanup(events.disable)

    def lines(self):
        return [json.loads(l) for l in self.stream.getvalue().splitlines()]

    def test_sweep_emits_harness_stage_and_summary_events(self):
        source = init_git_repo(self.tmp / "src" / "a")
        import subprocess
        head = subprocess.run(["git", "-C", str(source), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        entry = {"name": "a", "url": str(source), "commit": head, "repo": "o/a"}
        self.set_script(result=make_result(make_finding()))
        cases = self.tmp / "cases"
        cases.mkdir()
        run_sweep([entry], self.tmp / "sweep", ["single"], self.tmp / "work", RULEBOOK, cases, BINARIES, deep=True)
        lines = self.lines()
        self.assertEqual(lines[0]["type"], "harness")
        self.assertEqual(lines[0]["steps"], ["fetch", "single", "single+deep"])
        stages = [(l["stage"], l["status"]) for l in lines if l["type"] == "stage"]
        self.assertEqual(stages, [("fetch", "running"), ("fetch", "done"), ("single", "running"), ("single", "done"),
                                  ("single+deep", "running"), ("single+deep", "done")])
        done = [l for l in lines if l["type"] == "stage" and l["stage"] == "single" and l["status"] == "done"][0]
        self.assertEqual(done["detail"], {"candidates": 1, "unverified": 0})
        self.assertTrue(any(l["type"] == "progress" and l["stage"] == "single+deep" for l in lines))
        summary = lines[-1]
        self.assertEqual(summary["type"], "summary")
        self.assertEqual(summary["outcomes"][0]["status"], "unverified")
        self.stream.truncate(0), self.stream.seek(0)
        run_sweep([entry], self.tmp / "sweep", ["single"], self.tmp / "work", RULEBOOK, cases, BINARIES, deep=True)
        cached = [l for l in self.lines() if l["type"] == "stage"]
        self.assertTrue(all(l.get("cached") for l in cached))


class OutcomeTests(FakeCLITestCase):
    def test_outcomes_rank_confirmed_first_with_evidence(self):
        out = self.tmp / "out"
        (out / "single").mkdir(parents=True)
        cands = [{"id": f"c{i}", "rung": 0, "finding": make_finding(title=f"T{i}")} for i in (1, 2, 3)]
        (out / "single" / "candidates.json").write_text(json.dumps(cands))
        (out / "verify.json").write_text(json.dumps([
            {"candidate": "c1", "verdict": "reject", "reason": "dead", "upstream": "new", "upstream_ref": "",
             "reachable": "no", "intended": "no", "mechanism_holds": "yes"},
            {"candidate": "c2", "verdict": "keep", "reason": "ok", "upstream": "new", "upstream_ref": "",
             "reachable": "yes", "intended": "no", "mechanism_holds": "yes"}]))
        (out / "repro.json").write_text(json.dumps([{"candidate": "c2", "reproduced": "yes", "test_files": ["t"]}]))
        (out / "measure.json").write_text(json.dumps([{"candidate": "c2", "status": "measured", "weighted_delta": 9.0,
                                                        "totals": {}, "model": "m", "cost_usd": {"bug": 0.1, "fixed": 0.1}}]))
        items = harness_outcomes(out)
        self.assertEqual([(i["id"], i["status"]) for i in items],
                         [("c2", "confirmed"), ("c3", "unverified"), ("c1", "rejected")])
        self.assertEqual(step_detail(out, "verify"), {"keep": 1, "reject": 1})
        self.assertEqual(step_detail(out, "measure")["weighted_delta"], 9.0)
