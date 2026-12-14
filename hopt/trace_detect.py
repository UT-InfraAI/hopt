"""Detect prefix changes by capturing requests under coverage.

A. Opus builds a scenario-ready driver and captures a baseline session under coverage.
B/C. Code finds provider call sites and the files behind each request block (hopt.trace).
D. Sonnet walks back from those files to the branches the baseline never ran: one row per condition.
E. Per condition (at most MAX_CONDITIONS), Opus adds a scenario that enters that state; coverage confirms the
   branch really ran.
F. hopt.prefix compares the captured requests. G. Opus attributes the signals. H. A coverage report per condition."""

import json
from pathlib import Path
import shutil

from hopt import containers, events
from hopt.agents import ask
from hopt.detect import SCOUT_MODEL, guarded_ask, rule_ids, write_candidates
from hopt.findings import load_schema, to_candidates
from hopt.probe import WORK, attribution_prompt, check_capture, numbered, prepare, snapshot_and_revert
from hopt.prompts import static_prompt
from hopt.prefix import subtract as new_signals
from hopt.trace import block_sources, find_sinks, mark_executed, parse_lcov, unexecuted

MAX_CONDITIONS = 16  # scenarios cost about $0.25 each (nanobot pilot)
MAX_ROWS = 800
TIMEOUTS = {"driver": 2700, "conditions": 1200, "scenario": 1500, "attribution": 2700}
CONTAINER_ROOT = "/work"
AXES = ["time", "size", "external_input", "extension", "process", "helper_request", "turn_shape", "concurrency",
        "other"]

STRING, INTEGER = {"type": "string"}, {"type": "integer"}
DRIVER_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["wire_format", "real_builder", "setup_command", "run_command", "scenario_api", "clock_control",
                 "inputs", "notes"],
    "properties": {
        "wire_format": {"type": "string", "enum": ["anthropic-messages", "openai-chat", "openai-responses", "none"]},
        "real_builder": STRING, "setup_command": STRING, "run_command": STRING, "scenario_api": STRING,
        "clock_control": STRING, "inputs": {"type": "array", "items": STRING}, "notes": STRING}}
CONDITIONS_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["conditions", "notes"],
    "properties": {"notes": STRING, "conditions": {"type": "array", "items": {
        "type": "object", "additionalProperties": False,
        "required": ["id", "block", "chain", "branch", "condition", "trigger", "reachable", "axis", "kind"],
        "properties": {
            "id": STRING, "block": STRING, "chain": {"type": "array", "items": STRING}, "branch": STRING,
            "condition": STRING, "trigger": STRING,
            "reachable": {"type": "string", "enum": ["yes", "needs_clock", "needs_external", "no"]},
            "axis": {"type": "string", "enum": AXES},
            "kind": {"type": "string", "enum": ["changes_itself", "setting"]}}}}}}
SCENARIO_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["scenario_id", "how", "requests", "notes"],
    "properties": {"scenario_id": STRING, "how": STRING, "requests": INTEGER, "notes": STRING}}


def driver_prompt(repo, container):
    return f"""You build a request-capture driver for the agent harness in the repository at {repo} (mounted at
{CONTAINER_ROOT} inside the sandbox container `{container}`). Other sessions will later add scenarios to it, so
build it to be extended. You do not judge whether anything is a bug.

Rules:
- Run commands ONLY as: docker exec {container} sh -lc 'cd {CONTAINER_ROOT} && <command>'. Nothing else runs.
  The container has network access for installing dependencies; install only what the driver needs.
- Put everything under {CONTAINER_ROOT}/{WORK}/. Do not edit tracked files unless a state can only be reached
  through configuration the harness reads from the repository. Do not touch .git.

Build:
1. Find the code path that builds provider requests in a normal agent session, the path a real user hits. Drive it
   with only the network replaced by a fake model: a local server (or transport patch below request construction)
   that records each exact serialized request body and returns scripted replies, including tool calls. Every byte
   of the body must come from the harness. Use a cache-capable route (Anthropic Messages, an OpenAI-compatible
   route to an Anthropic model, or OpenAI Responses for harnesses that only speak it) with caching enabled the way
   a user would.
2. Layout: driver code in {WORK}/driver/; one scenario per file in {WORK}/driver/scenarios/<id>.*; one command
   runs one scenario under line and branch coverage of the harness's own source (not dependencies, not the
   driver) and writes {WORK}/<id>/req-1.json, req-2.json, ... (main-loop requests in send order),
   {WORK}/<id>/helper-1.json, ... (summarizers, titles, other helper requests) and {WORK}/<id>/coverage.lcov
   (LCOV with absolute {CONTAINER_ROOT}/... paths). Coverage tools: Python `coverage run --branch` then
   `coverage lcov`; JS/TS `c8 --reporter=lcov`; Rust `cargo llvm-cov --lcov` limited to the crates involved.
3. Give scenarios control over time and thresholds: a fake clock or a way to advance the time the harness reads,
   and a way to lower compaction, pruning or TTL limits through the harness's own settings where it has them.
4. Write and run the scenario "baseline": an ordinary session of at least 4 user turns in one process, including
   one tool loop. Write no other scenario.
5. Report: run_command with the literal placeholder {{scenario}}; setup_command that reinstalls dependencies in a
   fresh container; scenario_api (how to write a new scenario file: what it may call, how it scripts replies,
   advances time, changes settings, restarts the process); clock_control; inputs (every user message and scripted
   reply text you used, verbatim); real_builder (file:function you drove).
"""


def _code_line(repo, at):
    path, line = at.rsplit(":", 1)
    try:
        return (Path(repo) / path).read_text(errors="replace").splitlines()[int(line) - 1].strip()[:160]
    except (OSError, IndexError, ValueError):
        return ""


def unexecuted_rows(found, repo):
    """Branch outcomes the baseline never took; for files without branch data, line ranges that never ran."""
    rows = []
    for path, data in sorted(found.items()):
        for b in data["untaken_branches"]:
            at = f"{path}:{b['line']}"
            rows.append({"at": at, "code": _code_line(repo, at), "kind": "branch"})
        if not data["untaken_branches"]:
            for start, end in data["skipped"]:
                at = f"{path}:{start}"
                rows.append({"at": at, "code": _code_line(repo, at), "kind": f"lines {start}-{end} never ran"})
    return rows[:MAX_ROWS]


def conditions_prompt(repo, driver, sources, sinks, rows):
    return f"""Read-only source inspection of the agent harness at {repo}. Do not edit, install or run anything.

A driver ran an ordinary session of this harness against a fake model and captured every request. Code already
matched each request block to the files that contain its text, listed the provider call sites, and listed the
branches the ordinary session never took. Your job: find the conditions under which request content changes.

For each block source below, walk back through the code that writes, appends to, removes from or reorders that
content (callers, assignments, hooks, persistence, settings) until you reach a branch, timer, hook, setting or
event that decides it. Prefer branches from the NEVER-TAKEN list: those are states the ordinary session never
entered. Also make one row for every provider call site the session never executed (a helper request, another
client such as a desktop app) and for every hook or plugin point that lets outside code change request content.

One row per distinct condition:
- block: the request block it changes (a `where` value below), or "helper request" for call sites
- chain: file:line steps from the block source to the branch
- branch: file:line of the deciding branch, exactly as in the NEVER-TAKEN list when it is there, else "none"
- condition: the code that decides (quoted); trigger: how a user or deployment puts the harness in that state
- reachable: yes, needs_clock (time must pass), needs_external (a service or credential), or no (why in trigger)
- axis: {", ".join(AXES)}
- kind: changes_itself when the state arrives during a running session through time, use or the agent's own
  work (idle timeouts, length thresholds, helper requests, files the agent edits, background jobs); setting when a
  user or deployment fixes it before the session (enabled tools, installed plugins, model or provider settings).

DRIVER: {json.dumps({k: driver[k] for k in ("real_builder", "wire_format", "clock_control")}, ensure_ascii=False)}

BLOCK SOURCES (where -> files containing its text):
{json.dumps([{"where": s["where"], "sources": s["sources"][:12]} for s in sources], ensure_ascii=False)}

PROVIDER CALL SITES (executed: true / false / null = not code):
{json.dumps([s for s in sinks if s["executed"] is not None], ensure_ascii=False)}

NEVER-TAKEN ({len(rows)} rows):
{chr(10).join(f"{r['at']}  [{r['kind']}]  {r['code']}" for r in rows)}
"""


_HOW = {
    "changes_itself": "Start from an ordinary session, then let the state arrive the way it would in real use, and "
                      "capture at least 3 consecutive requests that span the change.",
    "setting": "Put the setting in place before the first request and never switch it during the session: changing "
               "a setting legitimately changes requests. Capture at least 4 consecutive requests under it, including "
               "a tool loop, so only differences the setting causes on its own show up.",
}


def scenario_prompt(repo, container, driver, condition):
    return f"""The agent harness at {repo} is mounted at {CONTAINER_ROOT} in the sandbox container `{container}`.
A request-capture driver already exists in {CONTAINER_ROOT}/{WORK}/driver/ (report below). Add ONE scenario that
puts the harness into the state described by the condition, run it, and report. You do not judge whether
anything is a bug.

Rules:
- Run commands ONLY as: docker exec {container} sh -lc 'cd {CONTAINER_ROOT} && <command>'.
- If dependencies are missing, run the driver's setup_command first. Do not edit tracked files unless the state
  can only be reached through configuration the harness reads from the repository. Do not touch .git.
- Scenario id: {condition["id"]}. Write it as {WORK}/driver/scenarios/{condition["id"]}.* using the driver's
  scenario API and run it with run_command. {_HOW[condition.get("kind", "changes_itself")]}
- Make the deciding branch really run ({condition["branch"]}): advance the clock or lower the harness's own
  thresholds rather than waiting. Coverage of this run is checked afterwards. Never write a request body by hand.

CONDITION: {json.dumps(condition, ensure_ascii=False)}
DRIVER: {json.dumps(driver, ensure_ascii=False)}
"""


def reached(branch, base, scenario):
    """Did the scenario run what the baseline did not? None when there is no branch to check. The branch is the
    model's own text: one that does not end in a line number ("a.py:12-14", "agent.ts:buildPrompt") cannot be
    checked either."""
    path, _, line = branch.rpartition(":")
    if not path or not line.isdecimal():
        return None
    line = int(line)
    before = [c for at, c in base.get(path, {}).get("branches", []) if at == line]
    after = [c for at, c in scenario.get(path, {}).get("branches", []) if at == line]
    if before and len(before) == len(after):
        return any(not b and a for b, a in zip(before, after))
    return scenario.get(path, {}).get("lines", {}).get(line, 0) > 0


def _block_rank(bodies, wire):
    from hopt.prefix import blocks
    rank = {}
    for body in bodies:
        for i, block in enumerate(blocks(body, wire)):
            rank.setdefault(block["where"], i)
    return rank


def select(conditions, rank):
    """Distinct reachable conditions, earliest request block first, capped."""
    seen, picked = set(), []
    for c in conditions:
        key = c["branch"] if c["branch"] not in ("", "none") else c["chain"][-1] if c["chain"] else c["id"]
        if key in seen or c["reachable"] == "no":
            continue
        seen.add(key)
        picked.append(c)
    picked.sort(key=lambda c: (c.get("kind") == "setting", rank.get(c["block"], float("inf"))))
    return picked[:MAX_CONDITIONS]


def _status(condition, picked, tested, reports):
    if condition["reachable"] == "no":
        return "unreachable"
    if condition["id"] not in picked:
        return "untested"
    t = tested.get(condition["id"], {})
    if "error" in t:
        return "error"
    report = reports.get(condition["id"])
    if not report:
        return "not_captured"
    if t.get("reached") is False:
        return "not_reached"
    signal = report["breaks"] or report["lookback_misses"] or report["unread_writes"]
    return "signal" if signal else "no_signal"


def coverage_report(conditions, picked, tested, reports):
    rows = [{**{k: c[k] for k in ("id", "axis", "block", "branch", "condition")},
             "reached": tested.get(c["id"], {}).get("reached"),
             "status": _status(c, picked, tested, reports)} for c in conditions]
    axes = {axis: [r["status"] for r in rows if r["axis"] == axis] for axis in AXES}
    return {"conditions": rows, "axes": {a: s for a, s in axes.items() if s},
            "empty_axes": [a for a, s in axes.items() if not s]}


def _lcov(path):
    return parse_lcov(path.read_text(), root=CONTAINER_ROOT) if path.exists() else {}


def _restore(repo, folder):
    """Resuming after the workspace was reverted: put the saved driver back (dependencies are reinstalled)."""
    work = Path(repo) / WORK
    if not work.exists() and (folder / "capture").exists():
        shutil.copytree(folder / "capture", work)


def run_trace(repo, harness, out, rulebook, binaries=None, language=None):
    out = Path(out)
    folder = out / "trace"
    folder.mkdir(parents=True, exist_ok=True)
    container = containers.start(harness, repo, language)
    _restore(repo, folder)
    prepare(repo)
    work = Path(repo) / WORK
    try:
        events.emit("progress", stage="trace", done=0, total=4, item="driver and baseline capture")
        driver = ask("claude", driver_prompt(repo, container), DRIVER_SCHEMA, folder / "driver", repo,
                     TIMEOUTS["driver"], binaries=binaries, tools="Read,Grep,Glob,Edit,Write,Bash",
                     allowed=f"Read,Grep,Glob,Edit(./**),Bash(docker exec {container} *)")
        bodies = [json.loads(p.read_text()) for p in numbered(work / "baseline", "req")]
        base_cov = _lcov(work / "baseline" / "coverage.lcov")
        sources = block_sources(bodies, driver["wire_format"], repo, exclude=driver["inputs"])
        sinks = mark_executed(find_sinks(repo), base_cov)
        rows = unexecuted_rows(unexecuted(base_cov), repo)
        (folder / "map.json").write_text(json.dumps({"sources": sources, "sinks": sinks, "never_taken": rows},
                                                    ensure_ascii=False, indent=2) + "\n")
        events.emit("progress", stage="trace", done=1, total=4, item="conditions")
        found = guarded_ask("claude", conditions_prompt(repo, driver, sources, sinks, rows), CONDITIONS_SCHEMA,
                            folder / "conditions", repo, TIMEOUTS["conditions"], binaries, model=SCOUT_MODEL)
        picked = select(found["conditions"], _block_rank(bodies, driver["wire_format"]))
        tested = {}
        for i, condition in enumerate(picked):
            events.emit("progress", stage="trace", done=2, total=4, item=f"state {i + 1}/{len(picked)}")
            try:
                ask("claude", scenario_prompt(repo, container, driver, condition), SCENARIO_SCHEMA,
                    folder / "scenarios" / condition["id"], repo, TIMEOUTS["scenario"], binaries=binaries,
                    tools="Read,Grep,Glob,Edit,Write,Bash",
                    allowed=f"Read,Grep,Glob,Edit(./**),Bash(docker exec {container} *)")
            except (RuntimeError, OSError, ValueError) as error:
                tested[condition["id"]] = {"error": str(error)}
                continue
            tested[condition["id"]] = {"reached": reached(condition["branch"], base_cov,
                                                          _lcov(work / condition["id"] / "coverage.lcov"))}
    finally:
        snapshot_and_revert(repo, folder)
        containers.stop(harness)
    raw = check_capture(folder / "capture", driver["wire_format"])
    (folder / "signals.json").write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n")
    base = raw.get("baseline", {"breaks": [], "lookback_misses": [], "unread_writes": []})
    reports = {k: v if k == "baseline" else new_signals(v, base) for k, v in raw.items()}
    (folder / "new-signals.json").write_text(json.dumps(reports, ensure_ascii=False, indent=2) + "\n")
    report = coverage_report(found["conditions"], [c["id"] for c in picked], tested, reports)
    (folder / "coverage.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    events.emit("progress", stage="trace", done=3, total=4, item="attribute signals")
    probe = {"driver": driver, "conditions": [c for c in picked if c["id"] in reports],
             "note": "Scenario signals list only differences an ordinary session (baseline) does not already show; "
                     "new_differences names them. Baseline signals are listed in full."}
    signals = {k: v for k, v in reports.items() if k == "baseline" or tested.get(k, {}).get("reached") is not False}
    result = guarded_ask("claude", attribution_prompt(repo, probe, signals), load_schema(), folder / "attribution",
                         repo, TIMEOUTS["attribution"], binaries, system=static_prompt(rulebook))
    return write_candidates(folder, to_candidates(result, repo, rule_ids(rulebook), harness, "trace", "attribution"))
