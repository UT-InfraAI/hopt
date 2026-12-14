"""Execution-grounded detection: put the harness into the states its inventory names, capture the real requests,
and let a mechanical prefix check (hopt.prefix), not model judgment, decide where cache reuse breaks.

1. An Opus session builds a driver that runs the harness's own request-building code against a fake model and
   captures request bodies for a baseline session and several state scenarios (in the sandbox container).
2. hopt.prefix compares consecutive requests: prefix breaks, unreachable cache entries, never-read writes.
3. A read-only Opus session traces each mechanical signal back to the code that produced it."""

import json
from pathlib import Path
import re
import shutil
import subprocess

from hopt import containers, events
from hopt.agents import ask
from hopt.detect import guarded_ask, rule_ids, scout_inventory, write_candidates
from hopt.findings import load_schema, to_candidates
from hopt.prefix import check_sequence
from hopt.prompts import static_prompt
from hopt.repro import fixture_png, staged_diff

WORK = ".hopt-probe"
TIMEOUT = 2700
MAX_SCENARIOS = 6
DEPENDENCY_DIRS = {"node_modules", ".venv", "venv", "site-packages", "target", "__pycache__", ".cache"}
DRIVER_SUFFIXES = (".lcov", ".py", ".ts", ".js", ".mjs", ".cjs", ".sh", ".md", ".json", ".toml", ".yaml", ".yml")

PROBE_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["wire_format", "real_builder", "driver_files", "scenarios", "notes"],
    "properties": {
        "wire_format": {"type": "string", "enum": ["anthropic-messages", "openai-chat", "openai-responses", "none"]},
        "real_builder": {"type": "string"}, "driver_files": {"type": "array", "items": {"type": "string"}},
        "notes": {"type": "string"},
        "scenarios": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["id", "state", "inventory_rows", "how", "requests"],
            "properties": {"id": {"type": "string"}, "state": {"type": "string"},
                           "inventory_rows": {"type": "array", "items": {"type": "string"}},
                           "how": {"type": "string"}, "requests": {"type": "integer"}}}}}}


def probe_prompt(repo, container, inventory):
    return f"""You build a request-capture driver for the agent harness in the repository at {repo} (mounted at /work
inside the sandbox container `{container}`), then use it to capture the provider requests the harness sends in
several states. You do not judge whether anything is a bug; a mechanical check reads your captures afterwards.

Rules:
- Run commands ONLY as: docker exec {container} sh -lc 'cd /work && <command>'. Nothing else runs.
  The container has network access for installing dependencies; install only what the driver needs.
- Put the driver and everything it writes under /work/{WORK}/. Do not edit tracked files unless a state can
  only be reached through configuration the harness reads from the repository. Do not touch .git.

Steps:
1. Find the code path that builds provider requests in a normal agent session, the path a real user hits.
   Write a driver that runs that path with only the network call replaced by a fake model: the fake records the
   exact serialized request body and returns scripted replies (plain text, and tool calls where a scenario
   needs a tool loop). Patch the HTTP client or SDK transport, not the request construction, so every byte of
   the body comes from the harness. Choose a cache-capable route (Anthropic Messages, or an OpenAI-compatible
   route to an Anthropic model) and enable prompt caching the way a user would.
2. Scenario "baseline": an ordinary session of at least 4 user turns, including one tool loop.
3. Up to {MAX_SCENARIOS - 1} state scenarios. From the inventory below, pick rows whose content changes only under some
   state, preferring different states. Put the harness into that state the way a user or deployment would:
   install a minimal plugin or hook, attach an image ({WORK}/fixture.png is a valid PNG), grow history past the
   compaction, pruning or summarization threshold (lower the threshold through the harness's own settings if it
   allows), edit a workspace or memory file between turns, start a new process or agent instance between
   messages, or trigger the harness's helper requests. Capture at least 3 consecutive requests that span the
   state change.
4. Save each scenario's main-loop requests in send order as {WORK}/<scenario-id>/req-1.json, req-2.json, ... and
   any helper requests (summarizers, condensers, titles) as {WORK}/<scenario-id>/helper-1.json, ... exactly as
   sent. Never write or edit a body by hand. If a state cannot be reached, say why in notes instead.
5. Report the code path you drove (file:function) in real_builder and, per scenario, the inventory rows it
   exercises and how the state was triggered.

INVENTORY (unverified rows from a cheaper model):
{json.dumps(inventory, ensure_ascii=False)}
"""


def attribution_prompt(repo, probe, reports):
    return f"""Analyze the local repository at {repo}, following the instructions in the system prompt.

A driver ran the harness's own request-building code against a fake model in the scenarios below and captured
every request. A mechanical comparison of consecutive requests (no model judgment) found these signals:
- breaks: request k+1 does not repeat block `where` of request k unchanged, so request k's cache cannot be read
  from that block onward (before/after are excerpts of the two versions);
- lookback_misses: request k+1's nearest cache marker is more than 20 blocks past request k's last marker;
- unread_writes: a request marks a prefix for caching that no later captured request repeats.

For each signal, trace the differing block back to the code that builds it, cite that code, name the state that
triggers it, and judge whether it wastes cache in real use. Report each real problem as a finding. A signal caused
only by the driver (its fake replies, its own scaffolding) is not a finding; mention it under limitations.

DRIVER REPORT:
{json.dumps(probe, ensure_ascii=False)}

SIGNALS PER SCENARIO:
{json.dumps(reports, ensure_ascii=False)}
"""


def numbered(folder, prefix):
    """prefix-N.json files of folder in numeric order. Side files an agent may leave next to them (req-1.headers.json,
    req-meta.json) are not requests."""
    rows = [(int(m.group(1)), p) for p in Path(folder).glob(f"{prefix}-*.json")
            if (m := re.fullmatch(rf"{re.escape(prefix)}-(\d+)\.json", p.name))]
    return [p for _, p in sorted(rows)]


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout


def prepare(repo):
    exclude = Path(repo) / ".git" / "info" / "exclude"
    if WORK not in exclude.read_text():
        exclude.write_text(exclude.read_text() + f"\n{WORK}/\n")
    (Path(repo) / WORK).mkdir(exist_ok=True)
    (Path(repo) / WORK / "fixture.png").write_bytes(fixture_png())


def snapshot_and_revert(repo, folder):
    """Keep the driver and captured bodies (not installed dependencies), then restore the pinned commit."""
    work, capture = Path(repo) / WORK, folder / "capture"
    for path in work.rglob("*"):
        if path.is_file() and path.suffix in DRIVER_SUFFIXES and not DEPENDENCY_DIRS & set(path.parts):
            target = capture / path.relative_to(work)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(path, target)
    _git(repo, "add", "-A", "--", ".")
    (folder / "patch.diff").write_bytes(staged_diff(repo))
    _git(repo, "reset", "-q", "--hard", "HEAD")
    _git(repo, "clean", "-q", "-fd")
    shutil.rmtree(work, ignore_errors=True)


def check_capture(capture, wire):
    """Run the mechanical checks on every scenario folder; helper requests are checked for never-read writes."""
    reports = {}
    for scenario in sorted(p for p in capture.iterdir() if p.is_dir()):
        main = [json.loads(p.read_text()) for p in numbered(scenario, "req")]
        if not main:
            continue
        report = check_sequence(main, wire)
        for helper in numbered(scenario, "helper"):
            unread = check_sequence([json.loads(helper.read_text()), *main], wire)["unread_writes"]
            report["unread_writes"] += [{**u, "request": helper.name} for u in unread if u["request"] == 1]
        reports[scenario.name] = report
    return reports


def run_probe(out, repo, harness, language, rulebook, binaries=None):
    """Probe detection for a harness whose scout inventory already exists in out/scout/inventory.json."""
    out = Path(out)
    folder = out / "probe"
    inventory = json.loads((out / "scout" / "inventory.json").read_text())
    if not (folder / "driver" / "result.json").exists():
        container = containers.start(harness, repo, language)
        prepare(repo)
        try:
            events.emit("progress", stage="probe", done=0, total=2, item="build driver and capture states")
            ask("claude", probe_prompt(repo, container, inventory), PROBE_SCHEMA, folder / "driver", repo, TIMEOUT,
                binaries=binaries, tools="Read,Grep,Glob,Edit,Write,Bash",
                allowed=f"Read,Grep,Glob,Edit(./**),Bash(docker exec {container} *)")
        finally:
            folder.mkdir(parents=True, exist_ok=True)
            snapshot_and_revert(repo, folder)
            containers.stop(harness)
    probe = json.loads((folder / "driver" / "result.json").read_text())
    reports = check_capture(folder / "capture", probe["wire_format"])
    (folder / "signals.json").write_text(json.dumps(reports, ensure_ascii=False, indent=2) + "\n")
    events.emit("progress", stage="probe", done=1, total=2, item="attribute mechanical signals")
    result = guarded_ask("claude", attribution_prompt(repo, probe, reports), load_schema(), folder / "attribution",
                         repo, TIMEOUT, binaries, system=static_prompt(rulebook))
    return write_candidates(folder, to_candidates(result, repo, rule_ids(rulebook), harness, "probe", "attribution"))


def run_probe_mode(repo, harness, out, rulebook, binaries=None, language=None):
    """Detection mode: scout inventory (reused when present), then the probe."""
    scout_inventory(repo, out, binaries)
    return run_probe(out, repo, harness, language, rulebook, binaries)
