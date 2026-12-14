import json
from pathlib import Path
import unittest.mock

from tests.helpers import BINARIES, FakeCLITestCase, init_git_repo
from hopt import loop, records
from hopt.agents import AgentProcessError


def action(kind="scenario", goal="Drive a 12-request tool loop", target="", consumed=()):
    return {"kind": kind, "goal": goal, "rationale": "r", "target": target, "rule_conditions": [],
            "consumed": list(consumed)}


def investigation(claim, *actions, consumed=()):
    return {"hypotheses": [{"claim": claim, "evidence": [], "rule_ids": ["RULE-010"], "open_questions": [],
                            "consumed": list(consumed)}],
            "actions": list(actions), "consumed": ["R1"], "decision_changed": ""}


def execution(variant=True, failure="none", consumed=(), parent="", reproduced=None):
    return {"outcome": "observed" if failure == "none" else "failed",
            "reproduced": reproduced or ("yes" if variant else "not applicable"),
            "package": {"scenario": "12-request tool loop", "entry_point": "cli", "unchecked": ""},
            "observations": [{"summary": "tail marker lands on the reminder", "files": [], "consumed": []}],
            "variant": {"made": variant, "summary": "mark the last tool result" if variant else "", "parent": parent},
            "captures": {"wire_format": "anthropic-messages" if variant else "none",
                         "bug_requests": [".hopt-repro/bug-1.json"] if variant else [],
                         "fixed_requests": [".hopt-repro/fixed-1.json"] if variant else []},
            "failure": {"class": failure, "summary": "loses on short loops" if failure != "none" else "", "about": ""},
            "consumed": list(consumed), "decision_changed": "R1 made me test long loops"}


def selection(choice, done=False, ranking=()):
    return {"ranking": list(ranking), "choices": [choice] if isinstance(choice, str) and choice else list(choice or []),
            "why": "w", "consumed": [], "decision_changed": "", "done": done}


REVIEW = {"verdict": "supported", "why": "captures show the move", "issues": [], "consumed": [],
          "decision_changed": ""}


def synthesis(done=False, actions=()):
    return {"connections": [{"records": ["R1", "R3"], "insight": "both depend on the carrier",
                             "prediction": "a second carrier breaks the same way", "test": "drive the second carrier",
                             "consumed": ["R3"]}],
            "actions": list(actions), "reopen": [], "consumed": ["R1"], "decision_changed": "", "done": done,
            "why": "w"}


class LoopTests(FakeCLITestCase):
    def setUp(self):
        super().setUp()
        self.repo = init_git_repo(self.tmp / "repo")
        self.inv = self.tmp / "inv"
        loop.init(self.inv, "h", self.repo, "Python", "Reduce repeated input in tool loops")
        patcher = unittest.mock.patch.multiple("hopt.containers", start=unittest.mock.DEFAULT,
                                               stop=unittest.mock.DEFAULT)
        self.docker = patcher.start()
        self.docker["start"].return_value = "hopt-h"
        self.addCleanup(patcher.stop)

    def recs(self):
        return records.load(self.inv / "records.jsonl")

    def test_invalid_request_package_is_recorded_once_without_claiming_a_variant(self):
        question = records.append(self.inv / "records.jsonl", "question",
                                  {"summary": "complete package", "action": "variant", "target": ""})
        folder = self.inv / "assignments" / "bad-package"
        (folder / "requests").mkdir(parents=True)
        (folder / "requests/bug-1.json").write_text("[]")
        (folder / "requests/fixed-1.json").write_text("{}")
        (folder / "usage.json").write_text(json.dumps({"cost_status": "known", "total_cost_usd": .25}))
        result = execution()
        for _ in range(2):
            loop._once(self.inv, "bad-package", lambda batch: loop._ingest_execution(
                self.inv, "bad-package", folder, "A", 1, question, result, batch))
        self.assertFalse(any(r["type"] == "variant" for r in self.recs()))
        failures = [r for r in self.recs() if r["type"] == "failure"]
        self.assertEqual(len(failures), 1)
        self.assertIn("JSON request object", failures[0]["body"]["summary"])
        self.assertNotIn(question["id"], loop.load_state(self.inv)["executed"])
        self.assertEqual(loop.load_state(self.inv)["agent_cost_usd"], .25)
        self.assertTrue(result["variant"]["made"])

    def one_round(self, **kwargs):
        # Round 1: A and B investigate, B selects, A executes, B reviews, A synthesizes.
        work = self.repo / ".hopt-repro"
        work.mkdir(exist_ok=True)
        for arm in ("bug", "fixed"):
            (work / f"{arm}-1.json").write_text("{}")
        self.set_script(results=[
            investigation("H-A carrier blocks in-turn reuse", action(), action("measure", "Measure R9", "R9")),
            investigation("H-B lookback reach", action("inspect", "Read the allocator")),
            selection("R2"), execution(), REVIEW, synthesis(done=True)])
        loop.run(self.inv, rounds=1, binaries=BINARIES, **kwargs)

    def test_first_round_investigates_independently_then_executes_reviews_and_synthesizes(self):
        self.one_round()
        prompts = [c["prompt"] for c in self.calls()]
        self.assertEqual(len(prompts), 6)
        self.assertNotIn("H-A", prompts[1])  # B does not see A's first interpretation
        offered = prompts[2].split("Open questions:")[1]
        self.assertNotIn("Measure R9", offered)  # no key: measurement is not offered to the selector
        self.assertIn("Drive a 12-request tool loop", offered)
        self.assertEqual(self.docker["start"].call_count, 1)  # only the execution runs in the container
        recs = self.recs()
        by_id = {r["id"]: r for r in recs}
        variant = next(r for r in recs if r["type"] == "variant")
        self.assertEqual(variant["links"]["parent"], ["R2"])
        self.assertTrue(variant["body"]["patch"].endswith("r01-execute-A/patch.diff"))
        self.assertEqual(variant["body"]["wire_format"], "anthropic-messages")
        review = next(r for r in recs if r["assignment"] == "r01-review-B")
        self.assertEqual((review["type"], review["body"]["verdict"]), ("hypothesis", "supported"))
        self.assertEqual(review["links"]["about"], [variant["id"]])
        self.assertEqual(by_id["R2"]["body"]["action"], "scenario")
        assignment = json.loads((self.inv / "assignments" / "r01-execute-A" / "assignment.json").read_text())
        self.assertEqual((assignment["question"], assignment["decision_changed"]), ("R2", "R1 made me test long loops"))
        state = loop.load_state(self.inv)
        self.assertTrue(state["done"])
        self.assertEqual(state["executed"], ["R2"])

    def test_rerunning_a_finished_round_adds_nothing(self):
        self.one_round()
        before, calls = len(self.recs()), len(self.calls())
        loop.run(self.inv, rounds=1, binaries=BINARIES)
        self.assertEqual((len(self.recs()), len(self.calls())), (before, calls))

    def test_a_crashed_execution_with_unknown_usage_blocks_without_a_rejection(self):
        self.set_script(results=[investigation("H-A", action()), investigation("H-B"), selection("R2"),
                                 synthesis()], exit_from_call=4)
        from hopt.production import UnknownUsage
        with self.assertRaises(UnknownUsage):
            loop.run(self.inv, rounds=1, binaries=BINARIES)
        self.assertFalse(any(r["type"] == "verdict" for r in self.recs()))
        self.assertNotIn("R2", loop.load_state(self.inv)["executed"])  # still open: repair work, not a verdict

    def test_a_reported_counterexample_obliges_the_sibling_variant(self):
        q = records.append(self.inv / "records.jsonl", "question", {"summary": "q", "action": "variant"})
        sibling = records.append(self.inv / "records.jsonl", "variant", {"summary": "V0"}, links={"parent": [q["id"]]})
        self.set_script(results=[investigation("H-A", action()), investigation("H-B"), selection("R4"),
                                 execution(variant=True, failure="counterexample", parent=q["id"]), REVIEW,
                                 synthesis(done=True)])
        loop.run(self.inv, rounds=1, binaries=BINARIES)
        open_ = records.obligations(self.recs())
        self.assertEqual([o["variant"] for o in open_], [sibling["id"]])

    def test_each_record_keeps_only_the_evidence_it_rests_on(self):
        records.append(self.inv / "records.jsonl", "observation", {"summary": "seeded lookback"})
        self.set_script(results=[investigation("H-A", action(), consumed=["R1"]), investigation("H-B"),
                                 selection("R3"), execution(), REVIEW, synthesis(done=True)])
        loop.run(self.inv, rounds=1, binaries=BINARIES)
        recs = {r["body"]["summary"]: r for r in self.recs()}
        self.assertEqual(recs["H-A"]["links"]["consumed"], ["R1"])
        self.assertNotIn("consumed", recs["H-B"]["links"])  # the assignment read R1, but H-B does not rest on it
        self.assertNotIn("consumed", recs["tail marker lands on the reminder"]["links"])
        self.assertEqual(recs["both depend on the carrier"]["links"]["consumed"], ["R3"])

    def test_a_supported_variant_is_measured_right_away_when_a_key_is_given(self):
        body = {"model": "x", "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]}
        original = loop.repro.snapshot_and_revert

        def snapshot(repo, folder):
            original(repo, folder)
            for name in ("bug-1", "fixed-1"):
                (folder / "requests" / f"{name}.json").write_text(json.dumps(body))

        posts = []

        def post(url, body, key):
            posts.append(body)
            return {"usage": {"input_tokens": 100, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0,
                              "output_tokens": 1}}
        with unittest.mock.patch.object(loop.repro, "snapshot_and_revert", snapshot):
            self.one_round(key="k", post=post)
        measured = next(r for r in self.recs() if r["body"].get("saving_pct") is not None)
        variant = next(r for r in self.recs() if r["type"] == "variant")
        self.assertEqual(measured["links"]["about"], [variant["id"]])
        self.assertIn("r01-measure-auto", loop.load_state(self.inv)["ingested"])
        self.assertTrue(posts)

    def test_a_round_interrupted_after_its_execution_resumes_where_it_stopped(self):
        body = {"model": "x", "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]}
        original = loop.repro.snapshot_and_revert

        def snapshot(repo, folder):
            original(repo, folder)
            for name in ("bug-1", "fixed-1"):
                (folder / "requests" / f"{name}.json").write_text(json.dumps(body))

        def post(url, body, key):
            return {"usage": {"input_tokens": 100, "output_tokens": 1}}
        self.set_script(results=[investigation("H-A", action()), investigation("H-B"), selection("R2"), execution(),
                                 REVIEW, synthesis(done=True)])
        with unittest.mock.patch.object(loop.repro, "snapshot_and_revert", snapshot), \
                unittest.mock.patch.object(loop, "measure_variant", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                loop.run(self.inv, rounds=1, binaries=BINARIES, key="k", post=post)
        state = loop.run(self.inv, rounds=1, binaries=BINARIES, key="k", post=post)
        self.assertIn("r01-measure-auto", state["ingested"])
        self.assertIn("r01-synthesize-A", state["ingested"])
        self.assertEqual(state["why"], "w")  # finished by the synthesis, not by a lost selection
        self.assertEqual(len(self.calls()), 6)  # nothing ran twice

    def test_status_shows_the_records_and_what_each_assignment_consumed(self):
        self.one_round()
        text = loop.status(self.inv)
        self.assertIn("Reduce repeated input in tool loops", text)
        self.assertIn("r01-execute-A", text)
        self.assertIn("R1 made me test long loops", text)


class SeedInitTests(FakeCLITestCase):
    def test_seeds_from_another_harness_are_transferred_evidence(self):
        run = self.tmp / "run" / "pi"
        (run / "single").mkdir(parents=True)
        (run / "single" / "candidates.json").write_text(json.dumps([{"id": "p:1", "finding": {"title": "lookback"}}]))
        (run / "verify.json").write_text(json.dumps([{"candidate": "p:1", "verdict": "keep"}]))
        inv = self.tmp / "inv"
        loop.init(inv, "openclaw", self.tmp, "TypeScript", "goal", seeds=[(run, "pi"), (run, "openclaw")])
        recs = records.load(inv / "records.jsonl")
        self.assertEqual([r["origin"] for r in recs], ["pi", None])


class MeasureTests(FakeCLITestCase):
    def setUp(self):
        super().setUp()
        self.inv = self.tmp / "inv"
        loop.init(self.inv, "h", self.tmp, "Python", "goal")
        folder = self.tmp / "caps"
        folder.mkdir()
        body = {"model": "x", "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]}
        for name in ("bug-1", "fixed-1"):
            (folder / f"{name}.json").write_text(json.dumps(body))
        path = self.inv / "records.jsonl"
        self.q = records.append(path, "question", {"summary": "q", "action": "variant"})
        self.v1 = records.append(path, "variant", {"summary": "V1", "requests": str(folder),
                                                   "wire_format": "anthropic-messages"}, links={"parent": [self.q["id"]]})
        self.v2 = records.append(path, "variant", {"summary": "V2"}, links={"parent": [self.q["id"]]})

    def post(self, url, body, key):
        # The fixed arm (second replay) writes more than the bug arm: a loss.
        self.posts = getattr(self, "posts", 0) + 1
        write = 0 if self.posts <= 3 else 5000
        return {"usage": {"input_tokens": 100, "cache_creation_input_tokens": write,
                          "cache_read_input_tokens": 0, "output_tokens": 1}}

    def test_a_losing_measurement_is_a_counterexample_for_the_variant(self):
        observation = loop.measure_variant(self.inv, self.v1["id"], "k", self.post, budget=1.0, at_round=2)
        self.assertEqual(observation["links"]["about"], [self.v1["id"]])
        self.assertLess(observation["body"]["saving_pct"], 0)
        self.assertIsNone(observation["body"]["breakeven_request"])
        failure = next(r for r in records.load(self.inv / "records.jsonl") if r["type"] == "failure")
        self.assertEqual(failure["body"]["class"], "counterexample")
        self.assertEqual(records.obligations(records.load(self.inv / "records.jsonl")),
                         [{"variant": self.v2["id"], "counterexample": failure["id"]}])
        self.assertGreater(loop.load_state(self.inv)["spent_usd"], 0)

    def test_breakeven_is_where_the_variant_stays_cheaper(self):
        u = lambda write, read: {"input": 0, "write": write, "read": read, "output": 0}
        bug = [u(100, 0), u(100, 0), u(100, 0)]
        fixed = [u(150, 0), u(0, 100), u(0, 100)]  # cumulative 187.5, 197.5, 207.5 against 125, 250, 375
        self.assertEqual(loop.breakeven(bug, fixed), 2)
        self.assertIsNone(loop.breakeven(bug[:1], fixed[:1]))  # a one-request workload never recovers the write

    def test_captures_with_thinking_are_measured_with_thinking_on(self):
        folder = self.tmp / "caps-thinking"
        folder.mkdir()
        for name in ("bug-1", "fixed-1"):
            (folder / f"{name}.json").write_text(json.dumps(
                {"thinking": {"type": "enabled", "budget_tokens": 32000}, "max_tokens": 64000,
                 "messages": [{"role": "user", "content": "hi"}]}))
        v = records.append(self.inv / "records.jsonl", "variant",
                           {"summary": "V3", "requests": str(folder), "wire_format": "anthropic-messages"})
        sent = []

        def post(url, body, key):
            sent.append(body)
            return {"usage": {"input_tokens": 100, "output_tokens": 50}}
        observation = loop.measure_variant(self.inv, v["id"], "k", post, budget=1.0)
        from hopt.measure import BUDGET_MODEL
        self.assertEqual(observation["body"]["thinking"]["model"], BUDGET_MODEL)
        self.assertTrue(all(b["model"] == BUDGET_MODEL for b in sent))
        self.assertTrue(any(b.get("thinking", {}).get("type") == "enabled" for b in sent))
        self.assertIn("thinking kept", observation["body"]["summary"])

    def test_captures_from_a_known_model_replay_on_it_with_their_own_budgets(self):
        folder = self.tmp / "caps-sonnet"
        folder.mkdir()
        for name in ("bug-1", "fixed-1"):
            (folder / f"{name}.json").write_text(json.dumps(
                {"model": "claude-sonnet-4-5", "thinking": {"type": "enabled", "budget_tokens": 32000},
                 "messages": [{"role": "user", "content": "hi"}]}))
        v = records.append(self.inv / "records.jsonl", "variant",
                           {"summary": "V4", "requests": str(folder), "wire_format": "anthropic-messages"})
        sent = []

        def post(url, body, key):
            sent.append(body)
            return {"usage": {"input_tokens": 100, "output_tokens": 50}}
        observation = loop.measure_variant(self.inv, v["id"], "k", post, budget=5.0)
        self.assertTrue(all(b["model"] == "claude-sonnet-4-5" for b in sent))
        self.assertIn(32000, {b.get("thinking", {}).get("budget_tokens") for b in sent})
        self.assertTrue(observation["body"]["thinking"]["faithful"])

    def test_the_replay_sends_the_beta_flags_the_capture_recorded(self):
        folder = Path(self.v1["body"]["requests"])
        (folder / "betas.json").write_text(json.dumps({"betas": ["interleaved-thinking-2025-05-14"], "source": "x"}))
        seen = []

        def post(url, body, key, betas=()):
            seen.append(betas)
            return {"usage": {"input_tokens": 100, "output_tokens": 1}}
        observation = loop.measure_variant(self.inv, self.v1["id"], "k", post, budget=1.0)
        self.assertEqual(set(seen), {("interleaved-thinking-2025-05-14",)})
        self.assertEqual(observation["body"]["betas"], ["interleaved-thinking-2025-05-14"])

    def test_side_files_next_to_the_captures_are_not_requests(self):
        folder = Path(self.v1["body"]["requests"])
        (folder / "bug-betas.json").write_text(json.dumps({"betas": []}))
        (folder / "fixed-betas.json").write_text(json.dumps({"betas": []}))
        observation = loop.measure_variant(self.inv, self.v1["id"], "k", self.post, budget=1.0)
        self.assertIn("over 1 requests", observation["body"]["summary"])

    def test_no_measurement_once_the_budget_is_spent(self):
        state = loop.load_state(self.inv)
        state["spent_usd"] = 1.0
        loop.save_state(self.inv, state)
        self.assertIsNone(loop.measure_variant(self.inv, self.v1["id"], "k", self.post, budget=1.0, at_round=2))
        self.assertFalse(hasattr(self, "posts"))


SESSION_FINDING = {"title": "Fork drops thinking", "mechanism": "m", "evidence": ["agent.py:2"], "reproduced": "yes",
                   "fixed": True, "measured_saving_percent": 30.0, "measurement": "live", "reach": "interactive",
                   "confidence": "high"}
SESSION = {"findings": [SESSION_FINDING, {**SESSION_FINDING, "title": "Extractor cold prefix", "fixed": False,
                                          "measured_saving_percent": None}], "notes": ""}
RESEARCH_SESSION = {"findings": [{**{k: v for k, v in f.items() if k not in ("fixed", "measured_saving_percent")},
                                   "diagnostics": ""} for f in SESSION["findings"]], "notes": ""}


class ExploreTests(FakeCLITestCase):
    """v1 round 1: executing sessions instead of the read-only A/B pass."""

    def setUp(self):
        super().setUp()
        from hopt import vanilla
        self.repo = init_git_repo(self.tmp / "repo")
        self.inv = self.tmp / "inv"
        loop.init(self.inv, "h", self.repo, "Python", "Reduce repeated input",
                  explore={"sessions": 2, "parallel": 1, "lenses": None})  # all-plain Researchers
        key = self.tmp / "anthropic.key"
        key.write_text("sk-test")
        patches = [unittest.mock.patch.multiple("hopt.containers", start=unittest.mock.DEFAULT, stop=unittest.mock.DEFAULT),
                   unittest.mock.patch.object(vanilla, "GENERIC_WORK", self.tmp / "work"),
                   unittest.mock.patch.object(vanilla, "KEY", key),
                   unittest.mock.patch.object(vanilla, "checkout",
                                              side_effect=lambda entry, ws: init_git_repo(Path(ws) / "repos" / "r"))]
        for patch in patches:
            started = patch.start()
            self.addCleanup(patch.stop)
        started  # noqa: B018

    def recs(self):
        return records.load(self.inv / "records.jsonl")

    def test_round_one_runs_executing_sessions_and_ingests_their_findings(self):
        from hopt import vanilla
        self.set_script(results=[RESEARCH_SESSION, RESEARCH_SESSION, selection("", done=True)])
        loop.run(self.inv, 1, binaries=BINARIES)
        sessions = self.calls()[:2]
        for call in sessions:
            self.assertIn(vanilla.NEUTRAL, call["prompt"])
            self.assertIn("Role: Researcher", call["prompt"])
            self.assertNotIn("python3 -m hopt.measure", call["prompt"])
            self.assertNotIn("rulebook.json", call["prompt"])
        hyps = [r for r in self.recs() if r["type"] == "hypothesis"]
        self.assertEqual(len(hyps), 4)
        self.assertEqual({r["assignment"] for r in hyps}, {"r01-explore-s1", "r01-explore-s2"})
        self.assertIsNone(hyps[0]["body"]["own_saving_pct"])
        self.assertTrue(all(not h["body"]["fixed"] for h in hyps))
        questions = [r for r in self.recs() if r["type"] == "question"]
        self.assertEqual([q["body"]["action"] for q in questions], ["variant"] * 4)
        self.assertTrue((self.inv / "assignments" / "r01-explore-s1" / "result.json").exists())
        self.assertFalse(any("investigate" in p.name for p in (self.inv / "assignments").iterdir()))

    def test_the_default_lenses_give_one_knowledge_guided_one_code_first_and_one_execution_first_researcher(self):
        conf = json.loads((self.inv / "investigation.json").read_text())
        conf["explore"] = {**loop.EXPLORE_DEFAULTS, "parallel": 1}
        (self.inv / "investigation.json").write_text(json.dumps(conf))
        self.set_script(results=[RESEARCH_SESSION] * 3 + [selection("", done=True)])
        loop.run(self.inv, 1, binaries=BINARIES)
        prompts = [call["prompt"] for call in self.calls()[:3]]
        self.assertIn("rulebook.json", prompts[0])
        self.assertIn(loop.FOCUS["knowledge"], " ".join(prompts[0].split()))
        for prompt, focus in zip(prompts[1:], ("code", "execution")):
            self.assertNotIn("rulebook.json", prompt)
            self.assertIn(loop.FOCUS[focus], " ".join(prompt.split()))
        for prompt in prompts:
            self.assertIn(vanilla_neutral(), prompt)
        lens = json.loads((self.inv / "assignments" / "r01-explore-s1" / "lens.json").read_text())
        self.assertEqual(lens, {"assets": "both", "focus": "knowledge"})

    def test_with_attention_each_researcher_is_told_its_name_and_the_shared_registry(self):
        conf = json.loads((self.inv / "investigation.json").read_text())
        conf["explore"] = {**loop.EXPLORE_DEFAULTS, "parallel": 1, "attention": True}
        (self.inv / "investigation.json").write_text(json.dumps(conf))
        self.set_script(results=[RESEARCH_SESSION] * 3 + [selection("", done=True)])
        loop.run(self.inv, 1, binaries=BINARIES)
        registry = str(self.inv.resolve() / "attention.jsonl")
        for i, call in enumerate(self.calls()[:3], 1):
            prompt = " ".join(call["prompt"].split())
            self.assertIn(f"python3 -m hopt.attention claim {registry} --who s{i}", prompt)
            self.assertIn("never conclusions", prompt)

    def test_without_attention_no_registry_is_mentioned(self):
        self.set_script(results=[RESEARCH_SESSION, RESEARCH_SESSION, selection("", done=True)])
        loop.run(self.inv, 1, binaries=BINARIES)
        self.assertNotIn("hopt.attention", self.calls()[0]["prompt"])

    def test_dependencies_are_installed_once_and_every_researcher_clones_the_main_checkout(self):
        self.set_script(results=[RESEARCH_SESSION, RESEARCH_SESSION, selection("", done=True)])
        with unittest.mock.patch("hopt.deps.install", return_value={}) as install, \
                unittest.mock.patch("hopt.vanilla.checkout", side_effect=AssertionError("fresh clone")):
            loop.run(self.inv, 1, binaries=BINARIES)
        install.assert_called_once()
        self.assertEqual(install.call_args.args[0], str(self.repo.resolve()))
        clones = sorted((self.tmp / "work").glob("explore-*/repos/repo"))
        self.assertEqual(len(clones), 2)
        self.assertTrue(all((c / "agent.py").exists() for c in clones))

    def test_with_a_key_every_finding_goes_through_verify(self):
        def fake_verify(index, finding, patch, repo, harness, language, out, key, post, binaries, model):
            fixed = finding.get("fixed", False)
            return {"status": "verified" if fixed else "observed", "reason_kind": None if fixed else "unfixed",
                    "reasons": [], "claims": {"own": finding.get("measured_saving_percent"), "host": 25.0 if fixed else None,
                                              "basis_mismatch": False},
                    "measurement": {"saving_pct": 25.0, "cost_usd": 0.1} if fixed else None,
                    "prepared": {"wire_format": "anthropic-messages"},
                    "scope": {"second_regime_reasons": ["the patch touches thinking, betas or output_config"]}}
        self.set_script(results=[RESEARCH_SESSION, RESEARCH_SESSION, selection("", done=True)])
        with unittest.mock.patch("hopt.verification.verify_finding", side_effect=fake_verify) as verify:
            loop.run(self.inv, 1, binaries=BINARIES, key="k")
        verify.assert_not_called()  # Researcher findings carry no change to verify: they wait for an Executor
        verdicts = [r["body"]["status"] for r in self.recs() if r["type"] == "observation"]
        self.assertEqual(verdicts, [])
        variants = [r for r in self.recs() if r["type"] == "variant"]
        self.assertEqual(variants, [])
        second = [q for q in self.recs() if q["type"] == "question" and q["body"]["action"] == "scenario"]
        self.assertEqual(second, [])
        self.assertAlmostEqual(loop.load_state(self.inv)["spent_usd"], 0.0)

    def test_a_failed_session_is_an_infrastructure_failure(self):
        def failed(conf, entry, folder, *a, **kw):
            Path(folder).mkdir(parents=True, exist_ok=True)
            (Path(folder) / "failed.json").write_text(json.dumps({"error": "TimeoutError"}))
            (Path(folder) / "usage.json").write_text(json.dumps({"total_cost_usd": .25}))
            return folder
        self.set_script(results=[selection("", done=True)])
        with unittest.mock.patch("hopt.vanilla.run_session", side_effect=failed):
            loop.run(self.inv, 1, binaries=BINARIES)
        failures = [r for r in self.recs() if r["type"] == "failure"]
        self.assertEqual([f["body"]["class"] for f in failures], ["infrastructure", "infrastructure"])

    def test_legacy_exploration_reports_keep_their_original_patch_and_measurement_claims(self):
        folder = self.inv / "assignments/legacy"
        folder.mkdir(parents=True)
        (folder / "result.json").write_text(json.dumps(SESSION))
        loop._ingest_session(self.inv, "legacy", folder)
        hyps = [r for r in self.recs() if r["type"] == "hypothesis"]
        self.assertTrue(hyps[0]["body"]["fixed"])
        self.assertEqual(hyps[0]["body"]["own_saving_pct"], 30.0)
        self.assertEqual(len([r for r in self.recs() if r["type"] == "question"]), 1)


def vanilla_neutral():
    from hopt import vanilla
    return vanilla.NEUTRAL


class DispatchTests(unittest.TestCase):
    """Which of the Selector's choices run together in one round."""

    def setUp(self):
        import tempfile
        self.folder = Path(tempfile.mkdtemp())
        self.recs = [
            {"id": "R1", "type": "hypothesis", "links": {}, "body": {}},
            {"id": "R2", "type": "hypothesis", "links": {}, "body": {}},
            {"id": "R3", "type": "variant", "links": {"parent": ["R1"]}, "body": {}},
            *[{"id": qid, "type": "question", "links": {"about": [target]} if target else {},
               "body": {"action": "variant", "target": target, "summary": qid}}
              for qid, target in [("Q1", "R1"), ("Q2", "R3"), ("Q3", "R2"), ("Q4", ""), ("Q5", "")]]]
        self.open = {r["id"]: r for r in self.recs if r["type"] == "question"}

    def dispatch(self, choices, ranking=(), n=3):
        rank = [{"id": i, "impact": "high", "likelihood": "high", "cost": "low", "upstream": "", "why": "",
                 "depends_on": deps} for i, deps in ranking]
        picked = loop._dispatch(self.folder, self.recs, [self.open[c] for c in choices], self.open, rank, n)
        return [q["id"] for q in picked], json.loads((self.folder / "dispatch.json").read_text())["postponed"]

    def test_questions_on_the_same_line_of_evidence_do_not_run_together(self):
        run, postponed = self.dispatch(["Q1", "Q2", "Q3"])  # Q2 targets a variant of Q1's hypothesis
        self.assertEqual(run, ["Q1", "Q3"])
        self.assertEqual([p["id"] for p in postponed], ["Q2"])
        self.assertIn("same line of evidence", postponed[0]["reason"])

    def test_a_named_prerequisite_runs_first_in_place_of_the_question_that_needs_it(self):
        run, postponed = self.dispatch(["Q5", "Q3"], ranking=[("Q5", ["Q4"])])
        self.assertEqual(run, ["Q4", "Q3"])
        self.assertEqual(postponed, [{"id": "Q5", "reason": "waits for Q4"}])

    def test_a_prerequisite_that_was_also_chosen_is_not_postponed_twice(self):
        run, postponed = self.dispatch(["Q5", "Q4"], ranking=[("Q5", ["Q4"])])
        self.assertEqual(run, ["Q4"])
        self.assertEqual([p["id"] for p in postponed], ["Q5"])

    def test_a_dependency_cycle_runs_the_top_choice_rather_than_stalling(self):
        run, _ = self.dispatch(["Q5"], ranking=[("Q5", ["Q4"]), ("Q4", ["Q5"])])
        self.assertEqual(run, ["Q5"])

    def test_no_more_than_n_run_and_a_resumed_round_reuses_the_decision(self):
        run, postponed = self.dispatch(["Q3", "Q4", "Q5"], n=2)
        self.assertEqual(run, ["Q3", "Q4"])
        self.assertEqual(postponed, [{"id": "Q5", "reason": "no free Executor"}])
        again, _ = self.dispatch(["Q5"], n=2)
        self.assertEqual(again, ["Q3", "Q4"])


class CommandTests(unittest.TestCase):
    def test_a_live_run_must_state_its_budget(self):
        import contextlib
        import io
        import tempfile
        key = Path(tempfile.mkdtemp()) / "key"
        key.write_text("sk-test")
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()) as err:
            loop.main(["run", str(key.parent / "inv"), "--rounds", "1", "--anthropic-key-file", str(key)])
        self.assertIn("--budget is required", err.getvalue())
