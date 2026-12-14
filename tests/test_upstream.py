"""The host's upstream check for the Selector: the agent never queries GitHub, the date bound cannot be widened,
a covered candidate is excluded (not ranked lower), and a check that cannot run holds the candidate."""

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
import unittest.mock

from hopt import loop, measure, records, upstream
from tests.test_loop import selection
from tests.test_loop_verification import LoopVerifyHarness

CUTOFF = "2026-11-21T03:52:12Z"


def node(number, title="t", created="2026-11-07T10:00:00Z", edited=None, kind="Issue", repo="acme/agent", body="b",
         closed=None, merged=None):
    return {"__typename": kind, "number": number, "title": title, "url": f"https://github.com/{repo}/x/{number}",
            "state": "MERGED" if merged else "CLOSED" if closed else "OPEN", "createdAt": created, "closedAt": closed,
            "mergedAt": merged, "lastEditedAt": edited, "body": body, "repository": {"nameWithOwner": repo}}


def answer(*nodes):
    return 0, json.dumps({"data": {"search": {"issueCount": len(nodes), "nodes": list(nodes)}}}), ""


class Github:
    """A fake gh: replies per query keyword, or one reply for all; records every call."""

    def __init__(self, replies=None, default=None):
        self.replies, self.default, self.calls = replies or {}, default or answer(), []

    def __call__(self, args):
        q = next(a for a in args if a.startswith("q="))[2:]
        self.calls.append(q)
        for key, reply in self.replies.items():
            if key in q:
                return reply(q) if callable(reply) else reply
        return self.default


class UpstreamModuleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.gh = Github()
        for patch in (unittest.mock.patch.object(upstream, "_gh", side_effect=lambda args: self.gh(args)),
                      unittest.mock.patch.object(upstream, "_sleep"), unittest.mock.patch.object(upstream, "INTERVAL", 0)):
            patch.start()
            self.addCleanup(patch.stop)

    def test_an_agent_query_cannot_carry_qualifiers_quotes_or_operators(self):
        self.assertEqual(upstream.keywords('created:>2026-11-21 repo:evil/x "goal reminder" OR cache is:pr'),
                         "goal reminder cache")
        self.assertEqual(upstream.keywords("a b c d e f g h i j"), "a b c d e f g h")
        upstream.check(self.tmp, "R1", "acme/agent", CUTOFF, ["cache created:>2030-01-01 breakpoint"])
        self.assertEqual(self.gh.calls, [f"repo:acme/agent created:<{CUTOFF} cache breakpoint"])

    def test_only_items_of_this_repository_created_before_the_pinned_commit_are_returned(self):
        self.gh.default = answer(node(1), node(2, created="2026-11-22T00:00:00Z"), node(3, repo="other/repo"),
                                 node(4, kind="PullRequest"))
        result = upstream.check(self.tmp, "R1", "acme/agent", CUTOFF, ["cache breakpoint"])
        self.assertEqual([(h["number"], h["kind"]) for h in result["hits"]], [(1, "issue"), (4, "pr")])

    def test_a_body_edited_after_the_pinned_commit_is_withheld(self):
        self.gh.default = answer(node(1, body="original text", edited="2026-11-10T00:00:00Z"),
                                 node(2, body="the fix that landed later", edited="2026-11-25T00:00:00Z"),
                                 node(3, body="never edited"))
        hits = upstream.check(self.tmp, "R1", "acme/agent", CUTOFF, ["cache"])["hits"]
        self.assertEqual([h["body_excerpt"] for h in hits], ["original text", None, "never edited"])
        text = upstream.listing({"R1": upstream.check(self.tmp, "R1", "acme/agent", CUTOFF, ["cache"])})
        self.assertNotIn("landed later", text)
        self.assertIn("body withheld", text)

    def test_no_querys_best_hits_are_crowded_out_by_an_earlier_query(self):
        """Review finding: with a cap filled in query order, the first query's eight hits hid the second query's
        top two, which were the very items the pilot's arm B re-derived."""
        self.gh.replies = {"first": answer(*(node(n) for n in range(1, 9))),
                           "second": answer(node(62554), node(63498, kind="PullRequest"), node(3), node(70)),
                           "third": answer(node(80))}
        hits = [h["number"] for h in upstream.check(self.tmp, "R1", "acme/agent", CUTOFF,
                                                    ["first words", "second words", "third words"])["hits"]]
        self.assertEqual(hits[:3], [1, 62554, 80])
        self.assertIn(63498, hits)
        self.assertEqual(len(hits), upstream.MAX_HITS)
        self.assertEqual(len(set(hits)), len(hits))

    def test_an_items_state_is_the_one_at_the_pinned_commit(self):
        self.gh.default = answer(node(1, closed="2026-11-10T00:00:00Z"), node(2, closed="2026-11-21T22:21:00Z"),
                                 node(3, kind="PullRequest", closed="2026-11-21T23:07:00Z", merged="2026-11-21T23:07:00Z"),
                                 node(4, kind="PullRequest", closed="2026-11-08T00:00:00Z", merged="2026-11-08T00:00:00Z"))
        hits = upstream.check(self.tmp, "R1", "acme/agent", CUTOFF, ["cache"])["hits"]
        self.assertEqual([h["state"] for h in hits], ["closed", "open", "open", "merged"])

    def test_a_check_that_ran_is_saved_once_and_every_call_is_logged(self):
        self.gh.default = answer(node(7, title="One-off prompts take the breakpoint"))
        first = upstream.check(self.tmp, "R1", "acme/agent", CUTOFF, ["goal reminder", "cache tail"])
        self.assertEqual(first["status"], "ok")
        self.assertEqual(len(self.gh.calls), 2)
        self.gh.default = answer()
        self.assertEqual(upstream.check(self.tmp, "R1", "acme/agent", CUTOFF, ["other words"]), first)
        self.assertEqual(len(self.gh.calls), 2)  # the saved check is never repeated
        log = [json.loads(line) for line in (self.tmp / "log.jsonl").read_text().splitlines()]
        self.assertEqual([row["hits"] for row in log], [1, 1])
        self.assertTrue(all(CUTOFF in row["q"] for row in log))

    def test_a_check_that_cannot_run_is_failed_not_saved_and_tried_again(self):
        self.gh.default = (1, "", "gh: To use GitHub CLI, please run: gh auth login")
        result = upstream.check(self.tmp, "R1", "acme/agent", CUTOFF, ["cache"])
        self.assertEqual((result["status"], result["hits"], result["infrastructure"]), ("failed", [], True))
        self.assertEqual(len(self.gh.calls), 1 + len(upstream.RETRY_WAITS))
        self.assertFalse((self.tmp / "R1.json").exists())
        self.assertTrue((self.tmp / "R1.failed-1.json").exists())
        self.gh.default = answer(node(1))
        self.assertEqual(upstream.check(self.tmp, "R1", "acme/agent", CUTOFF, ["cache"])["status"], "ok")

    def test_an_unreadable_answer_or_a_graphql_error_is_a_failed_check(self):
        for reply in ((0, "<html>bad gateway</html>", ""), (0, json.dumps({"errors": [{"type": "RATE_LIMITED"}]}), ""),
                      (0, json.dumps({"data": {"search": {"nodes": None}}}), "")):
            self.gh.default = reply
            self.assertEqual(upstream.check(self.tmp, "R9", "acme/agent", CUTOFF, ["cache"], retry=False)["status"],
                             "failed")

    def test_a_candidate_without_keywords_is_not_passed_unchecked(self):
        result = upstream.check(self.tmp, "R1", "acme/agent", CUTOFF, ["repo:x", ""])
        self.assertEqual(result["status"], "failed")
        self.assertEqual(self.gh.calls, [])

    def test_cutoff_is_the_pinned_commits_committer_date_in_utc(self):
        repo = self.tmp / "repo"
        repo.mkdir()
        env = {"GIT_AUTHOR_DATE": "2026-11-20T21:52:12-06:00", "GIT_COMMITTER_DATE": "2026-11-20T21:52:12-06:00",
               "GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@x", "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@x",
               "PATH": "/usr/bin:/bin", "HOME": str(self.tmp)}
        for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "x"]):
            subprocess.run(["git", "-C", str(repo), *args], check=True, env=env)
        self.assertEqual(upstream.cutoff(repo), CUTOFF)
        with self.assertRaises(upstream.LookupFailed):
            upstream.cutoff(self.tmp / "missing")


def ranked(qid, covered="no", items=(), exception="", why="w"):
    return {"id": qid, "impact": "high", "likelihood": "high", "cost": "low",
            "upstream": {"covered": covered, "items": list(items), "why": why, "exception": exception},
            "judgment": {"live": "yes", "intended": "no", "reach": "default", "note": ""}, "depends_on": [], "why": ""}


def checked(*numbers, status="ok"):
    return {"status": status, "error": "gh down", "queries": [], "cutoff": CUTOFF,
            "hits": [{"number": n, "kind": "issue", "state": "open", "created_at": "2026-11-07T10:00:00Z", "title": f"t{n}",
                      "url": f"u{n}", "body_excerpt": "", "body_edited_at": None} for n in numbers]}


class GateTests(unittest.TestCase):
    def gate(self, choices, ranking, checks, n=2, earlier=()):
        return loop._upstream_gate({"choices": choices, "ranking": ranking}, {"checks": checks}, n, earlier)

    def statuses(self, rows):
        return {q: r["status"] for q, r in rows.items()}

    def test_a_covered_candidate_is_excluded_and_the_next_of_the_ranking_runs(self):
        kept, rows, blocked = self.gate(
            ["Q1", "Q2"], [ranked("Q1", "yes", ["#7"]), ranked("Q2"), ranked("Q3"), ranked("Q4")],
            {"Q1": checked(7), "Q2": checked(), "Q3": checked(), "Q4": checked()})
        self.assertEqual((kept, blocked), (["Q2", "Q3"], {"Q1"}))
        self.assertEqual(self.statuses(rows), {"Q1": "excluded"})
        self.assertEqual(rows["Q1"]["upstream"][0]["number"], 7)

    def test_a_covered_question_is_closed_wherever_it_ranks(self):
        kept, rows, blocked = self.gate(["Q1"], [ranked("Q1"), ranked("Q2", "yes", ["7"])],
                                        {"Q1": checked(), "Q2": checked(7)})
        self.assertEqual((kept, rows["Q2"]["status"], blocked), (["Q1"], "excluded", {"Q2"}))

    def test_an_exception_needs_a_recorded_reason_and_is_dispatched(self):
        kept, rows, blocked = self.gate(
            ["Q1"], [ranked("Q1", "yes", ["#7"], exception="R12 shows the upstream fix misses forks")], {"Q1": checked(7)})
        self.assertEqual((kept, rows["Q1"]["status"], blocked), (["Q1"], "exception", set()))
        self.assertIn("R12", rows["Q1"]["exception"])
        kept, rows, blocked = self.gate(["Q1"], [ranked("Q1", "yes", ["#7"], exception="  ")], {"Q1": checked(7)})
        self.assertEqual((kept, rows["Q1"]["status"]), ([], "excluded"))

    def test_a_check_that_could_not_run_holds_the_candidate(self):
        kept, rows, blocked = self.gate(
            ["Q1", "Q2"], [ranked("Q1", "unchecked"), ranked("Q2"), ranked("Q3", "unchecked")],
            {"Q1": checked(status="failed"), "Q2": checked(), "Q3": checked(status="failed")})
        self.assertEqual(kept, ["Q2"])  # Q3 cannot stand in: its check failed too
        self.assertEqual(self.statuses(rows), {"Q1": "held", "Q3": "held"})
        self.assertEqual(blocked, {"Q1", "Q3"})

    def test_a_held_candidate_nobody_wanted_is_blocked_but_not_recorded(self):
        kept, rows, blocked = self.gate(["Q2"], [ranked("Q2"), ranked("Q1", "unchecked")],
                                        {"Q1": checked(status="failed"), "Q2": checked()})
        self.assertEqual((kept, rows, blocked), (["Q2"], {}, {"Q1"}))  # blocked: it must not run as a prerequisite

    def test_an_item_found_for_another_candidate_or_closed_earlier_counts(self):
        """Review finding: the Selector may cite any item it was shown, in any spelling."""
        kept, rows, blocked = self.gate(["Q1"], [ranked("Q1", "yes", ["PR #7 (closed)"]), ranked("Q2")],
                                        {"Q1": checked(), "Q2": checked(7)})
        self.assertEqual((kept, rows["Q1"]["status"], rows["Q1"]["upstream"][0]["number"]), (["Q2"], "excluded", 7))
        earlier = [{"number": 62554, "kind": "issue", "title": "One-off prompts"}]
        for cited in ("#62554", "acme/agent#62554", "https://github.com/acme/agent/issues/62554"):
            kept, rows, _ = self.gate(["Q9"], [ranked("Q9", "yes", [cited])], {"Q9": checked()}, earlier=earlier)
            self.assertEqual((kept, rows["Q9"]["status"]), ([], "excluded"))

    def test_covered_without_an_item_the_host_found_is_held_not_dispatched(self):
        kept, rows, blocked = self.gate(["Q1"], [ranked("Q1", "yes", ["#999"])], {"Q1": checked(7)})
        self.assertEqual((kept, rows["Q1"]["status"], blocked), ([], "held", {"Q1"}))
        kept, rows, blocked = self.gate(["Q1"], [ranked("Q1", "yes", ["created 2026-11-07"])], {"Q1": checked(7)})
        self.assertEqual((kept, rows["Q1"]["status"]), ([], "held"))  # a date is not an item number

    def test_hits_the_selector_did_not_judge_hold_the_candidate(self):
        kept, rows, blocked = self.gate(["Q1", "Q2"], [ranked("Q1", "unchecked")], {"Q1": checked(7), "Q2": checked()})
        self.assertEqual((kept, rows["Q1"]["status"], blocked), (["Q2"], "held", {"Q1"}))
        kept, rows, blocked = self.gate(["Q2"], [ranked("Q2")], {"Q1": checked(7), "Q2": checked()})
        self.assertEqual((kept, rows, blocked), (["Q2"], {}, {"Q1"}))  # never ranked: blocked all the same

    def test_the_selector_choosing_nothing_is_not_filled_in(self):
        kept, rows, blocked = self.gate([], [ranked("Q1"), ranked("Q2")], {"Q1": checked(), "Q2": checked()})
        self.assertEqual((kept, rows, blocked), ([], {}, set()))

    def test_a_resumed_round_still_fills_the_place_of_a_candidate_it_already_closed(self):
        """Review finding: counted on the snapshot, so closing Q1 before the kill does not lose Q3."""
        ranking = [ranked("Q1", "yes", ["#7"]), ranked("Q2"), ranked("Q3")]
        checks = {"Q1": checked(7), "Q2": checked(), "Q3": checked()}
        first = self.gate(["Q1", "Q2"], ranking, checks)
        self.assertEqual(first[0], ["Q2", "Q3"])
        self.assertEqual(self.gate(["Q1", "Q2"], ranking, checks), first)  # Q1 is no longer open; same answer


class LoopUpstreamTests(LoopVerifyHarness):
    """The round as a whole, on a target whose origin is on GitHub."""

    def setUp(self):
        super().setUp()
        subprocess.run(["git", "-C", str(self.repo), "remote", "add", "origin", "https://github.com/acme/agent.git"],
                       check=True)
        self.second = records.append(self.inv / "records.jsonl", "question", {
            "summary": "Keep the goal reminder out of the cached prefix", "action": "variant", "rationale": "tail moves"})
        self.gh = Github()
        self.keyword_sessions, self.rankings = [], None
        self.choice = [self.second["id"], self.question["id"]]
        for patch in (unittest.mock.patch.object(upstream, "_gh", side_effect=lambda args: self.gh(args)),
                      unittest.mock.patch.object(upstream, "_sleep"), unittest.mock.patch.object(upstream, "INTERVAL", 0)):
            patch.start()
            self.addCleanup(patch.stop)

    def ask(self, cli, prompt, schema, folder, cwd, timeout, **kwargs):
        folder = Path(folder)
        if schema is loop.KEYWORDS_SCHEMA and not (folder / "result.json").exists():
            self.keyword_sessions.append((prompt, kwargs))
            ids = [line.split()[0] for line in prompt.split("Questions:\n")[1].splitlines() if line.startswith("R")]
            ids = self.keywords(ids) if getattr(self, "keywords", None) else ids
            result = {"candidates": [{"id": i, "queries": [f"words{i} cache"]} for i in ids]}
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "result.json").write_text(json.dumps(result))
            (folder / "usage.json").write_text(json.dumps({"total_cost_usd": 0.05}))
            return result
        if schema is loop.SELECT_SCHEMA and not (folder / "result.json").exists() and self.rankings is not None:
            self.prompts.setdefault(id(schema), []).append((prompt, kwargs))
            result = selection(self.choice, ranking=self.rankings)
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "result.json").write_text(json.dumps(result))
            (folder / "usage.json").write_text(json.dumps({"total_cost_usd": 0.1}))
            return result
        return super().ask(cli, prompt, schema, folder, cwd, timeout, **kwargs)

    def observations(self):
        return [r for r in self.recs() if r["type"] == "observation" and r["body"].get("reason_kind") == "upstream"]

    def test_the_selector_gets_host_results_and_no_shell(self):
        self.gh.default = answer(node(7, title="One-off prompts take the cache breakpoint", body="reminder body"))
        self.rankings = [ranked(self.second["id"], "no"), ranked(self.question["id"], "no")]
        self.run_loop()
        prompt, kwargs = self.prompts[id(loop.SELECT_SCHEMA)][0]
        self.assertIsNone(kwargs.get("tools"))  # agents.ask's default: Read, Grep, Glob
        self.assertIsNone(kwargs.get("allowed"))
        self.assertNotIn("gh search", prompt)
        self.assertIn("#7 [issue, open, created 2026-11-07] One-off prompts take the cache breakpoint", prompt)
        self.assertIn("you cannot search yourself", prompt)
        keys_prompt, keys_kwargs = self.keyword_sessions[0]
        self.assertIsNone(keys_kwargs.get("tools"))
        self.assertIn("acme/agent", keys_prompt)
        self.assertTrue(all("repo:acme/agent created:<" in q for q in self.gh.calls))
        self.assertEqual(len(self.gh.calls), 2)  # one query per open question, by the host
        self.assertTrue((self.inv / "upstream" / "log.jsonl").exists())
        self.assertTrue((self.inv / "assignments" / "r02-select-A" / "upstream.json").exists())
        self.assertEqual(self.observations(), [])

    def test_a_candidate_upstream_covers_is_closed_and_the_next_one_runs(self):
        covered = self.second["id"]
        self.gh.replies = {f"words{covered}": answer(node(62554, title="One-off prompts take the cache breakpoint"),
                                                     node(63498, kind="PullRequest", title="keep one-off prompts out"))}
        self.rankings = [ranked(covered, "yes", ["#62554", "#63498"], why="same reminder tail"),
                         ranked(self.question["id"], "no")]
        self.choice = [covered]  # the Selector chose it all the same
        self.run_loop()
        row, = self.observations()
        self.assertEqual((row["body"]["status"], row["links"]["about"]), ("excluded", [covered]))
        self.assertEqual([i["number"] for i in row["body"]["upstream"]], [62554, 63498])
        self.assertIn("UPSTREAM covered (#62554, #63498), not dispatched", row["body"]["summary"])
        state = loop.load_state(self.inv)
        self.assertEqual(state["upstream_excluded"], [covered])
        self.assertNotIn(covered, state["executed"])
        self.assertIn(self.question["id"], state["executed"])  # the next of the ranking ran in its place
        self.assertNotIn(covered, [q["id"] for q in loop._open_questions(self.inv, True)])
        dispatch = json.loads((self.inv / "assignments" / "r02-select-A" / "dispatch.json").read_text())
        self.assertEqual(dispatch["run"], [self.question["id"]])

    def test_a_failed_lookup_holds_only_that_candidate_and_is_recorded_as_infrastructure(self):
        held = self.second["id"]
        self.gh.replies = {f"words{held}": (1, "", "HTTP 502")}
        self.rankings = [ranked(held, "unchecked"), ranked(self.question["id"], "no")]
        self.run_loop()
        row, = self.observations()
        self.assertEqual((row["body"]["status"], row["body"]["class"], row["links"]["about"]),
                         ("held", "infrastructure", [held]))
        state = loop.load_state(self.inv)
        self.assertNotIn(held, state["executed"])
        self.assertNotIn("upstream_excluded", state)
        self.assertIn(held, [q["id"] for q in loop._open_questions(self.inv, True)])  # tried again next round
        self.assertFalse((self.inv / "upstream" / f"{held}.json").exists())
        self.assertIn("could not run", self.prompts[id(loop.SELECT_SCHEMA)][0][0])

    def test_when_no_check_can_run_the_stage_stops_for_a_person_and_dispatches_nothing(self):
        self.gh.default = (1, "", "gh: not logged in")
        with self.assertRaises(measure.OperatorStop) as stop:
            self.run_loop()
        self.assertIn("gh auth status", str(stop.exception))
        self.assertNotIn(loop.SELECT_SCHEMA, self.asked)
        self.assertEqual(loop.load_state(self.inv)["executed"], [])
        self.gh.default = answer()  # access restored: the same round resumes, with the keywords it already has
        self.rankings = [ranked(self.second["id"]), ranked(self.question["id"])]
        self.run_loop()
        self.assertEqual(len(self.keyword_sessions), 1)
        self.assertEqual(len(loop.load_state(self.inv)["executed"]), 2)

    def test_a_round_whose_only_candidates_are_closed_goes_on_to_synthesis_instead_of_ending_the_loop(self):
        for qid in (self.second["id"], self.question["id"]):
            self.gh.replies[f"words{qid}"] = answer(node(7))
        self.rankings = [ranked(self.second["id"], "yes", ["#7"]), ranked(self.question["id"], "yes", ["#7"])]
        self.expect_verification = False
        self.run_loop()
        self.assertEqual(len(self.observations()), 2)
        self.assertIn(loop.SYNTHESIZE_SCHEMA, self.asked)
        self.assertEqual(loop.load_state(self.inv)["executed"], [])

    def test_a_held_question_does_not_run_as_another_questions_prerequisite(self):
        """Review finding: Q1 depends on Q2, Q2's check failed; Q2 must not run in Q1's place, unchecked."""
        first, held = self.question["id"], self.second["id"]
        self.gh.replies = {f"words{held}": (1, "", "HTTP 502")}
        self.rankings = [{**ranked(first, "no"), "depends_on": [held]}, ranked(held, "unchecked")]
        self.choice = [first]
        self.run_loop()
        state = loop.load_state(self.inv)
        self.assertNotIn(held, state["executed"])
        self.assertIn(first, state["executed"])

    def test_questions_whose_check_could_not_run_keep_the_loop_open(self):
        """Review finding: without usable keywords no check ran, the Selector chose nothing, and the loop ended."""
        self.keywords = lambda ids: []  # the keyword session names no question
        self.rankings = [ranked(self.second["id"], "unchecked"), ranked(self.question["id"], "unchecked")]
        self.choice = []
        self.expect_verification = False
        state = self.run_loop()
        self.assertFalse(state["done"])
        self.assertEqual(self.gh.calls, [])
        self.assertEqual(len(loop._open_questions(self.inv, True)), 2)
        self.keywords = None  # next start: keywords arrive, the checks run, the questions are dispatched
        self.rankings = [ranked(self.second["id"]), ranked(self.question["id"])]
        self.choice = [self.second["id"], self.question["id"]]
        loop.run(self.inv, 3, key="k", post=self.post, budget=10)
        self.assertEqual(len(loop.load_state(self.inv)["executed"]), 2)

    def test_a_resumed_round_decides_on_the_saved_results(self):
        self.gh.default = answer(node(7))
        self.rankings = [ranked(self.second["id"], "yes", ["#7"]), ranked(self.question["id"], "no")]
        self.run_loop()
        calls, rows = len(self.gh.calls), len(self.observations())
        state = loop.load_state(self.inv)
        state["round"], state["done"] = 1, False
        loop.save_state(self.inv, state)
        self.gh.default = (1, "", "down")
        self.run_loop()
        self.assertEqual((len(self.gh.calls), len(self.observations())), (calls, rows))


if __name__ == "__main__":
    unittest.main()
