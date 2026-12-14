from datetime import date
import json
import tempfile
from pathlib import Path
import unittest

from tests.helpers import BINARIES, FakeCLITestCase, FakeGh
from hopt.harnesses import (build_harness_list, fetch_metrics, repo_from_url, select_harnesses, select_tiered,
                            write_selection)
from hopt.prompts import harness_research_prompt

TODAY = date(2026, 11, 10)


def row(repo, stars=100, language="Python", archived=False, fork=False, pushed="2026-11-01T00:00:00Z",
        merged=5, multi=True, error=None):
    metrics = {"error": error} if error else {
        "stars": stars, "forks": 1, "language": language, "archived": archived, "fork": fork,
        "pushed_at": pushed, "default_branch": "main", "merged_prs_90d": merged, "commit": "c" * 40}
    return {"name": repo.split("/")[1], "url": f"https://github.com/{repo}", "repo": repo,
            "multi_turn_agent": multi, "why": "w", "metrics": metrics}


class SelectTests(unittest.TestCase):
    def reason(self, r):
        _, excluded = select_harnesses([r], TODAY)
        return excluded[0]["excluded_reason"]

    def test_select_applies_reasons_in_order(self):
        self.assertEqual(self.reason(row("a/a", archived=True, fork=True)), "archived")
        self.assertEqual(self.reason(row("a/a", multi=False, archived=True)), "not a multi-turn agent")
        self.assertEqual(self.reason(row("a/a", language="Go")), "language Go")
        self.assertEqual(self.reason(row("a/a", pushed="2026-01-01T00:00:00Z")), "no push in 183 days")
        self.assertEqual(self.reason(row("a/a", merged=0)), "no merged PR in 90 days")

    def test_select_ranks_by_stars_and_cuts(self):
        selected, excluded = select_harnesses([row("a/a", 10), row("b/b", 30), row("c/c", 20)], TODAY, n=2)
        self.assertEqual([s["repo"] for s in selected], ["b/b", "c/c"])
        self.assertEqual(excluded[0]["excluded_reason"], "below top 2 by stars")

    def test_select_dedupes_same_repo(self):
        selected, excluded = select_harnesses([row("a/a"), row("A/a")], TODAY)
        self.assertEqual((len(selected), len(excluded)), (1, 0))

    def test_metrics_error_is_excluded_not_raised(self):
        self.assertEqual(self.reason(row("a/a", error="boom")), "metrics error")

    def test_typescript_and_rust_are_allowed(self):
        selected, _ = select_harnesses([row("a/a", language="TypeScript"), row("b/b", language="Rust")], TODAY)
        self.assertEqual(len(selected), 2)


class TierTests(unittest.TestCase):
    def test_tiered_keeps_large_and_adds_mid_band(self):
        rows = [row("l/1", 90000), row("l/2", 50000), row("m/1", 20000), row("m/2", 5000),
                row("m/3", 1500), row("s/1", 900)]
        selected, excluded = select_tiered(rows, TODAY, n_large=2, n_mid=2, mid_range=(1000, 30000))
        self.assertEqual([(s["repo"], s["tier"]) for s in selected],
                         [("l/1", "large"), ("l/2", "large"), ("m/1", "mid"), ("m/2", "mid")])
        reasons = {e["repo"]: e["excluded_reason"] for e in excluded}
        self.assertEqual(reasons["m/3"], "below top 2 mid by stars")
        self.assertEqual(reasons["s/1"], "outside mid star range 1000-30000")

    def test_mid_research_prompt_names_range_and_excludes_known(self):
        prompt = harness_research_prompt({"k/k"}, star_range=(1000, 30000), exclude={"x/y"})
        self.assertIn("1,000", prompt)
        self.assertIn("30,000", prompt)
        self.assertIn("x/y", prompt)


class MetricsTests(unittest.TestCase):
    def test_fetch_metrics(self):
        gh = FakeGh({
            ("api", "repos/o/r"): {"stargazers_count": 5, "forks_count": 2, "language": "Rust",
                                   "archived": False, "fork": False, "pushed_at": "p", "default_branch": "dev"},
            ("api", "search/issues?q=repo:o/r+is:pr+is:merged+merged:>=2026-08-12"): {"total_count": 9},
            ("api", "repos/o/r/commits/dev"): {"sha": "abc"}})
        m = fetch_metrics("o/r", gh, TODAY)
        self.assertEqual((m["stars"], m["merged_prs_90d"], m["commit"], m["language"]), (5, 9, "abc", "Rust"))


class WriteTests(unittest.TestCase):
    def test_write_selection_marks_case_sources(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        out = Path(temp.name)
        selected, excluded = select_harnesses([row("a/a"), row("b/b", pushed="2025-01-01T00:00:00Z")], TODAY)
        write_selection(selected, excluded, {"a/a"}, out / "harnesses.json", out / "sel.md", TODAY)
        [entry] = json.loads((out / "harnesses.json").read_text())
        self.assertEqual(set(entry), {"name", "title", "tier", "url", "repo", "commit", "language", "stars", "forks",
                                      "merged_prs_90d", "case_source"})
        self.assertTrue(entry["case_source"])
        self.assertEqual((entry["name"], entry["url"]), ("a__a", "https://github.com/a/a.git"))
        doc = (out / "sel.md").read_text()
        self.assertIn("no push in 183 days", doc)
        self.assertIn("2026-11-10", doc)


class BuildTests(FakeCLITestCase):
    def test_repo_from_url(self):
        self.assertEqual(repo_from_url("https://github.com/o/r.git/"), "o/r")
        self.assertEqual(repo_from_url("https://github.com/o/r/tree/main"), "o/r")
        self.assertIsNone(repo_from_url("https://gitlab.com/o/r"))

    def test_build_skips_bad_urls_and_records_metric_errors(self):
        (self.tmp / "knowledge" / "cases").mkdir(parents=True)
        (self.tmp / "docs").mkdir()
        self.set_script(mode="codex", result={"candidates": [
            {"name": "x", "url": "https://gitlab.com/x/x", "multi_turn_agent": True, "why": "w"},
            {"name": "r", "url": "https://github.com/o/r", "multi_turn_agent": True, "why": "w"}]})
        summary = build_harness_list(FakeGh({}), TODAY, BINARIES, root=self.tmp)
        self.assertEqual(summary, {"selected": 0, "large": 0, "mid": 0, "excluded": 1})
        self.assertEqual(len(self.calls()), 2)
        self.assertIn("metrics error", (self.tmp / "docs" / "harness-selection.md").read_text())


if __name__ == "__main__":
    unittest.main()
