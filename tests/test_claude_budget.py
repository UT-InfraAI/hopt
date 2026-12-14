"""Protocol 2026-11-14-five-harness-three-arm section 6: Claude Code sessions are capped mid-session from the usage
each streamed assistant message carries, priced at the API list price (subscription-equivalent)."""
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from hopt import agents, measure, production
from tests.helpers import BINARIES, FakeCLITestCase

SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}}}
OPUS = measure.price_of("claude-opus-5-5")


def assistant(mid, input_tokens=0, read=0, write_5m=0, write_1h=0, output=0):
    return {"type": "assistant", "message": {"id": mid, "model": "claude-opus-5-5", "usage": {
        "input_tokens": input_tokens, "cache_read_input_tokens": read, "output_tokens": output,
        "cache_creation_input_tokens": write_5m + write_1h,
        "cache_creation": {"ephemeral_5m_input_tokens": write_5m, "ephemeral_1h_input_tokens": write_1h}}}}


class StreamUsageTests(FakeCLITestCase):
    def test_each_message_counts_once_and_hour_writes_cost_twice_the_input_price(self):
        session = self.tmp / "s"
        session.mkdir()
        events = [assistant("m1", input_tokens=10, write_1h=1000, output=5),
                  assistant("m1", input_tokens=10, write_1h=1000, output=50),  # same message, later block
                  assistant("m2", read=2000, write_5m=100, output=7),
                  {"type": "user"}]
        (session / "events.jsonl").write_text("\n".join(map(json.dumps, events)) + "\n{\"type\": \"assist")
        usage = agents.claude_stream_usage(session, "claude-opus-5-5")
        expected = (10 * OPUS["input"] + 1000 * 2 * OPUS["input"] + 50 * OPUS["output"]
                    + 2000 * OPUS["read"] + 100 * OPUS["write"] + 7 * OPUS["output"])
        self.assertAlmostEqual(usage["total_cost_usd"], expected)
        self.assertEqual(usage["messages"], 2)
        self.assertEqual(usage["cost_status"], "stream-estimate")


class MidSessionCapTests(FakeCLITestCase):
    def policy(self, cap):
        path = self.tmp / "policy.json"
        path.write_text(json.dumps({"deadline": time.time() + 600, "proxy_admission_usd": cap, "sessions": []}))
        return path

    def test_a_session_over_the_ceiling_is_stopped_before_it_finishes(self):
        # One message worth about $4 at Opus prices, then the CLI would keep running for 30 s.
        self.set_script(mode="claude", result={"answer": "ok"}, sleep=30,
                        early_events=[assistant("m1", write_1h=500_000)])
        policy = self.policy(cap=1.0)
        start = time.monotonic()
        with patch.object(agents, "WATCH_SECONDS", 0.2), self.assertRaises(agents.BudgetStop):
            agents.ask("claude", "p", SCHEMA, self.tmp / "s", self.tmp, 60, binaries=BINARIES, production=policy)
        self.assertLess(time.monotonic() - start, 10)
        process = json.loads((self.tmp / "s" / "process.json").read_text())
        self.assertEqual(process["stop_reason"], "budget")
        usage = json.loads((self.tmp / "s" / "usage.json").read_text())
        self.assertAlmostEqual(usage["total_cost_usd"], 500_000 * 2 * OPUS["input"])
        with self.assertRaises(production.ProductionStop):  # the overrun is charged; nothing new is admitted
            production.admit(policy, self.tmp / "next")

    def test_a_running_claude_session_counts_toward_admission(self):
        policy = self.policy(cap=1.0)
        running = self.tmp / "running"
        running.mkdir()
        (running / "session.json").write_text(json.dumps({"cli": "claude", "model": "claude-opus-5-5"}))
        (running / "process.json").write_text(json.dumps({"pid": 1}))
        (running / "events.jsonl").write_text(json.dumps(assistant("m", write_1h=500_000)) + "\n")
        value = json.loads(policy.read_text())
        value["sessions"] = [str(running)]
        policy.write_text(json.dumps(value))
        with self.assertRaisesRegex(production.ProductionStop, "ceiling"):
            production.admit(policy, self.tmp / "new")

    def test_success_uses_stream_cost_and_keeps_terminal_cost_separately(self):
        self.set_script(mode="claude", result={"answer": "ok"}, cost=0.3, early_events=[assistant("m1", output=10)])
        policy = self.policy(cap=5.0)
        with patch.object(agents, "WATCH_SECONDS", 0.2):
            self.assertEqual(agents.ask("claude", "p", SCHEMA, self.tmp / "s", self.tmp, 60, binaries=BINARIES,
                                        production=policy), {"answer": "ok"})
        usage = json.loads((self.tmp / "s" / "usage.json").read_text())
        self.assertEqual(usage["total_cost_usd"], 10 * OPUS["output"])
        self.assertEqual(usage["terminal_cost_usd"], 0.3)

    def test_concurrent_success_does_not_stop_peers_while_usage_is_finalized(self):
        self.set_script(result={"answer": "ok"}, cost=0.3, sleep=0.1)
        policy = self.policy(cap=100)
        original = agents.record_usage
        def slow_finalize(*args):
            time.sleep(0.1)
            original(*args)
        with patch.object(agents, "WATCH_SECONDS", 0.01), patch.object(agents, "record_usage", slow_finalize), \
                ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(agents.ask, "claude", "p", SCHEMA, self.tmp / name, self.tmp, 5,
                                   binaries=BINARIES, production=policy) for name in ("one", "two")]
            self.assertEqual([f.result() for f in futures], [{"answer": "ok"}] * 2)
        self.assertAlmostEqual(production.spent_usd(json.loads(policy.read_text())), 0.6)

    def test_retries_keep_prior_cost_in_running_and_final_usage(self):
        policy = self.policy(cap=2)
        session = self.tmp / "s"
        self.set_script(exit=3, early_events=[assistant("failed", input_tokens=100000)])
        with self.assertRaises(agents.AgentProcessError):
            agents.ask("claude", "p", SCHEMA, session, self.tmp, 5, binaries=BINARIES, production=policy)
        self.set_script(result={"answer": "ok"}, early_events=[assistant("retry", input_tokens=75000)])
        original = agents.record_usage
        observed = []
        def finalize(folder, cli, model):
            observed.append(agents.claude_usage(folder)["total_cost_usd"])
            original(folder, cli, model)
        with patch.object(agents, "record_usage", finalize):
            agents.ask("claude", "p", SCHEMA, session, self.tmp, 5, binaries=BINARIES, production=policy)
        self.assertAlmostEqual(observed[0], 0.7)
        self.assertAlmostEqual(production.spent_usd(json.loads(policy.read_text())), 0.7)
        self.assertEqual(json.loads((session / "usage.json").read_text())["attempts"], 2)


class SubscriptionAndResumeTests(FakeCLITestCase):
    def test_claude_never_sees_an_api_key_so_it_bills_the_subscription(self):
        self.set_script(mode="claude", result={"answer": "ok"})
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-should-not-leak"}):
            agents.ask("claude", "p", SCHEMA, self.tmp / "s", self.tmp, 60, binaries=BINARIES)
        self.assertFalse(self.calls()[0]["api_key_in_env"])

    def test_a_persisted_session_can_be_resumed_by_id(self):
        first = agents.claude_command(SCHEMA, session_id="abc")
        self.assertIn("--session-id", first)
        self.assertNotIn("--no-session-persistence", first)
        later = agents.claude_command(SCHEMA, resume="abc")
        self.assertEqual(later[later.index("--resume") + 1], "abc")
        self.assertNotIn("--no-session-persistence", later)
        self.assertIn("--no-session-persistence", agents.claude_command(SCHEMA))


class InvalidOutputUsageTests(FakeCLITestCase):
    def test_an_answer_that_breaks_the_schema_still_records_its_usage(self):
        # A finished session whose output fails validation still cost money; unknown usage would halt production.
        self.set_script(mode="claude", result={"unexpected": 1}, cost=0.4)
        with self.assertRaises(ValueError):
            agents.ask("claude", "p", SCHEMA, self.tmp / "s", self.tmp, 60, binaries=BINARIES)
        self.assertAlmostEqual(json.loads((self.tmp / "s" / "usage.json").read_text())["total_cost_usd"], 0.4)
