"""Rerun each reproduction on the upstream head: the test should still fail without the fix and pass with it,
and the captured requests should match the measured ones."""

import json
from pathlib import Path
import re
import shlex
import shutil
import subprocess

from hopt import containers, events
from hopt.repro import WORK, _git, prepare

TIMEOUT = 3600
TAIL = 1500
VOLATILE = [  # values that differ between runs without meaning anything: clocks, temp dirs, generated ids
    (re.compile(r"<current-time>[^<]*</current-time>"), "<current-time/>"),
    (re.compile(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(:\d\d(\.\d+)?)?( ?(Z|[+-]\d\d:?\d\d))?"), "<time>"),
    (re.compile(r"/tmp/[\w.-]+"), "<tmp>"),
    (re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"), "<uuid>"),
    (re.compile(r"\b(toolu|call|msg)_[A-Za-z0-9]+"), "<id>"),
]


def normalize(text):
    for pattern, replacement in VOLATILE:
        text = pattern.sub(replacement, text)
    return text


def command_argv(command, container):
    """The recorded test command as argv, only when it is a docker exec into this harness's container."""
    try:
        argv = shlex.split(command or "")
    except ValueError:
        return None
    return argv if argv[:3] == ["docker", "exec", container] else None


def _run(argv, timeout=TIMEOUT):
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, "timed out"
    return done.returncode, (done.stdout + done.stderr)[-TAIL:]


def _restore(repo, commit):
    _git(repo, "reset", "-q", "--hard")
    _git(repo, "clean", "-q", "-fd")
    shutil.rmtree(Path(repo) / WORK, ignore_errors=True)
    _git(repo, "checkout", "-q", "--detach", commit)


def _stage_work(repo, folder):
    """Fresh work dir with the fixture and the saved scenario scripts, no stale captures."""
    shutil.rmtree(Path(repo) / WORK, ignore_errors=True)
    prepare(repo)
    if (folder / "work").exists():
        shutil.copytree(folder / "work", Path(repo) / WORK, dirs_exist_ok=True)


def compare_requests(captured, measured):
    """How many measured request bodies the rerun produced again, up to volatile values."""
    names = sorted(p.name for p in Path(measured).glob("*.json"))
    same = sum((Path(captured) / n).exists()
               and normalize((Path(captured) / n).read_text()) == normalize((Path(measured) / n).read_text())
               for n in names)
    return {"identical": same, "total": len(names)}


def verdict(kind, red_exit, green_exit):
    if green_exit != 0:
        return "fix fails on head"
    if kind != "opportunity" and red_exit == 0:
        return "test passes without the fix on head"
    return "still present"


def _applies(repo, patch, include=()):
    return subprocess.run(["git", "-C", str(repo), "apply", "--check", *[f"--include={t}" for t in include],
                           str(patch)], capture_output=True).returncode == 0


def rebase_verdict(red_exit):
    """The fix no longer applies, but the test does: a failing test means the defect is still there."""
    return ("still present; patch needs rebase" if red_exit != 0
            else "test passes without the fix on head; possibly fixed upstream")


def recheck_one(repo, folder, row, container, run=_run):
    repo, folder = Path(repo), Path(folder)
    pinned = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "fetch", "-q", "--depth", "1", "origin", "HEAD")
    head = _git(repo, "rev-parse", "FETCH_HEAD").strip()
    result = {"candidate": row["candidate"], "pinned": pinned, "head": head}
    argv = command_argv(row.get("test_command"), container)
    if argv is None:
        return {**result, "verdict": "test command is not a docker exec into the sandbox"}
    patch = folder / "patch.diff"
    try:
        _git(repo, "checkout", "-q", "--detach", head)
        tests = [t for t in row.get("test_files", []) if not t.startswith(f"{WORK}/")]
        if not _applies(repo, patch):
            # Refactors near the patch also make it fail, so ask the test alone whether the defect is still there.
            if row.get("kind") == "opportunity" or not tests or not _applies(repo, patch, tests):
                return {**result, "verdict": "patch does not apply on head"}
            _stage_work(repo, folder)
            _git(repo, "apply", *[f"--include={t}" for t in tests], str(patch))
            red_exit, red_tail = run(argv)
            return {**result, "red_exit": red_exit, "red_tail": red_tail, "verdict": rebase_verdict(red_exit)}
        _stage_work(repo, folder)
        if tests:
            _git(repo, "apply", *[f"--include={t}" for t in tests], str(patch))
        red_exit, red_tail = run(argv)
        _git(repo, "reset", "-q", "--hard")
        _git(repo, "clean", "-q", "-fd")
        _stage_work(repo, folder)
        _git(repo, "apply", str(patch))
        green_exit, green_tail = run(argv)
        requests = compare_requests(repo / WORK, folder / "requests")
    finally:
        _restore(repo, pinned)
    return {**result, "red_exit": red_exit, "red_tail": red_tail, "green_exit": green_exit,
            "green_tail": green_tail, "requests": requests,
            "verdict": verdict(row.get("kind"), red_exit, green_exit)}


def recheck(out, repo, harness, language, run=_run):
    out = Path(out)
    rows = [r for r in json.loads((out / "repro.json").read_text())
            if r.get("reproduced") == "yes" and r.get("folder")]
    results = []
    container = None
    try:
        for index, row in enumerate(rows):
            events.emit("progress", stage="recheck", done=index, total=len(rows), item=row["candidate"])
            container = container or containers.start(harness, repo, language)
            results.append(recheck_one(repo, out / row["folder"], row, container, run))
    finally:
        if container:
            containers.stop(harness)
    (out / "recheck.json").write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n")
    return results
