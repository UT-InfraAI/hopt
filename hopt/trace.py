"""Trace detection: start from the requests a harness really sends and walk back to the conditions that change them.

This module implements three steps.
- parse_lcov / unexecuted: which code on the request path the baseline session never ran (candidate states);
- find_sinks / mark_executed: every place that calls a provider, and which of them the baseline never reached;
- block_sources: which tracked files contain the text of each request block."""

import json
import re
import subprocess

from hopt.knowledge import is_test_path
from hopt.prefix import blocks

SINK_PATTERNS = (
    r"messages\.(create|stream)\(",
    r"chat\.completions\.create\(",
    r"responses\.(create|stream)\(",
    r"/v1/messages",
    r"/chat/completions",
    r"/responses[\"'`]",
    r"(streamText|generateText|streamObject|generateObject)\(",
    r"litellm\.a?completion\(",
)
CODE_SUFFIXES = (".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".rs", ".go", ".java", ".kt", ".swift", ".rb")
COMMENT = re.compile(r"^\s*(#|//|/?\*|\"\"\"|''')")
INBOUND = re.compile(r"add_post|add_route|router\.|@app\.|\.route\(")  # endpoints the harness serves, not calls
MIN_PROBE, MIN_HEAD, PROBE_CHARS, MAX_PROBES = 24, 10, 80, 40


def parse_lcov(text, root=""):
    """{repo-relative path: {"lines": {line: count}, "branches": [(line, count or None), ...]}}."""
    files, current = {}, None
    prefix = root.rstrip("/") + "/" if root else ""
    for raw in text.splitlines():
        tag, _, value = raw.partition(":")
        if tag == "SF":
            current = files.setdefault(value.removeprefix(prefix), {"lines": {}, "branches": []})
        elif tag == "DA" and current is not None:
            line, count = value.split(",")[:2]
            current["lines"][int(line)] = int(count)
        elif tag == "BRDA" and current is not None:
            line, _block, _branch, count = value.split(",")
            current["branches"].append((int(line), None if count == "-" else int(count)))
        elif tag == "end_of_record":
            current = None
    return files


def _ranges(lines):
    """Runs of consecutive unexecuted DA lines, with no executed line between them."""
    out, run = [], None
    for line, count in sorted(lines.items()):
        if count:
            if run:
                out.append(run)
            run = None
        elif run:
            run[1] = line
        else:
            run = [line, line]
    return [*out, run] if run else out


def unexecuted(coverage):
    """Per file that ran at all: decisions with an outcome never taken, and line ranges never executed."""
    found = {}
    for path, data in coverage.items():
        if not any(data["lines"].values()):
            continue
        outcomes = {}
        for line, count in data["branches"]:
            outcomes.setdefault(line, []).append(count)
        untaken = [{"line": line, "taken": sum(1 for c in counts if c), "outcomes": len(counts)}
                   for line, counts in sorted(outcomes.items())
                   if any(c for c in counts) and not all(c for c in counts)]
        found[path] = {"untaken_branches": untaken, "skipped": _ranges(data["lines"])}
    return found


def _grep(repo, *args):
    run = subprocess.run(["git", "grep", "-I", "-n", *args], cwd=repo, capture_output=True, text=True)
    hits = []
    for row in run.stdout.splitlines():
        path, line, text = row.split(":", 2)
        if not is_test_path(path):
            hits.append((path, int(line), text))
    return hits


def find_sinks(repo):
    """Every non-test code line that looks like an outgoing provider call, in path order."""
    args = [arg for pattern in SINK_PATTERNS for arg in ("-e", pattern)]
    return [{"path": path, "line": line, "text": text.strip()}
            for path, line, text in sorted(_grep(repo, "-E", *args))
            if path.endswith(CODE_SUFFIXES) and not COMMENT.match(text) and not INBOUND.search(text)]


def mark_executed(sinks, coverage):
    """executed: True/False, or None for a line a covered file does not list as code (a docstring, a comment)."""
    def state(sink):
        lines = coverage.get(sink["path"], {}).get("lines")
        if lines and sink["line"] not in lines:
            return None
        return (lines or {}).get(sink["line"], 0) > 0
    return [{**s, "executed": state(s)} for s in sinks]


def _strings(text):
    try:
        value = json.loads(text)
    except ValueError:
        return [text]
    out = []

    def walk(v):
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, dict):
            for item in v.values():
                walk(item)
        elif isinstance(v, list):
            for item in v:
                walk(item)
    walk(value)
    return out


def _probes(text, exclude):
    """Long distinct lines in block order, spread over the whole block (a system prompt joins many files)."""
    lines = []
    for line in (line.strip() for s in _strings(text) for line in s.splitlines()):
        if len(line) >= MIN_PROBE and line not in lines and not any(x in line for x in exclude):
            lines.append(line)
    step = -(-len(lines) // MAX_PROBES) or 1
    return [line[:PROBE_CHARS] for line in lines[::step]]


def _locate(repo, probe):
    """Files containing the probe; a line built at runtime (a timestamp, a path) is retried by its literal head."""
    hits = _grep(repo, "-F", "-e", probe)
    head = re.split(r"\d", probe, maxsplit=1)[0]
    if not hits and len(head) >= MIN_HEAD and head != probe:
        probe, hits = head, _grep(repo, "-F", "-e", head)
    return {"text": probe, "hits": [f"{path}:{line}" for path, line, _ in hits]}


def block_sources(bodies, wire, repo, exclude=()):
    """Each distinct non-assistant block once, with the tracked files that contain its text."""
    seen, out = set(), []
    for k, body in enumerate(bodies, 1):
        for block in blocks(body, wire):
            if "(assistant)" in block["where"] or block["text"] in seen:
                continue
            seen.add(block["text"])
            probes = [_locate(repo, p) for p in _probes(block["text"], exclude)]
            sources = sorted({hit for p in probes for hit in p["hits"]})
            out.append({"where": block["where"], "request": k, "probes": probes, "sources": sources})
    return out
