"""OS-level isolation of a study's agent sessions (decision D9).

With "isolation": {"mode": "bwrap"} in the study config, every agent CLI a stage starts (hopt.agents.ask) runs in a
bubblewrap mount namespace in which what its arm must not read does not exist. Instructions and the leak scan
(hopt.study_leaks) stay; this makes a wandering search or a mistaken path harmless before it happens.

What a session of each stage sees (everything else below is an empty folder):
  C          <root>/C
  discovery  <root>/discovery
  A          <root>/discovery (it resumes that session and workspace) and <root>/A
  B          <root>/B and the frozen packet, read-only
  assess     only the anonymous output it judges (its cwd)
  audit      <root>/anonymous-grouping and <root>/anonymous-audit
plus, for every stage: the session's own cwd and the folders HOpt hands it (--add-dir), the pinned target checkout
(read-only), the hopt/ package of the HOpt checkout (read-only, for hopt.package_check), and whatever the config
lists under isolation.expose.

Hidden from every session:
  - the rest of the run dir (the study root's parent: other arms, stage logs, controller.jsonl, results, config),
  - the rest of the HOpt checkout (docs, knowledge, evidence, tests, .git),
  - ~/hopt-ga-work except the session's own workspace and its arm's own package-check area,
  - ~/.config/hopt (the provider key) and ~/.config/gh (GitHub credentials: no agent queries upstream),
  - every path the config lists under isolation.hide (earlier studies, development checkouts),
  - other arms' Claude Code state: transcripts, file history, shell snapshots, todos and task output are kept per arm
    under <root>/.isolation/<arm>/ and mounted over ~/.claude/<name> and /tmp/claude-<uid>,
  - other arms' scratch files: /tmp, /var/tmp and /dev/shm are per arm too (the pilot's sessions left records and
    patches in /tmp); what HOpt hands a session from there (its cwd, --add-dir) stays visible,
  - other processes (a private pid namespace and /proc), so /proc/<pid>/root and /proc/<pid>/cwd of a session of
    another arm cannot be walked.

Not closed, and said so in the pre-registration: the network stays open (the agent needs the model API, the
metering proxy and package registries), and a session with an unrestricted shell that can reach the Docker daemon
could mount any host path into a container. Both need a deliberate act that the leak scan looks for; neither is how
the pilot's cross-arm read happened.

Setup on Ubuntu 24.04 (kernel.apparmor_restrict_unprivileged_userns=1): apt-get install bubblewrap, and an AppArmor
profile that lets /usr/bin/bwrap create its user namespace (docs/experiment-hardening/runbook.md has it). check()
verifies both without spending anything."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess

VISIBLE = {"C": ("C",), "discovery": ("discovery",), "A": ("discovery", "A"), "B": ("B", "packet:ro"),
           "assess": (), "audit": ("anonymous-grouping", "anonymous-audit")}
STORE = {"C": "C", "discovery": "discovery", "A": "discovery", "B": "B", "assess": "assess", "audit": "audit"}
CLAUDE_STATE = ("projects", "file-history", "session-env", "shell-snapshots", "todos", "tasks", "plans", "debug",
                "paste-cache")
SECRETS = (".config/hopt", ".config/gh")
WORK = "hopt-ga-work"
CHECKS_ENV = "HOPT_PACKAGE_CHECK_ROOT"
_active = None


class SandboxUnavailable(RuntimeError):
    """The configured isolation cannot be set up on this host; no agent is started without it."""


def _real(path):
    return os.path.realpath(os.path.expanduser(str(path)))


def _under(path, top):
    return path == top or path.startswith(top.rstrip("/") + "/")


def mount_table(text=None):
    """[(device, root within the filesystem, mount point)] of this process (/proc/self/mountinfo)."""
    if text is None:
        try:
            text = Path("/proc/self/mountinfo").read_text()
        except OSError:
            return []
    unescape = lambda value: value.encode().decode("unicode_escape") if "\\" in value else value  # noqa: E731
    rows = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) > 5 and "-" in parts:
            rows.append((parts[2], unescape(parts[3]), unescape(parts[4])))
    return rows


def aliases(path, mounts):
    """Other paths under which files at or below `path` are mounted too. A bind mount shows one folder in two
    places; hiding one place must hide the other (the pilot's arm folders were bind mounts from the data volume)."""
    def inside(target):
        return [m for m in mounts if _under(target, m[2])]
    holders = inside(path)
    if not holders:
        return []
    device, root, target = max(holders, key=lambda m: len(m[2]))
    held = [(device, os.path.normpath(os.path.join(root, os.path.relpath(path, target))))]
    held += [(m[0], m[1]) for m in mounts if m[2] != path and _under(m[2], path)]  # mounts below the path
    found = set()
    for device, sub in held:
        for other, other_root, other_target in mounts:
            if other != device:
                continue
            if _under(sub, other_root):  # that mount shows a folder containing ours
                alias = os.path.normpath(os.path.join(other_target, os.path.relpath(sub, other_root)))
            elif _under(other_root, sub):  # that mount shows a part of ours
                alias = other_target
            else:
                continue
            if not _under(alias, path):
                found.add(alias)
    return sorted(found)


def policy(cfg, stage, checkout=None, home=None, mounts=None):
    """The isolation of one stage's agent sessions, or None when the config asks for none. Paths are real paths."""
    spec = cfg.get("isolation") or {}
    mode = spec.get("mode", "none")
    if mode == "none":
        return None
    if mode != "bwrap":
        raise ValueError(f"isolation.mode must be \"bwrap\" or \"none\", not {mode!r}")
    if stage not in VISIBLE:
        raise ValueError(f"no isolation is defined for stage {stage!r}")
    home = _real(home or Path.home())
    root = _real(cfg["root"])
    checkout = _real(checkout or Path(__file__).resolve().parent.parent)
    store = os.path.join(root, ".isolation", STORE[stage])
    zone = f"{hashlib.sha256(root.encode()).hexdigest()[:12]}-{STORE[stage]}"
    checks = os.path.join(home, WORK, "package-check", zone)
    masks = [os.path.dirname(root) if spec.get("run_dir", True) else root, checkout, os.path.join(home, WORK),
             *(os.path.join(home, name) for name in SECRETS), *(_real(p) for p in spec.get("hide", []))]
    table = mount_table() if mounts is None else mounts
    masks += [alias for mask in list(masks) for alias in aliases(mask, table)]
    visible = [(os.path.join(root, name.split(":")[0]), name.endswith(":ro")) for name in VISIBLE[stage]]
    visible += [(_real(cfg["repo"]), True), (os.path.join(checkout, "hopt"), True), (checks, False)]
    visible += [(_real(p), False) for p in spec.get("expose", [])]
    state = [(os.path.join(store, "claude", name), os.path.join(home, ".claude", name)) for name in CLAUDE_STATE]
    state += [(os.path.join(store, "scratch", name), target)
              for name, target in (("tmp", "/tmp"), ("var-tmp", "/var/tmp"), ("shm", "/dev/shm"))]
    state.append((os.path.join(store, "tmp"), f"/tmp/claude-{os.getuid()}"))
    return {"mode": mode, "stage": stage, "root": root, "masks": sorted(set(masks)), "visible": visible,
            "state": state, "env": {CHECKS_ENV: checks}, "bwrap": spec.get("bwrap", "bwrap"),
            "empty": os.path.join(store, "empty")}


def activate(value):
    """Set (or clear, with None) the isolation every later agents.ask of this process uses. One stage, one process."""
    global _active
    _active = value
    return value


def active():
    return _active


def env():
    """What an isolated session's environment gains: its arm's own package-check area."""
    return dict(_active["env"]) if _active else {}


def _mask(path, empty="/dev/null"):
    """Hide a path: an empty folder over a folder, an empty file over a file; nothing for what does not exist."""
    if os.path.isdir(path):
        return ["--tmpfs", path]
    if os.path.exists(path):
        return ["--ro-bind", empty, path]
    return []


def arguments(value, cwd=None, add_dirs=(), session_dir=None, executable=None):
    """The bwrap arguments for one session. Deeper paths are mounted later, so the most specific rule wins; among
    rules for one path a mask comes first and a read-only bind is never replaced by a writable one."""
    protected = {path for path, read_only in value["visible"] if read_only}
    binds = dict(value["visible"])
    covered = [*value["masks"], *(target for _, target in value["state"])]  # what a mount of ours takes away
    for path in (cwd, *add_dirs, session_dir, executable):
        if path is not None:
            path = _real(path)
            if any(_under(path, mask) for mask in covered):
                binds.setdefault(path, path in protected)
    steps = [(mask, 0, _mask(mask, value.get("empty", "/dev/null"))) for mask in value["masks"]]
    steps += [(path, 1, ["--ro-bind" if read_only else "--bind", path, path]) for path, read_only in binds.items()
              if os.path.exists(path)]
    steps += [(target, 2, ["--bind", source, target]) for source, target in value["state"]]
    args, done = ["--dev-bind", "/", "/", "--unshare-pid", "--proc", "/proc"], []
    for path, kind, step in sorted(steps, key=lambda s: (s[0].count("/"), len(s[0]), s[1])):
        above = [(p, k) for p, k in done if _under(path, p) and p != path]
        # A mask inside a mask would only draw the hidden folder's skeleton (bwrap creates its mount point).
        if not step or kind == 0 and above and max(above, key=lambda a: len(a[0]))[1] == 0:
            continue
        args += step
        done.append((path, kind))
    return args + (["--chdir", str(cwd)] if cwd is not None else [])


def prepare(value):
    """Create the folders the session's mounts need: the arm's state folders and its package-check area."""
    for source, target in value["state"]:
        os.makedirs(source, exist_ok=True)
        if not os.path.isdir(target):
            try:
                os.makedirs(target, exist_ok=True)
            except PermissionError:
                if target not in ("/tmp", "/var/tmp", "/dev/shm"):
                    raise
    if value.get("empty") and not os.path.exists(value["empty"]):
        os.makedirs(os.path.dirname(value["empty"]), exist_ok=True)
        open(value["empty"], "a").close()
    os.makedirs(value["env"][CHECKS_ENV], exist_ok=True)


def wrap(command, cwd=None, add_dirs=(), session_dir=None, share_session=False):
    """The command that runs `command` inside the active isolation; the command itself when none is active.
    share_session: the CLI reads and writes files in its session folder (Codex), so it is mounted too."""
    value = _active
    if value is None:
        return list(command)
    prepare(value)
    executable = shutil.which(command[0]) or command[0]
    return [value["bwrap"], *arguments(value, cwd, add_dirs, session_dir if share_session else None,
                                       os.path.realpath(executable)), "--", *command]


def describe(value):
    """What is recorded next to a session: enough to see afterwards that it ran isolated, and how."""
    return {"mode": value["mode"], "stage": value["stage"], "masks": value["masks"],
            "visible": [[path, read_only] for path, read_only in value["visible"]]}


def reach(command, path):
    """What a path was inside the sandbox a recorded launch command set up: "real" (the host's own file), "own" (the
    arm's private copy of a state folder), or "hidden". The last mount at or above the path decides, as in bwrap."""
    path, found, args = _real(path), "real", list(command)
    args = args[1:args.index("--")] if "--" in args else args[1:]
    i = 0
    while i < len(args):
        if args[i] == "--tmpfs" and i + 1 < len(args):
            if _under(path, _real(args[i + 1])):
                found = "hidden"
            i += 2
        elif args[i] in ("--bind", "--ro-bind", "--dev-bind") and i + 2 < len(args):
            source, target = _real(args[i + 1]), _real(args[i + 2])
            if _under(path, target):
                empty_mask = args[i] == "--ro-bind" and os.path.basename(source) == "empty" and "/.isolation/" in source
                found = "hidden" if source == "/dev/null" or empty_mask else "real" if source == target else "own"
            i += 3
        else:
            i += 1
    return found


def check(value, run=subprocess.run, docker=True):
    """Raise SandboxUnavailable unless a sandbox with this policy starts, hides the masks and (docker=True) keeps
    Docker reachable. Free: it starts `sh` and `docker version`, never an agent."""
    if shutil.which(value["bwrap"]) is None:
        raise SandboxUnavailable(f"{value['bwrap']} is not installed (apt-get install bubblewrap)")
    prepare(value)
    probe = next((m for m in value["masks"] if os.path.isdir(m) and os.listdir(m)), None)
    script = (f"test -z \"$(ls -A {json.dumps(probe)} 2>/dev/null | head -1)\" || exit 41; " if probe else "") \
        + ("docker version --format ok >/dev/null 2>&1 || exit 42" if docker else "true")
    args = [a for step in ([["--dev-bind", "/", "/", "--unshare-pid", "--proc", "/proc"]]
                           + [_mask(m, value.get("empty", "/dev/null")) for m in value["masks"]]) for a in step]
    try:
        done = run([value["bwrap"], *args, "--", "sh", "-c", script], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as error:
        raise SandboxUnavailable(f"bwrap could not start: {type(error).__name__}: {error}") from error
    if done.returncode == 41:
        raise SandboxUnavailable(f"a masked folder is still readable inside the sandbox: {probe}")
    if done.returncode == 42:
        raise SandboxUnavailable("the Docker daemon is not reachable from inside the sandbox (DOCKER_HOST)")
    if done.returncode:
        raise SandboxUnavailable(
            f"bwrap exited {done.returncode}: {done.stderr.strip()[-300:]} (on Ubuntu 24.04 install the AppArmor "
            "profile for /usr/bin/bwrap from docs/experiment-hardening/runbook.md)")
