"""Freeze and verify what a study runs: HOpt code, config, target commit and tree, agent, CLIs and images.

The first stage writes <root>/version.json; every later stage compares its own snapshot with it and refuses a drift
(VersionDrift) unless the change is accepted (--accept-version-change). An accepted drift re-baselines version.json to
the new snapshot (history with the old and new values in version-changes.json), so later stages compare with it.
Protocol-defining fields (NEVER_ACCEPTED) are never accepted: changing them means a new study root. Every stage start
and end appends one line to stage-versions.jsonl (phase, accepted, refused, differences)."""

import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import time

CHECKOUT = Path(__file__).resolve().parent.parent  # the checkout that contains the hopt package
# What the pipeline reads at runtime from the checkout: the code (prompts, kit and the Dockerfiles in containers.py),
# the rulebook and cases, the harness list and optional local evidence.
TREE = ("hopt", "knowledge", "docs/findings.md", "evidence", "harnesses.json")
LOCAL_INPUTS = ("docs/findings.md", "evidence/ledger.json")
DIFFED = TREE  # untracked files that count
CLIS = ("claude", "codex")
MACHINE = ("opencode_state", "production")  # agent keys that are machine paths, not configuration
COMPARED = ("hopt.commit", "hopt.diff_sha256", "hopt.tree_sha256", "config_sha256", "target.commit", "agent",
            "replay_models", "replay_fallback", "ceiling", "assessment_api_usd", "assessment_api_usd_per_item",
            "assessment_not_judged_after")
NEVER_ACCEPTED = ("target.commit", "agent", "replay_models", "replay_fallback", "ceiling", "assessment_api_usd", "assessment_api_usd_per_item",
                  "assessment_not_judged_after")
REBASED = ("hopt", "config_sha256", "target", "agent", "replay_models", "replay_fallback", "ceiling", "assessment_api_usd",
           "assessment_api_usd_per_item", "assessment_not_judged_after", "python", "cli")
CLEAN = hashlib.sha256(b"").hexdigest()  # the git status digest of a target without tracked modifications
PROBE_TIMEOUT, GIT_TIMEOUT = 15, 120


class VersionDrift(RuntimeError):
    def __init__(self, differences):
        self.differences = list(differences)
        super().__init__("study version differs from the frozen version.json: " + "; ".join(self.differences))


class VersionProblems(RuntimeError):
    def __init__(self, problems):
        self.problems = list(problems)
        super().__init__("cannot freeze the study version: " + "; ".join(self.problems))


class Problem(str):
    """A problem text; acceptable=False when --accept-version-change cannot accept it."""
    def __new__(cls, text, acceptable=True):
        value = super().__new__(cls, text)
        value.acceptable = acceptable
        return value


def probe(argv, timeout=PROBE_TIMEOUT):
    """Stripped stdout of a CLI or Docker version probe; None when the binary is missing, fails or hangs."""
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def _git(repo, *args):
    try:
        done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, timeout=GIT_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _content(path):
    """Bytes that identify one hashed entry; never raises. A directory (a nested repository or submodule) is its
    files outside .git."""
    try:
        if path.is_symlink():
            return b"symlink:" + os.fsencode(os.readlink(path))
        if path.is_dir():
            rows = sorted([str(p.relative_to(path)), _sha(_content(p))] for p in path.rglob("*")
                          if ".git" not in p.relative_to(path).parts and (p.is_symlink() or p.is_file()))
            return b"dir:" + json.dumps(rows).encode()
        return path.read_bytes() if path.exists() else b"<missing>"
    except OSError as error:
        return f"<unreadable: {error.errno}>".encode()


def _names(output):
    return sorted({name.rstrip("/") for name in (output or b"").decode(errors="surrogateescape").split("\0") if name})


def hopt_state(checkout=None):
    """The HOpt checkout: commit, uncommitted diff (with untracked files that git does not ignore) and a tree hash of
    the files under TREE, including optional local inputs even when ignored by Git."""
    checkout = Path(checkout or CHECKOUT)
    commit = _git(checkout, "rev-parse", "HEAD")
    diff = _git(checkout, "diff", "HEAD", "--binary")
    tracked = _git(checkout, "ls-files", "-z", "--", *TREE)
    untracked = _names(_git(checkout, "ls-files", "-z", "--others", "--exclude-standard", "--", *TREE))
    if tracked is not None:
        local = {name for name in LOCAL_INPUTS if (checkout / name).is_file()}
        untracked = sorted(set(untracked) | (local - set(_names(tracked))))
    digest = hashlib.sha256(diff or b"")
    for name in untracked:
        digest.update(b"\0" + name.encode(errors="surrogateescape") + b"\0" + _content(checkout / name))
    if tracked is None:  # not a git checkout: every file under TREE
        names = sorted(str(p.relative_to(checkout)) for top in TREE for p in (
            [checkout / top] if (checkout / top).is_file() else (checkout / top).rglob("*"))
            if p.is_file() and "__pycache__" not in p.parts)
    else:
        names = sorted({*_names(tracked), *untracked})
    rows = [[name, _sha(_content(checkout / name))] for name in names]
    known = commit is not None and diff is not None
    return {"commit": commit.decode().strip() if commit else None, "dirty": not known or bool(diff or untracked),
            "diff_sha256": digest.hexdigest() if known else None, "tree_sha256": _sha(json.dumps(rows).encode())}


def needed_clis(cfg):
    from hopt import study
    return sorted({*CLIS, study.production_agent(cfg).get("cli", "claude"),
                   dict(cfg.get("assessor", study.AGENT)).get("cli", "claude")})


def docker_state():
    listed = probe(["docker", "images", "--no-trunc", "--format", "{{.Repository}}:{{.Tag}} {{.ID}}"])
    images = None if listed is None else dict(sorted(
        line.split()[:2] for line in listed.splitlines() if line.startswith("hopt-") and len(line.split()) >= 2))
    return {"server": probe(["docker", "version", "--format", "{{.Server.Version}}"]), "images": images}


def snapshot(cfg):
    from hopt import study
    repo = cfg.get("repo")
    head = _git(repo, "rev-parse", "HEAD") if repo else None
    status = _git(repo, "status", "--porcelain", "--untracked-files=no") if head else None
    return {"hopt": hopt_state(),
            "config_sha256": _sha(json.dumps(cfg, sort_keys=True, separators=(",", ":")).encode()),
            "target": {"repo": repo, "commit": head.decode().strip() if head else None,
                       "status_sha256": None if status is None else _sha(status)},
            "agent": {k: v for k, v in study.production_agent(cfg).items() if k not in MACHINE},
            "replay_models": list(study.REPLAY_MODELS), "replay_fallback": study.REPLAY_FALLBACK,
            "ceiling": study._ceiling(cfg),
            "assessment_api_usd": cfg.get("assessment_api_usd", study.ASSESSMENT_API_USD),
            "assessment_api_usd_per_item": cfg.get("assessment_api_usd_per_item", study.ASSESSMENT_API_USD_PER_ITEM),
            "assessment_not_judged_after": cfg.get("assessment_not_judged_after", study.NOT_JUDGED_AFTER),
            "python": platform.python_version(),
            "cli": {name: probe([name, "--version"]) for name in needed_clis(cfg)},
            "docker": docker_state()}


def _docker_problem(snap):
    docker = snap.get("docker") or {}
    if docker.get("server") is None or docker.get("images") is None:
        return Problem("the docker daemon is unreachable (`docker version` reports no server); every stage but audit "
                       "needs it", acceptable=False)
    return None


def problems(cfg, snap=None, docker=True):
    """What is wrong before the first freeze; an empty list means the version can be frozen. docker: the stage needs
    the docker daemon (every stage but audit and a finalize-only closeout). A Problem that is not acceptable cannot be
    accepted with --accept-version-change."""
    snap = snap or snapshot(cfg)
    found, head = [], snap["target"]["commit"]
    if head is None:
        found.append(Problem(f"target {cfg.get('repo')} is not a readable git checkout", False))
    if not cfg.get("commit"):
        found.append(Problem("config has no commit: pin the target commit the study runs on", False))
    elif head and cfg["commit"] != head:
        found.append(Problem(f"config commit {cfg['commit']} is not the target HEAD {head}", False))
    if head:
        status = _git(cfg["repo"], "status", "--porcelain", "--untracked-files=no")
        if status is None or status.strip():
            found.append(Problem("target checkout has tracked modifications" if status is not None
                                 else "could not read the target checkout status"))
    hopt = snap["hopt"]
    if hopt["commit"] is None:
        found.append(Problem(f"HOpt code at {CHECKOUT} is not a readable git checkout", False))
    elif hopt["dirty"] and not cfg.get("allow_dirty_hopt"):
        found.append(Problem(f"HOpt checkout has uncommitted changes (diff_sha256 {hopt['diff_sha256']}); commit "
                             "them or set allow_dirty_hopt"))
    if not cfg.get("hopt_base_commit"):
        found.append(Problem("config has no hopt_base_commit: pin the HOpt commit every harness study runs", False))
    elif hopt["commit"] and cfg["hopt_base_commit"] != hopt["commit"]:
        found.append(Problem(f"config hopt_base_commit {cfg['hopt_base_commit']} is not the HOpt HEAD "
                             f"{hopt['commit']}", False))
    found += [Problem(f"{name} CLI is missing (`{name} --version` failed)") for name, v in snap["cli"].items()
              if v is None]
    if docker and (problem := _docker_problem(snap)):
        found.append(problem)
    return found


def _get(value, dotted):
    for part in dotted.split("."):
        value = value.get(part) if isinstance(value, dict) else None
    return value


def _seen(frozen):
    """The first image id seen for every hopt-* tag; a version.json frozen before images_seen starts from its images."""
    docker = frozen.get("docker") or {}
    return dict(docker.get("images_seen") or docker.get("images") or {})


def differences(frozen, current):
    """Human-readable differences on the fields that must not drift, and tracked modifications of the target (a
    clean tree is expected at every stage start)."""
    out = [f"{field}: {json.dumps(_get(frozen, field))} -> {json.dumps(_get(current, field))}"
           for field in COMPARED if _get(frozen, field) != _get(current, field)]
    minor = lambda snap: ".".join(str(snap.get("python") or "").split(".")[:2])  # noqa: E731
    if minor(frozen) != minor(current):
        out.append(f"python: {frozen.get('python')} -> {current.get('python')}")
    old, new = frozen.get("cli") or {}, current.get("cli") or {}
    out += [f"cli.{name}: {json.dumps(old.get(name))} -> {json.dumps(new.get(name))}"
            for name in sorted({*old, *new}) if old.get(name) != new.get(name)]
    # A tag seen before with another id is a drift; a tag that disappeared is not (it is rebuilt and then compared).
    seen, new = _seen(frozen), _get(current, "docker.images") or {}
    out += [f"docker.images_seen.{tag}: {seen[tag]} -> {new[tag]}" for tag in sorted(seen)
            if tag in new and new[tag] != seen[tag]]
    status, repo = _get(current, "target.status_sha256"), _get(current, "target.repo")
    if status is not None and status != CLEAN:
        out.append(f"target.status: {repo} has tracked modifications (git status sha256 {status}); a crashed sequential "
                   "Executor can leave the target dirty: restore the tracked files to the pinned commit before "
                   "running, or accept it with --accept-version-change")
    return out


def _save(path, value):
    pending = path.with_suffix(path.suffix + ".tmp")
    pending.write_text(json.dumps(value, indent=2) + "\n")
    pending.replace(path)


def _line(root, line):
    with (Path(root) / "stage-versions.jsonl").open("a") as stream:
        stream.write(json.dumps(line) + "\n")


def _rebaseline(root, frozen, snap, stage, now, found, kind):
    """version.json becomes the accepted snapshot; version-changes.json keeps the old and new values."""
    new = {**frozen, **{key: snap[key] for key in REBASED if key in snap},
           "docker": {**(frozen.get("docker") or {}), "images_seen": {**_seen(frozen), **(snap["docker"]["images"] or {})}},
           "baseline": {"time": now, "stage": stage}}
    new.pop("frozen_by_finalize_only", None)
    keys = [key for key in (*REBASED, "docker") if frozen.get(key) != new.get(key)]
    changes = Path(root) / "version-changes.json"
    log = json.loads(changes.read_text()) if changes.exists() else []
    _save(changes, log + [{"time": now, "stage": stage, "kind": kind, "differences": list(found),
                           "old": {key: frozen.get(key) for key in keys}, "new": {key: new.get(key) for key in keys},
                           "snapshot": snap}])
    _save(Path(root) / "version.json", new)
    return new


def ensure(cfg, root, stage, accept_change=False, *, snap=None, strict=True, docker=False):
    """Freeze the version on the first call, verify it on every later one (see the module docstring); returns the
    frozen version.json. strict=False (a finalize-only closeout, which starts no work) freezes despite problems and
    marks the freeze frozen_by_finalize_only; the next strict stage then re-checks problems() and refuses unless
    accepted. docker: the stage needs the docker daemon. Safe under concurrent stages: one lock covers it all."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    snap = snap or snapshot(cfg)
    now = time.time()
    line = {"time": now, "phase": "start", "stage": stage, "hopt_commit": snap["hopt"]["commit"],
            "tree_sha256": snap["hopt"]["tree_sha256"], "pid": os.getpid(), "images": snap["docker"]["images"],
            "differences": [], "accepted": False, "refused": False}
    with (root / "version.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = root / "version.json"
        try:
            frozen = json.loads(path.read_text()) if path.exists() else None
            confirm = frozen is not None and strict and frozen.get("frozen_by_finalize_only")
            found = list(problems(cfg, snap, docker=docker)) if frozen is None or confirm else \
                [p for p in [docker and _docker_problem(snap)] if p]
            if found:
                line["problems"] = found
            if found and strict and (not accept_change or not all(getattr(p, "acceptable", True) for p in found)):
                line["refused"] = True
                raise VersionProblems(found)
            if frozen is None:
                frozen = {"frozen_at": now, "frozen_by_stage": stage, **snap,
                          "docker": {**snap["docker"], "images_seen": dict(snap["docker"]["images"] or {})}}
                if found:
                    frozen["problems_at_freeze"] = list(found)
                if not strict:
                    frozen["frozen_by_finalize_only"] = True
                line["accepted"] = bool(found) and strict
                _save(path, frozen)
                return frozen
            found = differences(frozen, snap)
            line["differences"] = found
            if any(d.split(":")[0] in NEVER_ACCEPTED for d in found) or found and not accept_change:
                line["refused"] = True
                raise VersionDrift(found)
            if found or confirm and line.get("problems"):
                line["accepted"] = True
                return _rebaseline(root, frozen, snap, stage, now, [*line.get("problems", []), *found],
                                   "accepted-drift" if found else "accepted-finalize-only-problems")
            images = snap["docker"]["images"] or {}
            if confirm or set(images) - set(_seen(frozen)):
                frozen = {**frozen, "docker": {**frozen["docker"], "images_seen": {**images, **_seen(frozen)}}}
                if confirm:
                    frozen.pop("frozen_by_finalize_only")
                    frozen["confirmed_by_stage"] = stage
                _save(path, frozen)
            return frozen
        finally:
            _line(root, line)


def record_end(root, stage, start):
    """When a stage ends, compare the HOpt part of the snapshot with its start (start: the start snapshot's hopt).
    Appends a phase "end" line and returns the differences; never raises (a closeout must not fail on it)."""
    try:
        now = hopt_state()
        found = [f"hopt.{key}: {json.dumps(start.get(key))} -> {json.dumps(now.get(key))}"
                 for key in ("commit", "diff_sha256", "tree_sha256") if start.get(key) != now.get(key)]
        with (Path(root) / "version.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            _line(root, {"time": time.time(), "phase": "end", "stage": stage, "hopt_commit": now["commit"],
                         "tree_sha256": now["tree_sha256"], "pid": os.getpid(), "differences": found,
                         "accepted": False, "refused": False})
        return found
    except (OSError, ValueError, KeyError, TypeError):
        return []
