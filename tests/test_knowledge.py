import json
import subprocess
import tempfile
from pathlib import Path
import unittest

from tests.helpers import BINARIES, FakeCLITestCase, FakeGh, pull_responses
from hopt.knowledge import (apply_new_cases, collect_cases, fetch_case, is_test_path, parse_source,
                            research_cases, verify_new_cases)


def rulebook(*sources):
    return {"rules": [{"id": "RULE-001", "supporting_case_ids": [c for c, _ in sources],
                       "supporting_sources": [{"case_id": c, "primary_url": u} for c, u in sources]}]}


class ParseTests(unittest.TestCase):
    def test_parse_source_variants(self):
        self.assertEqual(parse_source("https://github.com/o/r/pull/12"),
                         {"kind": "pull", "repo": "o/r", "number": 12})
        self.assertEqual(parse_source("https://github.com/o/r/pull/12/files#diff-1"),
                         {"kind": "pull", "repo": "o/r", "number": 12})
        self.assertEqual(parse_source("https://github.com/o/r/commit/abc123"),
                         {"kind": "commit", "repo": "o/r", "sha": "abc123"})
        self.assertIsNone(parse_source("https://projectdiscovery.io/blog/x"))

    def test_is_test_path(self):
        for path in ["tests/a.py", "src/a.test.ts", "x_test.go", "test_a.py", "pkg/__tests__/a.ts",
                     "src/a.spec.ts"]:
            self.assertTrue(is_test_path(path), path)
        for path in ["src/attest.py", "src/contest/a.py"]:
            self.assertFalse(is_test_path(path), path)


class FetchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.out = Path(temp.name)

    def test_fetch_pull_case(self):
        meta = fetch_case("CASE-001", "https://github.com/o/r/pull/7", FakeGh(pull_responses()))
        self.assertTrue(meta["merged"])
        self.assertEqual((meta["fix_commit"], meta["pre_fix_commit"]), ("m1", "p1"))
        self.assertTrue(meta["has_test"])
        self.assertEqual(meta["diff"], "diff --git a/x b/x\n+1\n")
        self.assertEqual(meta["diff_lines"], 2)

    def test_missing_merge_commit_falls_back_to_pr_refs(self):
        responses = pull_responses()
        responses[("api", "repos/o/r/pulls/7")] = {"merged": True, "merge_commit_sha": "gone",
                                                    "base": {"sha": "b0"}, "head": {"sha": "h1"}}
        meta = fetch_case("CASE-015", "https://github.com/o/r/pull/7", FakeGh(responses))
        self.assertEqual((meta["fix_commit"], meta["pre_fix_commit"]), ("h1", "b0"))
        self.assertIn("merge commit gone", meta["commit_note"])

    def test_fetch_commit_case(self):
        gh = FakeGh({("api", "repos/o/r/commits/abc"): {"parents": [{"sha": "p0"}], "files": [
                         {"filename": "a.py", "additions": 1, "deletions": 1}]},
                     ("api", "-H", "Accept: application/vnd.github.diff", "repos/o/r/commits/abc"): "d\n"})
        meta = fetch_case("CASE-002", "https://github.com/o/r/commit/abc", gh)
        self.assertEqual((meta["fix_commit"], meta["pre_fix_commit"], meta["merged"]), ("abc", "p0", True))
        self.assertFalse(meta["has_test"])

    def test_collect_skips_existing_and_records_error(self):
        existing = self.out / "CASE-001"
        existing.mkdir()
        (existing / "meta.json").write_text("{}")
        gh = FakeGh({})
        metas = collect_cases(rulebook(("CASE-001", "https://github.com/o/r/pull/1"),
                                       ("CASE-002", "https://github.com/o/r/pull/2")), self.out, gh)
        self.assertFalse(any("pulls/1" in " ".join(c) for c in gh.calls))
        meta = json.loads((self.out / "CASE-002" / "meta.json").read_text())
        self.assertIn("error", meta)
        self.assertEqual(len(metas), 2)

    def test_errored_case_is_retried(self):
        folder = self.out / "CASE-001"
        folder.mkdir()
        (folder / "meta.json").write_text(json.dumps({"case_id": "CASE-001", "error": "x"}))
        collect_cases(rulebook(("CASE-001", "https://github.com/o/r/pull/7")), self.out,
                      FakeGh(pull_responses()))
        self.assertNotIn("error", json.loads((folder / "meta.json").read_text()))

    def test_non_github_case_is_narrative_only(self):
        collect_cases(rulebook(("CASE-005", "https://projectdiscovery.io/blog/x")), self.out, FakeGh({}))
        meta = json.loads((self.out / "CASE-005" / "meta.json").read_text())
        self.assertIsNone(meta["repo"])
        self.assertNotIn("error", meta)
        self.assertFalse((self.out / "CASE-005" / "fix.diff").exists())

    def test_collect_writes_diff_separately(self):
        collect_cases(rulebook(("CASE-001", "https://github.com/o/r/pull/7")), self.out,
                      FakeGh(pull_responses()))
        meta = json.loads((self.out / "CASE-001" / "meta.json").read_text())
        self.assertNotIn("diff", meta)
        self.assertEqual((self.out / "CASE-001" / "fix.diff").read_text(), "diff --git a/x b/x\n+1\n")


def proposal(url, rule_ids=("RULE-001",), proposed_rule=None):
    return {"url": url, "language": "Rust", "title": "t", "mechanism": "m",
            "rule_ids": list(rule_ids), "proposed_rule": proposed_rule}


class IntakeTests(unittest.TestCase):
    def test_verify_rejects_unmerged_duplicate_and_non_github(self):
        responses = pull_responses(number=7)
        responses.update(pull_responses(repo="o/r", number=8, merged=False))
        accepted, rejected = verify_new_cases(
            [proposal("https://github.com/o/r/pull/7"),
             proposal("https://github.com/k/k/pull/1/files"),
             proposal("https://github.com/o/r/pull/8"),
             proposal("https://blog.example/x")],
            {"https://github.com/k/k/pull/1"}, FakeGh(responses), 101)
        self.assertEqual([a["case_id"] for a in accepted], ["CASE-101"])
        self.assertEqual(accepted[0]["source"], "research")
        self.assertEqual(accepted[0]["rule_ids"], ["RULE-001"])
        self.assertEqual(len(rejected), 3)
        self.assertTrue(all(r["reason"] for r in rejected))

    def test_verify_rejects_duplicates_within_batch(self):
        accepted, rejected = verify_new_cases(
            [proposal("https://github.com/o/r/pull/7"), proposal("https://github.com/o/r/pull/7#x")],
            set(), FakeGh(pull_responses()), 101)
        self.assertEqual((len(accepted), len(rejected)), (1, 1))

    def test_apply_new_cases_appends_support_without_mutating(self):
        book = {"schema_version": "1.0", "case_count": 35, "rules": [
            {"id": "RULE-001", "supporting_case_ids": ["CASE-001"], "supporting_sources": []}]}
        before = json.dumps(book)
        accepted = [{"case_id": "CASE-101", "url": "u", "rule_ids": ["RULE-001"], "proposed_rule": None}]
        new, proposed = apply_new_cases(book, accepted)
        self.assertEqual(json.dumps(book), before)
        self.assertEqual(new["rules"][0]["supporting_case_ids"], ["CASE-001", "CASE-101"])
        self.assertEqual(new["rules"][0]["supporting_sources"], [{"case_id": "CASE-101", "primary_url": "u"}])
        self.assertEqual((new["schema_version"], new["case_count"]), ("2.0", 36))
        self.assertEqual(proposed, [])

    def test_apply_collects_proposed_rules_and_ignores_unknown_ids(self):
        book = {"schema_version": "1.0", "case_count": 1, "rules": [
            {"id": "RULE-001", "supporting_case_ids": [], "supporting_sources": []}]}
        accepted = [{"case_id": "CASE-101", "url": "u", "rule_ids": ["RULE-404"], "proposed_rule": "p"}]
        new, proposed = apply_new_cases(book, accepted)
        self.assertEqual(new["rules"][0]["supporting_case_ids"], [])
        self.assertEqual(proposed, [{"case_id": "CASE-101", "proposed_rule": "p"}])


class ResearchTests(FakeCLITestCase):
    def test_research_cases_end_to_end_with_fake_codex(self):
        knowledge = self.tmp / "knowledge"
        (knowledge / "cases" / "CASE-001").mkdir(parents=True)
        (knowledge / "cases" / "CASE-001" / "meta.json").write_text(json.dumps(
            {"case_id": "CASE-001", "url": "https://github.com/k/k/pull/1"}))
        (knowledge / "rulebook.json").write_text(json.dumps({"schema_version": "1.0", "case_count": 1,
            "rules": [{"id": "RULE-001", "supporting_case_ids": [], "supporting_sources": []}]}))
        self.set_script(mode="codex", result={"cases": [
            proposal("https://github.com/o/r/pull/7", proposed_rule="new rule"),
            proposal("https://github.com/k/k/pull/1")]})
        summary = research_cases(knowledge, FakeGh(pull_responses()), BINARIES, runs=self.tmp / "runs")
        self.assertEqual(summary, {"accepted": 1, "rejected": 1, "proposed_rules": 1})
        self.assertTrue((knowledge / "cases" / "CASE-101" / "meta.json").exists())
        self.assertTrue((knowledge / "cases" / "CASE-101" / "fix.diff").exists())
        self.assertEqual(len(json.loads((knowledge / "proposed-rules.json").read_text())), 1)
        self.assertEqual(len(json.loads((knowledge / "research-rejected.json").read_text())), 1)
        book = json.loads((knowledge / "rulebook.json").read_text())
        self.assertIn("CASE-101", book["rules"][0]["supporting_case_ids"])
        self.assertIn('web_search="live"', self.calls()[0]["argv"])


if __name__ == "__main__":
    unittest.main()
