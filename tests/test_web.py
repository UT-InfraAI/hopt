"""hopt.web: the live page's read-only view of an investigation folder."""
import json
import os
import signal
import subprocess
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

from hopt import web

T0 = 1_800_000_000.0


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data))


def record(rid, kind, summary, assignment, at, **links):
    return {"id": rid, "type": kind, "round": 1, "assignment": assignment, "scope": {}, "body": {"summary": summary},
            "links": links, "origin": None, "created_at": T0 + at}


def opencode_events(*events):
    return "\n".join(json.dumps(e) for e in events) + "\n"


class Fixture(unittest.TestCase):
    """A one-round folder: a researcher, a selector, an interrupted executor, a running one, a check, a replication."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        inv = self.inv = Path(self.tmp.name) / "study" / "C" / "inv"  # shaped like a study, so parents stay inside the temp dir
        write(inv / "investigation.json", {"harness": "anomalyco__opencode", "agent": {"cli": "opencode", "model": "opencode-go/deepseek-v4.1-flash"},
                                           "explore": {"sessions": 3}})
        write(inv / "state.json", {"round": 1, "done": False, "why": ""})
        rows = [
            record("R1", "question", "Goal reminder moves every turn", "r01-explore-s1", 60),
            record("R2", "variant", "Insert the reminder before the last user turn", "r01-execute-A1", 600),
            record("R3", "observation", "VERIFY verified: Insert the reminder", "followup", 900, about=["R2"]),
            record("R4", "variant", "Verified: Insert the reminder", "followup", 900, parent=["R2"]),
            record("R5", "observation", "REPLICATION replicated: Insert the reminder", "replication", 1500, about=["R4"]),
            record("R6", "correction", "Supersedes nothing", "r01-explore-s1", 61),
        ]
        write(inv / "records.jsonl", "\n".join(json.dumps(r) for r in rows) + "\n")
        a = inv / "assignments"
        write(a / "r01-explore-s1/process.json", {"started_at": T0, "elapsed_seconds": 120, "returncode": 0, "stop_reason": "completed"})
        write(a / "r01-explore-s1/lens.json", {"focus": "knowledge"})
        write(a / "r01-explore-s1/result.json", {})
        write(a / "r01-explore-s1/usage.json", {"total_cost_usd": 0.2, "cost_status": "reported"})
        write(a / "r01-select-B/process.json", {"started_at": T0 + 130, "elapsed_seconds": 60, "returncode": 0, "stop_reason": "completed"})
        write(a / "r01-select-B/result.json", {"choices": ["R1"]})
        ex = a / "r01-execute-A1"
        write(ex / "assignment.json", {"question": "R1", "consumed": ["R1", "R99"]})
        write(ex / "attempts/001/process.json", {"started_at": T0 + 200, "elapsed_seconds": 100, "returncode": 130, "stop_reason": "budget"})
        write(ex / "attempts/001/events.jsonl", opencode_events({"type": "tool_use", "timestamp": (T0 + 210) * 1000, "part": {"tool": "read", "state": {"input": {"filePath": "src/a.ts"}, "output": "x"}}}))
        write(ex / "process.json", {"started_at": T0 + 320, "elapsed_seconds": 280, "returncode": 0, "stop_reason": "completed"})
        write(ex / "result.json", {"outcome": "observed"})
        write(ex / "usage.json", {"total_cost_usd": 11.3, "reserved_unknown_cost_usd": 11.0, "cost_status": "reserved_upper_bound"})
        write(ex / "prompt.txt", "Reproduce, then test a fix.")
        write(ex / "events.jsonl", opencode_events(
            {"type": "tool_use", "timestamp": (T0 + 330) * 1000, "part": {"tool": "shell", "state": {"input": {"command": "docker exec hopt-x sh -lc 'cd /work && bun test'"}, "output": "29 pass"}}},
            {"type": "step_finish", "timestamp": (T0 + 331) * 1000, "part": {"tokens": {"input": 1200, "output": 40, "cache": {"read": 50000}}, "cost": 0.0021}},
            {"type": "text", "timestamp": (T0 + 340) * 1000, "part": {"text": "Done."}},
            {"type": "text", "timestamp": (T0 + 350) * 1000, "part": {"text": '{"outcome": "observed"}'}}))
        write(a / "r01-execute-A2/process.json", {"started_at": T0 + 320})
        write(a / "r01-execute-A2/assignment.json", {"question": "R1"})
        write(inv / "verification/followup/2/report.json", {
            "index": 2, "status": "verified", "reason_kind": None, "reasons": [], "checks": {"requests": 13, "rerun": {"ok": True}},
            "measurement": {"saving_pct": 32.4, "cost_usd": 0.12,
                            "totals": {"bug": {"input": 48, "write": 29290, "read": 112718}, "fixed": {"input": 72, "write": 15750, "read": 126262}}},
            "review": {"verdict": "supported", "why": "intent-clean"}})
        rep = inv / "verification/replication/4"
        write(rep / "report.json", {"index": 4, "status": "verified", "measurement": {"cost_usd": 0.05}})
        write(rep / "execute/process.json", {"started_at": T0 + 1000, "elapsed_seconds": 400, "returncode": 0, "stop_reason": "completed"})
        write(rep / "execute/usage.json", {"total_cost_usd": 0.1, "cost_status": "reported"})
        self.snap = web.snapshot(inv, now=T0 + 3000)
        self.by = {s["id"]: s for s in self.snap["sessions"]}

    def tearDown(self):
        self.tmp.cleanup()


class WebSnapshotTests(Fixture):
    def test_maps_agent_sessions_with_minutes_from_the_first_start(self):
        explore = self.by["r01-explore-s1"]
        self.assertEqual((explore["start"], explore["end"], explore["final"], explore["who"]), (0, 2, "done", "knowledge lens"))
        self.assertEqual(self.by["r01-select-B"]["text"], "Dispatched R1")
        self.assertEqual(self.snap["run"]["target"], "opencode")
        self.assertEqual(self.snap["run"]["repoUrl"], "https://github.com/anomalyco/opencode")
        self.assertEqual(self.snap["now"], 50)
        self.assertIsNone(self.snap["run"]["maxRounds"])
        self.assertIsNone(self.snap["run"]["apiCapUsd"])

    def test_an_interrupted_executor_starts_at_its_first_attempt_and_hides_the_reservation(self):
        ex = self.by["r01-execute-A1"]
        self.assertAlmostEqual(ex["start"], 200 / 60, places=3)
        self.assertAlmostEqual(ex["usageUsd"], 0.3)
        self.assertTrue(ex["usageUnknown"])
        self.assertEqual(ex["question"]["title"], "Goal reminder moves every turn")
        self.assertEqual(ex["read"], ["R1"])

    def test_a_running_session_is_open_and_shows_its_latest_tool_call(self):
        write(self.inv / "assignments/r01-execute-A2/events.jsonl", opencode_events(
            {"type": "tool_use", "timestamp": (T0 + 330) * 1000, "part": {"tool": "shell", "state": {"input": {"command": "docker exec c sh -lc 'bun test'"}}}}))
        running = {s["id"]: s for s in web.snapshot(self.inv, now=T0 + 3000)["sessions"]}["r01-execute-A2"]
        self.assertTrue(running["open"])
        self.assertIsNone(running["end"])
        self.assertEqual(running["activity"], "shell: bun test")
        self.assertIsNone(self.by["r01-execute-A1"]["activity"])

    def test_host_check_carries_the_measured_saving_and_cost_mix(self):
        host = self.by["r01-verify-A1"]
        self.assertEqual(host["final"], "verified")
        self.assertEqual(host["question"]["savingPct"], -32.4)
        self.assertAlmostEqual(host["end"], 15)
        before, after = host["question"]["mix"]["before"], host["question"]["mix"]["after"]
        self.assertAlmostEqual(sum(before.values()), 100, places=1)
        self.assertAlmostEqual(sum(after.values()), 100 * 32385.7 / 47932.3, places=0)
        self.assertTrue(all(c["ok"] for c in host["question"]["checks"]))

    def test_replication_takes_its_outcome_from_the_record_and_follows_verified_copies(self):
        rep = self.by["r01-replicate-A1"]
        self.assertEqual(rep["final"], "replicated")
        self.assertEqual(rep["produced"], ["R5"])
        self.assertIn({"id": "r01-verify-A1->r01-replicate-A1", "source": "r01-verify-A1", "target": "r01-replicate-A1"}, self.snap["edges"])
        self.assertIn("r01-explore-s1->r01-select-B", [e["id"] for e in self.snap["edges"]])

    def test_an_executor_without_a_recorded_question_takes_the_selectors_choice(self):
        write(self.inv / "assignments/r01-execute-A1/assignment.json", {"consumed": []})
        ex = {s["id"]: s for s in web.snapshot(self.inv, now=T0 + 3000)["sessions"]}["r01-execute-A1"]
        self.assertEqual(ex["question"]["recordId"], "R1")

    def test_titles_drop_the_executor_instruction_prefix(self):
        self.assertEqual(web._title("Reproduce, then test a fix for: Goal reminder moves"), "Goal reminder moves")

    def test_limits_come_from_limits_json_or_the_study_ceiling_above(self):
        write(Path(self.tmp.name) / "config.json", {"ceiling": {"rounds": 8, "api_usd": 10.0}})
        self.assertEqual(web.snapshot(self.inv, now=T0)["run"]["maxRounds"], 8)
        write(self.inv / "limits.json", {"rounds": 3, "api_usd": 2.5})
        run = web.snapshot(self.inv, now=T0)["run"]
        self.assertEqual((run["maxRounds"], run["apiCapUsd"]), (3, 2.5))

    def test_paid_measurement_comes_from_the_ledger_and_agent_usage_counts_reviewers(self):
        write(self.inv / "api-ledger.jsonl", "\n".join(json.dumps(r) for r in [
            {"time": T0 + 100, "status": 200, "cost_usd": 0.5}, {"time": T0 + 120, "type": "reservation", "reservation_usd": 9},
            {"time": T0 + 800, "status": 200, "cost_usd": 1.25}]) + "\n")
        write(self.inv / "verification/followup/2/review/process.json", {"started_at": T0 + 850, "elapsed_seconds": 30})
        write(self.inv / "verification/followup/2/review/usage.json", {"total_cost_usd": 0.4, "cost_status": "reported"})
        snap = web.snapshot(self.inv, now=T0 + 3000)
        self.assertEqual(snap["spend"]["api"][-1][1], 1.75)
        self.assertAlmostEqual(next(s for s in snap["sessions"] if s["id"] == "r01-verify-A1")["usageUsd"], 0.4)
        self.assertTrue(snap["spend"]["agentUnknown"])

    def test_a_check_that_could_not_run_is_not_a_rejection(self):
        write(self.inv / "verification/followup/2/report.json", {"index": 2, "status": "rejected", "reason_kind": "replay",
                                                                "reasons": ["claude-haiku-4-5 rejects adaptive thinking"], "checks": {}})
        host = {s["id"]: s for s in web.snapshot(self.inv, now=T0 + 3000)["sessions"]}["r01-verify-A1"]
        self.assertEqual(host["final"], "unchecked")

    def test_a_replication_that_never_measured_is_not_left_waiting(self):
        write(self.inv / "records.jsonl", (self.inv / "records.jsonl").read_text().replace("REPLICATION replicated", "REPLICATION pending"))
        write(self.inv / "verification/replication/4/report.json", {"index": 4, "status": "prepared", "budget_deferred": "cap"})
        rep = {s["id"]: s for s in web.snapshot(self.inv, now=T0 + 3000)["sessions"]}["r01-replicate-A1"]
        self.assertEqual(rep["final"], "unmeasured")

    def test_a_replication_under_way_shows_before_its_report(self):
        write(self.inv / "records.jsonl", (self.inv / "records.jsonl").read_text().replace("REPLICATION replicated", "REPLICATION pending"))
        (self.inv / "verification/replication/4/report.json").unlink()
        write(self.inv / "verification/replication/4/execute/process.json", {"started_at": T0 + 1000})
        rep = {s["id"]: s for s in web.snapshot(self.inv, now=T0 + 3000)["sessions"]}["r01-replicate-A1"]
        self.assertTrue(rep["open"])
        self.assertEqual(rep["attempts"][0]["folder"], "verification/replication/4/execute")

    def test_a_loop_busy_only_in_verification_is_not_idle(self):
        old = time.time() - 2 * web.IDLE
        for path in self.inv.rglob("*"):
            if path.is_file():
                os.utime(path, (old, old))
        self.assertTrue(web.snapshot(self.inv, now=T0 + 3000)["stopped"])
        write(self.inv / "verification/replication/4/execute/events.jsonl", "{}\n")
        snap = web.snapshot(self.inv, now=T0 + 3000)
        self.assertFalse(snap["stopped"])
        self.assertFalse(snap["done"])

    def test_the_production_session_after_the_loop_is_a_card(self):
        prod = self.inv.parent / "production"
        write(prod / "turn01/process.json", {"started_at": T0 + 2000})
        write(prod / "turn01/events.jsonl", "{}\n")
        snap = web.snapshot(self.inv, now=T0 + 3000)
        card = {s["id"]: s for s in snap["sessions"]}["production"]
        self.assertEqual((card["round"], card["role"], card["label"], card["open"]), (1, "synthesize", "Submit", True))
        self.assertEqual(card["text"], "Writing the final submission")
        self.assertFalse(snap["done"])
        write(prod / "turn01/process.json", {"started_at": T0 + 2000, "elapsed_seconds": 300, "returncode": 0})
        write(prod / "submission.json", {"items": [{"title": "a"}, {"title": "b"}]})
        card = {s["id"]: s for s in web.snapshot(self.inv, now=T0 + 3000)["sessions"]}["production"]
        self.assertEqual((card["text"], card["final"], card["open"]), ("Submitted 2 items", "done", False))

    def test_a_closed_study_stage_ends_the_run_whatever_state_json_says(self):
        write(self.inv.parent / "stage.json", {"status": "closed", "stop": "BudgetDeferred: stage meter refused 1 request(s)"})
        snap = web.snapshot(self.inv, now=T0 + 3000)
        self.assertTrue(snap["done"])
        self.assertIn("BudgetDeferred", snap["run"]["why"])
        # with a finished production session after the loop, too
        write(self.inv.parent / "production/turn01/process.json", {"started_at": T0 + 2000, "elapsed_seconds": 300, "returncode": 0})
        write(self.inv.parent / "production/submission.json", {"items": []})
        self.assertTrue(web.snapshot(self.inv, now=T0 + 3000)["done"])

    def test_an_executor_with_a_variant_is_being_checked_before_any_report(self):
        (self.inv / "verification/followup/2/report.json").unlink()
        host = {s["id"]: s for s in web.snapshot(self.inv, now=T0 + 3000)["sessions"]}["r01-verify-A1"]
        self.assertTrue(host["open"])
        self.assertEqual(host["start"], 10)

    def test_every_stop_reason_lands_on_its_check_and_could_not_run_is_not_a_rejection(self):
        cases = [({"status": "rejected", "reason_kind": "conditions"}, "rejected", 3),
                 ({"status": "rejected", "reason_kind": "workload"}, "rejected", 3),
                 ({"status": "prepared", "reasons": ["not measured: no key"]}, "unchecked", 4),
                 ({"status": "prepared", "budget_deferred": "cap"}, "unchecked", 4),
                 ({"status": "measured"}, "unchecked", 6),
                 ({"status": "observed", "reason_kind": "unfixed"}, "unchecked", 1)]
        for report, final, step in cases:
            with self.subTest(report=report):
                self.assertEqual(web._host_final(report), final)
                self.assertEqual([c["ok"] for c in web._checks(report)].index(False), step)

    def test_reasons_read_as_words(self):
        self.assertEqual(web._plain("arms not comparable: {'bug': 0, 'fixed': 0}"), "arms not comparable: bug 0, fixed 0")

    def test_a_stopped_executor_says_why(self):
        write(self.inv / "assignments/r01-execute-A2/process.json", {"started_at": T0 + 320, "elapsed_seconds": 2700, "returncode": 130, "stop_reason": "timeout"})
        ex = {s["id"]: s for s in web.snapshot(self.inv, now=T0 + 3000)["sessions"]}["r01-execute-A2"]
        self.assertEqual((ex["final"], ex["question"]["why"]), ("failed", "Timed out after 45m."))

    def test_host_attempts_wait_for_the_check_before_them(self):
        snap = web.snapshot(self.inv, now=T0 + 3000)
        host = {s["id"]: s for s in snap["sessions"]}["r01-verify-A1"]
        self.assertEqual(host["attempts"][0]["start"], host["start"])
        self.assertGreaterEqual(host["start"], 10)  # not before its executor finished

    def test_the_blind_re_test_reports_its_own_result_and_attempts(self):
        write(self.inv / "verification/replication/4/report.json", {"index": 4, "status": "verified",
              "measurement": {"saving_pct": 5.2, "cost_usd": 0.05, "by_condition": {"warm": {"saving_pct": 0.1}, "wide": {"saving_pct": 32.1}}},
              "review": {"conditions": "Holds for wide appends"}})
        by = {s["id"]: s for s in web.snapshot(self.inv, now=T0 + 3000)["sessions"]}
        retest = by["r01-verify-A1"]["question"]["retest"]
        self.assertEqual((retest["savingPct"], retest["holds"]), (-5.2, "Holds for wide appends"))
        self.assertIn({"name": "wide", "savingPct": -32.1}, retest["conditions"])
        self.assertEqual(len(by["r01-replicate-A1"]["attempts"]), 1)

    def test_an_older_folder_without_a_ledger_shows_its_recorded_api_total(self):
        write(self.inv / "state.json", {"round": 1, "done": True, "spent_usd": 0.981})
        self.assertEqual(web.snapshot(self.inv, now=T0 + 3000)["spend"]["api"][-1][1], 0.981)

    def test_unknown_record_types_show_as_observations(self):
        self.assertEqual(next(r for r in self.snap["records"] if r["id"] == "R6")["type"], "observation")

    def test_a_rejection_marks_the_failing_check(self):
        write(self.inv / "verification/followup/2/report.json", {"index": 2, "status": "rejected", "reason_kind": "rerun",
                                                                "reasons": ["32 bodies differ"], "checks": {}})
        host = {s["id"]: s for s in web.snapshot(self.inv, now=T0 + 3000)["sessions"]}["r01-verify-A1"]
        self.assertEqual(host["final"], "rejected")
        self.assertEqual(host["question"]["why"], "32 bodies differ")
        self.assertEqual([c["ok"] for c in host["question"]["checks"]][:5], [True, True, False, None, None])  # decide's order


class WebRoundThreeTests(Fixture):
    def test_a_rejected_report_passes_only_the_steps_before_its_stop(self):
        checks = web._checks({"status": "rejected", "reason_kind": "saving", "reasons": ["saving 0.2% is below 1%"],
                              "checks": {"reproduced": "yes", "patch": {"ok": True}, "isolation": {"comparable": True}, "requests": 20},
                              "measurement": {"saving_pct": 0.2}})
        self.assertEqual([c["ok"] for c in checks], [True, True, None, True, True, False, None])  # no rerun ran

    def test_a_verified_report_without_a_rerun_does_not_show_the_rerun_as_passed(self):
        checks = web._checks({"status": "verified", "checks": {"reproduced": "yes", "patch": {"ok": True}}})
        self.assertEqual([c["ok"] for c in checks], [True, True, None, True, True, True, True])
        self.assertEqual(web._sentence("saving -0.0% is below 1%"), "The change saved nothing measurable (0%, under 1%).")

    def test_an_open_session_is_left_out_of_the_finished_agent_series(self):
        write(self.inv / "assignments/r01-execute-A2/process.json", {"started_at": T0 + 400, "pid": 1, "pgid": 1})
        write(self.inv / "assignments/r01-execute-A2/usage.json", {"total_cost_usd": 5.0, "cost_status": "reported"})
        snap = web.snapshot(self.inv, now=T0 + 3000)
        self.assertNotIn(5.0, [round(b - a, 6) for (_, a), (_, b) in zip([[0, 0]] + snap["spend"]["agent"], snap["spend"]["agent"])])

    def test_a_retest_from_a_rejected_attempt_is_not_shown_as_its_saving(self):
        rep = self.inv / "verification/replication/4"
        write(rep / "report.json", {"index": 4, "status": "rejected", "reason_kind": "saving", "reasons": ["saving 0.1% is below 1%"],
                                    "measurement": {"saving_pct": 0.1}})
        snap = web.snapshot(self.inv, now=T0 + 3000)
        retests = [s["question"]["retest"] for s in snap["sessions"] if (s.get("question") or {}).get("retest")]
        self.assertEqual({(r["accepted"], r["holds"]) for r in retests}, {(False, "The change saved nothing measurable (0.1%, under 1%).")})

    def test_reasons_read_as_sentences_but_ids_stay_as_written(self):
        self.assertEqual(web._sentence("saving 0.2% is below 1%"), "The change saved nothing measurable (0.2%, under 1%).")
        self.assertEqual(web._sentence("workload too short: 6 < 12"), "Too few requests to measure (6, at least 12 needed).")
        self.assertEqual(web._sentence("bug-1: 9 vs 8 blocks"), "bug-1: 9 vs 8 blocks")

    def test_a_half_written_records_line_does_not_blank_the_page(self):
        with (self.inv / "records.jsonl").open("a") as out:
            out.write('{"id": "R7", "type": "obs')
        self.assertTrue(web.snapshot(self.inv, now=T0 + 3000)["records"])

    def test_paid_calls_after_the_last_session_end_the_timeline_with_it_and_are_reported_apart(self):
        write(self.inv / "state.json", {"round": 1, "done": True, "why": "max rounds"})
        last = max(s["end"] for s in web.snapshot(self.inv, now=T0 + 3000)["sessions"] if s["end"] is not None)
        rows = [{"time": T0 + 60, "status": "ok", "cost_usd": 1.0}, {"time": T0 + last * 60 + 7200, "status": "ok", "cost_usd": 0.33}]
        write(self.inv / "api-ledger.jsonl", "\n".join(json.dumps(r) for r in rows) + "\n")
        spend = web.snapshot(self.inv, now=T0 + 99999)["spend"]
        self.assertEqual(spend["api"][-1], [last, 1.33])
        self.assertEqual(spend["apiLate"], {"usd": 0.33, "minutes": 120.0})

    def test_a_stopped_run_says_so_explicitly(self):
        self.assertFalse(web.snapshot(self.inv, now=T0 + 3000)["stopped"])
        write(self.inv / "state.json", {"round": 1, "done": True, "why": "stopped by the user"})
        web._status(self.inv.parents[2], "Stopped by the user", failed=True)
        self.assertTrue(web.snapshot(self.inv, now=T0 + 3000)["stopped"])


class WebTranscriptTests(Fixture):
    def test_executor_transcript_unwraps_docker_and_marks_the_resume(self):
        entries = web.transcript(self.inv, "r01-execute-A1", now=T0 + 3000)
        kinds = [e["kind"] for e in entries]
        self.assertEqual(kinds, ["task", "read", "task", "shell", "text", "final"])
        self.assertIn("stopped (budget)", entries[2]["head"])
        shell = entries[3]
        self.assertEqual(shell["arg"], "bun test")  # the docker wrapper and the cd into the checkout are dropped
        self.assertEqual(shell["usage"], {"input": "1.2k", "output": 40, "cacheRead": "50.0k", "costUsd": "0.0021"})
        self.assertAlmostEqual(shell["at"], 330 / 60, places=3)

    def test_host_transcript_explains_each_step_and_shows_the_replay_per_request(self):
        report = json.loads((self.inv / "verification/followup/2/report.json").read_text())
        report["measurement"].update(weighted={"bug": 100, "fixed": 60}, basis={"requests": 2}, breakeven_request=2,
                                     rows={"bug": [{"input": 3, "write": 60, "read": 0}, {"input": 3, "write": 20, "read": 60}],
                                           "fixed": [{"input": 3, "write": 60, "read": 0}, {"input": 3, "write": 0, "read": 80}]})
        write(self.inv / "verification/followup/2/report.json", report)
        entries = web.transcript(self.inv, "r01-verify-A1", now=T0 + 3000)
        args = [e["arg"] for e in entries]
        self.assertEqual(args[1], "package R2")
        self.assertTrue(all(e["text"] for e in entries if e["kind"] == "host" and e["arg"] != "review verdict"))
        replay = next(e for e in entries if e["arg"].startswith("paid replay"))
        self.assertIn("2 request pairs", replay["arg"])
        self.assertIn("  1 ", replay["output"])
        self.assertIn("weighted = uncached input", replay["output"])
        self.assertIn("review verdict", args)
        self.assertEqual(entries[-1]["head"], "Decision for R2: verified")
        self.assertEqual([e["at"] for e in entries], sorted(e["at"] for e in entries))

    def test_a_check_that_failed_shows_its_reason_and_no_replay(self):
        write(self.inv / "verification/followup/2/report.json", {"index": 2, "status": "rejected", "reason_kind": "rerun",
                                                                "reasons": ["bug-1: 9 vs 8 blocks"], "checks": {"patch": {"ok": True}}})
        entries = web.transcript(self.inv, "r01-verify-A1", now=T0 + 3000)
        failed = next(e for e in entries if e["arg"].endswith("— failed"))
        self.assertEqual((failed["arg"], failed["output"]), ("Swapped-label rerun matches — failed", "bug-1: 9 vs 8 blocks"))
        self.assertFalse(any(e["arg"].startswith("paid replay") for e in entries))

    def test_the_rerun_check_shows_what_each_rebuild_printed(self):
        write(self.inv / "verification/followup/2/report.json", {"index": 2, "status": "rejected", "reason_kind": "rerun", "reasons": ["mismatch"],
              "checks": {"rerun": {"ok": False, "log": [{"arm": "bug", "label": "fixed", "command": "sh run.sh fixed /work/x", "returncode": 1, "output": "error TS2304"}]}}})
        failed = next(e for e in web.transcript(self.inv, "r01-verify-A1", now=T0 + 3000) if e["arg"].endswith("— failed"))
        self.assertIn('bug arm built as "fixed", exit 1', failed["output"])
        self.assertIn("error TS2304", failed["output"])

    def test_claude_stream_json_without_timestamps_is_spread_over_the_session(self):
        ex = self.inv / "assignments/r01-explore-s1"
        write(ex / "events.jsonl", opencode_events(
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}],
                                              "usage": {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 2000}}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": "a.ts"}]}]}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "Found it."}]}}))
        entries = web.transcript(self.inv, "r01-explore-s1", now=T0 + 3000)
        shell, text = entries[1], entries[2]
        self.assertEqual((shell["kind"], shell["arg"], shell["output"]), ("shell", "ls", "a.ts"))
        self.assertEqual(text["text"], "Found it.")
        self.assertTrue(0 < shell["at"] < text["at"] < 2)
        self.assertIsNone(shell["usage"]["costUsd"])  # Claude streams no per-step cost

    def test_the_first_loop_designs_stages_map_to_researchers_and_review(self):
        a = self.inv / "assignments"
        write(a / "r01-investigate-B/process.json", {"started_at": T0 + 5, "elapsed_seconds": 60, "returncode": 0, "stop_reason": "completed"})
        write(a / "r01-investigate-B/result.json", {})
        write(a / "r01-review-A/process.json", {"started_at": T0 + 2000, "elapsed_seconds": 60, "returncode": 0, "stop_reason": "completed"})
        write(a / "r01-review-A/result.json", {})
        snap = web.snapshot(self.inv, now=T0 + 3000)
        by = {s["id"]: s for s in snap["sessions"]}
        self.assertEqual((by["r01-investigate-B"]["role"], by["r01-investigate-B"]["row"]), ("explore", 1))
        self.assertEqual(by["r01-review-A"]["role"], "review")
        self.assertIn("r01-replicate-A1->r01-review-A", [e["id"] for e in snap["edges"]])

    def test_transcripts_send_only_new_entries_and_mark_guessed_times(self):
        everything = web.transcript(self.inv, "r01-execute-A1", now=T0 + 3000)
        self.assertEqual(web.transcript(self.inv, "r01-execute-A1", now=T0 + 3000, since=3), everything[3:])
        ex = self.inv / "assignments/r01-explore-s1"
        write(ex / "events.jsonl", opencode_events({"type": "assistant", "message": {"content": [{"type": "text", "text": "hi"}]}}))
        self.assertTrue(web.transcript(self.inv, "r01-explore-s1", now=T0 + 3000)[1]["approx"])

    def test_home_and_run_paths_are_hidden_anywhere_in_a_text(self):
        text = f"cd {Path.home()}/x && cat /Users/a/work/run/study/C/inv/assignments/r01/patch.diff /srv/target/acme__repo/src/a.ts"
        self.assertEqual(web._scrub(text), "cd ~/x && cat assignments/r01/patch.diff src/a.ts")

    def test_paths_inside_a_checkout_are_shown_from_its_root(self):
        self.assertEqual(web._short("/Users/x/work/run/target/anomalyco__opencode/packages/a.ts"), "packages/a.ts")
        self.assertEqual(web._short("/Users/x/work/run/study/C/inv/assignments/r01/patch.diff"), "assignments/r01/patch.diff")
        self.assertEqual(web._short("packages/a.ts"), "packages/a.ts")

    def test_unknown_session_is_none(self):
        self.assertIsNone(web.transcript(self.inv, "r09-execute-Z9", now=T0))


if __name__ == "__main__":
    unittest.main()


class WebStartTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_parses_github_links_and_owner_repo(self):
        self.assertEqual(web.parse_repo("https://github.com/anomalyco/opencode/"), ("anomalyco", "opencode"))
        self.assertEqual(web.parse_repo("github.com/earendil-works/pi.git"), ("earendil-works", "pi"))
        self.assertEqual(web.parse_repo("qwenlm/qwen-code"), ("qwenlm", "qwen-code"))
        with self.assertRaises(ValueError):
            web.parse_repo("https://gitlab.com/a/b")

    def test_detects_the_language_from_the_harness_list_then_marker_files(self):
        self.assertEqual(web.detect_language(self.dir, "openclaw__openclaw"), "TypeScript")
        write(self.dir / "go.mod", "module x\n")
        self.assertEqual(web.detect_language(self.dir, "someone__else"), "Go")

    def test_a_starting_run_shows_its_setup_phase_and_config_before_the_loop_exists(self):
        root = self.dir / "run"
        write(root / "config.json", {"harness": "anomalyco__opencode", "commit": "d432a06b9c07", "ceiling": {"rounds": 8, "api_usd": 10.0},
                                     "agent": {"cli": "claude", "model": "claude-opus-5-5"}})
        web._status(root, "Installing opencode's dependencies")
        run = web.snapshot(root / "study" / "C" / "inv", now=T0)["run"]
        self.assertEqual((run["target"], run["commit"], run["maxRounds"]), ("opencode", "d432a06", 8))
        self.assertEqual(run["phase"]["text"], "Installing opencode's dependencies")

    def test_start_asks_nothing_with_yes_writes_the_launch_and_spawns_the_worker(self):
        key = self.dir / "key"
        key.write_text("sk-test")
        key.chmod(0o600)
        with unittest.mock.patch.object(web.subprocess, "Popen") as popen, unittest.mock.patch.object(web, "serve") as serve, \
                unittest.mock.patch.object(web, "bind"), unittest.mock.patch.object(web, "_remote_head", return_value="a" * 40):
            popen.return_value.pid = 4242
            root = web.start("anomalyco/opencode", rounds=3, api_usd=2.0, key_file=key, yes=True, open_browser=False, runs=self.dir)
        launch = json.loads((root / "launch.json").read_text())
        self.assertEqual(launch["commit"], "a" * 40)
        self.assertEqual((launch["owner"], launch["repo"], launch["ceiling"]["rounds"], launch["ceiling"]["api_usd"]), ("anomalyco", "opencode", 3, 2.0))
        self.assertEqual(popen.call_args.args[0][-2:], ["work", str(root)])
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        self.assertEqual(json.loads((root / "launch.json").read_text())["pid"], 4242)
        self.assertEqual(serve.call_args.args[0], root / "study" / "C" / "inv")

    def test_bad_keys_stop_before_lookup_or_launch(self):
        key = self.dir / "key"
        with unittest.mock.patch.object(web, "_remote_head") as lookup:
            for path, value, mode in ((self.dir, None, 0), (key, " ", 0o600), (key, "never-echo", 0o644)):
                if value is not None:
                    path.write_text(value)
                    path.chmod(mode)
                with self.subTest(value=value), self.assertRaises(SystemExit) as error:
                    web.start("a/b", key_file=path, yes=True, runs=self.dir)
                self.assertNotIn("never-echo", str(error.exception))
            lookup.assert_not_called()

    def test_prepare_checks_out_the_confirmed_commit_even_if_head_moved(self):
        from tests.helpers import init_git_repo
        source = init_git_repo(self.dir / "source")
        git = lambda *a: subprocess.check_output(["git", "-C", str(source), *a], text=True).strip()
        commit = git("rev-parse", "HEAD")
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "--allow-empty", "-qm", "next")
        env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"url.{source}.insteadOf",
               "GIT_CONFIG_VALUE_0": "https://github.com/demo/fixture.git"}
        launch = {"owner": "demo", "repo": "fixture", "language": "Python", "ceiling": {}, "commit": commit}
        with unittest.mock.patch.dict(os.environ, env), unittest.mock.patch("hopt.deps.install", return_value={}) as install:
            self.assertEqual(web.prepare(self.dir / "run", launch)["commit"], commit)
            with self.assertRaisesRegex(RuntimeError, "expected"):
                web.prepare(self.dir / "run", dict(launch, commit=git("rev-parse", "HEAD")))
            install.assert_called_once()

    def test_the_agent_can_be_chosen_on_the_command_line_and_reaches_the_launch(self):
        self.assertEqual(web.parse_agent("opencode:opencode-go/deepseek-v4.1-flash"), {"cli": "opencode", "model": "opencode-go/deepseek-v4.1-flash"})
        self.assertEqual(web.parse_agent("claude:claude-opus-5-5")["effort"], "high")
        with self.assertRaises(SystemExit):
            web.parse_agent("deepseek")
        with unittest.mock.patch.object(web, "start") as start:
            web.main(["start", "HKUDS/nanobot", "--agent", "opencode:opencode-go/deepseek-v4.1-flash", "--yes"])
        self.assertEqual(start.call_args.kwargs["agent"], {"cli": "opencode", "model": "opencode-go/deepseek-v4.1-flash"})

    def test_a_repository_that_cannot_be_reached_stops_start_before_asking(self):
        key = self.dir / "key"
        key.write_text("offline")
        key.chmod(0o600)
        with unittest.mock.patch.object(web, "_remote_head", side_effect=ValueError("Repository not found.")), \
                unittest.mock.patch("builtins.input") as ask, self.assertRaises(SystemExit) as stopped:
            web.start("anomalyco/no-such-repo", key_file=key, runs=self.dir, open_browser=False)
        ask.assert_not_called()
        self.assertIn("Repository not found.", str(stopped.exception))

    def test_a_busy_port_stops_start_before_the_paid_worker_spawns(self):
        key = self.dir / "key"
        key.write_text("sk-test")
        key.chmod(0o600)
        with unittest.mock.patch.object(web.subprocess, "Popen") as popen, unittest.mock.patch.object(web, "_remote_head", return_value="a" * 40), \
                unittest.mock.patch.object(web, "bind", side_effect=SystemExit("ports busy")):
            with self.assertRaises(SystemExit):
                web.start("anomalyco/opencode", key_file=key, yes=True, open_browser=False, runs=self.dir)
        popen.assert_not_called()

    def test_bind_moves_to_the_next_free_port(self):
        first = web.bind(self.dir, 0)
        taken = first.server_address[1]
        second = web.bind(self.dir, taken)
        try:
            self.assertNotEqual(second.server_address[1], taken)
        finally:
            first.server_close()
            second.server_close()

    def test_links_follow_one_rule(self):
        for suffix in ("tree/dev/packages", "pull/12"):
            with self.assertRaisesRegex(ValueError, "--commit"):
                web.parse_repo("https://github.com/anomalyco/opencode/" + suffix)
        self.assertEqual(web.parse_repo("OpenClaw"), ("openclaw", "openclaw"))
        with self.assertRaises(ValueError):
            web.parse_repo("-x/y")
        with self.assertRaises(SystemExit):
            web.start("not a repo", key_file=self.dir / "k", yes=True, runs=self.dir)

    def test_start_refuses_without_a_key_file(self):
        with self.assertRaises(SystemExit):
            web.start("anomalyco/opencode", key_file=self.dir / "missing", yes=True, runs=self.dir)

    def test_serves_the_built_page_and_never_files_outside_it(self):
        import threading
        import urllib.request
        dist = self.dir / "dist"
        write(dist / "index.html", "<!doctype html><title>hopt</title>")
        write(dist / "assets" / "app.js", "console.log(1)")
        handler = type("H", (web._Handler,), {"inv": self.dir, "dist": dist})
        server = web.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            get = lambda path: urllib.request.urlopen(base + path)
            self.assertIn(b"<title>hopt</title>", get("/").read())
            js = get("/assets/app.js")
            self.assertIn("javascript", js.headers["Content-Type"])
            self.assertIn(b"<title>hopt</title>", get("/../../etc/passwd").read())
            self.assertIn(b'"sessions"', get("/api/snapshot").read())
        finally:
            server.shutdown()

    def test_the_dashboard_lists_every_run_and_serves_each_one_without_leaving_its_folders(self):
        import threading
        import urllib.error
        import urllib.request
        dist = self.dir / "dist"
        write(dist / "index.html", "<!doctype html><title>hopt</title>")
        base = self.dir / "live"
        write(base / "a__old-20261101-000000" / "launch.json", {"owner": "a", "repo": "old", "started_at": T0})
        write(base / "a__new-20261102-000000" / "launch.json", {"owner": "a", "repo": "new", "started_at": T0 + 99})
        (base / "not-a-run").mkdir()
        write(self.dir / "secret" / "launch.json", {"owner": "x", "repo": "y"})
        self.assertEqual([r["id"] for r in web.discover([base], registered=[])], ["a__new-20261102-000000", "a__old-20261101-000000"])
        handler = type("H", (web._RunsHandler,), {"bases": (base,), "dist": dist})
        server = web.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            listed = json.loads(urllib.request.urlopen(url + "/api/runs").read())
            self.assertEqual([(r["id"], r["snapshot"]["run"]["target"]) for r in listed],
                             [("a__new-20261102-000000", "new"), ("a__old-20261101-000000", "old")])
            one = json.loads(urllib.request.urlopen(url + "/api/runs/a__old-20261101-000000/snapshot").read())
            self.assertEqual(one["run"]["target"], "old")
            for bad in ("/api/runs/..%2Fsecret/snapshot", "/api/runs/secret/snapshot", "/api/runs/not-a-run/snapshot"):
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(url + bad)
                self.assertEqual(caught.exception.code, 404)
            self.assertIn(b"<title>hopt</title>", urllib.request.urlopen(url + "/runs/a__old-20261101-000000").read())
            self.assertTrue(urllib.request.urlopen(url + "/").geturl().endswith("/runs"))
        finally:
            server.shutdown()

    def test_the_dashboard_lists_every_arm_of_a_study_and_every_registered_loop(self):
        from hopt import registry
        studies = self.dir / "studies"
        write(studies / "opencode-abc" / "study" / "C" / "inv" / "investigation.json", {})
        write(studies / "opencode-abc" / "study" / "B" / "inv" / "records.jsonl", "")
        (studies / "opencode-abc" / "study" / "A").mkdir(parents=True)  # not a loop: nothing to show
        (studies / "opencode-abc" / "study" / "C" / "inv-rerun").mkdir()
        elsewhere = self.dir / "scratch" / "my-loop" / "inv"
        write(elsewhere / "investigation.json", {})
        with unittest.mock.patch.dict("os.environ", {"HOPT_LOOPS_REGISTRY": str(self.dir / "registry")}):
            registry.register(elsewhere)
            registry.register(studies / "opencode-abc" / "study" / "B" / "inv")  # also found by the scan: listed once
            registry.register(self.dir / "gone" / "inv")
            found = {f["id"]: f for f in web.discover([studies])}
        ids = sorted(found)
        self.assertEqual(len(ids), 3)
        self.assertIn("opencode-abc", ids)
        self.assertEqual(found["opencode-abc.B"]["arm"], "B")
        other = next(i for i in ids if i.startswith("my-loop-"))
        self.assertEqual(found[other]["inv"].resolve(), elsewhere.resolve())
        self.assertEqual(web.find_run([studies], "opencode-abc.B", registered=[])["inv"], studies / "opencode-abc" / "study" / "B" / "inv")
        self.assertIsNone(web.find_run([studies], "../etc", registered=[]))

    def test_registration_keeps_the_first_time_and_never_raises(self):
        from hopt import registry
        with unittest.mock.patch.dict("os.environ", {"HOPT_LOOPS_REGISTRY": str(self.dir / "registry")}):
            inv = self.dir / "inv"
            inv.mkdir()
            first = json.loads(registry.register(inv).read_text())["at"]
            self.assertEqual(json.loads(registry.register(inv).read_text())["at"], first)
            self.assertEqual([p for p, _ in registry.loops()], [inv.resolve()])
        write(self.dir / "file", "")
        with unittest.mock.patch.dict("os.environ", {"HOPT_LOOPS_REGISTRY": str(self.dir / "file" / "sub")}):
            self.assertIsNone(registry.register(inv))
            self.assertEqual(registry.loops(), [])

    def _stage(self, name, session, *, running=False, result=None, stage=None, pid=None):
        """A study stage folder as hopt.study writes it: policy, meter, and one agent session (agents.ask)."""
        root = self.dir / "studies" / "opencode-abc"
        write(root / "config.json", {"harness": "anomalyco__opencode", "commit": "0811b42484cc", "agent": {"cli": "claude", "model": "claude-opus-5-5"},
                                     "ceiling": {"api_usd": 10, "sub_usd": 300, "seconds": 86400}})
        folder = root / "study" / name
        write(folder / "policy.json", {"started_at": T0 - 60, "deadline": T0 - 60 + 86400, "proxy_admission_usd": 300, "sessions": []})
        write(folder / "meter.jsonl", opencode_events({"time": T0 + 120, "type": "reservation", "request_id": "q1"},
                                                     {"time": T0 + 130, "request_id": "q1", "status": 200, "cost_usd": 0.25},
                                                     {"time": T0 + 900, "request_id": "q2", "status": 200, "cost_usd": 0.5}))
        sdir = folder / session
        write(sdir / "prompt.txt", "Find cache defects.")
        write(sdir / "session.json", {"cli": "claude", "started_at": T0})
        write(sdir / "process.json", {"started_at": T0, "pid": pid or 1} if running else {"started_at": T0, "elapsed_seconds": 1800, "returncode": 0})
        write(sdir / "events.jsonl", opencode_events(
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Grep", "input": {"pattern": "cache_control"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": "src/a.ts"}]}]}}))
        write(sdir / "usage.json", {"reported_cost_usd": 4.5, "cost_status": "reported"})
        if result is not None:
            write(sdir / "result.json", result)
        if stage is not None:
            write(folder / "stage.json", stage)
        return root, folder

    def test_a_running_discovery_is_one_researcher_session_with_its_meter_and_caps(self):
        proc = self._spawn()
        _, folder = self._stage("discovery", "session", running=True, pid=proc.pid)
        snap = web.stage_snapshot(folder, now=T0 + 1200)
        self.assertEqual(snap["stage"], {"name": "discovery", "label": "Discovery", "findings": None, "capBound": False})
        (s,) = snap["sessions"]
        self.assertEqual((s["role"], s["open"], s["end"], s["who"]), ("explore", True, None, "Plain Claude Code, claude-opus-5-5"))
        self.assertEqual(s["activity"], "Grep: cache_control")
        self.assertEqual((snap["done"], snap["stopped"], snap["run"]["target"], snap["run"]["maxHours"], snap["run"]["apiCapUsd"]),
                         (False, False, "opencode", 24.0, 10.0))
        self.assertEqual(snap["spend"]["api"], [[2.1667, 0.25], [15.0, 0.75]])
        self.assertEqual(snap["now"], 20.0)

    def test_a_closed_arm_a_counts_its_submissions_and_a_stop_reads_as_stopped(self):
        _, folder = self._stage("A", "production/turn01", result={"items": [{}, {}, {}], "notes": ""},
                                stage={"status": "closed", "spent": {"sub": 7.25, "api": 0.75}, "caps": {"sub": 290, "api": 9.5},
                                       "finished_at": T0 + 1800, "cap_bound": False, "stop": ""})
        snap = web.stage_snapshot(folder, now=T0 + 5000)
        (s,) = snap["sessions"]
        self.assertEqual((s["role"], s["final"], s["end"], s["text"], s["usageUsd"]), ("execute", "done", 30.0, "Submitted 3 findings", 7.25))
        self.assertEqual((snap["done"], snap["stopped"], snap["run"]["apiCapUsd"], snap["stage"]["findings"]), (True, False, 9.5, 3))
        write(folder / "stage.json", {"status": "closed", "spent": {}, "caps": {}, "finished_at": T0 + 1800, "cap_bound": True,
                                      "stop": "ProductionStop: active production deadline reached"})
        snap = web.stage_snapshot(folder, now=T0 + 5000)
        self.assertEqual((snap["stopped"], snap["sessions"][0]["final"], snap["run"]["why"], snap["stage"]["capBound"]),
                         (True, "done", "ProductionStop: active production deadline reached", True))

    def test_a_stage_whose_agent_died_without_closing_is_stopped(self):
        _, folder = self._stage("A", "production/turn01", running=True, pid=2**22 + 12345)
        snap = web.stage_snapshot(folder, now=T0 + 600)
        self.assertEqual((snap["done"], snap["stopped"], snap["sessions"][0]["final"]), (True, True, "failed"))
        self.assertIn("process is gone", snap["run"]["why"])

    def test_a_stage_before_its_session_starts_is_setting_up(self):
        root, folder = self._stage("A", "production/turn01")
        for name in ("session.json", "process.json", "events.jsonl", "usage.json", "prompt.txt"):
            (folder / "production/turn01" / name).unlink()
        snap = web.stage_snapshot(folder, now=T0)
        self.assertEqual((snap["sessions"], snap["done"], snap["run"]["phase"]["text"]), ([], False, "Starting arm a"))

    def test_the_dashboard_lists_stages_once_they_start_and_serves_their_transcript(self):
        root, _ = self._stage("discovery", "session", result={"findings": [{}, {}]},
                              stage={"status": "closed", "spent": {"sub": 3.0, "api": 0.75}, "caps": {"sub": 300, "api": 10},
                                     "finished_at": T0 + 1800, "cap_bound": False, "stop": ""})
        (root / "study" / "A").mkdir()  # A has not started: not listed yet
        write(root / "study" / "C" / "inv" / "investigation.json", {})
        found = {f["id"]: f["kind"] for f in web.discover([root.parent], registered=[])}
        self.assertEqual(found, {"opencode-abc": "loop", "opencode-abc.discovery": "stage"})
        item = web.find_run([root.parent], "opencode-abc.discovery", registered=[])
        listed = next(r for r in web.runs([root.parent], registered=[]) if r["id"] == "opencode-abc.discovery")
        self.assertEqual((listed["kind"], listed["snapshot"]["stage"]["findings"]), ("stage", 2))
        entries = web.stage_transcript(item["inv"], "stage-discovery", now=T0 + 5000)
        self.assertEqual([e["kind"] for e in entries], ["task", "grep", "final"])
        self.assertEqual(entries[1]["arg"], "cache_control")
        self.assertIsNone(web.stage_transcript(item["inv"], "r01-explore-s1"))

    def test_stop_then_resume_gives_the_stopped_time_back_and_starts_the_worker_again(self):
        root = self.dir / "run"
        worker = self._spawn()
        write(root / "launch.json", {"owner": "a", "repo": "b", "pid": worker.pid})
        write(root / "study" / "C" / "policy.json", {"started_at": T0, "deadline": T0 + 3600, "proxy_admission_usd": 1, "sessions": []})
        write(root / "study" / "B" / "policy.json", {"started_at": T0, "deadline": T0 + 3600, "proxy_admission_usd": 1, "sessions": []})
        write(root / "study" / "B" / "stage.json", {"status": "closed"})  # a closed stage is left alone
        with unittest.mock.patch.object(web.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "")), \
                unittest.mock.patch("hopt.production.time.time", return_value=T0 + 100):
            web.stop(root)
        worker.wait(5)
        self.assertEqual(json.loads((root / "study/C/policy.json").read_text())["stopped_at"], T0 + 100)
        self.assertNotIn("stopped_at", json.loads((root / "study/B/policy.json").read_text()))
        spawned = unittest.mock.Mock(pid=4242)
        with unittest.mock.patch.object(web.subprocess, "Popen", return_value=spawned) as popen, \
                unittest.mock.patch("hopt.production.time.time", return_value=T0 + 700):
            web.resume(root)
        self.assertEqual(popen.call_args.args[0][-2:], ["work", str(root)])
        policy = json.loads((root / "study/C/policy.json").read_text())
        self.assertEqual((policy["deadline"], "stopped_at" in policy), (T0 + 3600 + 600, False))
        launch = json.loads((root / "launch.json").read_text())
        self.assertEqual((launch["pid"], len(launch["resumes"])), (4242, 1))
        self.assertEqual(json.loads((root / "status.json").read_text())["phase"], "Resuming where it stopped")

    def test_resume_refuses_a_running_or_finished_run(self):
        root = self.dir / "run"
        worker = self._spawn()
        write(root / "launch.json", {"owner": "a", "repo": "b", "pid": worker.pid})
        with self.assertRaises(SystemExit) as caught:
            web.resume(root)
        self.assertIn("still running", str(caught.exception))
        write(root / "launch.json", {"owner": "a", "repo": "b"})
        write(root / "status.json", {"phase": "Finished", "failed": False})
        with self.assertRaises(SystemExit) as caught:
            web.resume(root)
        self.assertIn("finished", str(caught.exception))

    def test_a_loop_waiting_out_a_usage_limit_shows_paused_not_gone(self):
        root = self.dir / "studies" / "s"
        inv = root / "study" / "C" / "inv"
        write(inv / "investigation.json", {})
        write(inv / "state.json", {"round": 1, "done": False})
        sdir = inv / "assignments" / "r01-explore-s1"
        write(sdir / "process.json", {"started_at": T0 - 4 * 3600, "pid": 1})
        write(sdir / "events.jsonl", "")
        import os
        old = T0 - 3 * 3600
        for path in (inv / "state.json", sdir / "events.jsonl", sdir / "process.json"):
            os.utime(path, (old, old))
        with unittest.mock.patch.object(web.time, "time", return_value=T0):
            self.assertTrue(web.snapshot(inv, now=T0)["stopped"])  # quiet for hours: gone
            write(root / "study" / "C" / "policy.json", {"started_at": T0 - 5 * 3600, "deadline": T0 + 3600, "paused_until": T0 + 1800,
                                                         "pauses": [{"at": T0 - 3 * 3600, "until": T0 + 1800, "reason": "usage limit"}]})
            snap = web.snapshot(inv, now=T0)
        self.assertFalse(snap["stopped"])
        self.assertEqual(snap["run"]["paused"], {"until": T0 + 1800, "reason": "usage limit"})
        self.assertIsNone(web.snapshot(inv, now=T0 + 1801)["run"]["paused"])

    def test_the_setup_shows_the_target_from_launch_json_before_config_exists(self):
        root = self.dir / "run"
        write(root / "launch.json", {"owner": "anomalyco", "repo": "opencode", "ceiling": {"rounds": 2, "api_usd": 3.0, "seconds": 7200}})
        run = web.snapshot(root / "study" / "C" / "inv", now=T0)["run"]
        self.assertEqual((run["target"], run["maxRounds"], run["maxHours"]), ("opencode", 2, 2.0))

    def _spawn(self):
        proc = subprocess.Popen(["sleep", "60"], start_new_session=True)
        self.addCleanup(lambda: (proc.poll() is None and proc.kill(), proc.wait()))
        return proc

    def test_stop_kills_the_worker_and_every_open_agent_and_marks_the_run_stopped(self):
        root = self.dir / "run"
        worker, agent, done = self._spawn(), self._spawn(), self._spawn()
        write(root / "launch.json", {"owner": "a", "repo": "b", "pid": worker.pid})
        inv = root / "study" / "C" / "inv" / "assignments"
        write(inv / "r01-execute-A1/process.json", {"started_at": T0, "pid": agent.pid, "pgid": agent.pid})
        write(inv / "r01-explore-s1/process.json", {"started_at": T0, "pid": done.pid, "pgid": done.pid, "elapsed_seconds": 9})
        with unittest.mock.patch.object(web.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "")):
            web.stop(root)
        self.assertEqual((worker.wait(5), agent.wait(5)), (-signal.SIGTERM, -signal.SIGTERM))
        self.assertIsNone(done.poll())  # a finished session's recorded pid is not ours to kill
        self.assertEqual(json.loads((root / "status.json").read_text())["phase"], "Stopped by the user")

    def test_stop_removes_only_this_runs_containers(self):
        root = self.dir / "run"
        write(root / "launch.json", {"owner": "a", "repo": "b"})
        # The names the loop gives its containers: the investigation's tag, then the slot. A second run on the same
        # repository has another tag, and so has a repository whose name starts with this one's.
        from hopt.loop import _tag
        mine = [f"hopt-{_tag(root / 'study/C/inv', {'harness': 'a__b'})}-{slot}" for slot in ("x1", "xr")]
        others = [f"hopt-{_tag(self.dir / 'run2/study/C/inv', {'harness': 'a__b'})}-x1",
                  f"hopt-{_tag(root / 'study/C/inv', {'harness': 'a__b-cli'})}-x1", "hopt-a__b-deps", "hopt-other__x"]
        ps = subprocess.CompletedProcess([], 0, "\n".join(mine + others) + "\n")
        with unittest.mock.patch.object(web.subprocess, "run", side_effect=[ps, subprocess.CompletedProcess([], 0)]) as run:
            self.assertEqual(web.stop(root), mine)
        self.assertEqual(run.call_args.args[0], ["docker", "rm", "-f", *mine])

    def test_stop_leaves_a_finished_run_and_a_wrong_folder_alone(self):
        root = self.dir / "run"
        web._status(root, "Finished")
        write(root / "launch.json", {"owner": "a", "repo": "b", "pid": 999999})
        with unittest.mock.patch.object(web.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "")):
            self.assertEqual(web.stop(root), [])
        self.assertEqual(json.loads((root / "status.json").read_text())["phase"], "Finished")
        with self.assertRaises(SystemExit):
            web.stop(self.dir / "not-a-run")
        self.assertFalse((self.dir / "not-a-run").exists())

    def test_a_live_run_on_the_same_repository_is_found_before_starting_another(self):
        write(self.dir / "a__b-20261119-120000" / "launch.json", {"owner": "a", "repo": "b", "pid": 4242})
        write(self.dir / "a__b-20261119-120000" / "status.json", {"phase": "Running the loop"})
        with unittest.mock.patch.object(web, "_alive", return_value=True):
            self.assertEqual(web.running_runs("a", "b", self.dir), [self.dir / "a__b-20261119-120000"])
        with unittest.mock.patch.object(web, "_alive", return_value=False):
            self.assertEqual(web.running_runs("a", "b", self.dir), [])

    def test_a_finished_worker_ends_the_run_even_when_state_says_otherwise(self):
        root = self.dir / "run"
        web._status(root, "Finished")
        inv = root / "study" / "C" / "inv"
        write(inv / "state.json", {"done": False})
        write(inv / "assignments/r01-explore-s1/process.json", {"started_at": T0})
        self.assertTrue(web.snapshot(inv, now=T0 + 60)["done"])

    def test_the_heartbeat_has_its_own_file(self):
        root = self.dir / "run"
        web._status(root, "Running the loop")
        stop = unittest.mock.Mock()
        stop.wait.side_effect = [False, True]
        web._heartbeat(root, stop)
        self.assertIn("at", json.loads((root / "beat.json").read_text()))
        self.assertEqual(json.loads((root / "status.json").read_text())["phase"], "Running the loop")

    def test_a_failed_or_silent_worker_ends_the_run_on_the_page(self):
        root = self.dir / "run"
        write(root / "status.json", {"phase": "Running the loop", "failed": False, "at": T0})
        write(root / "beat.json", {"at": T0})
        inv = root / "study" / "C" / "inv"
        write(inv / "assignments/r01-explore-s1/process.json", {"started_at": T0})
        live = web.snapshot(inv, now=T0 + 60)
        self.assertFalse(live["done"])
        dead = web.snapshot(inv, now=T0 + 600)
        self.assertTrue(dead["done"])
        self.assertIn("stopped responding", dead["run"]["why"])
        self.assertEqual(dead["sessions"][0]["final"], "failed")
        web._status(root, "Stopped during setup or run: RuntimeError: docker", failed=True)
        self.assertTrue(web.snapshot(inv, now=T0 + 60)["done"])

    def test_the_worker_prepares_runs_the_c_arm_and_reports_a_failure_on_the_page(self):
        root = self.dir / "run"
        key = self.dir / "key"
        key.write_text("sk-test\n")
        key.chmod(0o600)
        write(root / "launch.json", {"owner": "a", "repo": "b", "ceiling": {"rounds": 1}, "key_file": str(key)})
        from hopt import study
        with unittest.mock.patch.object(web, "prepare", return_value={"root": "x"}) as prep, \
                unittest.mock.patch.object(study, "stage_c") as stage:
            web.work(root)
        stage.assert_called_once_with({"root": "x"}, "sk-test")
        self.assertEqual(json.loads((root / "status.json").read_text())["phase"], "Finished")
        with unittest.mock.patch.object(web, "prepare", side_effect=RuntimeError("docker is not running")):
            with self.assertRaises(RuntimeError):
                web.work(root)
        status = json.loads((root / "status.json").read_text())
        self.assertTrue(status["failed"])
        self.assertIn("docker is not running", status["phase"])


C_RUN = web.ROOT / "work/deepseek-go-abc-20261114/study/C/inv"
QWEN_RUN = web.ROOT.parent / "harness-optimization/runs/loop-qwen-code-2026-11-13"


@unittest.skipUnless(C_RUN.exists(), "the 2026-11-14 OpenCode C run is not on this machine")
class RealOpenCodeRunTests(unittest.TestCase):
    """Pinned against the real folder: the numbers a reader of the page would check by hand."""

    @classmethod
    def setUpClass(cls):
        cls.snap = web.snapshot(C_RUN)
        cls.by = {s["id"]: s for s in cls.snap["sessions"]}

    def test_spend_matches_the_ledger_and_this_runs_usage_files(self):
        self.assertAlmostEqual(self.snap["spend"]["api"][-1][1], 9.608, places=3)
        self.assertAlmostEqual(self.snap["spend"]["agent"][-1][1], 6.452, places=3)

    def test_two_changes_are_ready(self):
        ready = [h for h in self.snap["sessions"] if h["role"] == "host" and h["final"] == "verified"
                 and self.by.get(h.get("replicaId", ""), {}).get("final") == "replicated"]
        self.assertEqual(sorted(h["id"] for h in ready), ["r03-verify-A1", "r04-verify-B2"])

    def test_statuses_and_host_timing(self):
        self.assertEqual(self.by["r03-verify-A3"]["final"], "unchecked")
        self.assertEqual(self.by["r04-replicate-B3"]["final"], "unmeasured")
        a1 = self.by["r01-verify-A1"]
        self.assertLess(a1["end"] - a1["start"], 20)  # queued time is not counted as checking
        self.assertEqual(self.by["r01-verify-A1"]["question"]["retest"]["savingPct"], -5.2)


@unittest.skipUnless(QWEN_RUN.exists(), "the 2026-11-13 Qwen Code loop is not on this machine")
class RealClaudeLoopTests(unittest.TestCase):
    def test_the_first_loop_design_reads_as_stopped_with_its_recorded_spend(self):
        snap = web.snapshot(QWEN_RUN)
        self.assertTrue(snap["done"])
        self.assertNotIn("host", {s["role"] for s in snap["sessions"]})
        self.assertEqual([s["who"] for s in snap["sessions"] if s["role"] == "explore"], ["Researcher A", "Researcher B"])
        self.assertAlmostEqual(snap["spend"]["api"][-1][1], 0.981, places=3)
