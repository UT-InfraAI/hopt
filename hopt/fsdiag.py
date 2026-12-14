"""Say why a file operation was refused: who owns the files involved, and with which mode.

A container that writes to a mounted checkout as another user (root under rootful Docker, a subuid under rootless
Docker) leaves files the host loop cannot read, and the error alone ("Permission denied", git's exit 128) does not
say so. These helpers attach that fact to the exception as a note, so the run log shows it."""

import os
import pwd
import shutil
import stat
import subprocess

LIMIT = 5


def describe(path):
    """path (owner name/uid:gid, mode), flagged when this user does not own it."""
    try:
        st = os.lstat(path)
    except OSError as error:
        return f"{path} (cannot stat: {error.strerror})"
    try:
        owner = pwd.getpwuid(st.st_uid).pw_name
    except KeyError:
        owner = "?"
    flag = "" if st.st_uid == os.getuid() else ", not owned by this user"
    return f"{path} (owner {owner}/{st.st_uid}:{st.st_gid}, mode {stat.filemode(st.st_mode)}{flag})"


def foreign(root, limit=LIMIT):
    """Up to limit paths under root that this user does not own or cannot enter."""
    uid, found = os.getuid(), []
    for folder, dirs, files in os.walk(root, onerror=lambda error: found.append(error.filename)):
        dirs[:] = [d for d in dirs if d != ".git" or folder == str(root)]
        for name in (*dirs, *files):
            path = os.path.join(folder, name)
            try:
                if os.lstat(path).st_uid != uid:
                    found.append(path)
            except OSError:
                found.append(path)
            if len(found) >= limit:
                return found[:limit]
    return found[:limit]


def _refused(error):
    if isinstance(error, shutil.Error) and error.args and isinstance(error.args[0], list):
        return [entry[0] for entry in error.args[0] if isinstance(entry, tuple) and entry]
    return [error.filename] if isinstance(error, OSError) and error.filename else []


def annotate(error, root=None):
    """Add the owner and mode of each refused path, or of the foreign files under root, to error as a note."""
    paths = _refused(error)[:LIMIT] or (foreign(root) if root else [])
    if paths:
        error.add_note("file access: " + "; ".join(describe(p) for p in paths))
    return error


def annotate_git(error, repo):
    """Add git's own message, and any files under repo this user does not own, to a failed git call."""
    if isinstance(error, subprocess.CalledProcessError):
        detail = (error.stderr or error.output or "")
        detail = detail.decode(errors="replace") if isinstance(detail, bytes) else detail
        if detail.strip():
            error.add_note("git said: " + detail.strip()[-1500:])
    others = foreign(repo)
    if others:
        error.add_note("not owned by this user: " + "; ".join(describe(p) for p in others))
    return error
