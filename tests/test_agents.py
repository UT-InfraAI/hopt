import json
import inspect
import tempfile
from pathlib import Path
import subprocess
import unittest
import unittest.mock

from tests.helpers import BINARIES, FakeCLITestCase
from hopt import agents
from hopt.agents import AgentProcessError, ask, check_shape, codex_command

SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}}}


class AskTests(FakeCLITestCase):
    def ask(self, cli="claude", timeout=30):
        return ask(cli, "prompt", SCHEMA, self.tmp / "session", self.tmp, timeout, binaries=BINARIES)

    def test_ask_claude_writes_result_and_usage(self):
        self.set_script(mode="claude", result={"answer": "ok"}, cost=0.5)
        self.assertEqual(self.ask(), {"answer": "ok"})
        session = self.tmp / "session"
        self.assertEqual(json.loads((session / "result.json").read_text()), {"answer": "ok"})
        self.assertEqual(json.loads((session / "usage.json").read_text())["total_cost_usd"], 0.5)

    def test_ask_codex_reads_last_message(self):
        self.set_script(mode="codex", result={"answer": "ok"})
        self.assertEqual(self.ask("codex"), {"answer": "ok"})
        usage = json.loads((self.tmp / "session" / "usage.json").read_text())
        self.assertEqual(usage["usage"]["input_tokens"], 1)

    def test_ask_resumes_without_rerun(self):
        self.set_script(mode="claude", result={"answer": "ok"})
        self.ask()
        self.ask()
        self.assertEqual(len(self.calls()), 1)

    def test_resume_revalidates_cached_output(self):
        self.set_script(result={"answer": "ok"})
        self.ask()
        (self.tmp / "session/result.json").write_text('{"answer": 1}')
        with self.assertRaises(ValueError):
            self.ask()
        self.assertEqual(len(self.calls()), 1)

    def test_ask_rejects_schema_mismatch(self):
        self.set_script(mode="claude", result={})
        with self.assertRaises(ValueError):
            self.ask()
        self.assertFalse((self.tmp / "session" / "result.json").exists())

    def test_ask_timeout_kills_and_raises(self):
        self.set_script(mode="claude", result={"answer": "ok"}, sleep=5)
        with self.assertRaises(subprocess.TimeoutExpired):
            self.ask(timeout=1)
        process = json.loads((self.tmp / "session" / "process.json").read_text())
        self.assertEqual(process["stop_reason"], "timeout")

    def test_ask_claude_unparseable_result_is_value_error(self):
        self.set_script(result=None)
        (self.tmp / "session").mkdir()
        with self.assertRaises(ValueError):
            self.ask()

    def test_ask_codex_malformed_raw_is_value_error(self):
        self.set_script(result={"answer": "ok"})
        with unittest.mock.patch("hopt.agents._codex_result", side_effect=KeyError("x")):
            with self.assertRaises(ValueError):
                self.ask("codex")

    def test_ask_nonzero_exit_raises(self):
        self.set_script(mode="claude", exit=3)
        with self.assertRaises(AgentProcessError) as caught:
            self.ask()
        self.assertEqual(caught.exception.returncode, 3)


class UsageLimitTests(FakeCLITestCase):
    def ask(self, cli="claude"):
        return ask(cli, "prompt", SCHEMA, self.tmp / "session", self.tmp, 30, binaries=BINARIES)

    def test_claude_limit_waits_then_retries_same_session(self):
        self.set_script(mode="claude", result={"answer": "ok"}, limit_calls=2)
        with unittest.mock.patch("hopt.agents._sleep") as sleep:
            self.assertEqual(self.ask(), {"answer": "ok"})
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(len(self.calls()), 3)

    def test_codex_limit_waits_then_retries(self):
        self.set_script(mode="codex", result={"answer": "ok"}, limit_calls=1,
                        limit_message="You've hit your usage limit. Try again in 2 hours.")
        with unittest.mock.patch("hopt.agents._sleep") as sleep:
            self.assertEqual(self.ask("codex"), {"answer": "ok"})
        self.assertEqual(sleep.call_args.args[0], 2 * 3600 + 60)

    def test_other_failures_still_raise_without_waiting(self):
        self.set_script(mode="claude", exit=3)
        with unittest.mock.patch("hopt.agents._sleep") as sleep:
            with self.assertRaises(AgentProcessError):
                self.ask()
        sleep.assert_not_called()

    def test_gives_up_after_max_waits(self):
        self.set_script(mode="claude", result={"answer": "ok"}, limit_calls=99)
        with unittest.mock.patch("hopt.agents._sleep"), unittest.mock.patch("hopt.agents.LIMIT_MAX_WAITS", 2):
            with self.assertRaises(AgentProcessError):
                self.ask()
        self.assertEqual(len(self.calls()), 3)


class ResumeTests(FakeCLITestCase):
    """An interrupted Claude session continues its conversation instead of starting over."""

    def ask(self, **kw):
        return ask("claude", "the task", SCHEMA, self.tmp / "session", self.tmp, 30, binaries=BINARIES, **kw)

    @staticmethod
    def flag(call, name):
        argv = call["argv"]
        return argv[argv.index(name) + 1] if name in argv else None

    def test_a_limit_mid_session_waits_then_resumes_the_same_conversation(self):
        self.set_script(mode="claude", result={"answer": "ok"}, limit_calls=1, limit_after_progress=True, session_events=True)
        with unittest.mock.patch("hopt.agents._sleep"):
            self.assertEqual(self.ask(), {"answer": "ok"})
        first, second = self.calls()
        sid = self.flag(first, "--session-id")
        self.assertTrue(sid)
        self.assertNotIn("--no-session-persistence", first["argv"])
        self.assertEqual((self.flag(second, "--resume"), self.flag(second, "--session-id")), (sid, None))
        self.assertEqual((first["prompt"], second["prompt"]), ("the task", agents.RESUME_PROMPT))
        self.assertEqual((self.tmp / "session" / "prompt.txt").read_text(), "the task")
        self.assertEqual(json.loads((self.tmp / "session" / "session.json").read_text())["resumed_from"], sid)

    def test_a_limit_before_the_session_exists_starts_it_again_with_the_task(self):
        self.set_script(mode="claude", result={"answer": "ok"}, limit_calls=1)
        with unittest.mock.patch("hopt.agents._sleep"):
            self.ask()
        first, second = self.calls()
        self.assertIsNone(self.flag(second, "--resume"))
        self.assertNotEqual(self.flag(first, "--session-id"), self.flag(second, "--session-id"))
        self.assertEqual(second["prompt"], "the task")

    def test_a_session_killed_by_a_stop_resumes_when_the_run_starts_again(self):
        folder = self.tmp / "session"
        folder.mkdir()
        (folder / "session.json").write_text(json.dumps({"cli": "claude", "started_at": 1}))
        (folder / "process.json").write_text(json.dumps({"started_at": 1, "pid": 1}))
        (folder / "events.jsonl").write_text(json.dumps({"type": "system", "subtype": "init", "session_id": "s-1"}) + "\n"
                                             + json.dumps({"type": "assistant", "session_id": "s-1", "message": {"content": []}}) + "\n")
        self.set_script(mode="claude", result={"answer": "ok"})
        self.assertEqual(self.ask(), {"answer": "ok"})
        (call,) = self.calls()
        self.assertEqual((self.flag(call, "--resume"), call["prompt"]), ("s-1", agents.RESUME_PROMPT))
        self.assertTrue((folder / "attempts" / "001" / "events.jsonl").exists())  # the killed attempt is kept

    def test_a_production_session_waits_out_the_limit_without_spending_its_deadline(self):
        import time as clock
        from hopt import production
        policy = self.tmp / "policy.json"
        start = clock.time()
        policy.write_text(json.dumps({"started_at": start, "deadline": start + 3600, "proxy_admission_usd": 100, "sessions": []}))
        self.set_script(mode="claude", result={"answer": "ok"}, limit_calls=1, limit_after_progress=True, session_events=True,
                        limit_message="You've hit your usage limit. Try again in 2 hours.")
        with unittest.mock.patch("hopt.agents._sleep") as sleep:
            self.assertEqual(self.ask(production=str(policy)), {"answer": "ok"})
        self.assertEqual(sleep.call_args.args[0], 2 * 3600 + 60)
        conf = json.loads(policy.read_text())
        self.assertAlmostEqual(conf["deadline"], start + 3600 + 2 * 3600 + 60, delta=5)
        self.assertEqual([p["reason"] for p in conf["pauses"]], ["usage limit"])
        self.assertEqual(self.flag(self.calls()[1], "--resume"), self.flag(self.calls()[0], "--session-id"))

    def test_an_attempt_the_limit_refused_before_any_message_costs_nothing(self):
        import time as clock
        policy = self.tmp / "policy.json"
        policy.write_text(json.dumps({"started_at": clock.time(), "deadline": clock.time() + 3600, "proxy_admission_usd": 100, "sessions": []}))
        self.set_script(mode="claude", result={"answer": "ok"}, limit_calls=1, cost=0.5)
        with unittest.mock.patch("hopt.agents._sleep"):
            self.assertEqual(self.ask(production=str(policy)), {"answer": "ok"})
        refused = json.loads((self.tmp / "session" / "attempts" / "001" / "usage.json").read_text())
        self.assertEqual(refused["attempt_cost_usd"], 0.0)
        self.assertIsNotNone(json.loads((self.tmp / "session" / "usage.json").read_text())["total_cost_usd"])

    def test_an_opencode_production_session_still_stops_at_the_limit(self):
        self.assertIn("cli == \"opencode\"", inspect.getsource(agents.ask).split("_session_limit_wait")[0][-400:])


class PolicyPauseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.policy = self.tmp / "policy.json"
        self.policy.write_text(json.dumps({"started_at": 1000.0, "deadline": 5000.0, "proxy_admission_usd": 1, "sessions": []}))

    def conf(self):
        return json.loads(self.policy.read_text())

    def test_parallel_sessions_waiting_out_one_limit_move_the_deadline_once(self):
        from hopt import production
        with unittest.mock.patch("hopt.production.time.time", return_value=2000.0):
            production.pause(self.policy, 600)
        with unittest.mock.patch("hopt.production.time.time", return_value=2010.0):
            production.pause(self.policy, 600)  # same limit, seen 10 s later: only those 10 s are new
        self.assertEqual(self.conf()["deadline"], 5610.0)
        self.assertEqual(production.paused_seconds(self.conf()), 610.0)

    def test_the_time_a_run_stood_stopped_is_given_back_when_it_resumes(self):
        from hopt import production
        with unittest.mock.patch("hopt.production.time.time", return_value=2000.0):
            production.mark_stopped(self.policy)
        with unittest.mock.patch("hopt.production.time.time", return_value=2100.0):
            production.mark_stopped(self.policy)  # stopping twice keeps the first stop
        with unittest.mock.patch("hopt.production.time.time", return_value=9000.0):
            production.mark_resumed(self.policy)
            production.mark_resumed(self.policy)  # nothing to give back the second time
        conf = self.conf()
        self.assertEqual((conf["deadline"], "stopped_at" in conf, [p["reason"] for p in conf["pauses"]]), (12000.0, False, ["stopped"]))

    def test_the_meter_reads_a_moving_deadline(self):
        from hopt import meter
        clock = {"deadline": 10.0}
        m = meter.Meter.__new__(meter.Meter)
        m._deadline = lambda: clock["deadline"]
        clock["deadline"] = 99.0
        self.assertEqual(m.deadline, 99.0)


class LimitWaitTests(unittest.TestCase):
    def test_parses_clock_reset_in_named_zone(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from hopt.agents import limit_wait_seconds
        now = datetime(2026, 11, 11, 0, 10, tzinfo=ZoneInfo("America/Chicago"))
        text = "You've hit your 5-hour limit · resets 1:10am (America/Chicago)"
        self.assertEqual(limit_wait_seconds(text, now), 3600 + 60)

    def test_reset_already_past_today_means_tomorrow(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from hopt.agents import limit_wait_seconds
        now = datetime(2026, 11, 11, 23, 0, tzinfo=ZoneInfo("America/Chicago"))
        self.assertEqual(limit_wait_seconds("You've hit your limit · resets 1am (America/Chicago)", now), 2 * 3600 + 60)

    def test_unparseable_limit_falls_back(self):
        from hopt.agents import LIMIT_FALLBACK, limit_wait_seconds
        self.assertEqual(limit_wait_seconds('{"api_error":"usage_limit_reached"}'), LIMIT_FALLBACK)

    def test_non_limit_text_is_none(self):
        from hopt.agents import limit_wait_seconds
        self.assertIsNone(limit_wait_seconds("Traceback: KeyError"))


class CommandTests(unittest.TestCase):
    def test_codex_command_web_search_flag(self):
        from pathlib import Path
        command = codex_command(Path("/s.json"), Path("/o.json"), Path("/r"), web_search=True)
        self.assertIn('web_search="live"', command)
        self.assertEqual(command[command.index("--model") + 1], "gpt-6-astra")


class ShapeTests(unittest.TestCase):
    def test_record_reference_pattern_requires_bare_ids(self):
        schema = {"type": "string", "pattern": "^R[1-9][0-9]*$"}
        check_shape("R2", schema)
        with self.assertRaises(ValueError):
            check_shape("R2 question supplied in the prompt", schema)

    def test_boolean_and_nullable(self):
        schema = {"type": "object", "properties": {"b": {"type": "boolean"},
                                                   "n": {"type": ["string", "null"]}}}
        check_shape({"b": True, "n": None}, schema)
        check_shape({"b": False, "n": "x"}, schema)
        with self.assertRaises(ValueError):
            check_shape({"b": 1, "n": None}, schema)


if __name__ == "__main__":
    unittest.main()
