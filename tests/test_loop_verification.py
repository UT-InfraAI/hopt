"""Exercise a v1 follow-up through the real VERIFY host logic, without Docker or paid calls. The Executor builds the
experiment package; VERIFY checks, replays and reviews it without capturing it again."""

import hashlib
import json
from pathlib import Path
import unittest.mock

from hopt import executor, loop, records, repro, verification, v1_eval
from tests.helpers import FakeCLITestCase, init_git_repo
from tests.test_loop import RESEARCH_SESSION, execution, selection, synthesis
from tests.test_verification import SUPPORTED, fake_rerun, write_package


class LoopVerifyHarness(FakeCLITestCase):
    """Fakes for every agent role and the provider; no tests of its own."""
    replicate = False  # replication has its own tests below

    def setUp(self):
        super().setUp()
        self.repo = init_git_repo(self.tmp / "repo")
        self.inv = self.tmp / "inv"
        loop.init(self.inv, "h", self.repo, "Python", "goal", explore={"sessions": 3, "replicate": self.replicate})
        state = loop.load_state(self.inv)
        state["round"] = 1
        loop.save_state(self.inv, state)
        self.question = records.append(self.inv / "records.jsonl", "question", {
            "summary": "Fix a helper's request", "action": "variant", "rationale": "Preserve compatible thinking"})
        self.choice = self.question["id"]
        self.requests = 12
        self.review = SUPPORTED
        self.interrupt_review = False
        self.fail_execute = False
        self.reproduced = "yes"
        self.prompts = {}
        self.exec_cwds = []
        self.replication = "same"  # same | loses | edits | conditional | no adverse
        self.replication_prompts = []
        self.staged_parent = []
        self.expect_verification = True
        self.loss = False
        self.distinct = False  # each non-replicating execution writes its own source change (else the same one)
        self.asked, self.posts = [], []
        self.reruns = []
        for patch in [
            unittest.mock.patch.multiple("hopt.containers", start=unittest.mock.DEFAULT, stop=unittest.mock.DEFAULT),
            unittest.mock.patch.object(verification, "_exec", side_effect=fake_rerun(self.reruns)),
            unittest.mock.patch.object(loop, "ask", side_effect=self.ask),
            unittest.mock.patch.object(executor, "ask", side_effect=self.ask),
            unittest.mock.patch.object(verification, "ask", side_effect=self.ask),
            unittest.mock.patch.object(loop, "measure_variant", side_effect=AssertionError("bypassed VERIFY")),
        ]:
            patch.start()
            self.addCleanup(patch.stop)

    def ask(self, cli, prompt, schema, folder, cwd, timeout, **kwargs):
        folder = Path(folder)
        if (folder / "result.json").exists():
            return json.loads((folder / "result.json").read_text())
        self.asked.append(schema)
        self.prompts.setdefault(id(schema), []).append((prompt, kwargs))
        if schema is loop.SELECT_SCHEMA:
            if self.choice is None:
                self.choice = next(r["id"] for r in self.recs() if r["type"] == "question")
            result = selection(self.choice)
        elif schema is loop.EXECUTE_SCHEMA:
            self.exec_cwds.append(str(cwd))
            if self.fail_execute:
                folder.mkdir(parents=True, exist_ok=True)
                (folder / "usage.json").write_text(json.dumps({"total_cost_usd": .1}))
                from hopt.agents import AgentProcessError
                raise AgentProcessError(1)
            result = execution(reproduced=self.reproduced, variant=self.reproduced == "yes")
            replicating = "independently replicate" in prompt
            if replicating:
                self.replication_prompts.append(prompt)
            self.staged_parent.append((Path(cwd) / repro.WORK / "parent.diff").exists())
            if self.reproduced == "yes":  # reproduce first, then leave the change and its package
                change = "# thinking kept\n" if not (replicating and self.replication == "edits") else "# tweaked\n"
                if self.distinct and not replicating:
                    change += f"# change {hashlib.sha256(prompt.encode()).hexdigest()[:8]}\n"  # per question
                (Path(cwd) / "agent.py").write_text('system = "stable"\nrequest = clock() + system\n' + change)
                write_package(Path(cwd) / repro.WORK, self.requests,
                              loses=replicating and self.replication == "loses",
                              adverse=2 if replicating and self.replication == "conditional" else 0,
                              conditions=replicating, adverse_named=self.replication != "no adverse")
        elif schema is verification.REVIEW_SCHEMA:
            if self.interrupt_review:
                raise RuntimeError("review interrupted")
            result = self.review
        elif schema is loop.SYNTHESIZE_SCHEMA:
            if self.expect_verification:
                self.assertIn("VERIFY", prompt)
            result = {**synthesis(done=True), "connections": []}
        else:
            self.fail("Unexpected legacy review or investigation path")
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "result.json").write_text(json.dumps(result))
        amount = 0.1
        (folder / "usage.json").write_text(json.dumps({"total_cost_usd": amount}))
        return result

    def post(self, url, request, key, betas=()):
        self.posts.append(request)
        content = request["messages"][0]["content"]
        is_turn = isinstance(content, list) and content[0]["text"].startswith("turn")
        miss = is_turn and "thinking" not in request
        if self.loss and is_turn:
            miss = not miss
        return {"content": [], "usage": {"input_tokens": 5, "output_tokens": 1,
                "cache_read_input_tokens": 0 if miss else 1000,
                "cache_creation_input_tokens": 1000 if miss else 10}}

    def run_loop(self, key="k", budget=10):
        return loop.run(self.inv, 2, key=key, post=self.post, budget=budget)

    def recs(self):
        return records.load(self.inv / "records.jsonl")

    def report(self):
        paths = list((self.inv / "verification" / "followup").glob("*/report.json"))
        self.assertEqual(len(paths), 1)
        return json.loads(paths[0].read_text())


class FollowupVerificationTests(LoopVerifyHarness):
    def test_followup_runs_the_uniform_gates_and_is_visible_to_scoring(self):
        state = self.run_loop()
        report = self.report()
        self.assertEqual(report["status"], "verified")
        self.assertEqual(report["checks"]["requests"], 12)
        self.assertTrue(report["checks"]["patch"]["ok"])
        verified = next(r for r in self.recs() if r["body"].get("verified"))
        raw = next(r for r in self.recs() if r["type"] == "variant" and not r["body"].get("verified"))
        self.assertEqual(verified["links"]["parent"], [raw["id"]])
        self.assertEqual(verified["round"], 2)
        second = next(r for r in self.recs() if r["type"] == "question" and r["body"].get("action") == "scenario")
        self.assertEqual(second["body"]["target"], verified["id"])
        self.assertAlmostEqual(state["spent_usd"], report["measurement"]["cost_usd"])
        self.assertAlmostEqual(state["agent_cost_usd"], 0.4)  # select, execute, review, synthesize: no re-capture
        self.assertEqual(self.asked.count(loop.EXECUTE_SCHEMA), 1)
        arms = {"arms": {"V1": {"kind": "v1", "sessions": {},
                                 "followup": str(self.inv / "verification" / "followup")}}}
        path = self.inv / "arms.json"
        path.write_text(json.dumps(arms))
        public, private = v1_eval.listing(path)
        self.assertEqual(len(public), 1)
        score = v1_eval.score(arms, private, {public[0]["id"]: "M1"})
        self.assertEqual(score["arms"]["V1"]["followup_added"], ["M1"])
        before = self.recs(), len(self.posts), list(self.asked), state
        self.run_loop()
        self.assertEqual((self.recs(), len(self.posts), self.asked, loop.load_state(self.inv)), before)

    def test_researcher_without_patch_reaches_executor_and_uniform_verification(self):
        (self.inv / "records.jsonl").unlink()
        state = loop.load_state(self.inv)
        state["round"] = 0
        loop.save_state(self.inv, state)
        self.choice = None

        def research(conf, entry, folder, *args, **kwargs):
            self.assertTrue(kwargs["research_only"])
            Path(folder).mkdir(parents=True)
            (Path(folder) / "usage.json").write_text(json.dumps({"total_cost_usd": .1}))
            findings = RESEARCH_SESSION["findings"][:1] if Path(folder).name.endswith("s1") else []
            (Path(folder) / "result.json").write_text(json.dumps({"findings": findings, "notes": ""}))

        with unittest.mock.patch("hopt.vanilla.run_session", side_effect=research):
            loop.run(self.inv, 1, key="k", post=self.post, budget=10)
        initial = next(r for r in self.recs() if r["type"] == "hypothesis" and "finding" in r["body"])
        self.assertFalse(initial["body"]["fixed"])
        self.assertIsNone(initial["body"]["own_saving_pct"])
        self.assertFalse((self.inv / "assignments/r01-explore-s1/patch.diff").exists())
        statuses = [r["body"]["status"] for r in self.recs()
                    if r["type"] == "observation" and "status" in r["body"]]
        self.assertEqual(statuses, ["verified"])  # no "observed" record for a finding nobody has tested yet
        self.assertEqual(self.report()["status"], "verified")
        self.assertEqual(self.asked.count(loop.EXECUTE_SCHEMA), 1)
        self.assertTrue((self.inv / "assignments/r01-execute-A1/patch.diff").is_file())
        question = next(r for r in self.recs() if r["type"] == "question")
        self.assertTrue(question["body"]["summary"].startswith("Reproduce, then test a fix"))

    def test_researcher_api_calls_go_through_a_capped_meter_and_count_against_the_budget(self):
        from tests.test_meter import USAGE, Upstream, call, list_price
        upstream = Upstream()
        self.addCleanup(upstream.close)
        (self.inv / "records.jsonl").unlink()
        state = loop.load_state(self.inv)
        state["round"] = 0
        loop.save_state(self.inv, state)
        caps = []

        def research(conf, entry, folder, *args, **kwargs):
            proxy = kwargs["meter"]
            caps.append(proxy.cap_usd)
            upstream.reply()
            self.assertEqual(call(proxy.host_url, proxy.token)[0], 200)
            Path(folder).mkdir(parents=True, exist_ok=True)  # the meter's log is already there
            (Path(folder) / "usage.json").write_text(json.dumps({"total_cost_usd": .1}))
            (Path(folder) / "result.json").write_text(json.dumps({"findings": [], "notes": ""}))

        with unittest.mock.patch("hopt.vanilla.run_session", side_effect=research), \
                unittest.mock.patch("hopt.meter.UPSTREAM", upstream.url):
            loop.run(self.inv, 1, key="k", post=self.post, budget=3)
        self.assertEqual(caps, [1.0, 1.0, 1.0])  # an equal share of the $3 budget, below the $3 per-session ceiling
        self.assertEqual({r["key"] for r in upstream.received}, {"k"})  # the loop's key, held by the proxy
        state = loop.load_state(self.inv)
        self.assertAlmostEqual(state["spent_usd"], 3 * list_price(USAGE), places=5)
        self.assertIn("r01-explore-s1", state["ingested"])  # findings and API cost now commit in the same batch

    def test_without_a_key_researchers_get_no_api(self):
        (self.inv / "records.jsonl").unlink()
        state = loop.load_state(self.inv)
        state["round"] = 0
        loop.save_state(self.inv, state)
        meters = []

        def research(conf, entry, folder, *args, **kwargs):
            meters.append(kwargs["meter"])
            Path(folder).mkdir(parents=True)
            (Path(folder) / "usage.json").write_text(json.dumps({"total_cost_usd": .1}))
            (Path(folder) / "result.json").write_text(json.dumps({"findings": [], "notes": ""}))

        with unittest.mock.patch("hopt.vanilla.run_session", side_effect=research):
            loop.run(self.inv, 1, key=None, post=self.post, budget=3)
        self.assertEqual(meters, [None, None, None])

    def test_short_captures_cannot_bypass_workload_gate(self):
        self.requests = 2
        self.run_loop()
        report = self.report()
        self.assertEqual((report["status"], report["reason_kind"]), ("rejected", "workload"))
        self.assertFalse(self.posts)
        self.assertNotIn(verification.REVIEW_SCHEMA, self.asked)
        self.assertFalse(any(r["body"].get("verified") for r in self.recs()))

    def test_unsupported_review_does_not_promote_a_measured_variant(self):
        self.review = {**SUPPORTED, "verdict": "not supported", "why": "wrong assertion"}
        self.run_loop()
        self.assertEqual(self.report()["reason_kind"], "review")
        self.assertTrue(self.posts)
        self.assertFalse(any(r["body"].get("verified") for r in self.recs()))

    def test_a_loss_remains_a_counterexample_to_the_original_variant(self):
        sibling = records.append(self.inv / "records.jsonl", "variant", {"summary": "Sibling"},
                                 links={"parent": [self.question["id"]]})
        self.loss = True
        self.run_loop()
        self.assertEqual(self.report()["reason_kind"], "saving")
        self.assertIn(sibling["id"], [o["variant"] for o in records.obligations(self.recs())])

    def test_key_added_after_research_ends_finishes_prepared_verification(self):
        self.run_loop(key=None)
        self.assertEqual(self.report()["status"], "prepared")
        self.assertFalse(self.posts)
        self.run_loop()
        self.assertEqual(self.report()["status"], "verified")
        self.assertEqual(self.asked.count(loop.EXECUTE_SCHEMA), 1)
        self.assertEqual(self.asked.count(verification.REVIEW_SCHEMA), 1)

    def test_budget_defers_verification_and_resume_can_complete_it(self):
        self.expect_verification = False
        self.run_loop(budget=0)
        self.assertNotIn(verification.REVIEW_SCHEMA, self.asked)
        self.assertFalse(self.posts)
        self.run_loop(budget=10)
        self.assertEqual(self.report()["status"], "verified")
        self.assertEqual(self.asked.count(loop.EXECUTE_SCHEMA), 1)

    def test_interrupted_review_resumes_even_at_cap_without_repaying_or_duplicate_records(self):
        self.interrupt_review = True
        with self.assertRaisesRegex(RuntimeError, "review interrupted"):
            self.run_loop()
        self.assertEqual(self.report()["status"], "measured")
        spent = loop.load_state(self.inv)["spent_usd"]
        posts = len(self.posts)
        self.assertGreater(spent, 0)
        self.interrupt_review = False
        self.run_loop(budget=spent)
        self.assertEqual(self.report()["status"], "verified")
        self.assertEqual(len(self.posts), posts)
        self.assertEqual(loop.load_state(self.inv)["spent_usd"], spent)
        self.assertEqual(self.asked.count(loop.EXECUTE_SCHEMA), 1)
        self.assertEqual(sum(bool(r["body"].get("verified")) for r in self.recs()), 1)

    def test_measure_action_checks_an_existing_package_instead_of_raw_replay(self):
        package = self.tmp / "earlier-execute"
        (package / "requests").mkdir(parents=True)
        write_package(package / "requests", self.requests)
        (package / "work").mkdir()
        (package / "requests" / "run.sh").rename(package / "work" / "run.sh")  # where snapshot_and_revert keeps it
        (self.repo / "agent.py").write_text('system = "stable"\nrequest = clock() + system\n')
        import subprocess
        (package / "patch.diff").write_text(subprocess.run(["git", "-C", str(self.repo), "diff"],
                                                           capture_output=True, text=True).stdout)
        subprocess.run(["git", "-C", str(self.repo), "checkout", "--", "agent.py"], check=True)
        (package / "result.json").write_text(json.dumps(execution()))
        variant = records.append(self.inv / "records.jsonl", "variant", {
            "summary": "Existing variant", "patch": str(package / "patch.diff"), "requests": str(package / "requests")})
        q = records.append(self.inv / "records.jsonl", "question", {
            "summary": "Measure it", "action": "measure", "target": variant["id"], "rationale": "check"})
        self.choice = q["id"]
        self.run_loop()
        self.assertEqual(self.report()["status"], "verified")
        self.assertNotIn(loop.EXECUTE_SCHEMA, self.asked)
        self.assertIn(verification.REVIEW_SCHEMA, self.asked)

    def test_an_execution_failure_is_infrastructure_not_a_counterexample_or_a_verified_finding(self):
        self.fail_execute = True
        self.expect_verification = False
        self.run_loop()
        self.assertFalse(list((self.inv / "verification").glob("**/report.json")))
        self.assertFalse(self.posts)
        failures = [r for r in self.recs() if r["type"] == "failure"]
        self.assertEqual([f["body"]["class"] for f in failures], ["infrastructure"])
        self.assertFalse(any(r["body"].get("verified") for r in self.recs()))

    def test_two_followups_keep_distinct_reports_and_scoring_ids(self):
        self.distinct = True  # the same change again is skipped (tests/test_loop_duplicates.py)
        self.run_loop()
        q = records.append(self.inv / "records.jsonl", "question", {
            "summary": "Another fix", "action": "variant", "rationale": "another mechanism"})
        self.choice = q["id"]
        state = loop.load_state(self.inv)
        state["done"] = False
        loop.save_state(self.inv, state)
        loop.run(self.inv, 3, key="k", post=self.post, budget=10)
        reports = list((self.inv / "verification" / "followup").glob("*/report.json"))
        self.assertEqual(len(reports), 2)
        self.assertEqual(len({json.loads(p.read_text())["index"] for p in reports}), 2)
        self.assertEqual(self.asked.count(loop.EXECUTE_SCHEMA), 2)
        self.assertEqual({r["round"] for r in self.recs() if r["body"].get("verified")}, {2, 3})


class ExecutorFlowTests(LoopVerifyHarness):
    """Behavior the merged Executor and the revised Selector, Reviewer and Synthesis add."""

    def test_a_claim_that_does_not_reproduce_makes_no_variant_and_no_verification(self):
        self.reproduced = "no"
        self.expect_verification = False
        self.run_loop()
        self.assertFalse([r for r in self.recs() if r["type"] == "variant"])
        self.assertFalse(list((self.inv / "verification").glob("**/report.json")))
        seen = [r["body"]["reproduced"] for r in self.recs() if "reproduced" in r["body"]]
        self.assertEqual(seen, ["no"])

    def test_a_review_that_needs_evidence_becomes_the_question_it_names(self):
        self.review = {**SUPPORTED, "verdict": "needs evidence", "why": "only one entry point was driven",
                       "next_experiment": {"kind": "scenario", "goal": "Drive the same workload over ACP"}}
        self.run_loop()
        self.assertEqual(self.report()["reason_kind"], "review")
        asked = [r for r in self.recs() if r["type"] == "question" and r["body"]["summary"] == "Drive the same workload over ACP"]
        self.assertEqual(len(asked), 1)
        self.assertEqual((asked[0]["body"]["action"], asked[0]["body"]["reuse_patch"]), ("variant", True))
        raw = next(r for r in self.recs() if r["type"] == "variant" and "-execute-" in (r["assignment"] or ""))
        self.assertEqual(asked[0]["body"]["target"], raw["id"])  # the same change, re-tested

    def test_the_selector_judges_from_the_code_and_has_no_shell(self):
        """The upstream check on a GitHub target is the host's (tests/test_upstream.py); the Selector never gets Bash."""
        self.run_loop()
        prompt, kwargs = self.prompts[id(loop.SELECT_SCHEMA)][0]
        self.assertIn("No upstream repository is known", prompt)
        self.assertNotIn("gh search", prompt)
        self.assertIn("Use the judgment only to lower a question's rank, never to drop it", " ".join(prompt.split()))
        self.assertIn("judgment", loop.SELECT_SCHEMA["properties"]["ranking"]["items"]["properties"])
        self.assertIsNone(kwargs.get("tools"))
        self.assertIsNone(kwargs.get("allowed"))

    def test_synthesis_hypotheses_keep_their_prediction_and_test(self):
        original = self.ask

        def with_connection(cli, prompt, schema, folder, cwd, timeout, **kwargs):
            result = original(cli, prompt, schema, folder, cwd, timeout, **kwargs)
            if schema is loop.SYNTHESIZE_SCHEMA:
                result = {**synthesis(done=True), "connections": [{
                    "records": [], "insight": "the fix relies on a non-empty tool result",
                    "prediction": "an empty tool result still loses the marker",
                    "test": "drive empty and non-empty tool results", "consumed": []}]}
                (Path(folder) / "result.json").write_text(json.dumps(result))
            return result
        for name in ("loop", "executor", "verification"):
            unittest.mock.patch.object({"loop": loop, "executor": executor, "verification": verification}[name],
                                       "ask", side_effect=with_connection).start()
        self.addCleanup(unittest.mock.patch.stopall)
        self.run_loop()
        hyp = next(r for r in self.recs() if r["type"] == "hypothesis" and r["body"].get("prediction"))
        self.assertEqual(hyp["body"]["prediction"], "an empty tool result still loses the marker")
        self.assertEqual(hyp["body"]["test"], "drive empty and non-empty tool results")


class ParallelExecutorTests(LoopVerifyHarness):
    """Several Executors per round, each in its own checkout and container."""

    def questions(self, count):
        return [records.append(self.inv / "records.jsonl", "question", {
            "summary": f"Fix helper {i}", "action": "variant", "rationale": f"mechanism {i}"})["id"]
            for i in range(count)]

    def test_three_executors_run_at_once_in_their_own_checkouts_and_each_is_verified(self):
        import subprocess
        from hopt import containers
        self.distinct = True
        self.choice = [self.question["id"], *self.questions(2)]
        self.run_loop()
        cwds = self.exec_cwds
        self.assertEqual(self.asked.count(loop.EXECUTE_SCHEMA), 3)
        self.assertEqual(len(set(cwds)), 3)
        self.assertTrue(all("/executors/x" in c for c in cwds))
        tags = {call.args[0] for call in containers.start.call_args_list}
        self.assertEqual(tags, {f"{loop._tag(self.inv, {'harness': 'h'})}-{slot}" for slot in ("x1", "x2", "x3", "rr")})  # scoped to this investigation
        self.assertEqual(len(self.reruns), 6)  # host code rebuilt each package twice
        reports = list((self.inv / "verification" / "followup").glob("*/report.json"))
        self.assertEqual(sorted(json.loads(p.read_text())["status"] for p in reports), ["verified"] * 3)
        self.assertEqual(subprocess.run(["git", "-C", str(self.repo), "status", "--porcelain"],
                                        capture_output=True, text=True).stdout, "")
        names = sorted(p.name for p in (self.inv / "assignments").iterdir() if "-execute-" in p.name)
        self.assertEqual(names, ["r02-execute-B1", "r02-execute-B2", "r02-execute-B3"])

    def test_no_more_executors_run_than_configured(self):
        conf = json.loads((self.inv / "investigation.json").read_text())
        conf["explore"]["executors"] = 2
        (self.inv / "investigation.json").write_text(json.dumps(conf))
        self.choice = [self.question["id"], *self.questions(2)]
        self.run_loop()
        self.assertEqual(self.asked.count(loop.EXECUTE_SCHEMA), 2)


class ReplicationTests(LoopVerifyHarness):
    """A verified change is replicated by a fresh Executor that never saw its workload."""
    replicate = True

    def replication_report(self, attempt=1):
        folder = "replication" if attempt == 1 else f"replication-a{attempt}"
        [path] = (self.inv / "verification" / folder).glob("*/report.json")
        return json.loads(path.read_text())

    def outcome(self):
        return [r["body"]["replication"] for r in self.recs() if "replication" in r["body"]]

    def test_a_verified_change_is_replicated_without_seeing_the_original_workload(self):
        self.run_loop()
        self.assertEqual(self.asked.count(loop.EXECUTE_SCHEMA), 2)
        [prompt] = self.replication_prompts
        self.assertIn("could cost more or change behavior", " ".join(prompt.split()))
        self.assertNotIn(str(self.inv), prompt)  # no path to the original package, its drivers or captures
        self.assertNotIn("Evidence records so far", prompt)  # and no record digest that would name them
        self.assertEqual(self.replication_report()["status"], "verified")
        self.assertTrue(self.replication_report()["checks"]["same_change"])
        self.assertEqual(self.outcome(), ["replicated"])
        replication_cwd = self.exec_cwds[-1]
        self.assertFalse(replication_cwd.startswith(str(self.inv) + "/"))  # outside the investigation folder
        _, kwargs = self.prompts[id(loop.EXECUTE_SCHEMA)][-1]
        allowed = kwargs["allowed"].split(",")
        self.assertNotIn("Read", allowed)  # no unrestricted reads anywhere on disk
        self.assertIn("Read(./**)", allowed)
        self.assertEqual(kwargs["add_dirs"], [str(executor.KIT)])
        verified = next(r for r in self.recs() if r["type"] == "variant" and r["body"].get("verified"))
        obs = next(r for r in self.recs() if "replication" in r["body"])
        self.assertEqual(obs["links"]["about"], [verified["id"]])

    def test_a_replication_that_loses_contests_the_change_and_is_a_counterexample(self):
        self.replication = "loses"
        self.run_loop()
        self.assertEqual(self.replication_report()["reason_kind"], "saving")
        self.assertEqual(self.outcome(), ["contested"])
        verified = next(r for r in self.recs() if r["type"] == "variant" and r["body"].get("verified"))
        counter = [r for r in self.recs() if r["type"] == "failure" and r["body"]["class"] == "counterexample"]
        self.assertEqual([c["links"]["about"] for c in counter], [[verified["id"]]])

    def test_a_net_saving_that_loses_under_an_adverse_condition_is_conditional_not_replicated(self):
        self.replication = "conditional"
        self.run_loop()
        report = self.replication_report()
        self.assertEqual(report["status"], "verified")  # it still saves overall
        self.assertLess(report["measurement"]["by_condition"]["cold"]["saving_pct"], 0)
        self.assertEqual(self.outcome(), ["conditional"])
        obs = next(r for r in self.recs() if "replication" in r["body"])
        self.assertEqual(obs["body"]["losing_conditions"], ["cold"])
        verified = next(r for r in self.recs() if r["type"] == "variant" and r["body"].get("verified"))
        repair = [r for r in self.recs() if r["type"] == "question" and r["body"]["summary"].startswith("Remove the loss")]
        self.assertEqual([q["body"]["target"] for q in repair], [verified["id"]])  # built on it: measures the repair

    def test_a_replication_without_an_adverse_condition_is_inconclusive(self):
        self.replication = "no adverse"
        self.run_loop()
        report = self.replication_report()
        self.assertEqual((report["status"], report["reason_kind"]), ("rejected", "conditions"))
        self.assertEqual(self.outcome(), ["inconclusive", "inconclusive"])

    def test_a_replication_that_edits_the_patch_is_inconclusive_and_retried_once(self):
        self.replication = "edits"
        self.run_loop()
        report = self.replication_report()
        self.assertFalse(report["checks"]["same_change"])
        self.assertEqual((report["status"], report["reason_kind"]), ("rejected", "patch"))
        self.assertEqual(self.outcome(), ["inconclusive", "inconclusive"])  # a slip, not evidence against the change
        self.assertEqual(len(self.replication_prompts), 2)
        self.assertFalse([r for r in self.recs() if r["type"] == "failure"])
        self.assertIsNone(report["measurement"])  # an edited patch is rejected before any replay


class TimeoutTests(LoopVerifyHarness):
    def test_an_executor_timeout_is_an_infrastructure_failure_and_the_question_stays_open(self):
        import subprocess
        original = self.ask

        def slow(cli, prompt, schema, folder, cwd, timeout, **kwargs):
            if schema is loop.EXECUTE_SCHEMA:
                Path(folder).mkdir(parents=True, exist_ok=True)
                (Path(folder) / "usage.json").write_text(json.dumps({"total_cost_usd": .1}))
                raise subprocess.TimeoutExpired("claude", timeout)
            return original(cli, prompt, schema, folder, cwd, timeout, **kwargs)
        self.expect_verification = False
        unittest.mock.patch.object(executor, "ask", side_effect=slow).start()
        self.addCleanup(unittest.mock.patch.stopall)
        self.run_loop()  # does not raise
        failures = [r for r in self.recs() if r["type"] == "failure"]
        self.assertEqual([f["body"]["class"] for f in failures], ["infrastructure"])
        self.assertNotIn(self.question["id"], loop.load_state(self.inv)["executed"])


class StackedVariantTests(LoopVerifyHarness):
    """A change built on a parent variant is measured against the parent, not the clean tree."""
    replicate = True

    def setUp(self):
        super().setUp()
        import subprocess
        (self.repo / "agent.py").write_text('system = "stable"\nrequest = system + clock()  # parent\n')
        parent_patch = self.tmp / "parent.diff"
        parent_patch.write_text(subprocess.run(["git", "-C", str(self.repo), "diff"], capture_output=True,
                                               text=True).stdout)
        subprocess.run(["git", "-C", str(self.repo), "checkout", "--", "agent.py"], check=True)
        self.parent = records.append(self.inv / "records.jsonl", "variant", {
            "summary": "Parent fix", "patch": str(parent_patch), "requests": ""})
        self.child = records.append(self.inv / "records.jsonl", "question", {
            "summary": "Fix the window on top of the parent", "action": "variant", "rationale": "masked defect",
            "target": self.parent["id"]})
        self.choice = self.child["id"]

    def test_the_parent_is_the_baseline_in_execution_review_and_replication(self):
        self.run_loop()
        self.assertEqual(self.staged_parent, [True, True])  # the Executor and the replicator both got parent.diff
        raw = next(r for r in self.recs() if r["type"] == "variant" and "-execute-" in (r["assignment"] or ""))
        self.assertEqual(raw["body"]["stacked_on"], self.parent["id"])
        report = self.report()
        self.assertEqual(report["finding"]["stacked_on"], self.parent["id"])
        review_prompt = self.prompts[id(verification.REVIEW_SCHEMA)][0][0]
        self.assertIn(f"stacked on parent variant {self.parent['id']}", review_prompt)
        [replication] = self.replication_prompts
        self.assertIn("variant.diff already contains the parent", " ".join(replication.split()))
        verified = next(r for r in self.recs() if r["type"] == "variant" and r["body"].get("verified"))
        self.assertEqual(verified["body"]["stacked_on"], self.parent["id"])
        execute_prompt = self.prompts[id(loop.EXECUTE_SCHEMA)][0][0]
        self.assertIn("baseline is the tree with the parent applied", " ".join(execute_prompt.split()))
        base, variant = self.reruns[:2]  # the host's rebuild: the parent alone, then patch.diff (which holds it)
        self.assertIn("# parent", base["agent"])
        self.assertEqual((base["built"], variant["built"]), ("bug", "fixed"))
        self.assertNotIn("# parent", variant["agent"])
        self.assertEqual(loop.replication_outcome({"status": "rejected", "reason_kind": "rerun"}), "inconclusive")


class RetestTests(LoopVerifyHarness):
    def test_a_blocked_execution_leaves_its_question_open(self):
        self.reproduced = "blocked"
        self.expect_verification = False
        self.run_loop()
        self.assertNotIn(self.question["id"], loop.load_state(self.inv)["executed"])

    def test_a_package_that_fails_the_workload_gate_gets_one_rebuild_question(self):
        self.requests = 3
        self.run_loop()
        rebuild = [r for r in self.recs() if r["type"] == "question" and r["body"].get("reuse_patch")]
        self.assertEqual(len(rebuild), 1)
        self.assertTrue(rebuild[0]["body"]["summary"].startswith("Rebuild the experiment package"))

    def test_a_retest_applies_the_same_change_and_may_not_alter_it(self):
        import subprocess
        (self.repo / "agent.py").write_text('system = "stable"\nrequest = clock() + system\n# thinking kept\n')
        patch = self.tmp / "orig.diff"
        patch.write_text(subprocess.run(["git", "-C", str(self.repo), "diff"], capture_output=True, text=True).stdout)
        subprocess.run(["git", "-C", str(self.repo), "checkout", "--", "agent.py"], check=True)
        original = records.append(self.inv / "records.jsonl", "variant", {"summary": "Earlier change",
                                                                           "patch": str(patch), "requests": ""})
        q = records.append(self.inv / "records.jsonl", "question", {
            "summary": "Drive it over ACP", "action": "variant", "rationale": "reviewer", "target": original["id"],
            "reuse_patch": True})
        self.choice = q["id"]
        self.run_loop()
        raw = next(r for r in self.recs() if r["type"] == "variant" and "-execute-" in (r["assignment"] or ""))
        self.assertEqual(raw["body"]["retest_of"], original["id"])
        self.assertNotIn("stacked_on", raw["body"])
        self.assertFalse(any(self.staged_parent))  # staged as variant.diff, not as a parent to build on
        report = self.report()
        self.assertTrue(report["checks"]["same_change"])
        self.assertEqual(report["status"], "verified")
