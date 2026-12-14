"""Where every investigation loop on this machine lives, so the runs dashboard finds new ones on its own.

`loop.run` registers its folder here when it starts: one small JSON file per loop, named by a hash of the
folder's path, in ~/.local/share/hopt/loops (or $HOPT_LOOPS_REGISTRY). Registration never stops a loop: a
registry that cannot be written is skipped. Entries whose folder is gone are ignored when read.
"""

import hashlib
import json
import os
import time
from pathlib import Path


def directory():
    return Path(os.environ.get("HOPT_LOOPS_REGISTRY") or Path.home() / ".local" / "share" / "hopt" / "loops")


def register(inv):
    """Record that a loop runs in `inv`; the first registration's time is kept when it resumes."""
    inv = Path(inv).resolve()
    path = directory() / f"{hashlib.sha256(str(inv).encode()).hexdigest()[:16]}.json"
    try:
        if path.exists():
            return path
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"inv": str(inv), "at": time.time()}) + "\n")
        tmp.replace(path)
        return path
    except OSError:
        return None


def loops():
    """[(inv, registered at)] for every registered folder that still exists."""
    out = []
    try:
        entries = sorted(directory().glob("*.json"))
    except OSError:
        return out
    for entry in entries:
        try:
            data = json.loads(entry.read_text())
            inv = Path(data["inv"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if inv.is_dir():
            out.append((inv, data.get("at")))
    return out
