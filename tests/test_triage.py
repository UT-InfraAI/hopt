import json
import subprocess
import unittest
import unittest.mock

from tests.helpers import FakeGh, FakeCLITestCase, init_git_repo, make_finding
from hopt.triage import final_candidates, queries, symbols, triage


def candidate(cid, finding=None, rung=0, deep_of=None):
    c = {"id": cid, "rung": rung, "finding": finding or make_finding()}
    if deep_of:
        c["deep_of"] = deep_of
    return c


class TriageTests(FakeCLITestCase):
    def write(self, mode, cands):
        (self.tmp / mode).mkdir(parents=True, exist_ok=True)
        (self.tmp / mode / "candidates.json").write_text(json.dumps(cands))

    def test_final_candidates_replace_traced_sources_and_drop_failed_citations(self):
        self.write("single", [candidate("s1"), candidate("s2"), candidate("s3", rung=None)])
        self.write("single+deep", [candidate("d1", deep_of=["s1"])])
        self.assertEqual([c["id"] for c in final_candidates(self.tmp)], ["d1", "s2"])

    def test_symbols_prefer_specific_identifiers(self):
        finding = make_finding(quote="msgs = self._sanitize_empty_content(apply(markMessageAt(x)))")
        self.assertEqual(symbols(finding), ["_sanitize_empty_content", "markMessageAt"])
        self.assertEqual(queries(finding)[-2:], ["Check clock", "clock placement"])

    def test_triage_records_hits_and_pinning_tests(self):
        repo = self.tmp / "repo"
        repo.mkdir()
        (repo / "src.py").write_text("def mark_tail_part(): pass\n")
        (repo / "tests").mkdir()
        (repo / "tests" / "test_cache.py").write_text("mark_tail_part()\n")
        init_git_repo(repo)
        finding = make_finding(quote="mark_tail_part()")
        self.write("single", [candidate("s1", finding)])
        hit = {"number": 7, "title": "t", "state": "OPEN", "url": "u", "isPullRequest": False}
        args = lambda q: ("search", "issues", q, "--repo", "o/r", "--include-prs", "--limit", "5",
                          "--json", "number,title,state,url,isPullRequest")
        gh = FakeGh({args("mark_tail_part"): [hit], args("clock placement"): [hit]})
        with unittest.mock.patch("hopt.triage._sleep"):
            rows = triage(self.tmp, repo, "o/r", gh)
        self.assertEqual(rows[0]["upstream_hits"][0]["queries"], ["mark_tail_part", "clock placement"])
        self.assertEqual(rows[0]["pinning_tests"], [{"path": "tests/test_cache.py", "symbols": ["mark_tail_part"]}])
        self.assertTrue((self.tmp / "triage.json").exists())

    def test_evaluation_searches_only_before_the_fix_and_hides_the_fix_itself(self):
        repo = self.tmp / "repo"
        repo.mkdir()
        (repo / "src.py").write_text("def mark_tail_part(): pass\n")
        init_git_repo(repo)
        self.write("single", [candidate("s1", make_finding(quote="mark_tail_part()"))])
        fix = {"number": 9, "title": "fix", "state": "MERGED", "url": "u", "isPullRequest": True}
        old = {"number": 3, "title": "report", "state": "OPEN", "url": "u", "isPullRequest": False}
        args = lambda q: ("search", "issues", q + " created:<2026-08-01", "--repo", "o/r", "--include-prs",
                          "--limit", "5", "--json", "number,title,state,url,isPullRequest")
        gh = FakeGh({args("mark_tail_part"): [fix, old], args("clock placement"): [old]})
        with unittest.mock.patch("hopt.triage._sleep"):
            rows = triage(self.tmp, repo, "o/r", gh, evaluation={"before": "2026-08-01", "hide_numbers": [9]})
        self.assertEqual([h["number"] for h in rows[0]["upstream_hits"]], [3])

    def test_threads_carry_text_notes_and_one_hop_references(self):
        from hopt.triage import threads
        user = lambda login, kind="User": {"login": login, "type": kind}
        pr = {"title": "feat: deferred tools", "state": "closed", "created_at": "2026-11-01T00:00:00Z",
              "user": user("dev"), "body": "Refs #20. Also see #20 and https://x/#99.",
              "pull_request": {"merged_at": "2026-11-09T00:00:00Z"}}
        design = {"title": "Tool discovery", "state": "open", "created_at": "2026-10-01T00:00:00Z",
                  "user": user("lead"), "body": "Design."}
        gh = FakeGh({
            ("api", "repos/o/r/issues/7"): pr,
            ("api", "repos/o/r/issues/7/comments?per_page=100"): [
                {"user": user("ci[bot]", "Bot"), "created_at": "2026-11-02T00:00:00Z", "body": "preview"},
                {"user": user("lead"), "created_at": "2026-11-03T00:00:00Z", "body": "looks good"}],
            ("api", "repos/o/r/pulls/7/reviews?per_page=100"): [
                {"user": user("lead"), "submitted_at": "2026-11-04T00:00:00Z", "body": ""}],
            ("api", "repos/o/r/issues/20"): design,
            ("api", "repos/o/r/issues/20/comments?per_page=100"): [
                {"user": user("lead"), "created_at": "2026-10-20T00:00:00Z",
                 "body": "Tradeoff: changing the tool list can invalidate prompt caches."}]})
        read = threads("o/r", [{"number": 7}], gh)
        self.assertEqual([t["number"] for t in read], [7, 20])
        self.assertEqual(read[0]["state"], "merged")
        self.assertEqual(read[0]["notes"], [{"author": "lead", "date": "2026-11-03", "text": "looks good"}])
        self.assertEqual(read[0]["refs"], [20])
        self.assertEqual(read[1]["referenced_by"], 7)
        self.assertIn("invalidate prompt caches", read[1]["notes"][0]["text"])

    def test_threads_hide_the_fix_and_anything_written_after_it(self):
        from hopt.triage import thread
        user = {"login": "a", "type": "User"}
        gh = FakeGh({
            ("api", "repos/o/r/issues/3"): {"title": "t", "state": "open", "created_at": "2026-07-01T00:00:00Z",
                                            "user": user, "body": ""},
            ("api", "repos/o/r/issues/3/comments?per_page=100"): [
                {"user": user, "created_at": "2026-07-05T00:00:00Z", "body": "early"},
                {"user": user, "created_at": "2026-08-02T00:00:00Z", "body": "fixed by #9"}],
            ("api", "repos/o/r/issues/4"): {"title": "t", "state": "open", "created_at": "2026-08-05T00:00:00Z",
                                            "user": user, "body": ""}})
        evaluation = {"before": "2026-08-01", "hide_numbers": [9]}
        self.assertEqual([n["text"] for n in thread("o/r", 3, gh, evaluation)["notes"]], ["early"])
        self.assertIsNone(thread("o/r", 4, gh, evaluation))
        self.assertIsNone(thread("o/r", 9, gh, evaluation))

    def test_prs_behind_the_cited_files_are_read_first(self):
        import hopt.triage as triage_module
        from hopt.triage import change_prs, threads
        repo = init_git_repo(self.tmp / "repo")
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.strip()
        evidence = lambda path: {"path": path, "start_line": 1, "end_line": 1, "quote": "x"}
        finding = {**make_finding(), "evidence": [evidence("src/ops/tools.rs"), evidence("tests/tools.rs"),
                                                  evidence("src/ops/tools.rs")]}
        commits = f"repos/o/r/commits?path=src/ops/tools.rs&per_page=3&sha={head}"
        gh = FakeGh({("api", commits): [{"sha": "c1"}, {"sha": "c2"}],
                     ("api", "repos/o/r/commits/c1/pulls"): [{"number": 13378, "merged_at": "2026-11-09"}],
                     ("api", "repos/o/r/commits/c2/pulls"): [{"number": 13378, "merged_at": "2026-11-09"},
                                                             {"number": 13001, "merged_at": None}]})
        self.assertEqual(change_prs(repo, "o/r", finding, gh), [13378])
        self.assertFalse(any("tests/tools.rs" in "".join(c) for c in gh.calls))
        with unittest.mock.patch.object(triage_module, "thread",
                                        side_effect=lambda slug, n, gh, ev=None: {"number": n, "refs": []}):
            read = threads("o/r", [{"number": 1}], gh, changed=[13378], reports=[5319, 1])
        self.assertEqual([(t["number"], t["why"]) for t in read],
                         [(13378, "changed the cited code"), (1, "search hit"),
                          (5319, "cache report on the same component")])

    def test_cache_reports_match_on_a_shared_component_word_and_search_once_per_repo(self):
        import hopt.triage as triage_module
        from hopt.triage import CACHE_QUERIES, cache_reports
        triage_module._cache_hits.clear()
        self.addCleanup(triage_module._cache_hits.clear)
        args = lambda q: ("search", "issues", q, "--repo", "o/r", "--include-prs", "--limit", "10",
                          "--json", "number,title,state,url,isPullRequest")
        same = {"number": 5319, "title": "Preserve the prompt-cache prefix during automatic summarization"}
        other = {"number": 77, "title": "Prompt cache misses after tool schema change"}
        gh = FakeGh({args("prompt cache"): [same, other], args("cache prefix"): [same],
                     args("prompt cache created:<2026-08-01"): [same, other]})
        finding = make_finding(title="Send the compaction summary through the main handler over the warm history")
        with unittest.mock.patch("hopt.triage._sleep"):
            self.assertEqual(cache_reports("o/r", finding, gh), [5319])
            self.assertEqual(cache_reports("o/r", make_finding(title="Tool schema order changes"), gh), [77])
            evaluation = {"before": "2026-08-01", "hide_numbers": [5319]}
            self.assertEqual(cache_reports("o/r", finding, gh, evaluation), [])
            self.assertEqual(cache_reports("o/r", make_finding(title="Tool schema order"), gh, evaluation), [77])
        searches = [c for c in gh.calls if c[0] == "search"]
        self.assertEqual(len(searches), 2 * len(CACHE_QUERIES))

    def test_long_text_keeps_its_late_lines_about_caching(self):
        from hopt.triage import excerpt
        text = "Suggested MVP. " + "Detail. " * 150 + "Tradeoff: changing the tool list can invalidate prompt caches. Done."
        kept = excerpt(text, 500)
        self.assertTrue(kept.startswith("Suggested MVP."))
        self.assertIn("... Tradeoff: changing the tool list can invalidate prompt caches.", kept)
        self.assertNotIn("Done.", kept)
        self.assertEqual(excerpt("short", 500), "short")

    def test_common_symbols_are_dropped(self):
        repo = self.tmp / "repo"
        repo.mkdir()
        for i in range(16):
            (repo / f"f{i}.py").write_text("tool_result\n")
        (repo / "g.py").write_text("rare_marker_fn\n")
        init_git_repo(repo)
        from hopt.triage import rare_symbols
        finding = make_finding(quote="rare_marker_fn(tool_result)")
        self.assertEqual(rare_symbols(repo, finding), ["rare_marker_fn"])


if __name__ == "__main__":
    unittest.main()
