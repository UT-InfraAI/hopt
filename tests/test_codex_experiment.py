"""Codex experiment configuration, cost accounting and role boundaries, without paid calls."""
import json
from pathlib import Path
import subprocess
import unittest.mock as mock

from hopt import agents, executor, loop, meter, vanilla, verification, v3_eval
from tests.helpers import BINARIES, FakeCLITestCase, init_git_repo
from tests.test_vanilla import RESEARCH_RESULT
from tests.test_meter import Upstream, call, USAGE

CONFIG = {"cli": "codex", "model": "gpt-6.1-sol", "effort": "high"}
SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}}}


class CodexTests(FakeCLITestCase):
    def ask(self, **options):
        return agents.ask("codex", "task", SCHEMA, self.tmp / "session", self.tmp, 10,
                          binaries=BINARIES, model="gpt-6.1-sol", effort="high", **options)

    def test_unicode_line_separators_inside_jsonl_do_not_hide_terminal_usage(self):
        folder = self.tmp / "unicode-events"
        folder.mkdir()
        events = [{"type": "item.completed", "item": {"type": "command_execution",
                   "aggregated_output": "whitespace: \u0085\u2028\u2029"}},
                  {"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 20}}]
        (folder / "events.jsonl").write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n")
        usage = agents.codex_usage(folder, "gpt-6.1-sol")
        self.assertEqual(usage["cost_status"], "known")
        self.assertAlmostEqual(usage["total_cost_usd"], .0004)

    def test_unknown_cost_is_checked_before_ingestion_side_effects(self):
        repo = init_git_repo(self.tmp / "repo")
        inv = self.tmp / "inv"
        loop.init(inv, "h", repo, "Python", "goal")
        folder = inv / "assignments" / "one"
        folder.mkdir(parents=True)
        (folder / "usage.json").write_text(json.dumps({"cost_status": "unknown", "total_cost_usd": None}))
        ingest = mock.Mock()
        with self.assertRaisesRegex(ValueError, "Unknown agent cost"):
            loop._once(inv, "one", ingest)
        ingest.assert_not_called()
        (folder / "usage.json").write_text(json.dumps({"cost_status": "known", "total_cost_usd": .25}))
        loop._once(inv, "one", ingest)
        loop._once(inv, "one", ingest)
        ingest.assert_called_once()
        self.assertEqual(loop.load_state(inv)["agent_cost_usd"], .25)

    def test_explicit_model_effort_writable_roots_and_turn_totals(self):
        self.set_script(result={"answer": "ok"}, usage={"input_tokens": 1000, "cached_input_tokens": 200,
                        "cache_write_input_tokens": 100, "output_tokens": 50, "reasoning_output_tokens": 20},
                        events=[{"type": "item.completed", "item": {"type": "command_execution"}},
                                {"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 10}}])
        self.ask(sandbox="workspace-write", writable_dirs=["/allowed"])
        argv = self.calls()[0]["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], "gpt-6.1-sol")
        self.assertIn('model_reasoning_effort="high"', argv)
        self.assertEqual(argv[argv.index("--sandbox") + 1], "workspace-write")
        self.assertIn("/allowed", argv)
        usage = json.loads((self.tmp / "session/usage.json").read_text())
        self.assertEqual(usage["usage"]["input_tokens"], 1100)
        self.assertAlmostEqual(usage["total_cost_usd"], (800*2 + 200*.1 + 100*2.5 + 60*10)/1e6)
        self.assertEqual(usage["turns"], 2)
        self.ask()
        self.assertEqual(len(self.calls()), 1)
        with self.assertRaisesRegex(ValueError, "different model"):
            agents.ask("codex", "task", SCHEMA, self.tmp / "session", self.tmp, 10, model="gpt-6-astra")

    def test_failed_attempts_preserve_usage_and_archive_without_double_counting(self):
        event = {"type": "turn.failed", "usage": {"input_tokens": 1000, "output_tokens": 10}}
        self.set_script(exit=1, events=[event])
        with self.assertRaises(agents.AgentProcessError):
            self.ask()
        first = agents.session_cost(self.tmp / "session")
        for n in range(2):
            self.set_script(result={"answer": "ok"}, usage={"input_tokens": 1000, "output_tokens": 10})
            self.ask()
            if n == 0:
                (self.tmp / "session/result.json").unlink()
        self.assertAlmostEqual(agents.tree_cost(self.tmp), first*3)
        self.assertEqual(len(list((self.tmp / "session/attempts").glob("*/events.jsonl"))), 2)

    def test_missing_failed_usage_blocks_scored_cost_and_remains_unknown_after_retry(self):
        self.set_script(exit=1)
        with self.assertRaises(agents.AgentProcessError):
            self.ask()
        self.set_script(result={"answer": "ok"})
        self.ask()
        with self.assertRaisesRegex(ValueError, "Unknown agent cost"):
            v3_eval.session_cost(self.tmp / "session")

    def test_schema_failure_still_records_paid_usage(self):
        self.set_script(result={"bad": "shape"})
        with self.assertRaises(ValueError):
            self.ask()
        self.assertGreater(agents.session_cost(self.tmp / "session"), 0)
        self.assertFalse((self.tmp / "session/result.json").exists())

    def test_unpriced_failed_turn_is_unknown_even_after_a_completed_turn(self):
        self.set_script(exit=1, events=[{"type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 2}},
                                      {"type": "turn.failed", "error": "connection lost"}])
        with self.assertRaises(agents.AgentProcessError):
            self.ask()
        with self.assertRaises(ValueError):
            agents.tree_cost(self.tmp)

    def test_researcher_has_writable_diagnostics_and_read_only_target_mount(self):
        repo = init_git_repo(self.tmp / "repo")
        conf = {"harness": "h", "repo": str(repo), "language": "Python", "goal": "goal", "agent": CONFIG}
        self.set_script(result=RESEARCH_RESULT)
        with mock.patch.object(vanilla, "checkout", return_value=repo), \
             mock.patch.object(vanilla.containers, "start", return_value="research") as start, \
             mock.patch.object(vanilla.containers, "stop"):
            folder = vanilla.run_session(conf, vanilla.entry_for(repo), self.tmp / "out", self.tmp / "work",
                                         "research", research_only=True, binaries=BINARIES)
        self.assertTrue((folder / "result.json").exists())
        self.assertTrue(start.call_args.kwargs["read_only"])
        argv = self.calls()[0]["argv"]
        self.assertEqual(argv[argv.index("--cd") + 1], str(self.tmp / "work/research"))
        self.assertNotIn(str(repo), [argv[i+1] for i, arg in enumerate(argv) if arg == "--add-dir"])

    def test_executor_configuration_reaches_replication_and_read_roles(self):
        repo = init_git_repo(self.tmp / "repo")
        with mock.patch.object(executor.containers, "start", return_value="c") as start, \
             mock.patch.object(executor.containers, "stop"), \
             mock.patch.object(executor.repro, "snapshot_and_revert"), \
             mock.patch.object(executor, "ask", return_value={}) as ask:
            executor.run(repo, "h", "Python", self.tmp / "execute", lambda c: "task", model=CONFIG, isolated=True)
        self.assertEqual(ask.call_args.args[0], "codex")
        self.assertEqual(ask.call_args.kwargs["model"], "gpt-6.1-sol")
        self.assertEqual(ask.call_args.kwargs["effort"], "high")
        self.assertEqual(ask.call_args.kwargs["add_dirs"], [str(executor.KIT)])
        self.assertEqual(start.call_args.kwargs["mounts"], [(executor.KIT, "/kit:ro")])
        self.assertIn("is in /kit", ask.call_args.args[1])
        inv = self.tmp / "inv"
        loop.init(inv, "h", repo, "Python", "goal")
        with mock.patch.object(loop, "ask", return_value={}) as ask:
            loop._read_only(inv, {"repo": str(repo)}, "selector", inv / "selector", "prompt", SCHEMA, None, CONFIG)
        self.assertEqual(ask.call_args.args[0], "codex")
        # The Selector no longer queries upstream itself (hopt.upstream does): no networked scratch sandbox, no shell.
        self.assertEqual(ask.call_args.args[4], str(repo))
        self.assertNotIn("sandbox", ask.call_args.kwargs)
        self.assertNotIn("writable_dirs", ask.call_args.kwargs)
        self.assertNotIn(str(Path.home() / ".config/gh"), ask.call_args.kwargs["add_dirs"])

    def test_followup_can_read_researcher_cited_diagnostics_from_host_metadata(self):
        inv = self.tmp / "inv"
        workspace = self.tmp / "original-research-workspace"
        workspace.mkdir()
        folder = inv / "assignments/r01-explore-s1"
        folder.mkdir(parents=True)
        (folder / "run.json").write_text(json.dumps({"workspace": str(workspace)}))
        self.assertIn(str(workspace), loop._read_dirs(inv, []))

    def test_common_executor_reads_vanilla_evidence_but_replication_remains_isolated(self):
        repo = init_git_repo(self.tmp / "repo")
        session = self.tmp / "vanilla"
        session.mkdir()
        workspace = self.tmp / "baseline-work"
        workspace.mkdir()
        (session / "run.json").write_text(json.dumps({"workspace": str(workspace)}))
        finding = {"title": "t", "mechanism": "m", "fixed": True}
        with mock.patch.object(executor, "run", side_effect=agents.AgentProcessError(1)) as run:
            verification.verify_finding(1, finding, session / "patch.diff", repo, "h", "Python",
                                        session / "verification", model=CONFIG)
        self.assertEqual(run.call_args.kwargs["add_dirs"], [str(session), str(workspace)])

    def test_rulebook_scrub_removes_target_examples(self):
        path = self.tmp / "rules.json"
        path.write_text(json.dumps({"rules": [{"id": "R1", "name": "generic", "supporting_case_ids": ["C1"],
                                               "evidence_roles": {"C1": "historical example"},
                                               "supporting_sources": [{"url": "github.com/anomalyco/opencode"}]}]}))
        text = json.dumps(vanilla.rulebook_for(path, "anomalyco__opencode"))
        self.assertNotIn("opencode", text)
        self.assertNotIn("C1", text)
        self.assertIn("generic", text)

    def test_codex_forbidden_read_events_are_reported(self):
        from hopt.generic_pilot import forbidden_reads
        path = self.tmp / "events.jsonl"
        path.write_text(json.dumps({"type": "item.completed", "item": {"type": "command_execution",
                        "command": "cat /Users/u/.config/hopt/anthropic.key"}})+'\n')
        self.assertEqual(len(forbidden_reads(path)), 1)


class HardCapTests(FakeCLITestCase):
    def test_budget_refusal_preserves_prepared_package_and_is_unconfirmed(self):
        folder = self.tmp / "verify"
        folder.mkdir()
        report = {"status": "prepared", "package": str(folder), "wire_format": "anthropic-messages",
                  "finding": {"title": "candidate", "mechanism": "cache", "measured_saving_percent": 50},
                  "measurement": None, "review": None,
                  "checks": {"applied": True, "reproduced": "yes", "patch": {"ok": True, "detail": ""},
                             "isolation": {"comparable": True, "counts": {"bug": 12, "fixed": 12}}, "requests": 12}}
        with mock.patch.object(verification.pairs, "check", side_effect=meter.BudgetDeferred("$3 cap")), \
             mock.patch.object(verification, "ask") as ask:
            result = verification._measure_and_review(folder, report, "token", None, "h", self.tmp, None, CONFIG)
        self.assertEqual((result["status"], result["reason_kind"]), ("prepared", "budget-deferred"))
        self.assertIsNone(result["measurement"])
        self.assertFalse(verification._resume(folder, "token")[1])
        self.assertIn(result["reason_kind"], v3_eval.UNCONFIRMED_KINDS)
        ask.assert_not_called()

    def test_reservation_refuses_before_forwarding_and_unknown_usage_blocks_resume(self):
        upstream = Upstream()
        self.addCleanup(upstream.close)
        body = {"model": "claude-sonnet-5-5", "max_tokens": 16, "messages": []}
        log = self.tmp / "meter.jsonl"
        with meter.Meter("key", meter.reservation(body)/2, log, upstream=upstream.url, hard_cap=True) as m:
            self.assertEqual(call(m.host_url, m.token, body)[0], 403)
            self.assertEqual(upstream.received, [])
        with meter.Meter("key", 1, log, upstream=upstream.url, hard_cap=True) as m:
            upstream.reply(usage={})
            self.assertEqual(call(m.host_url, m.token, body)[0], 200)
            self.assertEqual(call(m.host_url, m.token, body)[0], 403)
        with self.assertRaisesRegex(ValueError, "Unknown API spend"):
            meter.Meter("key", 1, log, hard_cap=True)

    def test_rejects_unbounded_requests(self):
        for body in ({"model": "unknown", "max_tokens": 10}, {"model": "claude-haiku-5-5"},
                     {"model": "claude-haiku-5-5", "max_tokens": 10, "tools": [{"type": "web_search"}]}):
            with self.assertRaises(ValueError):
                meter.reservation(body)

    def test_unsettled_durable_reservation_blocks_a_restart(self):
        log = self.tmp / "calls.jsonl"
        log.write_text(json.dumps({"type": "reservation", "request_id": "r1", "reservation_usd": .2})+'\n')
        with self.assertRaisesRegex(ValueError, "Unknown API spend"):
            meter.Meter("key", 3, log, hard_cap=True)
