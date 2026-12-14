"""Install a target's dependencies once, in its main checkout, and give every Researcher and Executor a clone of it.

A clone is a copy-on-write copy where the filesystem supports one, so six parallel checkouts share one dependency tree
on disk instead of installing six: GNU cp (Linux) clones with --reflink=auto on btrfs, XFS (reflink=1) and similar, and
silently makes a plain copy elsewhere (ext3/ext4); BSD cp (macOS) clones on APFS with -c. Only repository-local
dependency folders are shared this way (node_modules, a repository-local pnpm store, .venv). Caches outside the
repository (cargo, go modules) stay per container."""

import functools
import json
from pathlib import Path
import shutil
import subprocess

from hopt import containers, fsdiag

TIMEOUT = 3600
LOCKFILES = (  # first match wins; commands run in the language image at /work
    ("pnpm-lock.yaml", "pnpm install --frozen-lockfile --store-dir /work/.pnpm-store"),
    ("package-lock.json", "npm ci"),
    ("yarn.lock", "yarn install --frozen-lockfile"),
    ("bun.lock", "bun install --frozen-lockfile"),
    ("bun.lockb", "bun install --frozen-lockfile"),
    ("uv.lock", "uv sync --frozen"),
)
EXCLUDES = ("node_modules/", ".pnpm-store/", ".venv/")


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)


PYTHON = ("uv.lock", "pyproject.toml")


def command_for(repo, language=None):
    """(lockfile, install command) for the first lockfile at the repository root, or None. A Python harness takes its
    Python lockfile first (Hermes also ships a pnpm lockfile for its web UI), and without one installs its
    pyproject.toml in editable mode."""
    order = LOCKFILES
    if language == "Python":
        python = [entry for entry in LOCKFILES if entry[0] in PYTHON] + [("pyproject.toml", "pip install -e .")]
        order = (*python, *(entry for entry in LOCKFILES if entry[0] not in PYTHON))
    return next(((name, cmd) for name, cmd in order if (Path(repo) / name).exists()), None)


def exclude(repo):
    """Keep installed dependencies out of git status, so a checkout with them still counts as clean."""
    path = Path(repo) / _git(repo, "rev-parse", "--git-path", "info/exclude").stdout.strip()
    path.parent.mkdir(parents=True, exist_ok=True)
    text = path.read_text() if path.exists() else ""
    missing = [line for line in EXCLUDES if line not in text.splitlines()]
    if missing:
        path.write_text(text + ("" if text.endswith("\n") or not text else "\n") + "\n".join(missing) + "\n")


def _exec(container, command):
    return subprocess.run(["docker", "exec", container, "sh", "-lc", f"cd /work && {command}"],
                          capture_output=True, text=True, timeout=TIMEOUT)


def install(repo, harness, language, record):
    """Install once into the main checkout; the result is saved in record (a JSON path) and reused when it succeeded."""
    record = Path(record)
    if record.exists():
        saved = json.loads(record.read_text())
        if saved.get("returncode") in (None, 0):
            return saved
    found = command_for(repo, language)
    exclude(repo)
    result = {"repo": str(repo), "lockfile": None, "command": None, "returncode": None}
    if found:
        result.update(lockfile=found[0], command=found[1])
        tag = f"{harness}-deps"
        name = containers.start(tag, repo, language)
        try:
            done = _exec(name, found[1])
            result.update(returncode=done.returncode, tail=(done.stdout + done.stderr)[-2000:])
        finally:
            containers.stop(tag)
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps(result, indent=1) + "\n")
    return result


@functools.lru_cache(maxsize=None)
def _gnu_cp():
    """GNU cp answers --version; BSD cp (macOS) rejects it. The cp on PATH decides, not the platform, so GNU coreutils
    first on a macOS PATH still gets GNU flags."""
    try:
        return subprocess.run(["cp", "--version"], capture_output=True, text=True).stdout.startswith("cp (GNU")
    except OSError:
        return False


def _cp_command(source, dest):
    """The cp that clones source to dest: copy-on-write where it can, symlinks copied as links (-P), not followed."""
    if _gnu_cp():  # mode and timestamps kept, as copytree's copy2 keeps them (build tools compare mtimes)
        return ["cp", "-R", "-P", "--preserve=mode,timestamps", "--reflink=auto", str(source), str(dest)]
    return ["cp", "-c", "-R", "-P", str(source), str(dest)]  # BSD cp: -c is clonefile(2), APFS only


def clone(source, dest, fresh=False):
    """A private checkout of source, dependencies included, at the same commit and clean. A clone reused after an
    interrupted run is reset first; ignored folders (the shared dependencies) stay. fresh=True discards an existing
    clone first, so ignored build output (dist/, target/) from an earlier run cannot leak into a new baseline."""
    source, dest = Path(source), Path(dest)
    if fresh and dest.exists():
        if (dest / ".git").is_file():
            subprocess.run(["git", "-C", str(source), "worktree", "remove", "--force", str(dest)], capture_output=True)
        shutil.rmtree(dest, ignore_errors=True)
    if (dest / ".git").exists():
        _git(dest, "reset", "-q", "--hard", "HEAD")
        _git(dest, "clean", "-q", "-fd")
        return dest
    if dest.exists():  # a copy interrupted before it was complete: cp -R would nest into it, copytree would refuse it
        shutil.rmtree(dest, ignore_errors=True)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if (source / ".git").is_file():  # a worktree: copying would share its index, so add another worktree instead
        subprocess.run(["git", "-C", str(source), "worktree", "add", "-q", "--detach", str(dest), "HEAD"],
                       check=True, capture_output=True)
    elif subprocess.run(_cp_command(source, dest), capture_output=True).returncode:
        shutil.rmtree(dest, ignore_errors=True)  # a failed cp can leave part of the tree behind
        try:
            shutil.copytree(source, dest, symlinks=True)  # cp failed (e.g. BSD cp -c off APFS): a plain copy
        except OSError as error:
            raise fsdiag.annotate(error, source)
    return dest
