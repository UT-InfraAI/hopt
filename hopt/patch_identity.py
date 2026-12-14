"""THE definition of "the same non-test source change", shared by the study (attribution, results) and the loop (which
skips re-verifying and re-replicating a change that already has a verdict). Kept apart because hopt.study imports
hopt.loop; hopt.study re-exports every name here."""

import hashlib
import json
from pathlib import Path
import re

from hopt import repro

TEST_DIRS = {"test", "tests", "__tests__", "spec", "specs", "testdata", "fixtures", "e2e", repro.WORK}


def is_test_path(path):
    """Heuristic: a test, fixture or .hopt-repro path (a directory named like test(s), __tests__, spec(s), testdata,
    fixtures, e2e or .hopt-repro, or a file named test_*, *_test.*, *.test.* or *.spec.*). Everything else is source."""
    parts = Path(path).parts
    name = parts[-1] if parts else ""
    stem = name.split(".")[0]
    return (any(part in TEST_DIRS for part in parts[:-1]) or stem.startswith("test_") or stem.endswith("_test")
            or any(f".{kind}." in name for kind in ("test", "spec")))


HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")
MARKERS = ("old mode ", "new mode ", "rename from ", "rename to ", "Binary files ", "GIT binary patch")


def source_change(patch_text, include_tests=False):
    """{path: changed lines in order} of a diff's files (non-test only unless include_tests=True), without hunk
    positions or context. Hunk-aware: inside a hunk a removed '-- x' or added '++ y' line is a change, not a file
    header. A binary, mode or rename change counts with its marker line (a binary one with its index line, which
    names both blobs)."""
    out, path, index, left, lines = {}, None, "", [0, 0], patch_text.splitlines()

    def add(line):
        if path is not None and (include_tests or not is_test_path(path)):
            out.setdefault(path, []).append(line)
    for i, line in enumerate(lines):
        if left[0] > 0 or left[1] > 0:  # inside a hunk: count its old and new lines
            if line.startswith("\\"):
                continue  # "\ No newline at end of file"
            left[0] -= line[:1] != "+"
            left[1] -= line[:1] != "-"
            if line[:1] in ("+", "-"):
                add(line)
        elif line.startswith("diff --git "):
            path, index = line.split(" b/", 1)[-1].strip('"'), ""
        elif line.startswith("--- ") and i + 1 < len(lines) and lines[i + 1].startswith("+++ "):
            old, new = line[4:].split("\t")[0].strip('"'), lines[i + 1][4:].split("\t")[0].strip('"')
            path = (new if new != "/dev/null" else old).removeprefix("b/").removeprefix("a/")
        elif line.startswith("+++ "):
            continue
        elif match := HUNK.match(line):
            left = [int(match[1] or 1), int(match[2] or 1)]
        elif line.startswith("index "):
            index = line
        elif line.startswith(MARKERS):
            add(f"{line} {index}" if line.startswith(("Binary", "GIT binary")) else line)
    return {path: changed for path, changed in out.items() if changed}


def source_change_sha256(patch_text):
    """THE definition of "the same source change": the sha256 of source_change (non-test changed lines per file, in
    order, without positions); None when the patch changes no non-test file."""
    change = source_change(patch_text)
    return hashlib.sha256(json.dumps(change, sort_keys=True).encode()).hexdigest() if change else None


def file_source_change_sha256(path):
    """source_change_sha256 of a patch file; None when the file is missing or unreadable."""
    try:
        return source_change_sha256(Path(path).read_bytes().decode(errors="replace")) if path else None
    except OSError:
        return None
