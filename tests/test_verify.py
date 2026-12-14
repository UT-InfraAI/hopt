import json

from tests.helpers import BINARIES, FakeCLITestCase, init_git_repo, make_finding
from hopt.verify import verify

VERDICT = {"entry_point": "cli chat", "entry_path": [], "reachable": "no", "mechanism_holds": "yes",
           "trigger": "t", "frequency": "f", "exaggerations": [], "intended": "no", "intent_evidence": [],
           "upstream": "new", "upstream_ref": "", "unverified_provider_assumptions": [],
           "tradeoffs": [], "wins_when": "", "changes_content": "no", "headline": "h", "premises": [],
           "verdict": "reject", "reason": "config never assigned"}


class VerifyTests(FakeCLITestCase):
    def test_one_session_per_triaged_candidate_with_hits_in_prompt(self):
        repo = init_git_repo(self.tmp / "repo")
        out = self.tmp / "out"
        (out / "single").mkdir(parents=True)
        cands = [{"id": f"s{i}", "rung": 0, "finding": make_finding(title=f"T{i}")} for i in (1, 2)]
        (out / "single" / "candidates.json").write_text(json.dumps(cands))
        hit = {"number": 62554, "title": "goal reminder breaks cache", "state": "OPEN", "url": "u",
               "isPullRequest": False, "queries": ["q"]}
        (out / "triage.json").write_text(json.dumps([
            {"candidate": "s1", "symbols": [], "upstream_hits": [hit], "pinning_tests": []},
            {"candidate": "s2", "symbols": [], "upstream_hits": [], "pinning_tests": []}]))
        self.set_script(result=VERDICT)
        rows = verify(out, repo, BINARIES)
        self.assertEqual([r["candidate"] for r in rows], ["s1", "s2"])
        self.assertEqual(rows[0]["verdict"], "reject")
        self.assertIn("goal reminder breaks cache", self.calls()[0]["prompt"])
        self.assertIn("VERIFIED", self.calls()[0]["prompt"])
        verify(out, repo, BINARIES)
        self.assertEqual(len(self.calls()), 2)
        argv = self.calls()[0]["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], "claude-opus-5-5")

    def test_model_override(self):
        repo = init_git_repo(self.tmp / "repo")
        out = self.tmp / "out"
        (out / "single").mkdir(parents=True)
        (out / "single" / "candidates.json").write_text(json.dumps([{"id": "s1", "rung": 0, "finding": make_finding()}]))
        (out / "triage.json").write_text(json.dumps([{"candidate": "s1", "symbols": [], "upstream_hits": [],
                                                      "pinning_tests": []}]))
        self.set_script(result=VERDICT)
        verify(out, repo, BINARIES, model="claude-sonnet-5-5")
        argv = self.calls()[0]["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], "claude-sonnet-5-5")


class PremiseTests(FakeCLITestCase):
    def setUp(self):
        super().setUp()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        (self.repo / "prompt.rs").write_text('let ts = Utc::now().format("%H:00");\n')
        init_git_repo(self.repo)

    def premise(self, quote, about_request, reaches):
        return {"claim": "c", "about_request": about_request, "reaches_request": reaches,
                "citation": {"path": "prompt.rs", "start_line": 1, "end_line": 1, "quote": quote}}

    def test_request_claims_must_be_traced_and_quotes_must_exist(self):
        from hopt.verify import goes_to_repro, unconfirmed_premises
        result = {"verdict": "reject", "premises": [
            self.premise('Utc::now().format("%H:00")', True, "unclear"),
            self.premise("Utc::now()", False, "unclear"),
            self.premise("not in the file", False, "yes"),
            self.premise("Utc::now()", True, "yes")]}
        flagged = unconfirmed_premises(result, self.repo)
        self.assertEqual([(f["quote_found"], f["reaches_request"]) for f in flagged],
                         [(True, "unclear"), (False, "yes")])
        self.assertTrue(goes_to_repro({**result, "unconfirmed_premises": flagged}))
        self.assertFalse(goes_to_repro({"verdict": "reject", "unconfirmed_premises": []}))
        self.assertTrue(goes_to_repro({"verdict": "keep"}))

    def test_verifier_reads_thread_text_not_only_titles(self):
        out = self.tmp / "out"
        (out / "single").mkdir(parents=True)
        (out / "single" / "candidates.json").write_text(json.dumps([{"id": "s1", "rung": 0, "finding": make_finding()}]))
        thread = {"number": 10330, "title": "Make subdirectory hints injection resume-safe", "kind": "issue",
                  "state": "open", "author": "lead", "date": "2026-07-08", "body": "keeps prompt caching stable",
                  "notes": [{"author": "lead", "date": "2026-09-14", "text": "not in the system prompt"}], "refs": []}
        hit = {"number": 10330, "title": thread["title"], "state": "OPEN", "url": "u", "isPullRequest": False}
        other = {"number": 5, "title": "unrelated", "state": "OPEN", "url": "u", "isPullRequest": False}
        (out / "triage.json").write_text(json.dumps([{"candidate": "s1", "symbols": [], "upstream_hits": [hit, other],
                                                      "threads": [thread], "pinning_tests": []}]))
        self.set_script(result=VERDICT)
        rows = verify(out, self.repo, BINARIES)
        prompt = self.calls()[0]["prompt"]
        self.assertIn("keeps prompt caching stable", prompt)
        self.assertIn("[lead 2026-09-14] not in the system prompt", prompt)
        self.assertIn('"title": "unrelated"', prompt)
        self.assertEqual(rows[0]["unconfirmed_premises"], [])
