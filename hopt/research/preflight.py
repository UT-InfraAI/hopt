"""Check that this machine is ready for an unattended three-arm study, before it starts (hopt.study, hopt.study_run).

Read-only and free: no API call, no agent session, no image pull, nothing written except stdout and --out. Each check
yields {id, status: pass|warn|fail|skip|manual, detail, fix}; the exit status is 0 only when no check fails.
  python3 -m hopt.preflight CONFIG [CONFIG...] --key-file PATH [--json] [--out FILE] [--data-volume PATH]
      [--min-free-gb 60] [--min-root-free-gb 15] [--stages C,discovery,A,B,assess,audit] [--resume]

Storage: each study root, ~/hopt-ga-work (HOpt's work root: loop explore workspaces and package-check clones) and each
target checkout must live on the mounted data volume (one filesystem, so copy-on-write clones stay cheap); the free
space a filesystem needs is the sum over the configs on it of max(--min-free-gb, 8 x the target checkout's size)."""

import argparse
import importlib
import json
import os
from pathlib import Path
import re
import resource
import shutil
import subprocess
import sys
import types

from hopt import ROOT

GB = 1 << 30
STAGES = ("C", "discovery", "A", "B", "assess", "audit")
CLOSED = ("C", "discovery", "A", "B")
REQUIRED = ("root", "harness", "repo", "language", "goal", "commit", "hopt_base_commit")
CEILING_KEYS = ("sub_usd", "api_usd", "seconds", "rounds", "completion_reserve_api_usd")
RESERVE = "completion_reserve_api_usd"  # may be 0, and must stay below api_usd (hopt.study.loop_split)
PROTOCOL = ("agent", "ceiling", "assessment_api_usd", "assessment_api_usd_per_item", "assessment_not_judged_after",
            "replay_models")  # plus seeds == []; never the target commit
TARGET_FACTOR = 8  # 3 executor checkouts + rerun + replication + production per loop arm, plus assess clones
WORK_ROOT = "hopt-ga-work"
SECRET_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
DOCKER_ROOT_MIN_GB = 15
DEPS_DIRS = {"pnpm-lock.yaml": "node_modules", "package-lock.json": "node_modules", "yarn.lock": "node_modules",
             "bun.lock": "node_modules", "bun.lockb": "node_modules", "uv.lock": ".venv"}


def _run(cmd, env, timeout=60):
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=timeout, stdin=subprocess.DEVNULL)
        return done.returncode, (done.stdout + done.stderr).rstrip()
    except (OSError, subprocess.TimeoutExpired) as error:
        return 127, f"{type(error).__name__}: {error}"


class Host:
    """Everything the checks read from the machine; tests replace attributes with fakes."""

    def __init__(self, env=None, home=None, etc="/etc", proc="/proc", hopt_root=ROOT):
        self.env = dict(os.environ if env is None else env)
        self.home = Path(home or self.env.get("HOME") or Path.home())
        self.etc, self.proc, self.hopt_root = Path(etc), Path(proc), Path(hopt_root)
        self.python = sys.version_info[:3]
        self.free = lambda path: shutil.disk_usage(path).free
        self.dev = lambda path: os.stat(path).st_dev
        self.ismount = os.path.ismount
        self.size = tree_size
        self.nofile = lambda: resource.getrlimit(resource.RLIMIT_NOFILE)[0]
        self.sandbox = _sandbox_problem
        self.load = lambda: (os.getloadavg()[0], os.cpu_count() or 1)

    def run(self, cmd, timeout=60):
        return _run(cmd, self.env, timeout)

    def text(self, path):
        try:
            return Path(path).read_text()
        except OSError:
            return None

    def mounts(self):
        return parse_mountinfo(self.text(self.proc / "self/mountinfo") or "")

    def fstab(self):
        return parse_fstab(self.text(self.etc / "fstab") or "")


def _sandbox_problem(cfg, hopt_root):
    """Why the configured isolation cannot be set up here, or None. Starts a shell in the sandbox, never an agent."""
    from hopt import sandbox
    try:
        sandbox.check(sandbox.policy(cfg, "C", checkout=hopt_root))
    except (sandbox.SandboxUnavailable, ValueError, KeyError) as error:
        return str(error)
    return None


def tree_size(path):
    """Bytes a checkout occupies (du-style: allocated blocks, hard links once, symlinks not followed)."""
    total, seen = 0, set()
    for folder, dirs, files in os.walk(path):
        for name in files + dirs:
            try:
                st = os.lstat(os.path.join(folder, name))
            except OSError:
                continue
            if (st.st_dev, st.st_ino) not in seen:
                seen.add((st.st_dev, st.st_ino))
                total += st.st_blocks * 512
    return total


def check(id, status, detail, fix="", config=None):
    return {"id": id, "status": status, "detail": detail, "fix": fix, **({"config": str(config)} if config else {})}


def _unescape(text):
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), text)


def parse_mountinfo(text):
    out = []
    for line in text.splitlines():
        left, _, right = line.partition(" - ")
        fields, rest = left.split(), right.split()
        if len(fields) >= 5:
            out.append({"target": _unescape(fields[4]), "root": _unescape(fields[3]),
                        "fstype": rest[0] if rest else "", "source": _unescape(rest[1]) if len(rest) > 1 else ""})
    return out


def parse_fstab(text):
    return {os.path.normpath(_unescape(line.split()[1])) for line in text.splitlines()
            if line.strip() and not line.lstrip().startswith("#") and len(line.split()) >= 2}


def _inside(path, top):
    path, top = str(path), str(top).rstrip("/") or "/"
    return path == top or path.startswith(top if top == "/" else top + "/")


def containing(path, mounts):
    """The mount a path lives on: the last-mounted entry with the longest target that holds it."""
    best = None
    for m in mounts:
        if _inside(path, m["target"]) and (best is None or len(m["target"]) >= len(best["target"])):
            best = m
    return best


def study_mounts(root, mounts):
    """The mounts a study root depends on: the one holding it plus every mount at or below it."""
    root = os.path.realpath(root)
    held = containing(root, mounts)
    below = [m for m in mounts if _inside(m["target"], root)]
    return ([held] if held and held not in below else []) + below


def existing(path):
    path = Path(os.path.realpath(path))
    while not path.exists() and path != path.parent:
        path = path.parent
    return str(path)


def flatten(data, prefix=""):
    if isinstance(data, dict):
        out = {}
        for key, value in data.items():
            out.update(flatten(value, f"{prefix}{key}."))
        return out
    return {prefix.rstrip("."): data}


def study_version():
    try:
        return importlib.import_module("hopt.study_version")
    except Exception:
        return None


def default_ceiling():
    """The study's default ceiling (hopt.study.CEILING), or {} if it is unavailable."""
    try:
        return dict(importlib.import_module("hopt.study").CEILING)
    except Exception:
        return {}


def default_assessor():
    """The judge's agent config when a study config names none (hopt.study.AGENT), or None if it is unavailable."""
    try:
        return importlib.import_module("hopt.study").AGENT
    except Exception:
        return None


# ---------------------------------------------------------------------------------------------------------- checks

def _json(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def check_version(items, host, snaps, accept_change=False):
    out, sv = [], study_version()
    if sv is None:
        out.append(check("version.snapshot", "skip", "skipped: study_version unavailable",
                         "install a HOpt version with hopt/study_version.py"))
    else:
        for path, cfg in items:
            try:
                snaps[path] = sv.snapshot(cfg)
                problems = sv.problems(cfg, snaps[path])
            except Exception as error:
                out.append(check("version.problems", "fail", f"{type(error).__name__}: {error}", "", path))
                continue
            out.append(check("version.problems", "fail" if problems else "pass",
                             "; ".join(problems) or "no config/target/HOpt problems", "fix the listed problems", path))
    git = ["git", "-C", str(host.hopt_root)]
    rc, head = host.run([*git, "rev-parse", "HEAD"])
    rc2, status = host.run([*git, "status", "--porcelain", "--untracked-files=normal"])
    if rc or rc2:
        out.append(check("version.clean", "fail", f"HOpt checkout {host.hopt_root} is not a git commit: {head or status}",
                         "run from a git checkout of HOpt"))
    else:
        lines = [line for line in status.splitlines() if line.strip()]
        dirty = [line for line in lines if not line.startswith("??") or re.match(r"\?\? (hopt|tests)/", line)]
        other = len(lines) - len(dirty)
        allowed = bool(items) and all(cfg.get("allow_dirty_hopt") for _, cfg in items)
        out.append(check("version.clean", ("warn" if allowed else "fail") if dirty else "pass",
                         (f"{len(dirty)} uncommitted change(s): " + ", ".join(d[3:] for d in dirty[:8])) if dirty else
                         f"clean at {head[:12]}" + (f" ({other} untracked file(s) outside hopt/ and tests/)" if other else ""),
                         "commit the HOpt changes before the study freezes its version"))
    bases = {cfg.get("hopt_base_commit") for _, cfg in items}
    if items:
        problems = ([f"{len(bases)} distinct hopt_base_commit values across {len(items)} configs"] if len(bases) > 1 else [])
        problems += ["a config has no hopt_base_commit"] if None in bases or "" in bases else []
        problems += [f"hopt_base_commit {b[:12]} is not the HOpt HEAD {head[:12]}" for b in sorted(bases - {None, ""})
                     if not (rc or rc2) and b != head]
        out.append(check("version.base-commit", "fail" if problems else "pass",
                         "; ".join(problems) or f"every config pins hopt_base_commit {head[:12]} (the HOpt HEAD)",
                         "set hopt_base_commit in every config to the HOpt commit the study runs (git rev-parse HEAD)"))
    current = next((s["hopt"] for s in snaps.values() if isinstance(s.get("hopt"), dict)), None)
    if current is None and sv is not None and hasattr(sv, "hopt_state"):
        try:
            current = sv.hopt_state()
        except Exception:
            current = None
    for path, cfg in items:
        frozen = Path(cfg.get("root", "")) / "version.json"
        if not cfg.get("root") or not frozen.exists():
            continue
        saved = (_json(frozen) or {}).get("hopt") or {}
        if current is None:
            out.append(check("version.frozen-hopt", "skip", "current HOpt tree unknown: study_version unavailable", "", path))
            continue
        diff = [f"{k}: {str(saved.get(k))[:12]} -> {str(current.get(k))[:12]}" for k in ("commit", "tree_sha256")
                if saved.get(k) != current.get(k)]
        out.append(check("version.frozen-hopt", ("warn" if accept_change else "fail") if diff else "pass",
                         (f"{frozen} froze another HOpt: " + ", ".join(diff)) if diff else
                         f"{frozen} froze this HOpt commit and tree",
                         "run every harness study from the HOpt commit and tree its version.json froze", path))
    for path, cfg in items:
        frozen = Path(cfg.get("root", "")) / "version.json"
        if path not in snaps or not cfg.get("root") or not frozen.exists():
            continue
        try:
            saved = json.loads(frozen.read_text())
        except (OSError, ValueError) as error:
            out.append(check("version.frozen", "fail", f"unreadable {frozen}: {error}", "", path))
            continue
        if hasattr(sv, "differences"):
            diff = sv.differences(saved, snaps[path])
            never = [d for d in diff if d.split(":")[0] in getattr(sv, "NEVER_ACCEPTED", ())]
        else:
            flat = flatten(saved.get("snapshot", saved))
            diff, never = sorted(k for k, v in flatten(snaps[path]).items() if flat.get(k) != v), []
        out.append(check("version.frozen", ("warn" if accept_change and not never else "fail") if diff else "pass",
                         (f"differs from {frozen}: " + ", ".join(diff[:12])) if diff else f"matches {frozen}",
                         "restore the frozen code/config/CLI, or pass --accept-version-change deliberately", path))
    protocols = {}
    for path, cfg in items:
        snap = snaps.get(path, {})
        protocols[path] = json.dumps({**{k: snap[k] if k in snap else cfg.get(k) for k in PROTOCOL},
                                      "assessor": cfg.get("assessor", default_assessor()),  # the judge's agent
                                      "seeds_empty": not cfg.get("seeds")}, sort_keys=True)
    if len(items) > 1:
        distinct = len(set(protocols.values()))
        out.append(check("version.protocol", "fail" if distinct > 1 else "pass",
                         f"agent/assessor/ceiling/assessment_api_usd/replay models/seeds == []: {distinct} variant(s) across "
                         f"{len(items)} configs (target commits may differ)",
                         "use one agent, assessor, ceiling, assessment budget, replay models and no seeds for every "
                         "harness"))
    return out


def check_config(path, cfg, host, resume=False):
    out = []
    missing = [k for k in REQUIRED if not cfg.get(k)]
    out.append(check("config.keys", "fail" if missing else "pass",
                     f"missing: {', '.join(missing)}" if missing else "required keys present",
                     f"add {', '.join(missing)} to the config", path))
    names = set()
    try:
        names = {e.get("name") for e in json.loads((host.hopt_root / "harnesses.json").read_text())}
    except (OSError, ValueError):
        pass
    harness = cfg.get("harness", "")
    ok = bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", harness or ""))
    out.append(check("config.harness", "fail" if not ok else "pass" if harness in names else "warn",
                     f"{harness!r} is not a valid container-tag name" if not ok else
                     f"{harness} is in harnesses.json" if harness in names else
                     f"{harness} is not in harnesses.json; the study uses it only as a label, container tag and "
                     "rulebook exclusion key", "use the harnesses.json name (owner__repo)", path))
    seeds = cfg.get("seeds") or []
    out.append(check("config.seeds", "pass" if not seeds else "fail",
                     "no seeds" if not seeds else f"{len(seeds)} seed run(s): seeds give arm C knowledge B lacks",
                     "set seeds to [] (the protocol requires it)", path))
    ceiling, bad = cfg.get("ceiling", {}), []
    if not isinstance(ceiling, dict):
        bad.append("ceiling is not an object")
        ceiling = {}
    for key, value in ceiling.items():
        if key not in CEILING_KEYS:
            bad.append(f"unknown ceiling key {key}")
        elif isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0 or value == 0 and key != RESERVE:
            bad.append(f"ceiling.{key}={value!r}")
    merged = {**default_ceiling(), **ceiling}
    reserve, api = merged.get(RESERVE), merged.get("api_usd")
    if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (reserve, api)) and reserve >= api:
        bad.append(f"ceiling.{RESERVE}={reserve!r} is not below api_usd={api!r}")
    for name, kinds in (("assessment_api_usd", (int, float)), ("assessment_api_usd_per_item", (int, float)),
                        ("assessment_not_judged_after", int)):
        if name in cfg and (isinstance(cfg[name], bool) or not isinstance(cfg[name], kinds) or cfg[name] < 0
                            or name == "assessment_not_judged_after" and cfg[name] < 1):
            bad.append(f"{name}={cfg[name]!r}")
    out.append(check("config.ceiling", "fail" if bad else "pass", "; ".join(bad) or "ceiling values valid",
                     f"ceiling keys are {', '.join(CEILING_KEYS)} with positive numbers ({RESERVE} may be 0 and "
                     "must be below api_usd)", path))
    if cfg.get("root"):
        root = Path(os.path.realpath(cfg["root"]))
        inside = _inside(root, os.path.realpath(host.hopt_root))
        out.append(check("config.root", "fail" if inside else "pass",
                         f"{root} is inside the HOpt checkout" if inside else f"{root}",
                         "put the study root outside the HOpt checkout", path))
        closed = [s for s in CLOSED if (root / s / "stage.json").exists()]
        out.append(check("config.closed", "fail" if closed and not resume else "pass",
                         f"closed stages: {', '.join(closed)}" if closed else "no closed stages",
                         "pass --resume to continue this study, or choose a fresh root", path))
    return out


def _study_like(folder):
    return (folder / "config.json").is_file() or (folder / "study").is_dir()


def check_isolation(path, cfg, host):
    """Decision D9: agent sessions run in a mount namespace that holds only their own arm (hopt.sandbox)."""
    spec = cfg.get("isolation") if isinstance(cfg.get("isolation"), dict) else {}
    mode = spec.get("mode")
    out = [check("isolation.mode", "pass" if mode == "bwrap" else "fail",
                 "agent sessions are isolated with bubblewrap" if mode == "bwrap" else
                 f"isolation.mode is {mode!r}: arms would be separated by instruction only",
                 'add "isolation": {"mode": "bwrap", "hide": [...]} to the config (runbook: arm isolation)', path)]
    if mode != "bwrap" or not cfg.get("root") or not cfg.get("repo"):
        return out
    problem = host.sandbox(cfg, host.hopt_root)
    out.append(check("isolation.sandbox", "fail" if problem else "pass",
                     problem or "a sandbox starts, hides the masked folders and reaches Docker",
                     "install bubblewrap and its AppArmor profile (runbook: arm isolation)", path))
    root = Path(os.path.realpath(cfg["root"]))
    run_dir, hidden = root.parent, [os.path.realpath(os.path.expanduser(p)) for p in spec.get("hide", [])]
    covered = lambda p: any(_inside(os.path.realpath(p), h) for h in hidden)  # noqa: E731
    problems = [f"hide entry does not exist: {p}" for p in hidden if not os.path.exists(p)]
    try:
        beside = [p for p in sorted(run_dir.parent.iterdir()) if p != run_dir and p.is_dir() and _study_like(p)]
    except OSError:
        beside = []
    problems += [f"another study beside this one is readable by agents: {p}" for p in beside if not covered(p)]
    # Every other folder of the HOpt repository (worktrees; the repository this clone was made from, and its
    # worktrees) holds the same knowledge and documents as the checkout the sandbox hides.
    from hopt import study_leaks
    run = lambda cmd, **kw: types.SimpleNamespace(**dict(zip(("returncode", "stdout"), host.run(cmd))))  # noqa: E731
    problems += [f"another checkout of HOpt is readable by agents: {p}"
                 for p in study_leaks.related_checkouts(host.hopt_root, run)
                 if not covered(p) and not _inside(os.path.realpath(p), str(run_dir))]
    out.append(check("isolation.layout", "fail" if problems else "pass",
                     "; ".join(problems[:6]) or f"run dir {run_dir} is masked whole; {len(hidden)} more path(s) hidden",
                     "list every earlier study, pilot and development checkout under isolation.hide", path))
    return out


def check_upstream(path, cfg, host):
    """The loop's Selector check queries GitHub from the host (hopt.upstream): without gh the stage stops."""
    repo = cfg.get("repo")
    if not repo or not Path(repo).exists():
        return []
    rc, url = host.run(["git", "-C", str(repo), "remote", "get-url", "origin"])
    if rc or "github.com" not in url:
        return [check("upstream.gh", "skip", "the target's origin is not on GitHub: no upstream check", "", path)]
    rc, text = host.run(["gh", "auth", "status"])
    return [check("upstream.gh", "pass" if rc == 0 else "fail",
                  "gh is authenticated for the host's upstream check" if rc == 0 else text[:200],
                  "" if rc == 0 else "gh auth login (the loop stops for its operator when the check cannot run)", path)]


def check_target(path, cfg, host):
    repo, out = cfg.get("repo"), []
    if not repo:
        return [check("target.checkout", "skip", "no repo in config", "", path)]
    git = ["git", "-C", str(repo)]
    rc, head = host.run([*git, "rev-parse", "HEAD"])
    rc2, status = host.run([*git, "status", "--porcelain", "--untracked-files=no"])
    problems = ([f"not a git checkout: {head}"] if rc else
                ([f"HEAD {head[:12]} != commit {str(cfg.get('commit'))[:12]}"] if head != cfg.get("commit") else [])
                + ([f"{len(status.splitlines())} tracked modification(s)"] if rc2 == 0 and status else [])
                + ([f"git status failed: {status}"] if rc2 else []))
    out.append(check("target.checkout", "fail" if problems else "pass", "; ".join(problems) or f"{repo} clean at {head[:12]}",
                     "check out cfg['commit'] cleanly in the target repository", path))
    try:
        from hopt import deps
        found = deps.command_for(repo, cfg.get("language"))
    except Exception as error:
        return out + [check("target.deps", "skip", f"hopt.deps unavailable: {error}", "", path)]
    if not found:
        out.append(check("target.deps", "pass", "no lockfile: nothing to install", "", path))
    else:
        folder = DEPS_DIRS.get(found[0])
        present = folder is None or (Path(repo) / folder).is_dir()
        out.append(check("target.deps", "pass" if present else "warn",
                         f"{found[0]}: {folder or 'dependencies'} present" if present else
                         f"{found[0]} found but {folder}/ missing; the loop installs into the main checkout on first use",
                         f"install once in the target: {found[1]}", path))
    return out


def _volume(host, data_volume):
    """(problem or None) of the data volume itself: it must exist and be a mount point."""
    if not Path(data_volume).exists():
        return f"{data_volume} does not exist"
    if not host.ismount(data_volume):
        return f"{data_volume} is not a mount point (an empty directory on the root disk?)"
    return None


def _on_volume(host, path, data_volume, mounts):
    held = containing(path, mounts) or {}
    where = f"{path} is on {held.get('source', '?')} ({held.get('target', '?')})"
    problem = _volume(host, data_volume)
    if problem is None and host.dev(existing(path)) != host.dev(data_volume):
        problem = f"not on {data_volume}"
    return problem, where


def _fstab_missing(host, path, mounts):
    fstab = host.fstab()
    needed = [m for m in study_mounts(path, mounts) if m["target"] != "/"]
    return needed, sorted({m["target"] for m in needed if os.path.normpath(m["target"]) not in fstab})


def check_storage(path, cfg, host, data_volume, min_free_gb, min_root_free_gb, sizes=None):
    out, mounts = [], host.mounts()
    root = os.path.realpath(cfg.get("root") or ".")
    here = existing(root)
    free = host.free("/")
    out.append(check("storage.root-free", "pass" if free >= min_root_free_gb * GB else "fail",
                     f"{free / GB:.1f} GB free on / (need {min_root_free_gb})", "free space on the root disk", path))
    if data_volume:
        problem, where = _on_volume(host, root, data_volume, mounts)
        out.append(check("storage.data-volume", "fail" if problem else "pass", where + (f": {problem}" if problem else ""),
                         f"mount the data volume at {data_volume} and put the study root on it, e.g. a bind mount listed "
                         "in /etc/fstab", path))
    else:
        out.append(check("storage.data-volume", "skip", "no --data-volume specified", "", path))
    needed, missing = _fstab_missing(host, root, mounts)
    out.append(check("storage.fstab", "fail" if missing else "pass",
                     (f"{len(missing)} mount(s) not in /etc/fstab, gone after a reboot: " + ", ".join(missing[:8]))
                     if missing else f"{len(needed)} mount(s) under the study root, all in /etc/fstab",
                     "add each mount to /etc/fstab (bind,nofail,x-systemd.requires-mounts-for=...)", path))
    repo = cfg.get("repo")
    if repo and Path(repo).exists():
        same = host.dev(repo) == host.dev(here)
        size = (sizes or {}).get(repo)
        if size is None:
            size = host.size(repo)
            if sizes is not None:
                sizes[repo] = size
        out.append(check("storage.target-fs", "pass" if same else "fail",
                         f"target {repo} ({size / GB:.1f} GB) is {'on' if same else 'NOT on'} the study root's filesystem",
                         "keep the target checkout on the same filesystem as the study root: copy-on-write clones "
                         "fall back to full copies across filesystems", path))
    return out


def check_capacity(items, host, min_free_gb, sizes):
    """Free space per filesystem against the sum of every config's need on it: max(min, 8 x target size)."""
    need = {}
    for path, cfg in items:
        here = existing(os.path.realpath(cfg.get("root") or "."))
        repo = cfg.get("repo")
        size = sizes.get(repo)
        if size is None and repo and Path(repo).exists():
            size = sizes[repo] = host.size(repo)
        gb = max(min_free_gb, TARGET_FACTOR * (size or 0) / GB)
        need.setdefault(host.dev(here), {"at": here, "rows": []})["rows"].append((Path(path).name, gb))
    out = []
    for row in need.values():
        total, free = sum(gb for _, gb in row["rows"]), host.free(row["at"])
        out.append(check("storage.study-free", "pass" if free >= total * GB else "fail",
                         f"{free / GB:.1f} GB free at {row['at']}; need {total:.1f} GB = "
                         + " + ".join(f"{name} {gb:.1f}" for name, gb in row["rows"])
                         + f" (each max({min_free_gb:g}, {TARGET_FACTOR} x target size))",
                         "free space or move the study roots to the data volume"))
    return out


def check_work_root(host, data_volume, min_free_gb):
    """~/hopt-ga-work holds the loop's explore workspaces and every package-check clone."""
    work, mounts = host.home / WORK_ROOT, host.mounts()
    path = os.path.realpath(work)
    if data_volume:
        problem, where = _on_volume(host, path, data_volume, mounts)
    else:
        held = containing(path, mounts) or {}
        problem, where = None, f"{path} is on {held.get('source', '?')} ({held.get('target', '?')})"
    needed, missing = _fstab_missing(host, path, mounts)
    problems = ([problem] if problem else []) + ([f"not in /etc/fstab: {', '.join(missing)}"] if missing else [])
    free = host.free(existing(path))
    if free < min_free_gb * GB:
        problems.append(f"{free / GB:.1f} GB free (need {min_free_gb})")
    fix = (f"bind-mount a folder of {data_volume} at {work} and list it in /etc/fstab"
           if data_volume else f"ensure at least {min_free_gb:g} GB free at {work}")
    return [check("storage.work-root", "fail" if problems else "pass",
                  where + ("" if work.exists() else " (not created yet)") + (": " + "; ".join(problems) if problems else
                                                                            f", {free / GB:.1f} GB free"),
                  fix)]


def check_docker_root(host):
    if not host.env.get("DOCKER_HOST"):
        return [check("storage.docker-root", "skip", "DOCKER_HOST unset", "see docker.daemon")]
    rc, data_root = host.run(["docker", "info", "--format", "{{.DockerRootDir}}"])
    if rc or not data_root:
        return [check("storage.docker-root", "skip", f"docker info failed: {data_root[:200]}", "see docker.daemon")]
    data_root = data_root.splitlines()[-1].strip()
    try:
        free = host.free(data_root)
    except OSError as error:
        return [check("storage.docker-root", "warn", f"{data_root}: {error}", "")]
    held = containing(existing(data_root), host.mounts()) or {}
    return [check("storage.docker-root", "pass" if free >= DOCKER_ROOT_MIN_GB * GB else "fail",
                  f"{data_root} on {held.get('source', '?')} ({held.get('target', '?')}): {free / GB:.1f} GB free "
                  f"(need {DOCKER_ROOT_MIN_GB})", "free space on the docker data-root filesystem or prune images")]


def check_docker(host, report):
    if not host.env.get("DOCKER_HOST"):
        return [check("docker.daemon", "fail", "DOCKER_HOST is not set; the rootful socket is permission-denied",
                      "export DOCKER_HOST=unix://$XDG_RUNTIME_DIR/hopt-rootless/docker.sock")]
    rc, version = host.run(["docker", "info", "--format", "{{.ServerVersion}}"])
    if rc:
        return [check("docker.daemon", "fail", f"docker info failed at {host.env['DOCKER_HOST']}: {version[:200]}",
                      "start the rootless daemon (systemctl --user status docker)")]
    out = [check("docker.daemon", "pass", f"server {version} at {host.env['DOCKER_HOST']}")]
    rc, names = host.run(["docker", "ps", "-a", "--format", "{{.Names}}"])
    left = [n for n in names.splitlines() if n.startswith("hopt-")] if rc == 0 else []
    out.append(check("docker.leftovers", "skip" if rc else "warn" if left else "pass",
                     names[:200] if rc else (f"{len(left)} leftover container(s): " + ", ".join(left[:10]))
                     if left else "no hopt- containers", "inspect, then docker rm the leftovers that belong to no run"))
    rc, images = host.run(["docker", "images", "--format", "{{.Repository}}:{{.Tag}} {{.ID}}"])
    report["docker_images"] = images.splitlines() if rc == 0 else []
    out.append(check("docker.images", "skip" if rc else "pass",
                     images[:200] if rc else f"{len(report['docker_images'])} image(s) recorded", ""))
    return out


def check_credentials(key_file, host):
    out, key = [], Path(key_file) if key_file else None
    if key is None or not key.is_file():
        out.append(check("cred.key-file", "fail", f"no key file at {key}", "pass --key-file PATH (mode 600)"))
    else:
        st = key.stat()
        problems = ([f"mode {st.st_mode & 0o777:o} (want 600)"] if st.st_mode & 0o777 != 0o600 else []) + \
                   (["empty"] if st.st_size == 0 else [])
        out.append(check("cred.key-file", "fail" if problems else "pass",
                         ("; ".join(problems) if problems else "present") + "; not validated: a free validation call "
                         "is not available", f"chmod 600 {key}" if problems else ""))
    leaked = [k for k in SECRET_ENV if host.env.get(k)]
    out.append(check("cred.env", "fail" if leaked else "pass",
                     f"set in the environment: {', '.join(leaked)}" if leaked else "no API key in the environment",
                     f"unset {' '.join(leaked)}: agents must use the subscription login" if leaked else ""))
    creds = host.home / ".claude/.credentials.json"
    ok = creds.is_file() and creds.stat().st_size > 0
    out.append(check("cred.login", "pass" if ok else "fail", f"{creds} {'present' if ok else 'missing'}",
                     "" if ok else "log in once with `claude` (subscription)"))
    rc, version = host.run(["claude", "--version"])
    out.append(check("cred.claude", "fail" if rc else "pass", version[:200], "" if rc == 0 else "install Claude Code"))
    return out


def autoupdate_disabled(host):
    if host.env.get("DISABLE_AUTOUPDATER") == "1":
        return "DISABLE_AUTOUPDATER=1 in the environment"
    try:
        settings = json.loads((host.home / ".claude/settings.json").read_text())
    except (OSError, ValueError):
        return None
    if str((settings.get("env") or {}).get("DISABLE_AUTOUPDATER")) == "1":
        return "env.DISABLE_AUTOUPDATER in ~/.claude/settings.json"
    return None


def check_cli(host, stages):
    how = autoupdate_disabled(host)
    out = [check("cli.autoupdate", "pass" if how else "fail", how or "Claude Code may update itself mid-study "
                 "(the CLI changed version on this machine on 2026-11-20)",
                 "" if how else "export DISABLE_AUTOUPDATER=1 (hopt.study_run sets it for its stages) or add "
                 '"env": {"DISABLE_AUTOUPDATER": "1"} to ~/.claude/settings.json')]
    rc, version = host.run(["codex", "--version"])
    out.append(check("cli.codex", "pass" if rc == 0 else "fail" if "audit" in stages else "warn", version[:200],
                     "" if rc == 0 else "install the codex CLI (the audit stage uses it)"))
    if rc == 0:
        rc, status = host.run(["codex", "login", "status"])
        logged = rc == 0 and "not logged in" not in status.lower()
        out.append(check("cli.codex-login", "pass" if logged else "fail" if "audit" in stages else "warn", status[:200],
                         "" if logged else "codex login (the audit stage's grouping and auditor sessions need it)"))
    return out


def check_host(host):
    out = [check("host.python", "pass" if host.python >= (3, 14) else "fail",
                 ".".join(map(str, host.python)), "use Python 3.14 or newer")]
    rc, ntp = host.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"])
    out.append(check("host.clock", "pass" if ntp == "yes" else "warn", f"NTPSynchronized={ntp[:80]}",
                     "enable time sync (timedatectl set-ntp true): deadlines use wall-clock time"))
    user = host.env.get("USER", "")
    rc, linger = host.run(["loginctl", "show-user", user, "-p", "Linger"])
    out.append(check("host.linger", "pass" if linger.strip() == "Linger=yes" else "fail", linger[:120] or "unknown",
                     f"sudo loginctl enable-linger {user}"))
    reboot = []
    folder = host.etc / "apt/apt.conf.d"
    for conf in sorted(folder.iterdir()) if folder.is_dir() else []:
        text = host.text(conf) or ""
        text = re.sub(r"//[^\n]*|#[^\n]*", "", text)
        if re.search(r'Unattended-Upgrade::Automatic-Reboot\s+"(true|1|yes)"', text, re.I):
            reboot.append(conf.name)
    out.append(check("host.reboot", "fail" if reboot else "pass",
                     f"unattended-upgrades reboots automatically ({', '.join(reboot)})" if reboot else
                     "no automatic reboot configured", "set Unattended-Upgrade::Automatic-Reboot \"false\""))
    nofile = host.nofile()
    out.append(check("host.nofile", "pass" if nofile >= 4096 else "fail", f"ulimit -n {nofile}",
                     "raise the open-file limit to at least 4096 (LimitNOFILE= in the unit or limits.conf)"))
    load, cpus = host.load()
    mem = re.search(r"MemAvailable:\s+(\d+) kB", host.text(host.proc / "meminfo") or "")
    avail = int(mem.group(1)) / (1 << 20) if mem else None
    busy = load > cpus or (avail is not None and avail < 4)
    out.append(check("host.load", "warn" if busy else "pass",
                     f"load {load:.1f} on {cpus} CPU(s); " + (f"{avail:.1f} GB memory available" if avail is not None
                                                             else "memory unknown"), "stop other heavy work first"))
    out.append(check("host.lease", "manual", "host/VM lease or expiration (if on a time-limited cluster) cannot be read here",
                     "extend the host lease past the study's expected end (days per harness) before starting"))
    return out


def check_usage():
    try:
        production = importlib.import_module("hopt.production")
        ok = hasattr(production, "pause")
    except Exception:
        ok = False
    return [check("usage.pause", "pass" if ok else "fail",
                  "usage limits pause the deadline (hopt.production.pause)" if ok else
                  "this HOpt has no usage-limit pause: a limit would spend the arm's time",
                  "" if ok else "update HOpt to a version with hopt.production.pause"),
            check("usage.snapshot", "manual", "record the subscription usage panel before starting",
                  "save a screenshot or copy of the usage panel next to the study root")]


def check_concurrency(items):
    if len(items) < 2:
        return []
    roots = [os.path.realpath(c.get("root", "")) for _, c in items]
    harnesses = [c.get("harness") for _, c in items]
    shared = len(set(roots)) < len(roots) or len(set(harnesses)) < len(harnesses)
    return [check("concurrency.plan", "fail" if shared else "warn",
                  "two configs share a root or harness" if shared else
                  f"{len(items)} studies: in parallel they share one subscription and one API key; container tags "
                  "must be unique per study", "run harness studies one after another unless the budget allows both")]


def report(paths, key_file, host=None, data_volume=None, min_free_gb=60, min_root_free_gb=15,
           stages=STAGES, resume=False, accept_change=False):
    host = host or Host()
    items, checks, snaps, extra = [], [], {}, {}
    for path in paths:
        try:
            items.append((str(path), json.loads(Path(path).read_text())))
        except (OSError, ValueError) as error:
            checks.append(check("config.read", "fail", f"{type(error).__name__}: {error}", "", path))
    checks += check_version(items, host, snaps, accept_change)
    sizes = {}
    for path, cfg in items:
        checks += check_config(path, cfg, host, resume) + check_target(path, cfg, host)
        checks += check_isolation(path, cfg, host) + check_upstream(path, cfg, host)
        checks += check_storage(path, cfg, host, data_volume, min_free_gb, min_root_free_gb, sizes)
    checks += check_capacity(items, host, min_free_gb, sizes) + check_work_root(host, data_volume, min_free_gb)
    checks += check_docker_root(host) + check_docker(host, extra) + check_credentials(key_file, host)
    checks += check_cli(host, stages) + check_host(host) + check_usage() + check_concurrency(items)
    return {"ok": not any(c["status"] == "fail" for c in checks), "checks": checks, "snapshots": snaps, **extra}


def render(rep):
    lines = []
    for c in rep["checks"]:
        where = f" [{Path(c['config']).name}]" if c.get("config") else ""
        lines.append(f"{c['status'].upper():6} {c['id']}{where}: {c['detail']}")
        if c["fix"] and c["status"] in ("fail", "warn", "manual"):
            lines.append(f"       fix: {c['fix']}")
    counts = {s: sum(c["status"] == s for c in rep["checks"]) for s in ("fail", "warn", "manual")}
    lines.append(("READY" if rep["ok"] else "NOT READY") + f": {counts['fail']} fail, {counts['warn']} warn, "
                 f"{counts['manual']} manual")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python3 -m hopt.preflight")
    parser.add_argument("configs", nargs="+", type=Path)
    parser.add_argument("--key-file", type=Path, required=True)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--data-volume", default=None, help="optional dedicated data volume mount point to verify")
    parser.add_argument("--min-free-gb", type=float, default=60)
    parser.add_argument("--min-root-free-gb", type=float, default=15)
    parser.add_argument("--stages", default=",".join(STAGES))
    parser.add_argument("--resume", action="store_true", help="the study roots may already hold closed stages")
    parser.add_argument("--accept-version-change", action="store_true")
    args = parser.parse_args(argv)
    rep = report(args.configs, args.key_file, data_volume=args.data_volume, min_free_gb=args.min_free_gb,
                 min_root_free_gb=args.min_root_free_gb, stages=args.stages.split(","), resume=args.resume,
                 accept_change=args.accept_version_change)
    text = json.dumps(rep, indent=1, default=str)
    if args.out:
        args.out.write_text(text + "\n")
    print(text if args.json else render(rep))
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
