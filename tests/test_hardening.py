"""Inputs a real run can produce that used to crash a stage or give a wrong result: unpadded request numbers,
free-form model text, files an interrupted agent left half-written, CRLF sources, and two writers of one file."""

import json
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
import unittest.mock

from tests.helpers import init_git_repo
from hopt import agents, opencode, pairs, repro, trace_detect, verification, web


class TempDirTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)


class PackOrderTests(TempDirTestCase):
    def test_requests_are_packed_in_the_order_they_were_sent(self):
        run = self.tmp / "run"
        run.mkdir()
        for n in (1, 2, 10):
            (run / f"req-{n}.json").write_text(json.dumps({"n": n}))
        (run / "req-10.headers.json").write_text(json.dumps({"anthropic-beta": "b"}))
        (run / "kinds.tsv").write_text("1\tmain-a\n2\tmain-b\n10\thelper-c\n")
        folder = pairs.pack(run, run, self.tmp / "pair")
        self.assertEqual([json.loads((folder / f"bug-{i}.json").read_text())["n"] for i in (1, 2, 3)], [1, 2, 10])
        self.assertTrue((folder / "bug-3.headers.json").exists())  # the headers follow their request
        self.assertEqual(json.loads((folder / "labels.json").read_text())["bug"], ["main", "main", "helper"])


class ReachedTests(unittest.TestCase):
    def test_a_branch_that_does_not_end_in_a_line_number_cannot_be_checked(self):
        for branch in ("src/a.py:12-14", "a.py:12 (else)", "agent.ts:buildPrompt", "none", "", "a.py"):
            with self.subTest(branch):
                self.assertIsNone(trace_detect.reached(branch, {}, {}))
        self.assertTrue(trace_detect.reached("a.py:12", {}, {"a.py": {"lines": {12: 1}}}))


class SnapshotTests(TempDirTestCase):
    def test_a_finished_run_whose_replication_was_killed_still_has_a_snapshot(self):
        inv, t = self.tmp / "inv", time.time() - 600
        write = lambda path, value: (path.parent.mkdir(parents=True, exist_ok=True), path.write_text(json.dumps(value)))
        write(inv / "records.jsonl", {"id": "R1", "type": "variant", "round": 1, "assignment": "r01-execute-A1",
                                      "scope": {}, "body": {"summary": "s"}, "links": {}, "origin": None, "created_at": t})
        write(inv / "assignments/r01-execute-A1/process.json", {"started_at": t, "elapsed_seconds": 60, "returncode": 0})
        write(inv / "assignments/r01-execute-A1/result.json", {"outcome": "ok"})
        write(inv / "verification/replication/R1/report.json", {"index": 1, "status": "prepared"})
        write(inv / "verification/replication/R1/execute/process.json", {"started_at": t + 100})  # no elapsed_seconds
        write(inv / "state.json", {"done": True})
        retest = next(s for s in web.snapshot(inv)["sessions"] if s["role"] == "replicate")
        self.assertEqual(retest["end"], retest["start"])


class WebWriteTests(TempDirTestCase):
    def test_two_writers_of_one_file_do_not_take_each_others_temporary_file(self):
        path, errors = self.tmp / "beat.json", []

        def writer(n):
            try:
                for i in range(300):
                    web._write(path, {"writer": n, "i": i})
            except OSError as error:
                errors.append(error)
        threads = [threading.Thread(target=writer, args=(n,)) for n in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(json.loads(path.read_text())["i"], 299)
        self.assertEqual([p.name for p in self.tmp.iterdir()], ["beat.json"])


class StopTests(TempDirTestCase):
    def test_stop_removes_only_this_runs_containers(self):
        from hopt.loop import _tag
        launch = {"owner": "acme", "repo": "agent"}
        mine = _tag(self.tmp / "run" / "study" / "C" / "inv", {"harness": "acme__agent"})
        other = _tag(self.tmp / "other" / "study" / "C" / "inv", {"harness": "acme__agent"})
        longer = _tag(self.tmp / "run" / "study" / "C" / "inv", {"harness": "acme__agent-cli"})
        names = [f"hopt-{mine}-x1", f"hopt-{mine}-xr", f"hopt-explore-{mine}-s2", f"hopt-{other}-x1",
                 f"hopt-{longer}-x1", "hopt-acme__agent-deps", "hopt-acme__agent-cli-deps", "postgres"]
        own = web._own_containers(self.tmp / "run", launch, names)
        self.assertEqual(own, [f"hopt-{mine}-x1", f"hopt-{mine}-xr", f"hopt-explore-{mine}-s2"])
        self.assertEqual(web._own_containers(self.tmp / "run", launch, names, installing=True),
                         [*own, "hopt-acme__agent-deps"])


class ConditionCheckTests(TempDirTestCase):
    def test_a_conditions_file_of_another_shape_fails_the_check_instead_of_raising(self):
        for text in ('{"adverse": ["cold-cache"]}', '["warm", "cold-cache"]', '{"bug": "warm", "fixed": []}',
                     '{"bug": [], "fixed": [], "adverse": "cold"}', '{"bug": [', '{"bug": [], "fixed": []}'):
            with self.subTest(text):
                (self.tmp / "conditions.json").write_text(text)
                self.assertFalse(verification.condition_check(self.tmp)["ok"])

    def test_an_adverse_condition_some_request_ran_under_passes(self):
        for name in ("bug-1", "fixed-1"):
            (self.tmp / f"{name}.json").write_text("{}")
        (self.tmp / "conditions.json").write_text(json.dumps({"bug": ["cold"], "fixed": ["cold"], "adverse": ["cold"]}))
        self.assertEqual(verification.condition_check(self.tmp), {"ok": True, "adverse": ["cold"], "detail": ""})


class OpenCodeEventTests(TempDirTestCase):
    def test_an_event_of_another_shape_makes_the_cost_unknown_instead_of_raising(self):
        start = '{"type":"step_start","sessionID":"s","part":{"messageID":"m1"}}\n'
        for odd in ('{"type":"error","error":{"type":"x"},"part":null}', "null", '{"type":"step_finish","sessionID":"s"}',
                    '[1, 2]', '{"type":"text","part":{}}', '{"type":"error","error":"boom"}'):
            with self.subTest(odd):
                (self.tmp / "events.jsonl").write_text(start + odd + "\n")
                self.assertEqual(opencode.events(self.tmp)[1], {"type": "malformed_event"})
                self.assertIsNone(opencode.usage(self.tmp, final=True)["total_cost_usd"])
                with self.assertRaisesRegex(ValueError, "OpenCode"):
                    opencode.result(self.tmp)

    def test_well_formed_events_are_kept_as_they_are(self):
        rows = [{"type": "step_start", "sessionID": "s", "part": {"messageID": "m1"}},
                {"type": "text", "part": {"messageID": "m1", "text": "hi"}},
                {"type": "step_finish", "part": {"messageID": "m1", "cost": 0.5, "reason": "stop"}},
                {"type": "error", "error": {"type": "provider.quota"}}]
        (self.tmp / "events.jsonl").write_text("\n".join(map(json.dumps, rows)) + "\n")
        self.assertEqual(opencode.events(self.tmp), rows)
        self.assertEqual(opencode.usage(self.tmp, final=True)["total_cost_usd"], 0.5)


class PatchBytesTests(TempDirTestCase):
    def commit(self, repo, name, data):
        (repo / name).write_bytes(data)
        for args in (["add", "."], ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "more"]):
            subprocess.run(["git", "-C", str(repo), *args], check=True)

    def snapshot(self, name, before, after):
        repo, folder = init_git_repo(self.tmp / "repo"), self.tmp / "package"
        self.commit(repo, name, before)
        repro.prepare(repo)
        (repo / name).write_bytes(after)
        folder.mkdir()
        repro.snapshot_and_revert(repo, folder)
        self.assertEqual((repo / name).read_bytes(), before)  # the checkout is clean again
        return repo, folder / "patch.diff"

    def test_a_change_to_a_crlf_file_is_saved_as_a_patch_that_applies(self):
        repo, patch = self.snapshot("notes.txt", b"one\r\ntwo\r\n", b"one\r\nTWO\r\n")
        self.assertIn(b"+TWO\r\n", patch.read_bytes())
        self.assertEqual(verification.patch_check(repo, patch), {"ok": True, "detail": ""})

    def test_a_change_to_a_file_that_is_not_utf8_is_saved_and_the_checkout_reverted(self):
        repo, patch = self.snapshot("latin1.txt", "caf\xe9\n".encode("latin-1"), "caf\xe9s\n".encode("latin-1"))
        self.assertIn(b"+caf\xe9s\n", patch.read_bytes())
        self.assertTrue(verification.patch_check(repo, patch)["ok"])

    def test_an_empty_or_missing_patch_is_not_a_patch(self):
        (self.tmp / "patch.diff").write_text(" \n")
        for patch in (self.tmp / "patch.diff", self.tmp / "absent.diff"):
            self.assertEqual(verification.patch_check(self.tmp, patch), {"ok": False, "detail": "empty patch"})


class HalfWrittenCaptureTests(TempDirTestCase):
    def test_a_capture_the_executor_left_half_written_ends_in_a_saved_report(self):
        repo = init_git_repo(self.tmp / "repo")

        def interrupted(repo_, harness, language, folder, task, *args, **kwargs):
            (Path(folder) / "requests").mkdir(parents=True)
            for arm in ("bug", "fixed"):
                (Path(folder) / "requests" / f"{arm}-1.json").write_text('{"model": "m", "messages": [{"role": "us')
            raise subprocess.TimeoutExpired("claude", 2700)
        finding = {"title": "t", "mechanism": "m", "fixed": True, "evidence": []}
        with unittest.mock.patch("hopt.executor.run", interrupted):
            report = verification.verify_finding(1, finding, self.tmp / "none.diff", repo, "h", "Python", self.tmp / "out")
        self.assertEqual((report["status"], report["reason_kind"]), ("rejected", "infrastructure"))
        self.assertIn("execution failed", report["reasons"][0])
        self.assertEqual(json.loads((self.tmp / "out/01/report.json").read_text())["status"], "rejected")

    def test_a_capture_that_is_not_an_object_is_named(self):
        (self.tmp / "bug-1.json").write_text("{}")
        self.assertIsNone(verification._unreadable_capture(self.tmp))
        (self.tmp / "fixed-1.json").write_text("[]")
        self.assertEqual(verification._unreadable_capture(self.tmp), "fixed-1.json")


class LimitDetectionTests(TempDirTestCase):
    def events(self, *rows):
        (self.tmp / "events.jsonl").write_text("\n".join(map(json.dumps, rows)) + "\n")
        return agents._session_limit_wait(self.tmp)

    def test_a_tool_result_that_mentions_a_usage_limit_is_not_a_usage_limit(self):
        quoted = {"type": "user", "message": {"content": [{"type": "tool_result", "content":
                  'if (err.code === "usage_limit_reached") retry()  // You\'ve hit your usage limit'}]}}
        self.assertIsNone(self.events(quoted))
        self.assertIsNone(self.events(quoted, {"type": "result", "is_error": False, "result": "found the usage limit path"}))

    def test_the_cli_reporting_a_limit_is_one(self):
        message = "You've hit your usage limit. Try again in 2 hours."
        for row in ({"type": "error", "message": message}, {"type": "turn.failed", "error": {"message": message}},
                    {"type": "result", "is_error": True, "api_error": "usage_limit_reached", "result": message}):
            with self.subTest(row["type"]):
                self.assertEqual(self.events(row), 2 * 3600 + agents.LIMIT_MARGIN)
        (self.tmp / "events.jsonl").write_text(message + "\n")  # printed by the CLI, not an event
        self.assertEqual(agents._session_limit_wait(self.tmp), 2 * 3600 + agents.LIMIT_MARGIN)
        (self.tmp / "events.jsonl").write_text("")
        (self.tmp / "stderr.log").write_text(message)
        self.assertEqual(agents._session_limit_wait(self.tmp), 2 * 3600 + agents.LIMIT_MARGIN)


if __name__ == "__main__":
    unittest.main()
