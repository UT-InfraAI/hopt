import json
from pathlib import Path
import subprocess
import tempfile
import unittest.mock

from tests.helpers import FakeCLITestCase, init_git_repo
from hopt import executor, measure, repro, verification

FINDING = {"title": "Fork drops thinking", "mechanism": "The fork omits thinking, so the message cache misses.",
           "evidence": ["agent.py:2"], "reproduced": "yes", "fixed": True, "measured_saving_percent": 40.0,
           "measurement": "live on claude-haiku-4-5", "reach": "interactive sessions", "confidence": "high"}
PREPARED = {"outcome": "observed", "reproduced": "yes", "observations": [],
            "variant": {"made": True, "summary": "fork keeps thinking", "parent": ""},
            "captures": {"wire_format": "anthropic-messages", "bug_requests": [], "fixed_requests": []},
            "package": {"scenario": "12-turn interactive session", "entry_point": "interactive", "unchecked": ""},
            "failure": {"class": "none", "summary": "", "about": ""}, "consumed": [], "decision_changed": ""}
SUPPORTED = {"verdict": "supported", "scenario_fair": True, "why": "only the fork requests differ", "issues": [],
             "conditions": "interactive sessions, Claude 4.x", "next_experiment": {"kind": "none", "goal": ""}}


def arm_bodies(requests=12, loses=False, adverse=0):
    """The request bodies a fake harness sends for each build. loses: a workload where the variant, not the baseline,
    drops thinking on the fork requests. adverse: extra requests under a "cold" condition where the variant loses."""
    turns, extra = range(1, requests + 1), range(requests + 1, requests + adverse + 1)
    return {"bug": [body(f"turn {i}", thinking=loses or i % 4 != 0) for i in turns] + [body(f"turn {i}") for i in extra],
            "fixed": [body(f"turn {i}", thinking=not (loses and i % 4 == 0)) for i in turns]
            + [body(f"turn {i}", thinking=False) for i in extra]}


def write_package(work, requests=12, loses=False, adverse=0, conditions=False, adverse_named=True):
    """What an Executor leaves in the sandbox for a reproduced fork-thinking finding, run.sh included (it names the
    workload fake_rerun builds). conditions: also write the replicator's conditions.json."""
    for arm, bodies in arm_bodies(requests, loses, adverse).items():
        for i, b in enumerate(bodies, 1):
            (work / f"{arm}-{i}.json").write_text(json.dumps(b))
    (work / "run.sh").write_text("# fake harness " + json.dumps({"requests": requests, "loses": loses,
                                                                 "adverse": adverse}) + "\n")
    total = requests + adverse
    kinds = ["fork" if i % 4 == 0 else "main" for i in range(1, total + 1)]
    (work / "labels.json").write_text(json.dumps({"bug": kinds, "fixed": kinds}))
    if conditions:
        names = ["warm"] * requests + ["cold"] * adverse
        (work / "conditions.json").write_text(json.dumps({
            "bug": names, "fixed": names, "adverse": (["cold"] if adverse else ["warm"]) if adverse_named else []}))


def fake_rerun(calls, by_label=False):
    """Stands in for `docker exec ... sh run.sh LABEL OUTDIR`: it builds the clone's tree the way the fake harness
    would, sending the fixed bodies only when agent.py carries the change. by_label: a script that picks canned output
    by its label instead."""
    def run(container, command, clone):
        _, script, label, outdir = command.split()
        params = json.loads((Path(clone) / script).read_text().split("# fake harness ", 1)[1])
        built = "fixed" if "clock() + system" in (Path(clone) / "agent.py").read_text() else "bug"
        calls.append({"label": label, "built": built, "agent": (Path(clone) / "agent.py").read_text()})
        out = Path(clone) / outdir.removeprefix("/work/")  # /work is the clone inside the container
        out.mkdir(parents=True, exist_ok=True)
        for i, b in enumerate(arm_bodies(**params)[label if by_label else built], 1):
            (out / f"{label}-{i}.json").write_text(json.dumps(b))
        return subprocess.CompletedProcess(command, 0, "", "")
    return run


def body(text, thinking=True):
    b = {"model": "claude-haiku-4-5", "max_tokens": 100, "system": [{"type": "text", "text": "sys"}],
         "messages": [{"role": "user", "content": [{"type": "text", "text": text}]}]}
    if thinking:
        b["thinking"] = {"type": "enabled", "budget_tokens": 2048}
    return b


class VerificationHarness(FakeCLITestCase):
    """Fakes for the Executor, the reviewer, the provider and the rerun; no tests of its own."""

    def setUp(self):
        super().setUp()
        self.repo = init_git_repo(self.tmp / "repo")
        self.out = self.tmp / "verify"
        self.posts = []
        patch = unittest.mock.patch.multiple("hopt.containers", start=unittest.mock.DEFAULT, stop=unittest.mock.DEFAULT)
        self.containers = patch.start()
        self.addCleanup(patch.stop)
        self.containers["start"].return_value = "hopt-verify-h"
        self.reruns = []
        rerun = unittest.mock.patch.object(verification, "_exec", side_effect=fake_rerun(self.reruns))
        rerun.start()
        self.addCleanup(rerun.stop)
        self.prepared_requests = 12
        self.review = SUPPORTED
        self.execution = PREPARED
        self.asked = []

    def fake_ask(self, cli, prompt, schema, session_dir, cwd, timeout, **kw):
        self.asked.append(schema)
        if schema is executor.SCHEMA:
            if self.execution["reproduced"] == "yes":
                (Path(cwd) / "agent.py").write_text('system = "stable"\nrequest = clock() + system\n')  # the change
                write_package(Path(cwd) / repro.WORK, self.prepared_requests,
                              conditions="independently replicate" in prompt)
            return self.execution
        return self.review

    def post(self, url, b, key, betas=()):
        self.posts.append(b)
        text = b["messages"][0]["content"]
        fork_miss = isinstance(text, list) and "thinking" not in b and text[0]["text"].startswith("turn")
        read, write = (0, 1000) if fork_miss else (1000, 10)
        return {"content": [], "usage": {"input_tokens": 5, "output_tokens": 1, "cache_read_input_tokens": read,
                                          "cache_creation_input_tokens": write}}

    def run_one(self, finding=FINDING, key="k"):
        session_patch = self.tmp / "session.diff"
        session_patch.write_text("diff --git a/agent.py b/agent.py\n")
        with unittest.mock.patch.object(verification, "ask", side_effect=self.fake_ask), \
                unittest.mock.patch.object(executor, "ask", side_effect=self.fake_ask):
            return verification.verify_finding(1, finding, session_patch, self.repo, "h", "Python", self.out,
                                               key=key, post=self.post,
                                               rerun=verification.rerun_spec(self.out, self.repo, "Python", "h"))

    def change_patch(self):
        (self.repo / "agent.py").write_text('system = "stable"\nrequest = clock() + system\n')
        diff = subprocess.run(["git", "-C", str(self.repo), "diff"], capture_output=True, text=True).stdout
        subprocess.run(["git", "-C", str(self.repo), "checkout", "--", "agent.py"], check=True)
        return diff


class VerificationTests(VerificationHarness):
    def test_a_prepared_finding_is_checked_measured_reviewed_and_verified(self):
        report = self.run_one()
        self.assertEqual(report["status"], "verified", report["reasons"])
        self.assertTrue(report["checks"]["patch"]["ok"])
        self.assertTrue(report["checks"]["isolation"]["comparable"])
        self.assertEqual([r["request"] for r in report["checks"]["isolation"]["differing"]], [4, 8, 12])
        self.assertGreater(report["measurement"]["saving_pct"], 1)
        self.assertGreater(report["measurement"]["by_label"]["fork"]["saving_pct"], 50)
        self.assertEqual(report["review"]["verdict"], "supported")
        self.assertEqual(report["claims"]["own"], 40.0)
        self.assertFalse(report["claims"]["basis_mismatch"])  # the session named the replay model
        self.assertEqual(subprocess.run(["git", "-C", str(self.repo), "status", "--porcelain"], capture_output=True,
                                        text=True).stdout, "")  # the checkout is clean again
        stops = [c.args[0] for c in self.containers["stop"].call_args_list]
        self.assertTrue(stops[0].startswith("verify-h-"))
        self.assertEqual(stops[1:], ["h-rr"])
        self.assertTrue(report["checks"]["rerun"]["ok"], report["checks"]["rerun"])
        self.assertTrue((self.out / "01" / "report.json").exists())

    def test_verification_containers_are_unique_across_same_harness_runs(self):
        self.run_one(key=None)
        first = self.containers['start'].call_args_list[0].args[0]
        self.containers['start'].reset_mock()
        self.out = self.tmp / 'other-arm/verify'
        self.run_one(key=None)
        second = self.containers['start'].call_args_list[0].args[0]
        self.assertNotEqual(first, second)

    def test_an_unfixed_finding_is_observed_without_a_sandbox_run(self):
        report = self.run_one({**FINDING, "fixed": False})
        self.assertEqual(report["status"], "observed")
        self.assertEqual(self.asked, [])
        self.containers["start"].assert_not_called()

    def test_a_short_workload_is_rejected_before_any_spend(self):
        self.prepared_requests = 4
        report = self.run_one()
        self.assertEqual((report["status"], report["reason_kind"]), ("rejected", "workload"))
        self.assertEqual(self.posts, [])
        self.assertNotIn(verification.REVIEW_SCHEMA, self.asked)

    def test_a_saving_below_one_percent_is_rejected(self):
        self.post = lambda url, b, key, betas=(): {"content": [], "usage": {
            "input_tokens": 5, "output_tokens": 1, "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 10}}
        report = self.run_one()
        self.assertEqual((report["status"], report["reason_kind"]), ("rejected", "saving"))

    def test_an_unsupported_review_rejects_the_finding(self):
        self.review = {"verdict": "not supported", "scenario_fair": False, "why": "tuned toward the fix", "issues": []}
        report = self.run_one()
        self.assertEqual((report["status"], report["reason_kind"]), ("rejected", "review"))

    def test_a_failed_prepare_is_an_infrastructure_rejection_not_a_verdict(self):
        from hopt.agents import AgentProcessError
        def broken(cli, prompt, schema, session_dir, cwd, timeout, **kw):
            raise AgentProcessError("CLI exited 1")
        session_patch = self.tmp / "session.diff"
        session_patch.write_text("x")
        with unittest.mock.patch.object(executor, "ask", side_effect=broken):
            report = verification.verify_finding(1, FINDING, session_patch, self.repo, "h", "Python", self.out, key="k",
                                                 post=self.post)
        self.assertEqual((report["status"], report["reason_kind"]), ("rejected", "infrastructure"))

    def test_without_a_key_the_finding_stops_at_prepared(self):
        report = self.run_one(key=None)
        self.assertEqual(report["status"], "prepared")
        self.assertEqual(self.posts, [])

    def test_a_finished_report_is_not_redone(self):
        self.run_one()
        asked = len(self.asked)
        self.run_one()
        self.assertEqual(len(self.asked), asked)

    def test_prepared_without_a_key_can_resume_with_a_key_without_preparing_again(self):
        self.assertEqual(self.run_one(key=None)["status"], "prepared")
        self.assertEqual(self.run_one()["status"], "verified")
        self.assertEqual(self.asked.count(executor.SCHEMA), 1)
        self.assertEqual(self.asked.count(verification.REVIEW_SCHEMA), 1)

    def test_review_interruption_preserves_measurement_and_resumes_without_replay(self):
        original = self.fake_ask

        def interrupted(*args, **kwargs):
            if args[2] is verification.REVIEW_SCHEMA:
                raise RuntimeError("review interrupted")
            return original(*args, **kwargs)

        self.fake_ask = interrupted
        with self.assertRaisesRegex(RuntimeError, "review interrupted"):
            self.run_one()
        saved = json.loads((self.out / "01" / "report.json").read_text())
        self.assertEqual(saved["status"], "measured")
        posts = len(self.posts)
        self.fake_ask = original
        self.assertEqual(self.run_one()["status"], "verified")
        self.assertEqual(len(self.posts), posts)
        self.assertEqual(self.asked.count(executor.SCHEMA), 1)

    def test_a_claim_that_does_not_reproduce_is_rejected_before_any_patch_or_spend(self):
        self.execution = {**PREPARED, "reproduced": "no", "variant": {"made": False, "summary": "", "parent": ""}}
        report = self.run_one()
        self.assertEqual((report["status"], report["reason_kind"]), ("rejected", "reproduction"))
        self.assertEqual(self.posts, [])
        self.assertNotIn(verification.REVIEW_SCHEMA, self.asked)

    def test_a_blocked_execution_is_an_infrastructure_rejection(self):
        self.execution = {**PREPARED, "reproduced": "blocked", "variant": {"made": False, "summary": "", "parent": ""},
                          "failure": {"class": "infrastructure", "summary": "build failed", "about": ""}}
        report = self.run_one()
        self.assertEqual((report["status"], report["reason_kind"]), ("rejected", "infrastructure"))

    def test_a_package_the_loop_executor_built_is_checked_without_another_agent(self):
        package = self.tmp / "assignments" / "r02-execute-B"
        (package / "requests").mkdir(parents=True)
        write_package(package / "requests")
        (package / "patch.diff").write_text(subprocess.run(
            ["git", "-C", str(self.repo), "diff"], capture_output=True, text=True).stdout or self.change_patch())
        with unittest.mock.patch.object(verification, "ask", side_effect=self.fake_ask):
            report = verification.check_package(7, FINDING, PREPARED, package, self.repo, "h", self.out, key="k",
                                                post=self.post)
        self.assertEqual(report["status"], "verified", report["reasons"])
        self.assertEqual(self.asked, [verification.REVIEW_SCHEMA])  # only the reviewer; nobody re-captures
        self.containers["start"].assert_not_called()
        self.assertEqual(report["review"]["conditions"], "interactive sessions, Claude 4.x")

    def test_format_adapter_qualifiers_reach_the_reviewer(self):
        package = self.tmp / "package"
        (package / "requests").mkdir(parents=True)
        write_package(package / "requests")
        (package / "patch.diff").write_text(self.change_patch())
        audit = {"status": "accepted", "extra_fields": [{"path": "/uncertainty", "value": "Quality not tested"}]}
        (package / "schema-adaptation.json").write_text(json.dumps(audit))
        (package / "answer.json").write_text(json.dumps({"uncertainty": "Quality not tested"}))
        with unittest.mock.patch.object(verification, "ask", side_effect=self.fake_ask) as ask:
            report = verification.check_package(7, FINDING, PREPARED, package, self.repo, "h", self.out,
                                                key="k", post=self.post)
        self.assertEqual(report["submission_adaptation"], audit)
        self.assertIn("Quality not tested", ask.call_args.args[1])
        self.assertIn(str(package / "answer.json"), ask.call_args.args[1])

    def test_verified_session_findings_are_replicated_and_others_are_not(self):
        session = self.tmp / "session"
        session.mkdir()
        (session / "result.json").write_text(json.dumps({"findings": [FINDING, {**FINDING, "title": "t2", "fixed": False}],
                                                         "notes": ""}))
        (session / "patch.diff").write_text("diff --git a/agent.py b/agent.py\n")
        with unittest.mock.patch.object(verification, "ask", side_effect=self.fake_ask), \
                unittest.mock.patch.object(executor, "ask", side_effect=self.fake_ask):
            verification.verify_session(session, self.repo, "h", "Python", key="k", post=self.post)
            outcomes = verification.replicate_session(session, self.repo, "h", "Python", key="k", post=self.post)
        self.assertEqual(outcomes, [{"index": 1, "title": FINDING["title"], "replication": "replicated"}])
        report = json.loads((session / "replication" / "01" / "report.json").read_text())
        self.assertEqual(report["finding"]["source_report"], str(session / "verification" / "01" / "report.json"))
        self.assertTrue(report["checks"]["same_change"])

    def test_the_session_command_verifies_every_finding_and_writes_a_summary(self):
        session = self.tmp / "session"
        session.mkdir()
        (session / "result.json").write_text(json.dumps({"findings": [FINDING, {**FINDING, "title": "t2", "fixed": False}],
                                                         "notes": ""}))
        (session / "patch.diff").write_text("diff --git a/agent.py b/agent.py\n")
        with unittest.mock.patch.object(verification, "ask", side_effect=self.fake_ask), \
                unittest.mock.patch.object(executor, "ask", side_effect=self.fake_ask):
            summary = verification.verify_session(session, self.repo, "h", "Python", key="k", post=self.post)
        self.assertEqual([s["status"] for s in summary], ["verified", "observed"])
        self.assertTrue((session / "verification" / "summary.json").exists())


class RerunTests(VerificationHarness):
    """Host code rebuilds every package from its run.sh and patch.diff before any spend."""

    def run_tampered(self, tamper):
        original = self.fake_ask

        def ask(cli, prompt, schema, session_dir, cwd, timeout, **kw):
            result = original(cli, prompt, schema, session_dir, cwd, timeout, **kw)
            if schema is executor.SCHEMA:
                tamper(Path(cwd) / repro.WORK)
            return result
        self.fake_ask = ask
        return self.run_one()

    def test_both_arms_are_rebuilt_with_the_labels_swapped(self):
        self.run_one()
        self.assertEqual([(r["label"], r["built"]) for r in self.reruns], [("fixed", "bug"), ("bug", "fixed")])

    def test_driver_failure_is_rejected_even_when_capture_bytes_match(self):
        rebuild = fake_rerun(self.reruns)

        def failed(container, command, clone):
            result = rebuild(container, command, clone)
            return subprocess.CompletedProcess(result.args, 1, result.stdout, "driver assertion failed")
        with unittest.mock.patch.object(verification, "_exec", side_effect=failed):
            report = self.run_one()
        self.assertEqual((report["status"], report["reason_kind"]), ("rejected", "rerun"))
        self.assertEqual(report["checks"]["rerun"]["mismatches"], 0)
        self.assertEqual(self.posts, [])

    def test_a_capture_edited_after_the_run_is_rejected_before_any_spend(self):
        def edit(work):
            body = json.loads((work / "fixed-5.json").read_text())
            body["system"][0]["text"] = "sys, edited"
            (work / "fixed-5.json").write_text(json.dumps(body))
        report = self.run_tampered(edit)
        self.assertEqual((report["status"], report["reason_kind"]), ("rejected", "rerun"), report["reasons"])
        self.assertIn("fixed-5: system[0] differs", report["checks"]["rerun"]["detail"])
        self.assertEqual(self.posts, [])
        self.assertNotIn(verification.REVIEW_SCHEMA, self.asked)

    def test_a_script_that_picks_canned_output_by_its_label_is_caught(self):
        with unittest.mock.patch.object(verification, "_exec", side_effect=fake_rerun(self.reruns, by_label=True)):
            report = self.run_one()
        self.assertEqual(report["reason_kind"], "rerun")
        self.assertIn("bug-4: parameters differ: thinking", report["checks"]["rerun"]["detail"])

    def test_a_top_level_kit_file_moved_to_requests_is_back_for_the_rebuild(self):
        # snapshot_and_revert moves every top-level .hopt-repro/*.json into requests/, kit files included.
        rebuild = fake_rerun(self.reruns)
        seen = []

        def needs_kit(container, command, clone):
            kit = Path(clone) / repro.WORK / "opencode.json"
            seen.append(kit.exists() and json.loads(kit.read_text()))
            if not kit.exists():
                return subprocess.CompletedProcess(command, 1, "", "ENOENT: opencode.json")
            return rebuild(container, command, clone)
        with unittest.mock.patch.object(verification, "_exec", side_effect=needs_kit):
            report = self.run_tampered(lambda work: (work / "opencode.json").write_text('{"provider": "mock"}'))
        self.assertEqual(seen, [{"provider": "mock"}, {"provider": "mock"}])
        self.assertTrue(report["checks"]["rerun"]["ok"], report["checks"]["rerun"].get("detail"))

    def test_a_package_without_run_sh_is_rejected(self):
        report = self.run_tampered(lambda work: (work / "run.sh").unlink())
        self.assertEqual(report["reason_kind"], "rerun")
        self.assertEqual(report["checks"]["rerun"]["detail"], "no run.sh in the package")

    def test_a_rerun_container_that_does_not_start_is_infrastructure(self):
        self.containers["start"].side_effect = ["hopt-verify-h", subprocess.CalledProcessError(125, "docker run")]
        report = self.run_one()
        self.assertEqual((report["status"], report["reason_kind"]), ("rejected", "infrastructure"))
        self.assertEqual(self.posts, [])

    def test_volatile_values_match_and_real_differences_do_not(self):
        folder = self.tmp / "pair"
        folder.mkdir()

        def write(name, text, thinking=True, beta=None, uid="1f0e2d3c-4b5a-4968-8776-655443322110"):
            b = body(text, thinking)
            b["metadata"] = {"user_id": uid}
            b["system"].append({"type": "text", "text": f"session {uid} at 2026-11-13T09:00:00Z, call toolu_01AbCdEf9876"})
            (folder / f"{name}.json").write_text(json.dumps(b))
            if beta:
                (folder / f"{name}.headers.json").write_text(json.dumps({"anthropic-beta": beta}))
            return folder / f"{name}.json"
        same = verification._same_request
        a = write("a", "turn 1")
        self.assertIsNone(same(a, write("b", "turn 1", uid="99999999-aaaa-4bbb-8ccc-dddddddddddd"), "anthropic-messages"))
        self.assertEqual(same(a, write("c", "turn 2"), "anthropic-messages"), "messages[0].content[0] (user) differs")
        self.assertEqual(same(a, write("d", "turn 1", thinking=False), "anthropic-messages"),
                         "parameters differ: thinking")
        self.assertEqual(same(a, write("e", "turn 1", beta="interleaved-thinking-2025-05-14"), "anthropic-messages"),
                         "beta headers differ")

    def test_a_package_rebuilt_on_another_day_still_matches(self):
        """The assessment rebuilds a package days after it was captured; opencode prints today's date in its system
        prompt (pilot: "bug-1: system[2] differs" for every request from the next UTC day on)."""
        folder = self.tmp / "days"
        folder.mkdir()

        def write(name, stamp, text="turn 1"):
            b = body(text, True)
            b["system"].append({"type": "text", "text": f"Here is some useful information.\n{stamp}\nPlatform: linux"})
            (folder / f"{name}.json").write_text(json.dumps(b))
            return folder / f"{name}.json"
        same = verification._same_request
        for i, (then, now) in enumerate((
                ("Today's date: Sat Nov 21 2026", "Today's date: Sun Nov 22 2026"),
                ("Today is Saturday, November 21, 2026 at 11:38:48 PM", "Today is Sunday, November 22, 2026 at 5:02:09 AM"),
                ("Date: 30 Nov 2026 23:59", "Date: 1 Dec 2026 00:01"), ("11/30/2026, 11:59 PM", "12/1/2026, 12:01 AM"),
                ("Sat, 21 Nov 2026 07:28:00 GMT", "Sun, 22 Nov 2026 07:28:00 GMT"), ("It is Saturday.", "It is Sunday."))):
            with self.subTest(then=then):
                self.assertIsNone(same(write(f"a{i}", then), write(f"b{i}", now), "anthropic-messages"))
        day = "Today's date: Sat Nov 21 2026"
        self.assertEqual(same(write("x", day), write("y", day, "turn 2"), "anthropic-messages"),
                         "messages[0].content[0] (user) differs")
        self.assertIn("differs", same(write("p", "Model: Sun"), write("q", "Model: Sat"), "anthropic-messages"))
        self.assertIn("differs", same(write("m", "Max turns: 21"), write("n", "Max turns: 22"), "anthropic-messages"))


class ReplayFallbackTests(unittest.TestCase):
    """I-53: captures every pinned generation refuses are replayable when the fallback generation can take them."""
    def test_a_budget_thinking_capture_over_haiku_4_5s_window_goes_to_the_fallback(self):
        folder = Path(tempfile.mkdtemp())
        for arm in ("bug", "fixed"):
            (folder / f"{arm}-1.json").write_text(json.dumps({
                "model": "claude-opus-4-5", "max_tokens": 4096, "thinking": {"type": "enabled", "budget_tokens": 2048},
                "messages": [{"role": "user", "content": [{"type": "text", "text": f"{arm} turn"}]}]}))
        pinned = ("claude-haiku-4-5", "claude-haiku-5-5")
        with unittest.mock.patch.object(measure, "REPLAY_MODELS", pinned), \
                unittest.mock.patch.dict(measure.CONTEXT_WINDOW, {"claude-haiku-4-5": 10}):
            with unittest.mock.patch.object(measure, "REPLAY_FALLBACK", None):
                refused = verification.replayable(folder, "anthropic-messages")
            with unittest.mock.patch.object(measure, "REPLAY_FALLBACK", "claude-sonnet-4-6"):
                accepted = verification.replayable(folder, "anthropic-messages")
        self.assertTrue(refused.startswith("regime: "), refused)
        self.assertIn("budget_tokens thinking is unsupported", refused)
        self.assertIsNone(accepted)


class ScopeTests(unittest.TestCase):
    def test_a_patch_touching_thinking_or_betas_needs_a_second_regime(self):
        self.assertTrue(verification.scope_reasons("+      thinkingConfig: { includeThoughts: true },\n"))
        self.assertTrue(verification.scope_reasons("-    headers['anthropic-beta'] = beta\n"))
        self.assertTrue(verification.scope_reasons("+  output_config: {effort: 'low'}\n"))
        self.assertEqual(verification.scope_reasons("+  history: full,\n--- a/thinking.ts\n"), [])
        self.assertEqual(verification.scope_reasons("+ x\n", disagreement=True), ["sessions disagree on this mechanism"])


if __name__ == "__main__":
    unittest.main()
