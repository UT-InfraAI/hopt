import hashlib
import itertools
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import unittest
from unittest.mock import patch

from hopt import preflight, study_run

GB = preflight.GB


class FakeProc:
    pids = itertools.count(1000)

    def __init__(self, runner, cmd, kw):
        self.runner, self.cmd, self.kw, self.pid = runner, cmd, kw, next(self.pids)
        modules = {m: name for name, m in study_run.EXTRAS.items()}
        self.stage = cmd[4] if cmd[3] == "hopt.study" else modules[cmd[3]]
        self.code, self.polls = None, runner.slow.get(self.stage, 0)

    def poll(self):
        if self.code is None and self.polls > 0 and not self.runner.signalled.get(self.pid):
            self.polls -= 1
            return None
        if self.code is None:
            self.code = self.runner.finish(self)
        return self.code

    def wait(self):
        return self.poll()


class Runner:
    """Fake Popen: each stage writes its checkpoint and exits with the scripted code."""

    def __init__(self, root, codes=None, checkpoint=None, status=None, extra=None):
        self.root, self.codes, self.status, self.extra = Path(root), codes or {}, status or {}, extra or {}
        self.checkpoint = checkpoint or {}
        self.started, self.finished, self.live_at_wait = [], [], []
        self.on_wait, self.slow, self.signalled = None, {}, {}

    def __call__(self, cmd, **kw):
        proc = FakeProc(self, cmd, kw)
        self.started.append(proc)
        return proc

    def finish(self, proc):
        if self.on_wait:
            self.on_wait(proc)
        self.live_at_wait.append([p.stage for p in self.started if p not in self.finished])
        self.finished.append(proc)
        codes = self.codes.get(proc.stage, [0])
        code = codes.pop(0) if len(codes) > 1 else codes[0]
        if self.checkpoint.get(proc.stage, code == 0):
            write_checkpoint(self.root, proc.stage, self.status.get(proc.stage, "closed"), **self.extra.get(proc.stage, {}))
        return code


def write_checkpoint(root, stage, status="closed", **extra):
    root = Path(root)
    if stage in study_run.CLOSED:
        (root / stage).mkdir(parents=True, exist_ok=True)
        (root / stage / "stage.json").write_text(json.dumps({
            "status": status, "spent": {"sub": 1.0, "api": 0.5}, "caps": {"sub": 300, "api": 10}, "cap_bound": False,
            "stop": "", "elapsed_seconds": 10, "active_seconds": 9, "paused_seconds": 1, "packet_sha256": "x",
            "stopped_by": None, **extra}))
    elif stage == "assess":
        for name in study_run.ASSESS_DONE:
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text("{}")
    elif stage == "audit":
        (root / "human-adjudication-packet.json").write_text("{}")


class StudyRunTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name).resolve()
        self.root = self.tmp / "run" / "study"
        self.rundir = self.tmp / "run"
        self.cfg = {"root": str(self.root), "harness": "h"}
        self.config = self.rundir / "config.json"
        self.rundir.mkdir()
        self.config.write_text(json.dumps(self.cfg))
        self.key = self.tmp / "key"
        self.lines = []
        self.mountinfo = [{"target": "/", "root": "/", "fstype": "ext3", "source": "/dev/sda3"}]
        self.space = 100 * GB
        self.killed, self.docker_calls, self.orphan_list, self.slept, self.now = [], [], [], [], 0.0
        self.docker_names, self.docker_up = "", [True]

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds

    def docker(self, args):
        self.docker_calls.append(args)
        return 0, self.docker_names if args[0] == "ps" else ""

    def controller(self, runner, **kw):
        options = dict(popen=runner, killpg=lambda pid, sig: self.killed.append((pid, sig)), out=self.lines.append,
                       free=lambda path: self.space, mounts=lambda: list(self.mountinfo), verify=lambda root: None,
                       docker=self.docker, docker_ok=lambda: self.docker_up.pop(0) if len(self.docker_up) > 1
                       else self.docker_up[0], orphans=lambda since=None: list(self.orphan_list), sleep=self.sleep,
                       clock=lambda: self.now, poll_seconds=0.5, alive=lambda pid: False, work_root=self.tmp / "ga")
        options.update(kw)
        return study_run.Controller(self.cfg, self.config, self.key, self.rundir, {"DOCKER_HOST": "unix:///d"}, **options)

    def events(self):
        return [json.loads(line) for line in (self.rundir / "controller.jsonl").read_text().splitlines()]

    def test_plan_skips_checkpointed_stages_and_groups_a_with_b(self):
        write_checkpoint(self.root, "C")
        (self.root / "discovery").mkdir()
        steps = study_run.plan(self.cfg, "audit", ["leaks"])
        self.assertEqual([(s["stage"], s["run"]) for s in steps],
                         [("C", False), ("discovery", True), ("A", True), ("B", True), ("assess", True),
                          ("audit", True), ("leaks", True)])
        self.assertIn("resumes", steps[1]["why"])
        self.assertEqual(study_run.groups(steps), [["C"], ["discovery"], ["A", "B"], ["assess"], ["audit"], ["leaks"]])
        self.assertIn(["A"], study_run.groups(steps, sequential=True))
        self.assertEqual([s["stage"] for s in study_run.plan(self.cfg, "B", ["leaks"])], ["C", "discovery", "A", "B"])
        for stage in ("assess", "audit"):
            self.assertFalse(study_run.done(self.root, stage))
            write_checkpoint(self.root, stage)
            self.assertTrue(study_run.done(self.root, stage))

    def test_full_run_launches_children_with_a_scrubbed_environment(self):
        env = study_run.child_env({"DOCKER_HOST": "unix:///d", "ANTHROPIC_API_KEY": "k", "ANTHROPIC_AUTH_TOKEN": "t",
                                   "DOCKER_CONTEXT": "x", "PATH": "/bin"})
        self.assertEqual(env, {"DOCKER_HOST": "unix:///d", "PATH": "/bin", "DISABLE_AUTOUPDATER": "1"})
        with self.assertRaisesRegex(ValueError, "DOCKER_HOST"):
            study_run.child_env({"PATH": "/bin"})
        runner = Runner(self.root)
        verified = []
        ctl = self.controller(runner, verify=verified.append)
        ctl.env = env
        self.assertEqual(ctl.execute("audit", extras=["leaks"]), 0)
        # Decision D9: the leak scan runs after every stage group, and once more as the plan's last step.
        self.assertEqual([p.stage for p in runner.started], ["C", "leaks", "discovery", "leaks", "A", "B", "leaks",
                                                             "assess", "leaks", "audit", "leaks"])
        first = runner.started[0]
        self.assertEqual(first.cmd, [sys.executable, "-u", "-m", "hopt.study", "C", str(self.config), "--key-file",
                                     str(self.key)])
        self.assertEqual(runner.started[-1].cmd, [sys.executable, "-u", "-m", "hopt.study_leaks", str(self.config),
                                                  "--out", str(self.rundir / "results/leaks.json"),
                                                  "--run-dir", str(self.rundir)])
        self.assertEqual(study_run.command("results", self.config, self.key, rundir=self.rundir)[-3:],
                         ["--out", str(self.rundir / "results"), "--pre-gate"])
        self.assertTrue(first.kw["start_new_session"])
        self.assertEqual(first.kw["env"], env)
        self.assertEqual(first.kw["cwd"], str(study_run.ROOT))
        self.assertEqual(verified, [self.root])
        self.assertIn(["A", "B"], runner.live_at_wait)  # A and B ran together
        self.assertTrue((self.rundir / "C.log").read_text().startswith("=== "))
        exits = [e for e in self.events() if e["event"] == "stage-exit"]
        self.assertEqual(exits[0]["status"], "closed")
        self.assertEqual(exits[0]["spent"], {"sub": 1.0, "api": 0.5})
        self.assertEqual(self.events()[-1]["event"], "finished")
        # Run again: everything but the extras is skipped.
        runner2 = Runner(self.root)
        self.assertEqual(self.controller(runner2).execute("audit", extras=["leaks"]), 0)
        self.assertEqual([p.stage for p in runner2.started], ["leaks"])

    def test_sequential_ab_and_accept_version_change_only_on_the_first_launch(self):
        runner = Runner(self.root, codes={"C": [1, 0]})
        self.assertEqual(self.controller(runner, accept=True, retries=1).execute("B", sequential=True), 0)
        self.assertNotIn(["A", "B"], runner.live_at_wait)
        self.assertEqual([p.stage for p in runner.started], ["C", "C", "discovery", "A", "B"])
        self.assertEqual([("--accept-version-change" in p.cmd) for p in runner.started], [True, True, False, False, False])
        for stage in ("C", "discovery"):
            write_checkpoint(self.tmp / "r2" / "study", stage)
        self.cfg = {"root": str(self.tmp / "r2" / "study")}
        runner = Runner(self.tmp / "r2" / "study")
        self.assertEqual(self.controller(runner, accept=True).execute("B"), 0)
        self.assertEqual([("--accept-version-change" in p.cmd) for p in runner.started], [True, True])  # A+B together

    def test_a_failure_still_awaits_b_and_stops_before_assess(self):
        for stage in ("C", "discovery"):
            write_checkpoint(self.root, stage)
        runner = Runner(self.root, codes={"A": [1]})
        self.assertEqual(self.controller(runner).execute(), study_run.FAILED)
        self.assertEqual(sorted(p.stage for p in runner.finished), ["A", "B"])
        stopped = self.events()[-1]
        self.assertEqual((stopped["event"], stopped["stage"]), ("stopped", "A"))

    def test_retry_only_without_a_checkpoint_and_never_beyond_the_limit(self):
        runner = Runner(self.root, codes={"C": [1, 0]})
        self.assertEqual(self.controller(runner, retries=1).execute("B"), 0)
        self.assertEqual([p.stage for p in runner.started][:2], ["C", "C"])
        self.assertEqual(sum(e["event"] == "retry" for e in self.events()), 1)

        root2 = self.tmp / "r2" / "study"
        self.cfg = {"root": str(root2)}
        runner = Runner(root2, codes={"C": [1]}, checkpoint={"C": True})  # failed but left stage.json: no retry
        self.assertEqual(self.controller(runner, retries=3).execute("B"), study_run.FAILED)
        self.assertEqual([p.stage for p in runner.started], ["C"])

        root3 = self.tmp / "r3" / "study"
        self.cfg = {"root": str(root3)}
        runner = Runner(root3, codes={"C": [1]})
        self.assertEqual(self.controller(runner, retries=2).execute("B"), study_run.FAILED)
        self.assertEqual([p.stage for p in runner.started], ["C", "C", "C"])

    def test_exit_zero_without_checkpoint_is_a_failure(self):
        runner = Runner(self.root, checkpoint={"C": False})
        self.assertEqual(self.controller(runner).execute("B"), study_run.FAILED)
        self.assertIn("without its checkpoint", self.events()[-1]["reason"])

    def test_unknown_accounting_stops_before_assess(self):
        runner = Runner(self.root, status={"B": "closed-shared-accounting-unknown"})
        self.assertEqual(self.controller(runner).execute(), study_run.RECONCILE)
        self.assertEqual([p.stage for p in runner.started], ["C", "discovery", "A", "B"])
        last = self.events()[-1]
        self.assertEqual(last["event"], "needs-reconcile")
        self.assertIn("hopt.meter reconcile", last["help"])
        self.assertEqual(last["statuses"], {"B": "closed-shared-accounting-unknown"})

    def test_bad_packet_stops_before_a_and_b(self):
        def bad(root):
            raise ValueError("frozen discovery packet changed")
        runner = Runner(self.root)
        self.assertEqual(self.controller(runner, verify=bad).execute(), study_run.FAILED)
        self.assertEqual([p.stage for p in runner.started], ["C", "discovery"])
        self.assertEqual(self.events()[-1]["event"], "packet-invalid")

    def test_disk_guard_stops_before_a_stage(self):
        runner = Runner(self.root)
        ctl = self.controller(runner, min_free_gb=30)
        runner.on_wait = lambda proc: setattr(self, "space", 10 * GB) if proc.stage == "discovery" else None
        self.assertEqual(ctl.execute(), study_run.GUARD)
        self.assertEqual([p.stage for p in runner.started], ["C", "discovery"])
        last = self.events()[-1]
        self.assertEqual((last["event"], last["stage"]), ("guard-stop", "A"))
        self.assertIn("below 30", last["reason"])

    def test_mount_guard_stops_when_a_recorded_mount_disappears(self):
        bind = {"target": str(self.root / "A"), "root": "/x/A", "fstype": "xfs", "source": "/dev/sda4"}
        self.mountinfo.append(bind)
        runner = Runner(self.root)
        runner.on_wait = lambda proc: self.mountinfo.remove(bind) if proc.stage == "C" else None
        self.assertEqual(self.controller(runner).execute(), study_run.GUARD)
        self.assertEqual([p.stage for p in runner.started], ["C"])
        self.assertIn(str(self.root / "A"), self.events()[-1]["reason"])
        start = [e for e in self.events() if e["event"] == "start"][0]
        self.assertIn(bind, start["mounts"])
        # After a reboot the mount is still missing: a new controller remembers it from the first start, waits for
        # it, and exits with a code systemd restarts on (a host slow to come up), never running a stage.
        runner = Runner(self.root)
        self.assertEqual(self.controller(runner, host_wait=60).execute(), study_run.HOST_NOT_READY)
        self.assertEqual(runner.started, [])
        self.assertNotIn(study_run.HOST_NOT_READY, study_run.NO_RESTART)
        self.assertEqual(self.events()[-1]["event"], "host-not-ready")

    def test_signal_is_forwarded_to_every_child_and_exits_130(self):
        for stage in ("C", "discovery"):
            write_checkpoint(self.root, stage)
        runner = Runner(self.root, checkpoint={"A": False, "B": False}, codes={"A": [-15], "B": [-15]})
        ctl = self.controller(runner)
        runner.on_wait = lambda proc: ctl.forward(signal.SIGTERM) if proc.stage == "A" and not ctl.interrupted else None
        self.assertEqual(ctl.execute(), study_run.INTERRUPTED)
        self.assertEqual(sorted(pid for pid, _ in self.killed), sorted(p.pid for p in runner.started))
        self.assertEqual({sig for _, sig in self.killed}, {signal.SIGTERM})
        self.assertEqual(sorted(p.stage for p in runner.finished), ["A", "B"])  # both awaited: no orphans
        self.assertEqual(self.events()[-1]["event"], "interrupted")

    def test_real_children_get_their_own_process_group_and_receive_the_signal(self):
        import subprocess
        import threading
        for stage in ("C", "discovery"):
            write_checkpoint(self.root, stage)
        started = []

        def popen(cmd, **kw):
            proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], **kw)
            started.append(proc)
            return proc
        ctl = self.controller(popen, killpg=os.killpg, sleep=__import__("time").sleep, poll_seconds=0.05)
        threading.Timer(0.5, ctl.forward, (signal.SIGTERM,)).start()
        self.assertEqual(ctl.execute(), study_run.INTERRUPTED)
        self.assertEqual([p.returncode for p in started], [-signal.SIGTERM] * 2)
        self.assertTrue(all(os.getpgid(os.getpid()) != p.pid for p in started))

    def test_preflight_failure_exits_2_before_any_stage(self):
        runner = Runner(self.root)
        rep = {"ok": False, "checks": [{"id": "storage.fstab", "status": "fail"}]}
        self.assertEqual(self.controller(runner).execute(check=lambda: rep), study_run.PREFLIGHT)
        self.assertEqual(runner.started, [])
        self.assertEqual(self.events()[-1]["failed"], ["storage.fstab"])

    def test_main_lock_dry_run_unit_and_missing_docker_host(self):
        args = [str(self.config), "--key-file", str(self.key)]
        out = []
        self.assertEqual(study_run.main(args, environ={}, out=out.append), study_run.LOCKED)
        self.assertIn("DOCKER_HOST", out[-1])
        out.clear()
        write_checkpoint(self.root, "C")
        self.assertEqual(study_run.main(args + ["--dry-run", "--through", "assess"], environ={}, out=out.append), 0)
        self.assertTrue(any(line.startswith("SKIP C") for line in out))
        self.assertTrue(any(line.startswith("RUN  A (with B)") for line in out))
        self.assertFalse((self.rundir / "controller.jsonl").exists())
        out.clear()
        self.assertEqual(study_run.main(args + ["--print-systemd-unit", "--sequential-ab", "--data-volume", "/mnt/hopt-data"],
                                        environ={"PATH": "/usr/bin"}, out=out.append), 0)
        unit = out[0]
        for text in ("Restart=on-failure", f"WorkingDirectory={study_run.ROOT}", "DISABLE_AUTOUPDATER=1",
                     f"ExecStart={sys.executable} -u -m hopt.study_run {self.config}", "--sequential-ab",
                     f"/run/user/{os.getuid()}/hopt-rootless/docker.sock", "WantedBy=default.target",
                     "RestartPreventExitStatus=1 2 3 4 5 6 7 8 130", "After=hopt-rootless-docker.service",
                     "Wants=hopt-rootless-docker.service", f"RequiresMountsFor={self.root} /mnt/hopt-data",
                     "KillMode=control-group", "TimeoutStopSec=1800", f"PATH={Path.home()}/.local/bin"):
            self.assertIn(text, unit)
        out.clear()
        study_run.main(args + ["--print-systemd-unit"], environ={"DOCKER_HOST": "unix:///var/run/docker.sock"},
                       out=out.append)
        self.assertNotIn("After=", out[0])
        self.assertIn("DOCKER_HOST=unix:///var/run/docker.sock", out[0])
        import fcntl
        with (self.rundir / "controller.lock").open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            out.clear()
            self.assertEqual(study_run.main(args + ["--skip-preflight"], environ={"DOCKER_HOST": "unix:///d"},
                                            out=out.append), study_run.LOCKED)
            self.assertIn("another controller", out[-1])

    def test_main_runs_preflight_with_the_child_environment(self):
        seen = {}

        def fake_report(paths, key, host=None, **kw):
            seen.update(env=host.env, **kw)
            return {"ok": False, "checks": []}
        with patch("hopt.study_run.preflight.report", fake_report):
            code = study_run.main([str(self.config), "--key-file", str(self.key)],
                                  environ={"DOCKER_HOST": "unix:///d", "ANTHROPIC_API_KEY": "k"}, out=self.lines.append)
        self.assertEqual(code, study_run.PREFLIGHT)
        self.assertNotIn("ANTHROPIC_API_KEY", seen["env"])
        self.assertEqual(seen["env"]["DISABLE_AUTOUPDATER"], "1")
        self.assertTrue(seen["resume"])
        self.assertEqual(seen["min_free_gb"], 60)

    def test_assess_is_done_only_with_the_packets_and_parseable_files(self):
        for name in ("identity.json", "claim-accuracy.json"):
            (self.root / "assessment-private").mkdir(parents=True, exist_ok=True)
            (self.root / "assessment-private" / name).write_text("{}")
        self.assertFalse(study_run.done(self.root, "assess"))  # a crash inside _packets
        write_checkpoint(self.root, "assess")
        self.assertTrue(study_run.done(self.root, "assess"))
        (self.root / "assessment-private/audit-key.json").write_text('{"A001": {"fid"')
        self.assertFalse(study_run.done(self.root, "assess"))
        (self.root / "human-adjudication-packet.json").write_text("{")
        self.assertFalse(study_run.done(self.root, "audit"))

    def test_arm_stopped_by_infrastructure_needs_a_decision_before_the_next_stage(self):
        runner = Runner(self.root, extra={"C": {"stopped_by": "AgentProcessError"}})
        self.assertEqual(self.controller(runner).execute(), study_run.DECISION)
        self.assertEqual([p.stage for p in runner.started], ["C"])
        last = self.events()[-1]
        self.assertEqual((last["event"], last["stage"]), ("needs-decision", "C"))
        self.assertIn("AgentProcessError", last["arms"]["C"][0])
        self.assertIn("preregistration section 5", last["rule"])
        # the same command again still stops: the checkpoint is skipped but the decision is pending
        self.assertEqual(self.controller(Runner(self.root)).execute(), study_run.DECISION)
        # --proceed-with-stopped-arms covers the stops that exist when the controller starts (C), never one that
        # appears later in the same run (B): that still needs a decision before assess.
        runner = Runner(self.root, extra={"B": {"refusals": {"accounting": 2}, "version_drift_during_stage": ["x"]}})
        self.assertEqual(self.controller(runner, proceed=True).execute(), study_run.DECISION)
        self.assertEqual([p.stage for p in runner.started], ["discovery", "A", "B"])
        proceeded = [e for e in self.events() if e["event"] == "proceed-with-stopped-arms"]
        self.assertEqual([list(e["arms"]) for e in proceeded], [["C"]])
        last = self.events()[-1]
        self.assertEqual((last["event"], list(last["arms"])), ("needs-decision", ["B"]))
        self.assertIn("2 accounting refusal(s)", last["arms"]["B"][0])
        runner = Runner(self.root)  # the next invocation with the flag covers both and goes on
        self.assertEqual(self.controller(runner, proceed=True).execute(), 0)
        self.assertEqual([p.stage for p in runner.started], ["assess", "audit"])
        self.assertEqual([list(e["arms"]) for e in self.events() if e["event"] == "proceed-with-stopped-arms"][-1],
                         ["C", "B"])

    def test_an_interrupted_discovery_needs_a_decision_before_it_would_start(self):
        write_checkpoint(self.root, "C")
        session = self.root / "discovery/session"
        session.mkdir(parents=True)
        (session / "events.jsonl").write_text("")  # the agent turn started; no result.json or failed.json
        self.assertIn("needs a decision", [s for s in study_run.plan(self.cfg) if s["stage"] == "discovery"][0]["why"])
        runner = Runner(self.root)
        self.assertEqual(self.controller(runner).execute(), study_run.DECISION)
        self.assertEqual(runner.started, [])
        last = self.events()[-1]
        self.assertEqual((last["event"], last["stage"]), ("needs-decision", "discovery"))
        self.assertIn("never resumed", last["reason"])
        (session / "result.json").write_text("{}")  # a finished turn resumes into its freeze
        runner = Runner(self.root)
        self.assertEqual(self.controller(runner).execute("B"), 0)
        self.assertEqual([p.stage for p in runner.started], ["discovery", "A", "B"])

    def test_disk_floor_watchdog_also_watches_the_docker_data_root(self):
        runner = Runner(self.root)
        runner.slow = {"C": 5}
        docker_root = self.tmp / "docker-data"
        docker_root.mkdir()
        free = {str(docker_root): 1 * GB}
        ctl = self.controller(runner, free=lambda path: free.get(str(path), self.space), watch_seconds=1,
                              docker=lambda args: (0, str(docker_root) + "\n") if args[0] == "info" else (0, ""))

        def killpg(pid, sig):
            runner.signalled[pid] = True
            runner.codes["C"] = [-15]
            runner.checkpoint["C"] = False
        ctl.killpg = killpg
        self.assertEqual(ctl.execute("B"), study_run.GUARD)
        self.assertIn(str(docker_root), self.events()[-1]["reason"])

    def test_b_with_accounting_refusals_stops_before_assess(self):
        runner = Runner(self.root, extra={"B": {"refusals": {"accounting": 1}}})
        self.assertEqual(self.controller(runner).execute(), study_run.DECISION)
        self.assertEqual([p.stage for p in runner.started], ["C", "discovery", "A", "B"])
        self.assertEqual(self.events()[-1]["stage"], "B")

    def test_operator_stop_is_resumable_and_never_retried(self):
        for stage in ("C", "discovery"):
            write_checkpoint(self.root, stage)

        def operator(proc):
            if proc.stage == "A":
                with (self.rundir / "A.log").open("a") as log:
                    log.write("Traceback\nhopt.production.OperatorStop: the meter holds spend it cannot price\n")
        runner = Runner(self.root, codes={"A": [1]}, checkpoint={"A": False})
        runner.on_wait = operator
        self.assertEqual(self.controller(runner, retries=2).execute(), study_run.OPERATOR_STOP)
        self.assertEqual(sorted(p.stage for p in runner.started), ["A", "B"])
        last = self.events()[-1]
        self.assertEqual((last["event"], last["stage"]), ("operator-stop", "A"))
        self.assertIn("OperatorStop", last["log_tail"][-1])
        runner = Runner(self.root, codes={"A": [-15]}, checkpoint={"A": False})
        self.assertEqual(self.controller(runner).execute(), study_run.OPERATOR_STOP)

    def test_disk_floor_watchdog_stops_a_running_stage(self):
        runner = Runner(self.root)
        runner.slow = {"C": 5}
        free = {str(self.tmp / "ga"): 1 * GB}
        ctl = self.controller(runner, free=lambda path: free.get(str(path), self.space), watch_seconds=1)
        (self.tmp / "ga").mkdir()

        def killpg(pid, sig):
            self.killed.append((pid, sig))
            runner.signalled[pid] = True
            runner.codes["C"] = [-15]
            runner.checkpoint["C"] = False
        ctl.killpg = killpg
        self.assertEqual(ctl.execute("B"), study_run.GUARD)
        self.assertEqual(self.killed, [(runner.started[0].pid, signal.SIGTERM)])
        names = [e["event"] for e in self.events()]
        self.assertIn("disk-floor", names)
        self.assertEqual(names[-1], "guard-stop")
        self.assertIn("below the 5 GB floor", self.events()[-1]["reason"])

    def test_orphans_of_an_earlier_run_block_every_stage_unless_killed(self):
        self.orphan_list = [{"pid": 4242, "pgid": 4242, "kind": "agent", "where": "B/inv/assignments/x"}]
        runner = Runner(self.root)
        self.assertEqual(self.controller(runner).execute(), study_run.ORPHANS)
        self.assertEqual(runner.started, [])
        self.assertEqual(self.events()[-1]["pids"], [4242])
        (self.root / "C" / "inv").mkdir(parents=True)
        suffix = hashlib.sha256(str((self.root / "C" / "inv").resolve()).encode()).hexdigest()[:12]
        self.docker_names = f"hopt-h-inv-{suffix}-x1\nhopt-other-inv-0123456789ab\nunrelated-{suffix}"
        ctl = self.controller(runner, kill_orphans=True)
        ctl.orphans = lambda since=None: self.orphan_list if not runner.started else []
        self.assertEqual(ctl.execute("C"), 0)
        self.assertIn((4242, signal.SIGTERM), self.killed)
        self.assertIn(["rm", "-f", f"hopt-h-inv-{suffix}-x1"], self.docker_calls)
        self.assertEqual([p.stage for p in runner.started], ["C"])

    def test_agent_and_stage_orphan_discovery(self):
        def proc(folder, **info):
            (self.root / folder).mkdir(parents=True, exist_ok=True)
            (self.root / folder / "process.json").write_text(json.dumps(info))
        proc("B/inv/assignments/r1", pid=11, pgid=11, started_at=1000.0)
        proc("B/inv/assignments/r2", pid=12, pgid=12, started_at=5000.0)  # pid reused by a later process
        proc("B/inv/assignments/r3", pid=13, pgid=13, started_at=1000.0)  # dead
        proc("C/production/turn01", pid=11, pgid=11, started_at=1000.0, elapsed_seconds=4)
        proc("C/x/node_modules/p", pid=11, pgid=11, started_at=1000.0)
        found = study_run.agent_orphans(self.root, alive=lambda pid: pid in (11, 12), started=lambda pid: 1001.0,
                                        getpgid=lambda pid: pid)
        self.assertEqual([(p["pid"], p["where"]) for p in found], [(11, "B/inv/assignments/r1")])
        self.assertEqual(study_run.agent_orphans(self.root, alive=lambda pid: True, started=lambda pid: 1001.0,
                                                 getpgid=lambda pid: pid, since=2000.0), [])
        listing = lambda: [(21, ["python3", "-u", "-m", "hopt.study", "B", str(self.config), "--key-file", "k"]),  # noqa: E731
                           (22, ["python3", "-m", "hopt.study", "B", "/elsewhere/config.json"]),
                           (23, ["python3", "-m", "hopt.study_run", str(self.config)])]
        self.assertEqual(study_run.stage_orphans(self.config, listing=listing),
                         [{"pid": 21, "pgid": 21, "kind": "stage", "stage": "B"}])
        self.assertEqual(study_run.stage_orphans(self.config, own={21}, listing=listing), [])

    def test_resuming_waits_for_docker_and_recorded_mounts_before_preflight(self):
        bind = {"target": str(self.root / "A"), "root": "/x/A", "fstype": "xfs", "source": "/dev/sda4"}
        self.mountinfo.append(bind)
        self.controller(Runner(self.root)).event("start", mounts=[bind])
        self.mountinfo.remove(bind)  # after a reboot: the bind mount and docker come up after the controller
        self.docker_up = [False, False, True]
        later = lambda: (self.mountinfo.append(bind) if bind not in self.mountinfo and self.now >= 20 else None)  # noqa: E731
        checked = []
        ctl = self.controller(Runner(self.root), mounts=lambda: (later(), list(self.mountinfo))[1])
        rep = {"ok": False, "checks": []}
        self.assertEqual(ctl.execute(check=lambda: checked.append(self.now) or rep), study_run.PREFLIGHT)
        names = [e["event"] for e in self.events()]
        self.assertEqual(names[-4:], ["start", "waiting-for-host", "host-ready", "preflight"])
        self.assertGreaterEqual(checked[0], 20)
        self.docker_up = [False]
        ctl = self.controller(Runner(self.root), host_wait=60)
        self.assertEqual(ctl.execute(check=lambda: rep), study_run.HOST_NOT_READY)  # restarted, not a preflight failure
        self.assertEqual([e["event"] for e in self.events()][-2:], ["waiting-for-host", "host-not-ready"])
        self.assertEqual(self.events()[-1]["exit_code"], study_run.HOST_NOT_READY)

    def test_interrupt_cleans_up_agent_sessions_and_containers_of_its_stages(self):
        for stage in ("C", "discovery"):
            write_checkpoint(self.root, stage)
        runner = Runner(self.root, checkpoint={"A": False, "B": False}, codes={"A": [-15], "B": [-15]})
        seen = []
        self.orphan_list = [{"pid": 77, "pgid": 77, "kind": "agent"}]
        ctl = self.controller(runner)
        ctl.orphans = lambda since=None: seen.append(since) or ([] if since is None else self.orphan_list)
        runner.on_wait = lambda proc: ctl.forward(signal.SIGTERM) if not ctl.interrupted else None
        self.assertEqual(ctl.execute(), study_run.INTERRUPTED)
        self.assertEqual(seen[-1], ctl.started_at)
        self.assertIn((77, signal.SIGTERM), self.killed)
        self.assertEqual(self.events()[-1]["event"], "interrupt-cleanup")

    def test_a_content_leak_stops_the_run_right_after_the_stage_that_leaked(self):
        """Decision D9: scanned after every stage; the arm named is void and nothing later is started."""
        scans = []

        def finish(proc):
            if proc.stage == "leaks":
                dirty = len(scans) == 1  # clean after C, a content hit after discovery
                scans.append(dirty)
                (self.rundir / "results").mkdir(exist_ok=True)
                (self.rundir / "results/leaks.json").write_text(json.dumps({
                    "content_hits": 2 if dirty else 0, "suspect_hits": 1,
                    "arms": {"C": {"clean": True, "counts": {"blocked": 3}},
                             "discovery": {"clean": not dirty, "counts": {"blocked": 0}}}}))
        runner = Runner(self.root, codes={"leaks": [0, 3]})
        runner.on_wait = finish
        self.assertEqual(self.controller(runner).execute(extras=["leaks", "results"]), study_run.DECISION)
        self.assertEqual([p.stage for p in runner.started], ["C", "leaks", "discovery", "leaks"])
        events = self.events()
        first = next(e for e in events if e["event"] == "leak-scan")
        self.assertEqual((first["stage"], first["content_hits"], first["blocked"]), ("C", 0, 3))
        last = events[-1]
        self.assertEqual((last["event"], last["stage"], last["void"], last["after"]),
                         ("needs-decision", "leaks", ["discovery"], "discovery"))
        self.assertTrue((self.rundir / "results/leaks-after-C.json").exists())
        self.assertTrue((self.rundir / "results/leaks-after-discovery.json").exists())

    def test_leak_content_ends_with_needs_decision_after_the_results(self):
        for stage in study_run.STAGES:
            write_checkpoint(self.root, stage)

        def scan(proc):
            if proc.stage == "leaks":
                (self.rundir / "results").mkdir(exist_ok=True)
                (self.rundir / "results/leaks.json").write_text(json.dumps(
                    {"content_hits": 2, "arms": {"B": {"clean": False}, "A": {"clean": True}}}))
        runner = Runner(self.root, codes={"leaks": [3]})
        runner.on_wait = scan
        self.assertEqual(self.controller(runner).execute(extras=["leaks", "results"]), study_run.DECISION)
        self.assertEqual([p.stage for p in runner.started], ["leaks", "results"])
        last = self.events()[-1]
        self.assertEqual((last["event"], last["stage"], last["arms"]), ("needs-decision", "leaks", ["B"]))


if __name__ == "__main__":
    unittest.main()
