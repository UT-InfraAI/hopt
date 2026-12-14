import json
import unittest

from tests.helpers import BINARIES, RULEBOOK, FakeCLITestCase, init_git_repo, make_finding, make_result
from hopt.agents import claude_command
from hopt.detect import (PLAIN_SESSIONS, REPEAT_COUNT, SCOUT_MODEL, debate_status, deep_targets, guard_repo, moderate,
                         run_debate, run_deep, run_plain, run_plain_review, run_scout, run_single, run_single_repeat,
                         run_wide)
from hopt.prompts import REGIONS, WIDE_FOCUS, static_prompt, task_prompt


class DetectTestCase(FakeCLITestCase):
    def setUp(self):
        super().setUp()
        self.repo = init_git_repo(self.tmp / "repo")
        self.cases = self.tmp / "cases"
        self.cases.mkdir()
        self.out = self.tmp / "out"


class WideTests(DetectTestCase):
    def test_uncapped_sessions_start_at_different_regions_and_are_grouped(self):
        from hopt.detect import DEEP_TOPS, WIDE_SESSIONS
        per_session = [make_result(make_finding(title=f"T{i}a"), make_finding(title=f"T{i}b")) for i in range(1, 5)]
        ids = [f"h:wide:{i}" for i in range(1, 2 * WIDE_SESSIONS + 1)]
        self.set_script(results=[*per_session, {"groups": [{"member_ids": ids[:2], "title": "a", "rank": 2},
                                                           {"member_ids": ids[2:], "title": "b", "rank": 1}]}])
        candidates = run_wide(self.repo, "h", self.out, RULEBOOK, self.cases, BINARIES)
        self.assertEqual([c["id"] for c in candidates], ids)
        self.assertEqual([c["sessions"] for c in candidates][::2], [[f"session-{i}"] for i in range(1, 5)])
        self.assertEqual([c["group_rank"] for c in candidates[:3]], [2, 2, 1])
        calls = self.calls()
        systems = {c["argv"][c["argv"].index("--append-system-prompt") + 1] for c in calls[:WIDE_SESSIONS]}
        self.assertEqual(systems, {static_prompt(RULEBOOK, WIDE_FOCUS)})
        self.assertNotIn("at most three strong candidates", next(iter(systems)))
        firsts = [c["prompt"].split("starting here):\n1. ")[1].split("\n")[0] for c in calls[:WIDE_SESSIONS]]
        self.assertEqual(firsts, REGIONS[:WIDE_SESSIONS])
        self.assertIsNone(DEEP_TOPS["wide"])  # every group is traced

    def test_the_wide_deep_pass_traces_every_group(self):
        groups = [{"id": f"h:wide:{i}", "rung": 0, "group": f"g{i}", "group_rank": i, "finding": make_finding()}
                  for i in range(1, 9)]
        (self.out / "wide").mkdir(parents=True)
        (self.out / "wide" / "candidates.json").write_text(json.dumps(groups))
        self.set_script(result=make_result())
        run_deep(self.repo, "h", self.out, RULEBOOK, self.cases, "wide", BINARIES)
        self.assertEqual(len(self.calls()), 8)


class PlainReviewTests(DetectTestCase):
    def test_b2_is_one_plain_session_with_the_fixed_self_review_text(self):
        from hopt.prompts import PLAIN_SYSTEM
        self.set_script(result=make_result(make_finding()))
        [c] = run_plain_review(self.repo, "h", self.out, RULEBOOK, self.cases, BINARIES)
        self.assertEqual((c["mode"], c["sessions"]), ("plain-review", ["session-1"]))
        call = self.calls()[0]
        self.assertIn("report only the ones you are\nconfident are real, ranked by expected cost impact", call["prompt"])
        self.assertNotIn("RULE LIBRARY", call["prompt"])
        self.assertEqual(call["argv"][call["argv"].index("--append-system-prompt") + 1], PLAIN_SYSTEM)


class SingleTests(DetectTestCase):
    def test_run_single_writes_candidates(self):
        self.set_script(mode="claude", result=make_result(make_finding()))
        candidates = run_single(self.repo, "h", self.out, RULEBOOK, self.cases, BINARIES)
        stored = json.loads((self.out / "single" / "candidates.json").read_text())
        self.assertEqual(stored, candidates)
        [c] = candidates
        self.assertEqual((c["mode"], c["sessions"], c["rung"]), ("single", ["session-1"], 0))

    def test_static_prompt_has_rules_and_no_per_harness_text(self):
        static = static_prompt({**RULEBOOK, "target_fixed": ["https://x/pull/9"]})
        for text in ("RULE LIBRARY:", "Fundamental model", "at most three strong candidates",
                     "final serialized provider request"):
            self.assertIn(text, static)
        for text in (str(self.repo), str(self.cases), "https://x/pull/9"):
            self.assertNotIn(text, static)
        self.assertEqual(static, static_prompt(RULEBOOK))

    def test_task_prompt_names_repo_cases_and_target_fixes(self):
        prompt = task_prompt(self.repo, {**RULEBOOK, "target_fixed": ["https://x/pull/9"]}, self.cases)
        self.assertIn(str(self.cases), prompt)
        self.assertIn("ALREADY FIXED IN THIS REPOSITORY", prompt)
        self.assertIn("https://x/pull/9", prompt)
        self.assertNotIn("RULE LIBRARY:", prompt)

    def test_claude_gets_static_part_as_system_prompt_and_codex_inline(self):
        self.set_script(mode="claude", result=make_result())
        run_single(self.repo, "h", self.out, RULEBOOK, self.cases, BINARIES)
        call = self.calls()[0]
        system = call["argv"][call["argv"].index("--append-system-prompt") + 1]
        self.assertEqual(system, static_prompt(RULEBOOK))
        self.assertNotIn("RULE LIBRARY:", call["prompt"])
        from hopt.agents import ask
        self.set_script(mode="codex", result={"a": "x"})
        ask("codex", "TASK", {"type": "object", "properties": {"a": {"type": "string"}}}, self.tmp / "cx",
            self.repo, 30, binaries=BINARIES, system="STATIC")
        self.assertEqual(self.calls()[-1]["prompt"], "STATIC\nTASK")

    def test_claude_gets_cases_dir_access(self):
        self.set_script(mode="claude", result=make_result())
        run_single(self.repo, "h", self.out, RULEBOOK, self.cases, BINARIES)
        argv = self.calls()[0]["argv"]
        self.assertEqual(argv[argv.index("--add-dir") + 1], str(self.cases))

    def test_repeat_runs_nine_sessions_with_unique_ids(self):
        self.assertEqual(REPEAT_COUNT, 9)
        self.set_script(mode="claude", results=[make_result(make_finding())] * REPEAT_COUNT +
                        [{"groups": [{"member_ids": [f"h:single-repeat:{i}" for i in range(1, 10)],
                                      "title": "clock", "rank": 1}]}])
        candidates = run_single_repeat(self.repo, "h", self.out, RULEBOOK, self.cases, BINARIES)
        self.assertEqual(len(self.calls()), REPEAT_COUNT + 1)
        self.assertEqual(len({c["id"] for c in candidates}), REPEAT_COUNT)
        self.assertTrue(all(c["group"] == "g1" for c in candidates))

    def test_plain_baseline_gets_no_method_knowledge_and_hopts_session_budget(self):
        self.assertEqual(PLAIN_SESSIONS, 10)  # scored as one session, or as a prefix matching hopt's cost
        self.set_script(mode="claude", result=make_result(make_finding(rule_ids=())))
        candidates = run_plain(self.repo, "h", self.out, RULEBOOK, self.cases, BINARIES)
        calls = self.calls()
        self.assertEqual(len(calls), PLAIN_SESSIONS)
        self.assertEqual(len({c["id"] for c in candidates}), PLAIN_SESSIONS)
        self.assertTrue(all(c["rung"] == 0 and c["mode"] == "plain" for c in candidates))
        for call in calls:
            text = call["prompt"] + " ".join(call["argv"])
            for leaked in ("RULE LIBRARY", "Fundamental model", "final serialized provider request",
                           str(self.cases), "--add-dir"):
                self.assertNotIn(leaked, text)
            self.assertIn("verbatim quote", text)

    def test_scout_inventories_sources_with_sonnet_then_opus_reviews_every_row(self):
        inventory = {"sources": [{"id": "S1", "what": "HEARTBEAT.md contents", "category": "injected_file",
                                  "where_in_request": "system", "changes_when": "heartbeat job rewrites it",
                                  "path": "agent.py", "start_line": 1, "end_line": 1, "quote": "x"}]}
        opus = {**make_result(make_finding()), "source_review": [
            {"source_id": "S1", "varies": "conditional", "condition": "heartbeat", "before_boundary": "yes"}]}
        self.set_script(mode="claude", results=[inventory, opus])
        candidates = run_scout(self.repo, "h", self.out, RULEBOOK, self.cases, BINARIES)
        scout_call, opus_call = self.calls()
        self.assertEqual(scout_call["argv"][scout_call["argv"].index("--model") + 1], SCOUT_MODEL)
        self.assertIn("client", scout_call["prompt"].lower())
        self.assertNotIn("RULE LIBRARY", scout_call["prompt"] + " ".join(scout_call["argv"]))
        self.assertIn("HEARTBEAT.md contents", opus_call["prompt"])
        self.assertIn("unverified", opus_call["prompt"].lower())
        schema = opus_call["argv"][opus_call["argv"].index("--json-schema") + 1]
        self.assertIn("source_review", schema)
        self.assertEqual(json.loads((self.out / "scout" / "inventory.json").read_text()), inventory)
        self.assertEqual([(c["mode"], c["rung"]) for c in candidates], [("scout", 0)])

    def test_repo_change_during_session_raises(self):
        self.set_script(mode="claude", result=make_result(make_finding()), touch=str(self.repo / "new.txt"))
        with self.assertRaises(RuntimeError):
            run_single(self.repo, "h", self.out, RULEBOOK, self.cases, BINARIES)
        self.assertFalse((self.out / "single" / "candidates.json").exists())
        self.assertFalse((self.out / "single" / "session-1" / "result.json").exists())

    def test_guard_repo_passes_when_unchanged(self):
        check = guard_repo(self.repo)
        check()



def gate_result(title):
    return make_result(make_finding(title=title))


class DebateTests(DetectTestCase):
    def test_debate_status_table(self):
        cases = {("refuted", True): "refuted", ("refuted", False): "contested",
                 ("uncertain", None): "contested", ("upheld", None): "upheld", (None, None): "upheld"}
        for (verdict, concede), status in cases.items():
            self.assertEqual(debate_status(verdict, concede), status, (verdict, concede))

    def candidates(self, n):
        return [{"id": f"h:debate:{i}", "finding": make_finding(title=f"t{i}"), "group": None}
                for i in range(1, n + 1)]

    def test_moderate_fallback_keeps_all(self):
        self.set_script(result={"groups": [
            {"member_ids": ["h:debate:1", "h:debate:1"], "title": "x", "rank": 1}]})
        session = self.tmp / "moderator"
        result = moderate(self.candidates(2), session, self.repo, BINARIES)
        self.assertEqual(len(result), 2)
        self.assertTrue(all(c["group"].startswith("g-") for c in result))
        fallback = json.loads((session / "fallback.json").read_text())
        self.assertEqual((fallback["missing"], fallback["duplicate"]), (["h:debate:2"], ["h:debate:1"]))

    def test_moderate_assigns_rank_groups(self):
        self.set_script(result={"groups": [{"member_ids": ["h:debate:2"], "title": "b", "rank": 2},
                                           {"member_ids": ["h:debate:1"], "title": "a", "rank": 1}]})
        result = moderate(self.candidates(2), self.tmp / "m", self.repo, BINARIES)
        self.assertEqual([c["group"] for c in result], ["g1", "g2"])
        self.assertEqual([(c["group_title"], c["group_rank"]) for c in result], [("a", 1), ("b", 2)])

    def test_moderate_duplicate_ranks_do_not_merge_groups(self):
        self.set_script(result={"groups": [{"member_ids": ["h:debate:1"], "title": "a", "rank": 1},
                                           {"member_ids": ["h:debate:2"], "title": "b", "rank": 1}]})
        result = moderate(self.candidates(2), self.tmp / "m", self.repo, BINARIES)
        self.assertEqual(len({c["group"] for c in result}), 2)

    def test_moderator_sees_debate_outcome(self):
        self.set_script(result={"groups": [{"member_ids": ["h:debate:1"], "title": "a", "rank": 1}]})
        [c] = self.candidates(1)
        c["debate"] = {"status": "refuted", "verdict": "refuted", "rebuttal": "intended by design"}
        moderate([c], self.tmp / "m", self.repo, BINARIES)
        self.assertIn("intended by design", self.calls()[0]["prompt"])

    def test_debate_resumes_after_skeptic_failure(self):
        self.set_script(results=[gate_result(f"gate{i}") for i in range(1, 5)])
        script = json.loads(self.script.read_text())
        script["exit_from_call"] = 5
        self.script.write_text(json.dumps(script))
        with self.assertRaises(RuntimeError):
            run_debate(self.repo, "h", self.out, RULEBOOK, self.cases, BINARIES)
        self.assertEqual(len(self.calls()), 5)
        self.set_script(results=[{"rebuttals": []},
                                 {"groups": [{"member_ids": [f"h:debate:{i}" for i in range(1, 5)],
                                              "title": "all", "rank": 1}]}])
        candidates = run_debate(self.repo, "h", self.out, RULEBOOK, self.cases, BINARIES)
        self.assertEqual(len(self.calls()), 7)
        self.assertEqual([c["id"] for c in candidates], [f"h:debate:{i}" for i in range(1, 5)])
        self.assertTrue((self.out / "debate" / "candidates.json").exists())

    def debate_script(self, rebuttals, replies):
        self.set_script(results=[gate_result(f"gate{i}") for i in range(1, 5)] +
                        [{"rebuttals": rebuttals}] + [{"replies": r} for r in replies] +
                        [{"groups": [{"member_ids": [f"h:debate:{i}" for i in range(1, 5)],
                                      "title": "all", "rank": 1}]}])

    def test_run_debate_end_to_end(self):
        self.debate_script([{"candidate_id": "h:debate:2", "verdict": "refuted", "argument": "intended",
                             "evidence": []}],
                           [[{"candidate_id": "h:debate:2", "concede": True, "argument": "ok"}]])
        candidates = run_debate(self.repo, "h", self.out, RULEBOOK, self.cases, BINARIES)
        self.assertEqual(len(candidates), 4)
        self.assertEqual([c["debate"]["status"] for c in candidates], ["upheld", "refuted", "upheld", "upheld"])
        self.assertEqual([c["debate"]["gate"] for c in candidates],
                         ["identity", "materialization", "availability", "value"])
        self.assertEqual(candidates[1]["debate"]["rebuttal"], "intended")
        argv = [call["argv"] for call in self.calls()]
        self.assertEqual(["exec" in a[:1] for a in argv[:4]], [False, True, False, True])
        self.assertEqual(json.loads((self.out / "debate" / "candidates.json").read_text()), candidates)

    def test_reply_skipped_without_rebuttal(self):
        self.debate_script([{"candidate_id": "h:debate:1", "verdict": "uncertain", "argument": "?",
                             "evidence": []}],
                           [[{"candidate_id": "h:debate:1", "concede": False, "argument": "no"}]])
        candidates = run_debate(self.repo, "h", self.out, RULEBOOK, self.cases, BINARIES)
        self.assertTrue((self.out / "debate" / "reply-identity").exists())
        self.assertFalse((self.out / "debate" / "reply-materialization").exists())
        self.assertEqual(candidates[0]["debate"]["status"], "contested")

    def test_unknown_rebuttal_id_is_ignored(self):
        self.debate_script([{"candidate_id": "h:debate:99", "verdict": "refuted", "argument": "x",
                             "evidence": []}], [])
        candidates = run_debate(self.repo, "h", self.out, RULEBOOK, self.cases, BINARIES)
        self.assertTrue(all(c["debate"]["status"] == "upheld" for c in candidates))
        self.assertEqual(len(self.calls()), 6)



def cand(i, group=None, rank=None, rung=0, mode="single"):
    return {"id": f"h:{mode}:{i}", "harness": "h", "mode": mode, "finding": make_finding(title=f"t{i}"),
            "rung": rung, "rung_reason": None, "citation_adjustments": [], "sessions": ["s"],
            "debate": None, "group": group, "group_title": None, "group_rank": rank}


class DeepTests(DetectTestCase):
    def test_targets_follow_group_rank_and_skip_unverified(self):
        cs = [cand(1, "g2", 2), cand(2, "g1", 1), cand(3, "g1", 1), cand(4, "g3", 3, rung=None), cand(5, "g4", 4)]
        targets = deep_targets(cs, top=2)
        self.assertEqual([[c["id"] for c in t] for t in targets], [["h:single:2", "h:single:3"], ["h:single:1"]])

    def test_targets_without_groups_use_each_candidate(self):
        targets = deep_targets([cand(1), cand(2)], top=3)
        self.assertEqual([[c["id"] for c in t] for t in targets], [["h:single:1"], ["h:single:2"]])

    def test_run_deep_traces_top_groups(self):
        source = self.out / "single"
        source.mkdir(parents=True)
        (source / "candidates.json").write_text(json.dumps([cand(1, "g1", 1), cand(2, "g2", 2)]))
        self.set_script(results=[gate_result("deeper1"), make_result(make_finding(title="a"), make_finding(title="b"))])
        candidates = run_deep(self.repo, "h", self.out, RULEBOOK, self.cases, "single", BINARIES, top=2)
        self.assertEqual([c["id"] for c in candidates], ["h:single+deep:1", "h:single+deep:2", "h:single+deep:3"])
        self.assertEqual([c["deep_of"] for c in candidates], [["h:single:1"], ["h:single:2"], ["h:single:2"]])
        self.assertEqual(candidates[0]["mode"], "single+deep")
        prompts = [call["prompt"] for call in self.calls()]
        self.assertIn("h:single:1", prompts[0])
        self.assertIn("DEEP TRACE", prompts[0])
        stored = json.loads((self.out / "single+deep" / "candidates.json").read_text())
        self.assertEqual(stored, candidates)

    def test_run_deep_with_no_targets_writes_empty(self):
        source = self.out / "single"
        source.mkdir(parents=True)
        (source / "candidates.json").write_text(json.dumps([cand(1, rung=None)]))
        self.assertEqual(run_deep(self.repo, "h", self.out, RULEBOOK, self.cases, "single", BINARIES), [])
        self.assertEqual(self.calls(), [])


if __name__ == "__main__":
    unittest.main()
