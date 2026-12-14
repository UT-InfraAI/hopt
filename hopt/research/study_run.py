"""Run one harness's three-arm study end to end, unattended and resumable (replaces the pilot's sequence.sh).

  [wait for docker and mounts when resuming] -> preflight -> C -> discovery -> verify packet -> A + B (concurrently;
  --sequential-ab: A then B) -> assess -> audit -> leak scan (<run dir>/results/leaks.json) -> results (pre-gate)

Each stage is a child `python3 -u -m hopt.study STAGE CONFIG --key-file PATH` in its own process group, logging to
<run dir>/<stage>.log (run dir: the parent of cfg["root"], or --logs). A stage with its checkpoint is skipped, so
running the same command again after a crash or reboot continues from the first unfinished stage. Before any stage
starts, agent sessions or stages of this study still alive from an earlier run stop the controller (--kill-orphans
terminates them and removes this study's leftover containers). While a stage runs, free space on the study root's,
~/hopt-ga-work's and the docker data-root's filesystems is polled every 60 s; below --disk-floor-gb the stage is
stopped (it resumes).
A production stage that closed after an infrastructure stop, accounting refusals, account-level API errors or a
version drift, and a leak scan with a content hit, end the run with `needs-decision` (preregistration section 5);
--proceed-with-stopped-arms covers only the stops that exist when the controller starts (logged). A discovery whose
agent turn was interrupted is never resumed: `needs-decision` before it would start. Events go to
<run dir>/controller.jsonl. Exit: 0 done, 1 a stage failed, 2 preflight failed, 3 another controller holds the lock or
the setup is unusable, 4 disk/mount guard stopped it, 5 accounting needs reconciliation, 6 needs a decision, 7 a stage
stopped for an operator (resumable), 8 orphans of an earlier run alive, 9 docker or mounts not up after
--host-wait-seconds (systemd restarts it), 70 controller error, 130 interrupted.
  python3 -m hopt.study_run CONFIG --key-file PATH [--through audit|assess|B] [--sequential-ab] [--skip-preflight]
      [--accept-version-change] [--proceed-with-stopped-arms] [--kill-orphans] [--retries N] [--min-free-gb 30]
      [--disk-floor-gb 5] [--host-wait-seconds 600] [--logs DIR] [--dry-run] [--print-systemd-unit]"""

import argparse
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import time
import traceback

from hopt import ROOT
from hopt.research import preflight

STAGES = ("C", "discovery", "A", "B", "assess", "audit")
CLOSED = ("C", "discovery", "A", "B")
THROUGH = ("B", "assess", "audit")
EXTRAS = {"leaks": "hopt.study_leaks", "results": "hopt.study_results"}
SCRUB = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "DOCKER_CONTEXT")
SUMMARY = ("status", "spent", "caps", "cap_bound", "stop", "elapsed_seconds", "active_seconds", "paused_seconds",
           "ceilings_hit", "refusals", "account_errors", "rounds", "stopped_by", "version_drift_during_stage")
FAILED, PREFLIGHT, LOCKED, GUARD, RECONCILE, DECISION, OPERATOR_STOP, ORPHANS, HOST_NOT_READY = 1, 2, 3, 4, 5, 6, 7, 8, 9
ERROR, INTERRUPTED = 70, 130
NO_RESTART = (FAILED, PREFLIGHT, LOCKED, GUARD, RECONCILE, DECISION, OPERATOR_STOP, ORPHANS, INTERRUPTED)
LEAK_CONTENT = 3  # hopt.study_leaks exit code for a content hit: a decision, not a crash
ASSESS_DONE = ("assessment-private/identity.json", "assessment-private/claim-accuracy.json",
               "anonymous-audit/items.json", "assessment-private/audit-key.json")  # _packets writes the last two last
OPERATOR = re.compile(r"\bOperatorStop\b")
SKIP_DIRS = ("node_modules", ".git", ".isolation")
RECONCILE_HELP = ("reconcile by hand: `python3 -m hopt.meter reconcile LEDGER [--unknown-at-bound]` for orphaned "
                  "reservations, then `python3 -m hopt.study STAGE CONFIG --finalize-only` to close the stage with known "
                  "accounting")
RERUN_RULE = ("preregistration section 5: a stage cut short by infrastructure, version drift or unknown accounting may "
              "be re-run from scratch only when that is decided and logged (who, when, why) before its outputs are "
              "inspected for outcomes; a re-run replaces the whole arm (discovery: discovery, A and B together) and the "
              "discarded run is kept. To keep the arm as it is, run again with --proceed-with-stopped-arms (logged).")
OPERATOR_HELP = ("the stage stopped for a person (OperatorStop: the API account or the meter needs attention, or "
                 "SIGTERM); it is resumable: fix the cause (`python3 -m hopt.meter reconcile LEDGER "
                 "[--unknown-at-bound]` for the meter), then run the same command again")


def read(path):
    return json.loads(Path(path).read_text())


def _json(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def done(root, stage):
    """Whether a stage left its complete checkpoint (every file parses). Extras have none and always run."""
    root = Path(root)
    if stage in CLOSED:
        return _json(root / stage / "stage.json") is not None
    if stage == "assess":
        return all(_json(root / name) is not None for name in ASSESS_DONE)
    if stage == "audit":
        return _json(root / "human-adjudication-packet.json") is not None
    return False


def stop_reasons(root, stage):
    """Why a closed production stage needs a decision before assess (empty when it does not)."""
    data = _json(Path(root) / stage / "stage.json") or {}
    reasons = []
    if data.get("stopped_by"):
        reasons.append(f"stopped by {data['stopped_by']} (infrastructure, not a ceiling)")
    refused = (data.get("refusals") or {}).get("accounting") or 0
    if refused:
        reasons.append(f"{refused} accounting refusal(s)")
    if data.get("account_errors"):
        reasons.append(f"{data['account_errors']} account-level API error(s) (key, permission, credit or spend limit)")
    if data.get("version_drift_during_stage"):
        reasons.append("HOpt version changed while the stage ran: " + json.dumps(data["version_drift_during_stage"])[:200])
    return reasons


def available_extras():
    return [name for name, module in EXTRAS.items() if importlib.util.find_spec(module) is not None]


def plan(cfg, through="audit", extras=()):
    """[{stage, run, why}] in order; extras only when running through audit."""
    root = Path(cfg["root"])
    stages = list(STAGES[:STAGES.index(through) + 1]) + (list(extras) if through == "audit" else [])
    out = []
    for stage in stages:
        if done(root, stage):
            status = read(root / stage / "stage.json").get("status") if stage in CLOSED else "done"
            out.append({"stage": stage, "run": False, "why": f"checkpoint exists ({status})"})
        elif stage == "discovery" and interrupted_discovery(root):
            out.append({"stage": stage, "run": True, "why": "interrupted after its agent turn started: needs a decision"})
        elif stage in CLOSED and (root / stage).exists():
            out.append({"stage": stage, "run": True, "why": "started earlier without a checkpoint: resumes"})
        else:
            out.append({"stage": stage, "run": True, "why": "always runs" if stage in EXTRAS else "not started"})
    return out


def groups(steps, sequential=False):
    """Stages to launch together: A and B share a group unless sequential."""
    out = []
    for step in steps:
        if step["stage"] == "B" and not sequential and out and out[-1] == ["A"]:
            out[-1].append("B")
        else:
            out.append([step["stage"]])
    return out


def child_env(environ):
    env = {k: v for k, v in environ.items() if k not in SCRUB}
    if not env.get("DOCKER_HOST"):
        raise ValueError("DOCKER_HOST is not set; export DOCKER_HOST=unix://$XDG_RUNTIME_DIR/hopt-rootless/docker.sock")
    env["DISABLE_AUTOUPDATER"] = "1"
    return env


def command(stage, config, key, accept=False, rundir=None):
    if stage == "leaks":
        out = ["--out", str(Path(rundir) / "results" / "leaks.json"), "--run-dir", str(rundir)] if rundir else []
        return [sys.executable, "-u", "-m", EXTRAS[stage], str(config), *out]
    if stage == "results":  # never unblinded by the controller: the human gates come first
        out = ["--out", str(Path(rundir) / "results")] if rundir else []
        return [sys.executable, "-u", "-m", EXTRAS[stage], str(config), *out, "--pre-gate"]
    return [sys.executable, "-u", "-m", "hopt.study", stage, str(config), "--key-file", str(key),
            *(["--accept-version-change"] if accept else [])]


def summary(root, stage):
    data = _json(Path(root) / stage / "stage.json") if stage in CLOSED else None
    return {k: data[k] for k in SUMMARY if k in data} if data else {}


def mount_key(m):
    return (m["target"], m.get("root"), m.get("fstype"))


def interrupted_discovery(root):
    from hopt import study
    return study.interrupted_discovery(root)


def verify_packet(root):
    from hopt import three_arm
    three_arm.verify_packet(Path(root) / "packet", read(Path(root) / "discovery/stage.json")["packet_sha256"])


# --------------------------------------------------------------------------------------------- orphans of a run

def _alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


def _group_alive(pgid):
    """Whether any process of the group is left. An isolated session's recorded pid is its bwrap launcher, which can
    be gone while the CLI inside still runs."""
    try:
        os.killpg(int(pgid), 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


def _proc_start(pid):
    """Wall-clock start of a process (Linux /proc), or None."""
    try:
        ticks = int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19])
        boot = next(int(line.split()[1]) for line in Path("/proc/stat").read_text().splitlines()
                    if line.startswith("btime "))
        return boot + ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError, StopIteration):
        return None


def _proc_list():
    out = []
    for entry in Path("/proc").iterdir() if Path("/proc").is_dir() else []:
        if entry.name.isdigit():
            try:
                out.append((int(entry.name), (entry / "cmdline").read_bytes().decode(errors="replace").split("\0")))
            except OSError:
                continue
    return out


def agent_orphans(root, alive=_alive, started=_proc_start, getpgid=os.getpgid, since=None, group_alive=_group_alive):
    """Agent sessions of this study still running: a process.json without elapsed_seconds whose process (checked
    against its recorded start, so a reused pid is never taken) still leads its own process group; or, for an
    isolated session (sandbox.json beside it) whose launcher is gone, whose process group still has members."""
    out = []
    for folder, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        if "process.json" not in files:
            continue
        info = _json(Path(folder) / "process.json")
        if not isinstance(info, dict) or info.get("elapsed_seconds") is not None:
            continue
        pid, pgid, began = info.get("pid"), info.get("pgid") or info.get("pid"), info.get("started_at")
        if not isinstance(pid, int) or (since is not None and (began or 0) < since):
            continue
        if not alive(pid):
            if "sandbox.json" in files and group_alive(pgid):
                out.append({"pid": pid, "pgid": pgid, "kind": "agent", "where": os.path.relpath(folder, root)})
            continue
        at = started(pid)
        if at is not None and isinstance(began, (int, float)) and not began - 5 <= at <= began + 120:
            continue
        try:
            if getpgid(pid) != pgid:
                continue
        except OSError:
            continue
        out.append({"pid": pid, "pgid": pgid, "kind": "agent", "where": os.path.relpath(folder, root)})
    return out


def stage_orphans(config, own=(), listing=_proc_list):
    """`python3 -m hopt.study STAGE <this config>` processes not started by this controller."""
    config, out = os.path.realpath(config), []
    for pid, argv in listing():
        if pid == os.getpid() or pid in own or "-m" not in argv:
            continue
        at = argv.index("-m")
        if argv[at + 1:at + 2] == ["hopt.study"] and any(a and os.path.realpath(a) == config for a in argv[at + 2:]):
            out.append({"pid": pid, "pgid": pid, "kind": "stage", "stage": (argv[at + 2:at + 3] or ["?"])[0]})
    return out


def study_suffixes(root, depth=3):
    """Container-tag suffixes this study's paths produce (loop._tag, three_arm.root_suffix: sha256 of a resolved
    folder, 12 hex digits): the root and every folder up to `depth` below it."""
    root, found = Path(root).resolve(), set()
    for folder, dirs, _ in os.walk(root):
        level = len(Path(folder).relative_to(root).parts)
        dirs[:] = [] if level >= depth else [d for d in dirs if d not in SKIP_DIRS]
        found.add(hashlib.sha256(str(Path(folder)).encode()).hexdigest()[:12])
    return found


def _docker(env):
    def run(args):
        try:
            done_ = subprocess.run(["docker", *args], capture_output=True, text=True, env=env, timeout=120,
                                   stdin=subprocess.DEVNULL)
            return done_.returncode, (done_.stdout + done_.stderr).strip()
        except (OSError, subprocess.TimeoutExpired) as error:
            return 127, str(error)
    return run


class Controller:
    def __init__(self, cfg, config, key, rundir, env, popen=subprocess.Popen, killpg=os.killpg, out=print,
                 min_free_gb=30, retries=0, accept=False, free=None, mounts=None, verify=verify_packet, cwd=ROOT,
                 proceed=False, kill_orphans=False, disk_floor_gb=5, work_root=None, sleep=time.sleep,
                 clock=time.monotonic, docker=None, docker_ok=None, orphans=None, host_wait=600, watch_seconds=60,
                 poll_seconds=1.0, alive=_alive):
        self.cfg, self.config, self.key, self.rundir, self.env = cfg, Path(config), Path(key), Path(rundir), env
        self.root = Path(cfg["root"])
        self.popen, self.killpg, self.out, self.verify, self.cwd = popen, killpg, out, verify, cwd
        self.min_free_gb, self.retries, self.accept = min_free_gb, retries, accept
        self.free = free or (lambda path: preflight.Host().free(path))
        self.mounts = mounts or (lambda: preflight.Host().mounts())
        self.proceed, self.kill_orphans, self.disk_floor_gb = proceed, kill_orphans, disk_floor_gb
        self.work_root = Path(work_root) if work_root else Path.home() / preflight.WORK_ROOT
        self.sleep, self.clock, self.alive = sleep, clock, alive
        self.docker = docker or _docker(env)
        self.docker_ok = docker_ok or (lambda: self.docker(["info", "--format", "{{.ServerVersion}}"])[0] == 0)
        # after an interrupt (since=...) only agent sessions our own, already awaited, stages started
        self.orphans = orphans or (lambda since=None: agent_orphans(self.root, since=since)
                                   + ([] if since else stage_orphans(self.config, own=set(self.live))))
        self.host_wait, self.watch_seconds, self.poll_seconds = host_wait, watch_seconds, poll_seconds
        self.live, self.interrupted, self.offsets = {}, None, {}
        self.expected, self.accept_group, self.covered, self.docker_root = [], None, {}, None
        self.started_at = time.time()

    def event(self, event, stage=None, **fields):
        row = {"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "event": event, "stage": stage,
               "pid": fields.pop("pid", os.getpid()), **fields}
        self.rundir.mkdir(parents=True, exist_ok=True)
        with (self.rundir / "controller.jsonl").open("a") as f:
            f.write(json.dumps(row, default=str) + "\n")
        extra = " ".join(f"{k}={json.dumps(v, default=str)}" for k, v in fields.items() if k not in ("mounts", "plan"))
        self.out(f"{row['time']} {event}{' ' + stage if stage else ''} {extra}"[:400].rstrip())
        return row

    def earlier_start(self):
        """The first `start` event an earlier controller recorded, or None."""
        log = self.rundir / "controller.jsonl"
        for line in log.read_text().splitlines() if log.exists() else []:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("event") == "start":
                return row
        return None

    def record_mounts(self):
        """Mounts the study depends on now, plus any an earlier controller recorded (lost on a reboot)."""
        now = preflight.study_mounts(self.root, self.mounts())
        earlier = (self.earlier_start() or {}).get("mounts") or []
        seen = {mount_key(m) for m in now}
        self.expected = now + [m for m in earlier if mount_key(m) not in seen]
        return self.expected

    def gone_mounts(self):
        present = {mount_key(m) for m in self.mounts()}
        return [m["target"] for m in self.expected if mount_key(m) not in present]

    def guard(self):
        """A reason to stop before a stage: too little disk, or a mount the study root depends on is gone."""
        here = preflight.existing(self.root)
        free = self.free(here)
        if free < self.min_free_gb * preflight.GB:
            return f"{free / preflight.GB:.1f} GB free at {here}, below {self.min_free_gb} GB"
        gone = self.gone_mounts()
        if gone:
            return f"mount(s) gone: {', '.join(gone)}; data would land on the wrong disk"
        return None

    def floor(self):
        """A reason to stop a running stage: the study root's, the work root's or the docker data-root's filesystem below
        the hard floor."""
        if self.docker_root is None:
            rc, text = self.docker(["info", "--format", "{{.DockerRootDir}}"])
            last = (text.splitlines() or [""])[-1].strip() if not rc else ""
            self.docker_root = last if last.startswith("/") else ""
        for path in (self.root, self.work_root, *([self.docker_root] if self.docker_root else [])):
            here = preflight.existing(path)
            free = self.free(here)
            if free < self.disk_floor_gb * preflight.GB:
                return f"{free / preflight.GB:.1f} GB free at {here}, below the {self.disk_floor_gb} GB floor"
        return None

    def wait_for_host(self, resuming):
        """After a reboot docker and the bind mounts may come up after the controller: wait (bounded) before judging."""
        if not resuming:
            return True
        deadline, waited = self.clock() + self.host_wait, False
        while True:
            missing = ([] if self.docker_ok() else ["docker daemon"]) + [f"mount {m}" for m in self.gone_mounts()]
            if not missing:
                if waited:
                    self.event("host-ready")
                return True
            if self.clock() >= deadline:
                self.event("host-not-ready", missing=missing, waited_seconds=self.host_wait, exit_code=HOST_NOT_READY,
                           help="the controller exits; systemd restarts it (RestartSec) to wait again")
                return False
            if not waited:
                self.event("waiting-for-host", missing=missing, up_to_seconds=self.host_wait)
                waited = True
            self.sleep(10)

    def terminate(self, found):
        """SIGTERM each orphan's process group, then SIGKILL what is still alive after 10 s."""
        own = os.getpgid(0)
        groups_ = sorted({p["pgid"] for p in found if p["pgid"] != own})
        for sig in (signal.SIGTERM, signal.SIGKILL):
            for pgid in groups_:
                try:
                    self.killpg(pgid, sig)
                except (ProcessLookupError, PermissionError):
                    pass
            for _ in range(20):
                if sig == signal.SIGKILL or not any(self.alive(p["pid"]) for p in found):
                    break
                self.sleep(0.5)
            if not any(self.alive(p["pid"]) for p in found):
                break

    def remove_containers(self):
        rc, names = self.docker(["ps", "-a", "--format", "{{.Names}}"])
        if rc:
            return []
        suffixes = study_suffixes(self.root)
        mine = [n for n in names.split() if n.startswith("hopt-") and any(s in n for s in suffixes)]
        if mine:
            self.docker(["rm", "-f", *mine])
        return mine

    def orphan_check(self):
        found = self.orphans()
        if not found:
            return 0
        pids = [p["pid"] for p in found]
        if not self.kill_orphans:
            self.event("orphans", pids=pids, processes=found,
                       help="processes of an earlier run of this study are still alive (two writers in one arm); "
                            "stop them or run again with --kill-orphans")
            return ORPHANS
        self.terminate(found)
        self.event("orphans-killed", pids=pids, processes=found, containers=self.remove_containers())
        return 0

    def cleanup(self):
        """After an interrupt: agent sessions the stages started (own sessions survive their stage) and containers."""
        found = self.orphans(since=self.started_at)
        if found:
            self.terminate(found)
        containers = self.remove_containers()
        if found or containers:
            self.event("interrupt-cleanup", pids=[p["pid"] for p in found], containers=containers)

    def forward(self, sig, frame=None):
        self.interrupted = sig
        for pid in list(self.live):
            try:
                self.killpg(pid, sig)
            except (ProcessLookupError, PermissionError):
                pass

    def start(self, stage, accept):
        cmd = command(stage, self.config, self.key, accept, self.rundir)
        path = self.rundir / f"{stage}.log"
        with path.open("ab") as log:
            log.write(f"=== {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} controller {os.getpid()}: "
                      f"{shlex.join(cmd)}\n".encode())
            log.flush()
            self.offsets[stage] = log.tell()
            proc = self.popen(cmd, cwd=str(self.cwd), env=self.env, stdin=subprocess.DEVNULL, stdout=log,
                              stderr=subprocess.STDOUT, start_new_session=True)
        self.live[proc.pid] = proc
        self.event("stage-start", stage, child=proc.pid, command=cmd)
        return proc

    def log_tail(self, stage, lines=20):
        try:
            with (self.rundir / f"{stage}.log").open("rb") as log:
                log.seek(self.offsets.get(stage, 0))
                return log.read().decode(errors="replace").splitlines()[-lines:]
        except OSError:
            return []

    def wait_all(self, procs):
        """Await every stage; every watch_seconds check the disk floor and stop the stages below it."""
        codes, floor_hit, last = {}, None, self.clock()
        while True:
            for stage, proc in procs.items():
                if stage not in codes:
                    code = proc.poll()
                    if code is not None:
                        codes[stage] = code
                        self.live.pop(proc.pid, None)
            if len(codes) == len(procs):
                return codes, floor_hit
            if floor_hit is None and self.clock() - last >= self.watch_seconds:
                last = self.clock()
                floor_hit = self.floor()
                if floor_hit:
                    running = [s for s in procs if s not in codes]
                    self.event("disk-floor", ",".join(running), reason=floor_hit)
                    for stage in running:
                        try:
                            self.killpg(procs[stage].pid, signal.SIGTERM)
                        except (ProcessLookupError, PermissionError):
                            pass
            self.sleep(self.poll_seconds)

    def run_group(self, stages):
        """Launch the stages together and await every one; retry only those that left no checkpoint."""
        attempts, pending = {s: 0 for s in stages}, list(stages)
        if self.accept and self.accept_group is None and set(stages) & set(STAGES):
            self.accept_group = tuple(stages)  # an accepted drift re-baselines version.json: only the first launch
        while pending:
            if self.interrupted:
                self.event("interrupted", signal=int(self.interrupted))
                return INTERRUPTED
            reason = self.guard()
            if reason:
                self.event("guard-stop", pending[0], reason=reason)
                return GUARD
            accept = self.accept_group == tuple(stages)
            procs = {s: self.start(s, accept and s in STAGES) for s in pending}
            codes, floor_hit = self.wait_all(procs)
            for s, code in codes.items():
                self.event("stage-exit", s, child=procs[s].pid, exit_code=code, checkpoint=done(self.root, s),
                           **summary(self.root, s))
            if self.interrupted:
                self.event("interrupted", signal=int(self.interrupted))
                self.cleanup()
                return INTERRUPTED
            if floor_hit:
                self.event("guard-stop", ",".join(pending), reason=floor_hit, resumable=True)
                return GUARD
            ok = lambda s: codes[s] == 0 or (s == "leaks" and codes[s] == LEAK_CONTENT)  # noqa: E731
            failed = [s for s in codes if not ok(s) or (s not in EXTRAS and not done(self.root, s))]
            operator = [s for s in failed if s in STAGES and not done(self.root, s) and codes[s] != 0
                        and (OPERATOR.search("\n".join(self.log_tail(s, 200))) or codes[s] in (-signal.SIGTERM, 143))]
            retry = [s for s in failed if s not in operator and codes[s] != 0 and not done(self.root, s)
                     and attempts[s] < self.retries]
            crashed = [s for s in failed if s not in operator and s not in retry]
            if crashed:
                self.event("stopped", ",".join(crashed), reason="stage failed" if all(codes[s] for s in crashed)
                           else "stage exited without its checkpoint", logs=[str(self.rundir / f"{s}.log") for s in crashed])
                return FAILED
            if operator:  # resumable, never retried here: a person acts first
                for s in operator:
                    self.event("operator-stop", s, exit_code=codes[s], log_tail=self.log_tail(s), help=OPERATOR_HELP)
                return OPERATOR_STOP
            for s in retry:
                attempts[s] += 1
                self.event("retry", s, attempt=attempts[s], of=self.retries)
            pending = retry
        return 0

    def decision(self):
        """needs-decision when a closed production stage was cut short (preregistration section 5)."""
        flagged = {s: r for s, r in self.stops().items() if self.covered.get(s) != r}  # proceeded at start: covered
        if not flagged:
            return 0
        self.event("needs-decision", ",".join(flagged), arms=flagged, rule=RERUN_RULE)
        return DECISION

    def stops(self):
        return {s: r for s in CLOSED if (r := stop_reasons(self.root, s))}

    def leak_decision(self, after=None):
        """needs-decision when the scan found a content hit: the arms it names are void (preregistration section 4)
        until a person applies the re-run rule. after: the stages that had just run (the scan runs after each)."""
        path = self.rundir / "results" / "leaks.json"
        scan = _json(path)
        if after and scan is not None:  # keep each scan: the next one overwrites leaks.json
            kept = self.rundir / "results" / f"leaks-after-{after.replace(',', '+')}.json"
            kept.write_text(path.read_text())
            self.event("leak-scan", after, content_hits=scan.get("content_hits"), suspect_hits=scan.get("suspect_hits"),
                       blocked=sum((row.get("counts") or {}).get("blocked", 0) for row in (scan.get("arms") or {}).values()),
                       file=str(kept))
        if scan and scan.get("content_hits"):
            dirty = sorted(a for a, row in (scan.get("arms") or {}).items() if not row.get("clean", True))
            self.event("needs-decision", "leaks", content_hits=scan["content_hits"], arms=dirty, void=dirty,
                       file=str(path), **({"after": after} if after else {}),
                       rule="preregistration sections 4 and 5: an arm with a content leak is void and is a re-run "
                            "cause; decide and log before reading outcomes")
            return DECISION
        return 0

    def execute(self, through="audit", sequential=False, extras=(), check=None):
        steps = plan(self.cfg, through, extras)
        resuming = self.earlier_start() is not None or any((self.root / s).exists() for s in CLOSED)
        self.event("start", plan=steps, mounts=self.record_mounts(), through=through, sequential_ab=sequential,
                   config=str(self.config), resuming=resuming)
        if not self.wait_for_host(resuming):
            return HOST_NOT_READY  # a host slow to come up after a reboot: systemd restarts the controller
        if self.proceed:  # covers the stops that exist now, never one that appears later in this run
            self.covered = self.stops()
            self.event("proceed-with-stopped-arms", ",".join(self.covered) or None, arms=self.covered, rule=RERUN_RULE)
        if check is not None:
            rep = check()
            failed = [c["id"] for c in rep["checks"] if c["status"] == "fail"]
            self.event("preflight", ok=rep["ok"], failed=failed,
                       warned=[c["id"] for c in rep["checks"] if c["status"] == "warn"])
            if not rep["ok"]:
                return PREFLIGHT
        todo = {s["stage"] for s in steps if s["run"]}
        for step in steps:
            if not step["run"]:
                self.event("skip", step["stage"], why=step["why"], **summary(self.root, step["stage"]))
        verified = False
        for group in groups(steps, sequential):
            group = [s for s in group if s in todo]
            if not group:
                continue
            if set(group) & set(STAGES):
                code = self.decision() or self.orphan_check()
                if code:
                    return code
            if group == ["discovery"] and (why := interrupted_discovery(self.root)):
                self.event("needs-decision", "discovery", reason=why, rule=RERUN_RULE)
                return DECISION
            if {"A", "B"} & set(group) and not verified:
                try:
                    self.verify(self.root)
                except Exception as error:
                    self.event("packet-invalid", "discovery", error=f"{type(error).__name__}: {error}")
                    return FAILED
                self.event("packet-verified", "discovery")
                verified = True
            if group == ["assess"]:
                open_ = {s: summary(self.root, s).get("status") for s in CLOSED}
                bad = {s: v for s, v in open_.items() if v != "closed"}
                if bad:
                    self.event("needs-reconcile", "assess", statuses=bad, help=RECONCILE_HELP)
                    return RECONCILE
            code = self.run_group(group)
            if code:
                return code
            # Decision D9: scan for cross-arm reads after every stage, before the next one spends anything. The
            # scan after the last stage is the plan's own "leaks" step.
            if "leaks" in extras and set(group) & set(STAGES) and not (group == ["audit"] and "leaks" in todo):
                code = self.run_group(["leaks"]) or self.leak_decision(after=",".join(group))
                if code:
                    return code
        code = self.decision() or (self.leak_decision() if "leaks" in todo else 0)
        if code:
            return code
        self.event("finished", through=through)
        return 0


def docker_unit(docker_host):
    """The user unit of the rootless daemon behind DOCKER_HOST (…/hopt-rootless/docker.sock), or None."""
    match = re.fullmatch(r"unix://.*/(hopt-rootless)/docker\.sock", docker_host or "")
    return f"{match.group(1)}-docker.service" if match else None


def systemd_unit(args, env):
    runtime = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    docker = env.get("DOCKER_HOST") or f"unix://{runtime}/hopt-rootless/docker.sock"
    cmd = [sys.executable, "-u", "-m", "hopt.study_run", str(args.config.resolve()), "--key-file",
           str(args.key_file.resolve()), "--through", args.through, "--retries", str(args.retries),
           "--min-free-gb", str(args.min_free_gb), "--disk-floor-gb", str(args.disk_floor_gb),
           *(["--data-volume", args.data_volume] if args.data_volume else []),
           *(["--sequential-ab"] if args.sequential_ab else []),
           *(["--logs", str(args.logs.resolve())] if args.logs else [])]
    path = os.pathsep.join([str(Path.home() / ".local/bin"), *[p for p in env.get("PATH", "").split(os.pathsep)
                                                                if p and p != str(Path.home() / ".local/bin")]])
    try:
        root = str(Path(read(args.config)["root"]).resolve())
    except (OSError, ValueError, KeyError):
        root = None
    unit = docker_unit(docker)
    mounts = [m for m in (root, args.data_volume, str(Path.home() / preflight.WORK_ROOT)) if m]
    return "\n".join([
        "[Unit]", f"Description=HOpt three-arm study controller ({Path(args.config).resolve().parent.name})",
        *([f"After={unit}", f"Wants={unit}"] if unit else []), f"RequiresMountsFor={' '.join(mounts)}",
        "StartLimitIntervalSec=3600", "StartLimitBurst=3", "",
        "[Service]", "Type=simple", f"WorkingDirectory={ROOT}",
        f"Environment={shlex.quote('PATH=' + path)}", f"Environment={shlex.quote('DOCKER_HOST=' + docker)}",
        "Environment=DISABLE_AUTOUPDATER=1", "UnsetEnvironment=ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN DOCKER_CONTEXT",
        f"ExecStart={shlex.join(cmd)}",
        "Restart=on-failure", "RestartSec=300",
        f"RestartPreventExitStatus={' '.join(map(str, NO_RESTART))}",
        "KillMode=control-group", "TimeoutStopSec=1800", "LimitNOFILE=65536", "",
        "[Install]", "WantedBy=default.target", ""])


def main(argv=None, environ=None, out=print):
    parser = argparse.ArgumentParser(prog="python3 -m hopt.study_run")
    parser.add_argument("config", type=Path)
    parser.add_argument("--key-file", type=Path, required=True)
    parser.add_argument("--through", choices=THROUGH, default="audit")
    parser.add_argument("--sequential-ab", action="store_true")
    parser.add_argument("--skip-preflight", action="store_true")
    parser.add_argument("--accept-version-change", action="store_true",
                        help="passed only to the first stage group this invocation launches")
    parser.add_argument("--proceed-with-stopped-arms", action="store_true",
                        help="continue past arms cut short by infrastructure, accounting refusals or drift (logged)")
    parser.add_argument("--kill-orphans", action="store_true",
                        help="terminate this study's agent sessions/stages left alive by an earlier run")
    parser.add_argument("--retries", type=int, default=0)
    parser.add_argument("--min-free-gb", type=float, default=30)
    parser.add_argument("--disk-floor-gb", type=float, default=5)
    parser.add_argument("--host-wait-seconds", type=float, default=600)
    parser.add_argument("--data-volume", default=None, help="optional dedicated data volume mount point")
    parser.add_argument("--logs", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--print-systemd-unit", action="store_true")
    args = parser.parse_args(argv)
    environ = os.environ if environ is None else environ
    if args.print_systemd_unit:
        out(systemd_unit(args, environ))
        return 0
    try:
        cfg = read(args.config)
        rundir = (args.logs or Path(cfg["root"]).resolve().parent).resolve()
    except (OSError, ValueError, KeyError) as error:
        out(f"unusable config {args.config}: {type(error).__name__}: {error}")
        return LOCKED
    extras = available_extras()
    if args.dry_run:
        out(f"run dir {rundir}; preflight {'skipped' if args.skip_preflight else 'first'}"
            + ("" if environ.get("DOCKER_HOST") else "; DOCKER_HOST unset: a real run would refuse to start"))
        steps = plan(cfg, args.through, extras)
        for group in groups(steps, args.sequential_ab):
            for step in (s for s in steps if s["stage"] in group):
                together = " (with " + "+".join(g for g in group if g != step["stage"]) + ")" if len(group) > 1 else ""
                out(f"{'RUN ' if step['run'] else 'SKIP'} {step['stage']}{together}: {step['why']}")
        for stage in CLOSED:
            if stop_reasons(cfg["root"], stage):
                out(f"DECIDE {stage}: {'; '.join(stop_reasons(cfg['root'], stage))}")
        missing = [e for e in EXTRAS if e not in extras]
        if missing and args.through == "audit":
            out(f"not available: {', '.join(missing)}")
        return 0
    try:
        env = child_env(environ)
    except ValueError as error:
        out(str(error))
        return LOCKED
    rundir.mkdir(parents=True, exist_ok=True)
    lock = (rundir / "controller.lock").open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        out(f"another controller holds {rundir / 'controller.lock'}")
        return LOCKED
    config, key = args.config.resolve(), args.key_file.resolve()
    ctl = Controller(cfg, config, key, rundir, env, out=out, min_free_gb=args.min_free_gb, retries=args.retries,
                     accept=args.accept_version_change, proceed=args.proceed_with_stopped_arms,
                     kill_orphans=args.kill_orphans, disk_floor_gb=args.disk_floor_gb,
                     host_wait=args.host_wait_seconds)
    fresh = not any(done(cfg["root"], s) for s in STAGES)
    stages = [s for s in STAGES[:STAGES.index(args.through) + 1]]
    check = None if args.skip_preflight else lambda: preflight.report(
        [config], key, host=preflight.Host(env=env), data_volume=args.data_volume,
        min_free_gb=60 if fresh else args.min_free_gb, stages=stages, resume=True,
        accept_change=args.accept_version_change)
    old = {s: signal.signal(s, ctl.forward) for s in (signal.SIGTERM, signal.SIGINT)}
    try:
        return ctl.execute(args.through, args.sequential_ab, extras, check)
    except Exception as error:
        ctl.forward(signal.SIGTERM)
        for proc in list(ctl.live.values()):
            proc.wait()
        ctl.live.clear()
        ctl.event("controller-error", error=f"{type(error).__name__}: {error}", traceback=traceback.format_exc())
        try:
            ctl.cleanup()
        except Exception:
            pass
        return ERROR
    finally:
        for s, handler in old.items():
            signal.signal(s, handler)
        lock.close()


if __name__ == "__main__":
    sys.exit(main())
