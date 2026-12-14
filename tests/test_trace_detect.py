import json
import unittest
from unittest import mock

from tests.helpers import BINARIES, RULEBOOK, FakeCLITestCase, init_git_repo, make_finding, make_result
from hopt.probe import WORK
from hopt.trace import parse_lcov
from hopt.trace_detect import coverage_report, new_signals, reached, run_trace, scenario_prompt, select

BASE_LCOV = "SF:/work/agent.py\nDA:1,1\nDA:2,1\nBRDA:2,0,0,4\nBRDA:2,0,1,0\nend_of_record\n"
HIT_LCOV = "SF:/work/agent.py\nDA:1,1\nDA:2,1\nBRDA:2,0,0,4\nBRDA:2,0,1,2\nend_of_record\n"


def condition(cid, branch="agent.py:2", block="system[0]", reachable="yes", axis="time", kind="changes_itself"):
    return {"id": cid, "block": block, "chain": ["agent.py:1", branch], "branch": branch,
            "condition": "if idle > ttl", "trigger": "stay idle", "reachable": reachable, "axis": axis, "kind": kind}


def diff(where, before):
    return {"where": where, "before": before, "after": "x"}


def body(system, *texts):
    return {"system": system, "messages": [{"role": "user", "content": t} for t in texts]}


class PureTests(unittest.TestCase):
    def test_reached_means_an_outcome_the_baseline_never_took_now_ran(self):
        base, hit = parse_lcov(BASE_LCOV, "/work"), parse_lcov(HIT_LCOV, "/work")
        self.assertTrue(reached("agent.py:2", base, hit))
        self.assertFalse(reached("agent.py:2", base, base))
        self.assertIsNone(reached("none", base, hit))

    def test_reached_falls_back_to_lines_without_branch_data(self):
        base = parse_lcov("SF:/work/a.rs\nDA:5,0\nend_of_record\n", "/work")
        ran = parse_lcov("SF:/work/a.rs\nDA:5,1\nend_of_record\n", "/work")
        self.assertTrue(reached("a.rs:5", base, ran))

    def test_select_prefers_states_that_change_by_themselves_then_orders_by_block_and_caps(self):
        rows = [condition("toggle", "t.py:1", block="tools[0]", kind="setting"),
                condition("late", "a.py:1", block="messages[3].content[0] (user)"),
                condition("dup", "a.py:1", block="messages[3].content[0] (user)"),
                condition("never", "a.py:2", reachable="no"),
                condition("early", "a.py:3", block="tools[0]"),
                *[condition(f"x{i}", f"b.py:{i}", block="messages[9].content[0] (user)") for i in range(20)]]
        rank = {"tools[0]": 0, "messages[3].content[0] (user)": 3}
        picked = select(rows, rank)
        self.assertEqual([c["id"] for c in picked[:2]], ["early", "late"])
        self.assertEqual(len(picked), 16)
        self.assertNotIn("toggle", [c["id"] for c in picked])

    def test_a_setting_scenario_starts_in_the_setting_and_never_switches_mid_session(self):
        driver = {"run_command": "x", "scenario_api": "y"}
        setting = scenario_prompt("/r", "c", driver, condition("p", kind="setting"))
        self.assertIn("before the first request", setting)
        self.assertNotIn("span the change", setting)
        self.assertIn("span the change", scenario_prompt("/r", "c", driver, condition("i")))

    def test_new_signals_drop_differences_the_baseline_already_shows(self):
        replay = diff("messages[0].content[0] (user)", "[Message Time: 2026-11-11T22:35] hi")
        baseline = {"breaks": [{"pair": [1, 2], "differences": [replay]}], "lookback_misses": [],
                    "unread_writes": [{"request": 1, "marker_at": "system[0]"}]}
        same = diff("messages[4].content[0] (user)", "[Message Time: 2026-11-11T22:41] go")
        fresh = diff("messages[6].content[0] (user)", "Summary of earlier work")
        scenario = {"breaks": [{"pair": [1, 2], "differences": [same]},
                               {"pair": [3, 4], "differences": [same, fresh]}],
                    "lookback_misses": [], "unread_writes": [{"request": 2, "marker_at": "system[0]"},
                                                            {"request": "helper-1.json", "marker_at": "system[0]"}]}
        kept = new_signals(scenario, baseline)
        self.assertEqual([b["pair"] for b in kept["breaks"]], [[3, 4]])
        self.assertEqual(kept["breaks"][0]["new_differences"], [fresh])
        self.assertEqual(kept["unread_writes"], [{"request": "helper-1.json", "marker_at": "system[0]"}])

    def test_coverage_report_gives_every_condition_a_status_and_lists_empty_axes(self):
        rows = [condition("a"), condition("b", "x.py:1"), condition("c", "x.py:2", reachable="no", axis="extension"),
                condition("d", "x.py:3")]
        tested = {"a": {"reached": True}, "b": {"reached": False}}
        reports = {"a": {"breaks": [{"pair": [1, 2]}], "lookback_misses": [], "unread_writes": []},
                   "b": {"breaks": [], "lookback_misses": [], "unread_writes": []}}
        report = coverage_report(rows, ["a", "b"], tested, reports)
        self.assertEqual([r["status"] for r in report["conditions"]],
                         ["signal", "not_reached", "unreachable", "untested"])
        self.assertIn("size", report["empty_axes"])
        self.assertNotIn("time", report["empty_axes"])


class RunTraceTests(FakeCLITestCase):
    def test_states_are_traced_entered_checked_and_attributed(self):
        repo = init_git_repo(self.tmp / "repo")
        out = self.tmp / "out"
        work = repo / WORK
        # What the driver and scenario sessions leave behind (the fake CLI cannot write files).
        files = {
            # The baseline already rewrites the first user message on replay.
            "baseline/req-1.json": body("request = system + clock()", "[Runtime] hi"),
            "baseline/req-2.json": body("request = system + clock()", "[Time 10:01] hi", "next"),
            "baseline/coverage.lcov": BASE_LCOV,
            # Same replay rewrite, plus a summary that changes the current message: only the latter is new.
            "idle/req-1.json": body("stable", "[Runtime] hi", "[Runtime] Summary v1"),
            "idle/req-2.json": body("stable", "[Time 10:02] hi", "[Runtime] Summary v2", "next"),
            "idle/coverage.lcov": HIT_LCOV,
            "plugin/req-1.json": body("s", "a"),
            "plugin/req-2.json": body("s", "a", "b"),
            "plugin/coverage.lcov": BASE_LCOV,
            # Reached, but its only difference is the baseline's replay rewrite.
            "clock/req-1.json": body("s", "[Runtime] hi"),
            "clock/req-2.json": body("s", "[Time 10:05] hi", "next"),
            "clock/coverage.lcov": "SF:/work/z.py\nDA:3,1\nend_of_record\n",
        }
        for name, value in files.items():
            (work / name).parent.mkdir(parents=True, exist_ok=True)
            (work / name).write_text(value if isinstance(value, str) else json.dumps(value))
        driver = {"wire_format": "anthropic-messages", "real_builder": "agent.py:build", "setup_command": "true",
                  "run_command": "python driver.py {scenario}", "scenario_api": "def run(bot): ...",
                  "clock_control": "bot.advance(seconds)", "inputs": ["hi", "next", "again"], "notes": ""}
        found = {"conditions": [condition("idle"), condition("plugin", "x.py:9", axis="extension", kind="setting"),
                                condition("clock", "z.py:3"),
                                condition("remote", "y.py:1", reachable="no", axis="process")], "notes": ""}
        scenario = {"scenario_id": "s", "how": "advanced the clock", "requests": 3, "notes": ""}
        self.set_script(mode="claude", results=[driver, found, scenario, scenario, scenario, make_result(make_finding())])
        with mock.patch("hopt.trace_detect.containers.start", return_value="hopt-x"), \
                mock.patch("hopt.trace_detect.containers.stop"):
            candidates = run_trace(repo, "x", out, RULEBOOK, BINARIES, "Python")
        folder = out / "trace"
        mapping = json.loads((folder / "map.json").read_text())
        self.assertEqual(mapping["sources"][0]["sources"], ["agent.py:2"])
        self.assertEqual(mapping["never_taken"][0]["at"], "agent.py:2")
        calls = self.calls()
        self.assertIn("agent.py:2", calls[1]["prompt"])  # the never-taken branch reaches the conditions session
        self.assertIn("claude-sonnet-5-5", calls[1]["argv"])
        self.assertIn("docker exec hopt-x", calls[2]["prompt"])
        coverage = {r["id"]: r["status"] for r in json.loads((folder / "coverage.json").read_text())["conditions"]}
        self.assertEqual(coverage, {"idle": "signal", "plugin": "not_reached", "clock": "no_signal",
                                    "remote": "unreachable"})
        self.assertNotIn('"plugin"', calls[-1]["prompt"].split("SIGNALS PER SCENARIO:")[1])
        self.assertEqual([c["mode"] for c in candidates], ["trace"])
        self.assertTrue((folder / "capture" / "idle" / "coverage.lcov").exists())
        self.assertFalse(work.exists())


if __name__ == "__main__":
    unittest.main()
