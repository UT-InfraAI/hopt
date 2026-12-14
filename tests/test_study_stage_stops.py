"""How a study stage ends when it is not the arm's own doing: infrastructure cuts it short (stopped_by), a person must
act (OperatorStop) or a signal stops it (unclosed, clock stopped, resumed later); and an assessment that cannot work."""
import errno
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import textwrap
import time
from unittest.mock import patch

from hopt import agents, measure, production, study, three_arm
from tests.helpers import FakeCLITestCase, init_git_repo
from tests import test_study
from tests.test_study import PATCH, SNAPSHOT, TEST_PATCH, finding

ROOT = Path(__file__).resolve().parent.parent


class StudyCase(FakeCLITestCase):
    """test_study.StudyTests' fixture without its tests; containers are never touched."""
    stage, discovery, frozen_evidence_fixture = (test_study.StudyTests.stage, test_study.StudyTests.discovery,
                                                 test_study.StudyTests.frozen_evidence_fixture)

    def setUp(self):
        super().setUp()
        for target, value in (("hopt.study_version.snapshot", SNAPSHOT), ("hopt.study_version.problems", []),
                              ("hopt.study_version.hopt_state", SNAPSHOT["hopt"]), ("hopt.study._remove_containers", None)):
            patched = patch(target, return_value=value)
            patched.start()
            self.addCleanup(patched.stop)
        self.root = self.tmp / "study"
        self.cfg = {"root": str(self.root), "harness": "h", "repo": str(self.tmp / "base"), "language": "TypeScript",
                    "goal": "g"}


def gone(pid, wait=5):
    deadline = time.time() + wait
    while time.time() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        stat = Path(f"/proc/{pid}/stat")
        if stat.exists() and stat.read_text().split()[2] == "Z":
            return True
        time.sleep(0.1)
    return False


class SourceChangeTests(FakeCLITestCase):
    def sha(self, text):
        return study.source_change_sha256(text)

    def test_one_definition_of_the_same_source_change(self):
        base = PATCH
        self.assertEqual(self.sha(base), self.sha(base.replace("@@ -1 +1 @@", "@@ -400 +400 @@")))
        self.assertEqual(self.sha(base), self.sha(base.replace("\n", "\r\n")))
        self.assertEqual(self.sha(base), self.sha(base + TEST_PATCH))
        self.assertIsNone(self.sha(TEST_PATCH))
        self.assertIsNone(self.sha(""))
        reordered = ("diff --git a/s.ts b/s.ts\n--- a/s.ts\n+++ b/s.ts\n@@ -1,2 +1,2 @@\n-x()\n-y()\n+y2()\n+x2()\n")
        swapped = reordered.replace("-x()\n-y()\n+y2()\n+x2()", "-y()\n-x()\n+x2()\n+y2()")
        self.assertNotEqual(self.sha(reordered), self.sha(swapped))  # a different program

    def test_header_like_lines_inside_a_hunk_are_changes_and_binary_changes_count(self):
        sql = ("diff --git a/q.sql b/q.sql\n--- a/q.sql\n+++ b/q.sql\n@@ -1,2 +1,2 @@\n--- old comment\n"
               "+++ new comment\n-select 1\n+select 2\n")
        self.assertEqual(study.source_change(sql), {"q.sql": ["--- old comment", "+++ new comment", "-select 1",
                                                              "+select 2"]})
        binary = "diff --git a/img.png b/img.png\nindex 1a..2b 100644\nBinary files a/img.png and b/img.png differ\n"
        self.assertIsNotNone(self.sha(binary))
        self.assertNotEqual(self.sha(binary), self.sha(binary.replace("1a..2b", "1a..3c")))
        self.assertNotEqual(self.sha(PATCH), self.sha(PATCH + binary))


class StageStopTests(StudyCase):
    def test_an_infrastructure_stop_closes_with_stopped_by_and_a_ceiling_stop_does_not(self):
        self.stage("discovery", 1, .1, session_id="sid-1")
        self.discovery([finding("one")])
        error = agents.AgentProcessError(1, self.tmp)
        with patch("hopt.containers.start"), patch("hopt.containers.stop"), patch("hopt.agents.ask", side_effect=error):
            study.stage_a(self.cfg, "key")
        stage = study.read(self.root / "A/stage.json")
        self.assertEqual((stage["status"], stage["stopped_by"]), ("closed", "AgentProcessError"))
        self.assertIn("AgentProcessError", stage["stop"])
        folder = self.root / "C"
        policy = study.new_policy(folder / "policy.json", 300, 60)
        study._finish(folder, policy, folder / "meter.jsonl", 300, 10, "ProductionStop: active production deadline")
        self.assertIsNone(study.read(folder / "stage.json")["stopped_by"])
        self.assertIsNone(three_arm.stopped_by(production.ProductionStop("ceiling")))
        self.assertIsNone(three_arm.stopped_by(agents.BudgetStop("ceiling", self.tmp)))
        self.assertEqual(three_arm.stopped_by(ValueError("unreadable output")), "ValueError")

    def test_a_later_closeout_keeps_the_recorded_stop(self):
        folder = self.root / "B"
        policy = study.new_policy(folder / "policy.json", 300, 60)
        three_arm.record_stop(folder / "production", subprocess.TimeoutExpired("claude", 10))
        study._finish(folder, policy, folder / "inv/api-ledger.jsonl", 300, 10, "", closeout="finalize-only")
        self.assertEqual(study.read(folder / "stage.json")["stopped_by"], "TimeoutExpired")

    def test_a_pause_running_past_the_end_counts_only_until_then(self):
        folder = self.root / "discovery"
        with patch("hopt.study.time.time", return_value=1000):
            policy = study.new_policy(folder / "policy.json", 300, 24 * 3600)
        with patch("hopt.production.time.time", return_value=1000 + 3000):
            production.pause(policy, 5 * 3600)  # a usage-limit wait, announced just before the stage ends
        with patch("hopt.study.time.time", return_value=1000 + 3600):
            study._finish(folder, policy, folder / "meter.jsonl", 300, 10)
        stage = study.read(folder / "stage.json")
        self.assertEqual((stage["elapsed_seconds"], stage["paused_seconds"], stage["active_seconds"]), (3600, 600, 3000))
        self.assertEqual(study.caps(self.cfg)["seconds"], 24 * 3600 - 3000)

    def main(self, stage, **stages):
        config, key = self.tmp / "config.json", self.tmp / "key"
        config.write_text(json.dumps(self.cfg))
        key.write_text("k")
        self.addCleanup(setattr, measure, "REPLAY_MODELS", measure.REPLAY_MODELS)
        with patch.dict(os.environ), patch.dict(study.STAGES, stages):
            study.main([stage, str(config), "--key-file", str(key)])

    def test_an_operator_stop_leaves_c_open_and_its_clock_stopped_until_it_resumes(self):
        init_git_repo(Path(self.cfg["repo"]))
        with patch("hopt.loop.run", side_effect=production.OperatorStop("the API account refuses every request")), \
                patch("hopt.three_arm.completion", side_effect=AssertionError("no freeze")):
            with self.assertRaises(production.OperatorStop):
                self.main("C")
        policy = self.root / "C/policy.json"
        self.assertIn("stopped_at", study.read(policy))
        self.assertFalse((self.root / "C/stage.json").exists())
        self.assertFalse((self.root / "C/production/submission.json").exists())
        with patch("hopt.loop.run"), patch("hopt.three_arm.completion"):
            self.main("C")
        resumed = study.read(policy)
        self.assertNotIn("stopped_at", resumed)
        self.assertEqual(resumed["pauses"][-1]["reason"], "stopped")  # the downtime is not charged to C
        self.assertIsNone(study.read(self.root / "C/stage.json")["stopped_by"])

    def test_sigterm_stops_a_live_agent_without_snapshot_or_closeout_and_the_stage_resumes(self):
        self.stage("discovery", 1, .1, session_id="sid-1")
        self.discovery([finding("one")])
        keyfile = self.tmp / "workspace" / "anthropic.key"

        def agent(*args, **kwargs):
            self.assertTrue(keyfile.exists())
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(5)
            self.fail("the signal did not stop the stage")
        before = signal.getsignal(signal.SIGTERM)
        with patch("hopt.containers.start"), patch("hopt.containers.stop") as stopped, \
                patch("hopt.agents.ask", side_effect=agent), \
                patch("hopt.repro.snapshot_and_revert", side_effect=AssertionError("no snapshot")):
            with self.assertRaises(three_arm.StageStopped) as raised:
                self.main("A", A=study.stage_a)
        self.assertEqual(raised.exception.signum, signal.SIGTERM)
        self.assertEqual(signal.getsignal(signal.SIGTERM), before)
        stopped.assert_called()
        self.assertFalse(keyfile.exists())
        self.assertFalse((self.root / "A/stage.json").exists())
        self.assertFalse((self.root / "A/production/submission.json").exists())
        self.assertIn("stopped_at", study.read(self.root / "A/policy.json"))
        with patch("hopt.containers.start"), patch("hopt.containers.stop"), patch("hopt.repro.snapshot_and_revert"), \
                patch("hopt.agents.ask", return_value={"done": True, "items": [], "notes": "resumed"}):
            self.main("A", A=study.stage_a)
        self.assertEqual(study.read(self.root / "A/policy.json")["pauses"][-1]["reason"], "stopped")
        self.assertEqual(study.read(self.root / "A/production/submission.json")["notes"], "resumed")

    def test_a_signal_during_completion_neither_snapshots_nor_freezes(self):
        base = init_git_repo(self.tmp / "base")
        packet = self.tmp / "packet"
        three_arm.save(packet / "discovery.json", {"findings": [finding("one")]})
        proxy = type("P", (), {"token": "t", "host_url": "http://127.0.0.1:1", "container_url": "http://h:1", "cap_usd": 1})()
        folder = self.tmp / "B/production"
        with patch("hopt.containers.start", return_value="c"), patch("hopt.containers.stop"), \
                patch("hopt.agents.ask", side_effect=three_arm.StageStopped("SIGTERM")), \
                patch("hopt.repro.snapshot_and_revert", side_effect=AssertionError("no snapshot")):
            with self.assertRaises(three_arm.StageStopped):
                three_arm.completion(folder, base, packet, None, proxy)
        self.assertFalse((folder / "submission.json").exists())
        self.assertFalse((folder / "workspace/session-token.key").exists())
        (folder / "workspace/base/edited.txt").write_text("the agent's work so far\n")
        (folder / "turn01").mkdir()  # agents.ask had started the session
        with patch("hopt.containers.start", return_value="c"), patch("hopt.containers.stop"), \
                patch("hopt.agents.ask", side_effect=agents.AgentProcessError(1, folder)):
            result = three_arm.completion(folder, base, packet, None, proxy)
        self.assertIn("edited.txt", (folder / "submission/patch.diff").read_text())  # resumed on its own tree
        self.assertIn("AgentProcessError", result["stop"])
        self.assertEqual(study.read(folder / "stopped-by.json")["stopped_by"], "AgentProcessError")


class StageEndTests(StudyCase):
    """The deadline, account-level errors seen only by agents, an interrupted discovery and a restart that fails."""

    def test_an_agent_still_running_at_the_deadline_is_the_deadline_ceiling_not_an_infrastructure_stop(self):
        self.stage("discovery", 1, .1, session_id="sid-1")
        self.discovery([finding("one")])

        def at_deadline(*args, **kwargs):  # the turn's communicate timeout is the time left: it fires at the deadline
            policy = self.root / "A/policy.json"
            three_arm.save(policy, {**study.read(policy), "deadline": time.time() - 1})
            raise subprocess.TimeoutExpired("claude", 10)
        with patch("hopt.containers.start"), patch("hopt.containers.stop"), patch("hopt.agents.ask", side_effect=at_deadline):
            study.stage_a(self.cfg, "key")
        stage = study.read(self.root / "A/stage.json")
        self.assertEqual((stage["stopped_by"], stage["cap_bound"], stage["ceilings_hit"]), (None, True, ["deadline"]))
        self.assertFalse((self.root / "A/stopped-by.json").exists())
        from hopt import study_run
        self.assertEqual(study_run.stop_reasons(self.root, "A"), [])
        early = study.new_policy(self.tmp / "early/policy.json", 300, 3600)  # the same error before the deadline
        self.assertEqual(three_arm.stopped_by(subprocess.TimeoutExpired("claude", 10), early), "TimeoutExpired")

    def test_account_errors_on_an_agents_own_calls_are_counted_and_need_a_decision(self):
        import threading
        import urllib.error
        import urllib.request
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from hopt import meter, study_results, study_run

        class Upstream(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["content-length"]))
                body = json.dumps({"type": "error", "error": {"type": "invalid_request_error",
                                   "message": "Your credit balance is too low to access the Anthropic API."}}).encode()
                self.send_response(400)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        folder = self.root / "A"
        policy = study.new_policy(folder / "policy.json", 300, 3600)
        with meter.Meter("sk", 10, folder / "meter.jsonl", upstream=f"http://127.0.0.1:{server.server_address[1]}",
                         hard_cap=True) as proxy:
            for _ in range(2):  # the agent's own validation call, as the agent makes it
                body = {"model": "claude-haiku-4-5", "max_tokens": 16, "messages": [{"role": "user", "content": "x"}]}
                request = urllib.request.Request(proxy.host_url + "/v1/messages", data=json.dumps(body).encode(),
                                                 headers={"x-api-key": proxy.token, "content-type": "application/json"})
                with self.assertRaises(urllib.error.HTTPError) as refused:
                    urllib.request.urlopen(request)
                refused.exception.read()
                refused.exception.close()
        rows = [row for row in meter.rows(folder / "meter.jsonl") if row.get("type") != "reservation"]
        self.assertEqual([row.get("failure") for row in rows], ["account", "account"])
        study._finish(folder, policy, folder / "meter.jsonl", 300, 10)
        self.assertEqual(study.read(folder / "stage.json")["account_errors"], 2)
        self.assertIn("2 account-level API error(s)", study_run.stop_reasons(self.root, "A")[0])
        flags, detail = study_results.validity(self.root, None, [])
        self.assertIn("A_account_errors", flags)
        # Listed for a person, who decides under the pre-registered rule: an arm stopped for its operator and then
        # resumed also carries these rows, and that arm is not void.
        self.assertNotIn("A_account_errors", detail["voiding"])
        with (folder / "meter.jsonl").open("a") as ledger:  # a wrong URL or model is the caller's, not the account's
            ledger.write(json.dumps({"request_id": "x", "status": 404, "failure": "account", "cost_usd": 0}) + "\n")
        (folder / "stage.json").unlink()
        (folder / "closeout.json").unlink(missing_ok=True)
        study._finish(folder, policy, folder / "meter.jsonl", 300, 10)
        self.assertEqual(study.read(folder / "stage.json")["account_errors"], 2)

    def test_an_interrupted_discovery_is_never_resumed(self):
        self.stage("C", 1, .1)
        session = self.root / "discovery/session"
        three_arm.save(self.root / "discovery/session-id.json", {"session_id": "sid", "tag": "t"})
        study.new_policy(self.root / "discovery/policy.json", 300, 3600)
        self.assertIsNone(study.interrupted_discovery(self.root))  # set up, no turn started: resumable
        three_arm.save(session / "process.json", {"pid": 1, "started_at": 1.0})  # the turn started, then the stop
        with patch("hopt.vanilla.run_session", side_effect=AssertionError("must not resume")), \
                patch("hopt.study.meter.Meter", side_effect=AssertionError("must not open the meter")):
            with self.assertRaisesRegex(study.DiscoveryInterrupted, "moving .*discovery aside"):
                study.stage_discovery(self.cfg, "key")
        three_arm.save(session / "result.json", {"findings": []})  # a finished turn is not an interruption
        self.assertIsNone(study.interrupted_discovery(self.root))

    def test_a_restart_that_fails_before_any_work_leaves_the_clock_stopped(self):
        from hopt import meter
        folder = self.root / "C"
        policy = study.new_policy(folder / "policy.json", 300, 3600)
        production.mark_stopped(policy)
        ledger = folder / "ledger.jsonl"
        ledger.write_text(json.dumps({"type": "reservation", "request_id": "r1", "reservation_usd": .2,
                                      "pid": 1 << 22, "host": "x"}) + "\n")

        def restart(cfg, key):
            with meter.Meter(key, 10, ledger, hard_cap=True):  # an unsettled reservation: ValueError
                raise AssertionError("not reached")
        with self.assertRaisesRegex(ValueError, "reconcile"):
            StageStopTests.main(self, "C", C=restart)
        self.assertIn("stopped_at", study.read(policy))  # the hours until someone reconciles are not C's
        self.assertEqual(study.read(policy)["pauses"][-1]["reason"], "stopped")
        with patch("hopt.loop.run"), patch("hopt.three_arm.completion"):
            StageStopTests.main(self, "C")
        self.assertNotIn("stopped_at", study.read(policy))  # a normal close leaves it running (and closed)
        self.assertTrue((folder / "stage.json").exists())


class AssessmentAbortTests(StudyCase):
    def run_assess(self, error, docker=True):
        self.root = self.tmp / f"study-{len(list(self.tmp.glob('study*')))}"
        self.cfg["root"] = str(self.root)
        self.frozen_evidence_fixture()
        with patch("hopt.three_arm.assess_package", side_effect=error), patch("hopt.three_arm.docker_up", return_value=docker), \
                patch("hopt.agents.ask", side_effect=AssertionError("no judge")):
            study.assess(self.cfg, "unused")

    def test_a_full_disk_a_dead_daemon_or_an_operator_stop_abort_instead_of_judging_an_item(self):
        for error, docker, raised in ((OSError(errno.ENOSPC, "No space left on device"), True, three_arm.InfrastructureDown),
                                      (RuntimeError("git clone: fatal: No space left on device"), True,
                                       three_arm.InfrastructureDown),
                                      (ValueError("container did not start"), False, three_arm.InfrastructureDown),
                                      (production.OperatorStop("credit exhausted"), True, production.OperatorStop),
                                      (three_arm.InfrastructureDown("replay failed for transient reasons 3 times"), True,
                                       three_arm.InfrastructureDown)):
            with self.subTest(error=repr(error)):
                with self.assertRaises(raised):
                    self.run_assess(error, docker)
                self.assertFalse((self.root / "assessment-private/identity.json").exists())
                self.assertFalse((self.root / "anonymous-outputs/F001/evidence-manifest.json").exists())

    def test_an_item_error_on_a_working_host_is_that_items_infrastructure(self):
        self.run_assess(ValueError("unreadable package"))
        report = study.read(self.root / "anonymous-outputs/F001/report.json")
        self.assertIn("unreadable package", report["checks"]["infrastructure"])
        self.assertEqual(study.read(self.root / "assessment-private/identity.json")["F001"]["outcome"], "incomplete")

    def test_a_generation_infrastructure_kept_from_measuring_is_never_refuted(self):
        self.frozen_evidence_fixture()
        lost = {"measurement": {"saving_pct": -3.0, "generations": {
            "claude-haiku-4-5": {"model": "claude-haiku-4-5", "error": "RuntimeError: KeyError: 'content'"},
            "claude-haiku-5-5": {"model": "claude-haiku-5-5", "saving_pct": -3.0}}}}
        checks = {"workload": {"ok": True}, "patch": {"ok": True}, "required_files": dict.fromkeys("abcde", True),
                  "rerun": {"ok": True}, "tests": {"returncode": 0}, "live": lost}
        with patch("hopt.three_arm.assess_package", return_value=checks), \
                patch("hopt.agents.ask", return_value={"outcome": "refuted", "why": "loses 3%", "evidence": []}):
            study.assess(self.cfg, "unused")
        self.assertEqual(study.read(self.root / "assessment-private/identity.json")["F001"]["outcome"], "incomplete")
        report = study.read(self.root / "anonymous-outputs/F001/report.json")
        self.assertIn("replay incomplete", report["checks"]["infrastructure"])

    def test_reports_scrub_this_studys_host_paths(self):
        self.frozen_evidence_fixture()
        checks = {"live": {"measurement": {"saving_pct": 20}}, "rerun": {"log": f"wrote {self.root}/C/inv/x\n/tmp/c"}}
        with patch("hopt.three_arm.assess_package", return_value=checks), \
                patch("hopt.agents.ask", return_value={"outcome": "incomplete", "why": "t", "evidence": []}):
            study.assess(self.cfg, "unused")
        text = (self.root / "anonymous-outputs/F001/report.json").read_text()
        self.assertNotIn(str(self.tmp), text)
        self.assertIn("/tmp/c", text)
        self.assertNotIn('"index"', text)
        self.assertIn(str(self.root.resolve()), study.host_prefixes(self.cfg))


class HardStopTests(FakeCLITestCase):
    """A stage whose main thread waits on worker threads cannot unwind: after the grace it stops at once."""

    def test_a_stage_blocked_on_worker_agents_is_killed_whole_and_exits_unclosed(self):
        root = self.tmp / "study"
        pidfile = self.tmp / "agent.pid"
        script = textwrap.dedent(f"""
            import json, os, signal, subprocess, sys, time
            from concurrent.futures import ThreadPoolExecutor
            from pathlib import Path
            from unittest.mock import patch
            from hopt import study
            snap = json.loads({json.dumps(SNAPSHOT)!r})
            cfg = {{"root": {str(root)!r}, "harness": "h", "repo": {str(self.tmp)!r}, "language": "Python", "goal": "g"}}
            Path({str(self.tmp / "config.json")!r}).write_text(json.dumps(cfg))
            Path({str(self.tmp / "key")!r}).write_text("k")
            def agent():
                child = subprocess.Popen(["sleep", "300"], start_new_session=True)  # like agents.run_agent
                Path({str(pidfile)!r}).write_text(str(child.pid))
                child.wait()
                Path({str(self.tmp / "recorded")!r}).write_text("a worker recorded a failure")
            def stage(cfg, key):
                study.new_policy(Path(cfg["root"]) / "B" / "policy.json", 300, 3600)
                with ThreadPoolExecutor(2) as pool:
                    pool.submit(agent)
                    while not Path({str(pidfile)!r}).exists():
                        time.sleep(0.05)
                    os.kill(os.getpid(), signal.SIGTERM)
                    time.sleep(60)
            with patch("hopt.study_version.snapshot", return_value=snap), \\
                    patch("hopt.study_version.problems", return_value=[]), \\
                    patch("hopt.study_version.hopt_state", return_value=snap["hopt"]), \\
                    patch.object(study, "GRACE", 1), patch.dict(study.STAGES, {{"B": stage}}):
                study.main(["B", {str(self.tmp / "config.json")!r}, "--key-file", {str(self.tmp / "key")!r}])
        """)
        done = subprocess.run([sys.executable, "-c", script], cwd=ROOT, capture_output=True, text=True, timeout=60,
                              env={**os.environ, "PYTHONPATH": str(ROOT)})
        self.assertEqual(done.returncode, 128 + signal.SIGTERM, done.stderr)
        self.assertTrue(gone(int(pidfile.read_text())), "the worker's agent outlived the stage")
        self.assertFalse((self.tmp / "recorded").exists())
        self.assertIn("stopped_at", json.loads((root / "B" / "policy.json").read_text()))
        self.assertFalse((root / "B" / "stage.json").exists())
