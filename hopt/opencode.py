"""Experimental OpenCode v2 CLI backend; agent usage is separate from paid cache validation."""

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

MODEL = "opencode/deepseek-v4.1-flash-free"
GO_MODEL = "opencode-go/deepseek-v4.1-flash"
MODELS = {MODEL, GO_MODEL, "opencode/nemotron-3.5-lightning-free"}
CONTEXT = 512000  # CLI probes accepted 477,360 input tokens; larger inputs were rejected.


def import_console_auth(binary, env, cwd):
    """Transfer only the active Console credential through stdin, never through run logs."""
    try:
        exported = subprocess.run([binary, "auth", "export", "OpenCode Console", "--standalone"],
                                  capture_output=True, text=True, timeout=30, check=True)
        credentials = [c for c in json.loads(exported.stdout) if c.get("active")]
        if not credentials:
            raise ValueError("No active Console credential")
        subprocess.run([binary, "auth", "import", "--standalone"], input=json.dumps(credentials),
                       capture_output=True, text=True, timeout=30, check=True, env=env, cwd=cwd)
    except (subprocess.SubprocessError, OSError, ValueError, TypeError, AttributeError):
        raise ValueError("Could not import the active OpenCode Console login for Go") from None


def prepare(folder, cwd, schema, model, tools, allowed, readable, state_dir, session_id, resume, binary):
    if model not in MODELS:
        raise ValueError(f"Unsupported OpenCode model {model}; select an allowed free model or explicit Go model")
    runtime = folder / "opencode"
    runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
    runtime.chmod(0o700)
    config = runtime / "config" / "opencode"
    config.mkdir(parents=True, exist_ok=True)
    permissions = [{"action": "*", "resource": "*", "effect": "deny"}]
    mapping = {"Read": "read", "Grep": "grep", "Glob": "glob", "Edit": "edit", "Write": "edit", "Bash": "shell"}
    for tool in ("Read,Grep,Glob" if tools is None else tools).split(","):
        if not tool:
            continue
        if tool not in mapping:
            raise ValueError(f"Unsupported OpenCode tool permission: {tool}")
        patterns = re.findall(re.escape(tool) + r"\(([^)]+)\)", allowed or "") or ["*"]
        if mapping[tool] in ("read", "edit"):
            prefix = str(Path(cwd).resolve()) + "/"
            patterns = [p.removeprefix(prefix).removeprefix("./") for p in patterns]
        elif tool in ("Grep", "Glob"):
            # OpenCode matches search expressions here; external_directory and read rules bound file access.
            patterns = ["*"]
        permissions.extend({"action": mapping[tool], "resource": p, "effect": "allow"} for p in patterns)
    permissions.extend({"action": "external_directory", "resource": str(Path(p).resolve()) + "/*", "effect": "allow"}
                       for p in readable)
    conf = {"update": "disable", "snapshot": False,
            "agents": {"hopt": {"mode": "primary", "permissions": permissions}},
            "policies": [{"action": "provider.use", "resource": "*", "effect": "deny"},
                         {"action": "provider.use", "resource": model.split("/")[0], "effect": "allow"},
                         *[{"action": "tool.use", "resource": action + ":*", "effect": "deny"}
                           for action in ("subagent", "skill", "websearch")]]}
    if model in (MODEL, GO_MODEL):
        provider, name = model.split("/", 1)
        conf["providers"] = {provider: {"models": {name: {"limit": {"context": CONTEXT}}}}}
    (config / "opencode.json").write_text(json.dumps(conf))
    env = {k: v for k, v in os.environ.items() if not re.search(r"(API_KEY|SECRET|PASSWORD|ACCESS_TOKEN|AUTH_TOKEN)$", k)}
    # Only discovery/A share history; independent workers must not race SQLite bootstrap.
    state = Path(state_dir) if state_dir and (session_id or resume) else runtime
    env.update(XDG_CONFIG_HOME=str(runtime / "config"), XDG_DATA_HOME=str(state / "data"),
               XDG_STATE_HOME=str(state / "state"), XDG_CACHE_HOME=str(state / "cache"),
               OPENCODE_DISABLE_PROJECT_CONFIG="1", PWD=str(Path(cwd).resolve()))
    # Isolate OpenCode config without hiding the Selector's existing GitHub CLI login.
    env["GH_CONFIG_DIR"] = os.environ.get("GH_CONFIG_DIR", str(Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "gh"))
    if model == GO_MODEL:
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        state.chmod(0o700)
        imported = state / "console-auth-imported"
        if not imported.exists():
            import_console_auth(binary, env, cwd)
            imported.touch(mode=0o600)
    # Free-model requests require a CLI-created session ID; arbitrary hopt UUIDs are rejected.
    command = [binary, "run", "--standalone", "--model", model, "--agent", "hopt",
               "--title", "hopt " + folder.name, "--format", "json"]
    if alias := resume or session_id:
        ref = state / "sessions" / (hashlib.sha256(alias.encode()).hexdigest() + ".json")
        if resume and not ref.exists():
            raise ValueError("OpenCode continuation has no saved CLI session ID")
        (folder / "opencode-session.json").write_text(json.dumps({"ref": str(ref.resolve())}))
        if ref.exists():
            command += ["--session", json.loads(ref.read_text())["id"]]
    instruction = ("\nReturn your final answer as ONLY one JSON value matching this schema. No Markdown or prose "
                   "outside the JSON. The host validates the answer.\n" + json.dumps(schema))
    return command, env, instruction


def _well_formed(row):
    """An event the readers below can take: an object whose part, when present, is an object, with the message ID a
    step_finish settles and the text a text event carries."""
    if not isinstance(row, dict) or not isinstance(row.get("part", {}), dict) or not isinstance(row.get("error", {}), dict):
        return False
    part = row.get("part", {})
    return not (row.get("type") == "step_finish" and not isinstance(part.get("messageID"), str)
                or row.get("type") == "text" and not isinstance(part.get("text"), str))


def events(folder):
    """The session's event stream. A line that is not JSON, or is JSON of another shape, becomes a malformed_event:
    usage and result then report unknown cost and an unsettled answer instead of raising."""
    path = folder / "events.jsonl"
    rows = []
    for line in path.read_text().split("\n") if path.exists() else []:
        if line.strip():
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                row = None
            rows.append(row if _well_formed(row) else {"type": "malformed_event"})
    return rows


def capture(folder, command, env, cwd):
    """Export canonical completion/usage: v2.0.29 can omit step_finish events on success."""
    rows = events(folder)
    ids = {r["sessionID"] for r in rows if r.get("sessionID")}
    if len(ids) != 1:
        return
    sid = ids.pop()
    reference = folder / "opencode-session.json"
    if reference.exists():
        ref = Path(json.loads(reference.read_text())["ref"])
        ref.parent.mkdir(parents=True, exist_ok=True)
        ref.write_text(json.dumps({"id": sid}))
    mids = {r.get("part", {}).get("messageID") for r in rows if r.get("part", {}).get("messageID")}
    finishes = {r["part"]["messageID"] for r in rows if r.get("type") == "step_finish"}
    if not (mids - finishes):
        return
    try:
        exported = subprocess.run([command[0], "session", "export", sid, "--standalone"], cwd=cwd, env=env,
                                  capture_output=True, text=True, timeout=15, check=True)
        data = json.loads(exported.stdout)
        if data["info"]["id"] != sid:
            raise ValueError("OpenCode exported a different session")
        (folder / "export.json").write_text(json.dumps(data))
    except (subprocess.SubprocessError, OSError, ValueError, KeyError) as error:
        (folder / "export-error.log").write_text(str(error))


def messages(folder, rows):
    path = folder / "export.json"
    if not path.exists():
        return []
    mids = {r.get("part", {}).get("messageID") for r in rows}
    # A resumed export contains discovery history; count only this invocation's streamed messages.
    return [m for m in json.loads(path.read_text())["messages"]
            if m.get("type") == "assistant" and m["id"] in mids]


def usage(folder, final=False):
    rows = events(folder)
    steps = {r["part"]["messageID"]: r["part"] for r in rows if r.get("type") == "step_finish"}
    steps.update({m["id"]: m for m in messages(folder, rows) if m.get("time", {}).get("completed")})
    starts = {r["part"]["messageID"] for r in rows if r.get("part", {}).get("messageID")}
    errors = [r.get("error", {}) for r in rows if r.get("type") == "error"]
    rejected = bool(errors) and all(e.get("type") == "provider.quota" for e in errors) and not starts and not steps
    costs = [p.get("cost") for p in steps.values()]
    reported = sum(c for c in costs if isinstance(c, (int, float)) and c >= 0)
    known = all(isinstance(c, (int, float)) and c >= 0 for c in costs)
    if final:
        # The real accounting risk is a started message with no settlement. A between-step provider error after
        # every message settled (for example a quota refusal) costs nothing and must not fabricate unknown spend.
        known = known and (bool(steps) or rejected) and not (starts - steps.keys()) and not any(
            r.get("type") == "malformed_event" for r in rows)
    attempt_cost = sum(costs) if known else None
    prior = []
    for attempt in sorted((folder / "attempts").glob("*")):
        path = attempt / "usage.json"
        value = json.loads(path.read_text()) if path.exists() else {}
        prior.append(value.get("attempt_cost_usd", value.get("total_cost_usd")))
    costs = [*prior, attempt_cost]
    total = sum(costs) if all(c is not None for c in costs) else None
    metadata = folder / "session.json"
    model = json.loads(metadata.read_text()).get("model", MODEL) if metadata.exists() else MODEL
    return {"total_cost_usd": total, "attempt_cost_usd": attempt_cost, "attempts": len(costs),
            "attempt_reported_cost_usd": reported, "unaccounted_message_ids": sorted(starts - steps.keys()),
            "cost_status": "reported" if total is not None else "unknown", "model": model,
            "cost_basis": "OpenCode reported cost, not Opus API-equivalent subscription usage",
            "malformed_events": sum(r.get("type") == "malformed_event" for r in rows),
            "steps": len(steps), "step_usage": [{"message_id": mid, "tokens": p.get("tokens"), "cost": p.get("cost")}
                                               for mid, p in steps.items()], "errors": errors}


def _retain_rejected(folder, reason, text=None, rows=None):
    """Keep the stream's terminal text when an answer is not accepted, without ever writing result.json."""
    value = {"reason": reason,
             "text": text if isinstance(text, str) else None,
             "errors": [r.get("error") for r in (rows or []) if r.get("type") == "error"],
             "malformed_events": sum(1 for r in (rows or []) if r.get("type") == "malformed_event")}
    (folder / "answer-rejected.json").write_text(json.dumps(value, indent=1) + "\n")


def result(folder):
    """The final answer only when the stream proves it finished: a positively completed assistant message (or a
    terminal step_finish with reason stop) and no started-but-unsettled message. A transport error after that point
    does not discard the answer; an error with no completed terminal step still fails and keeps its raw text as
    evidence in answer-rejected.json."""
    rows = events(folder)
    starts = {r.get("part", {}).get("messageID") for r in rows if r.get("part", {}).get("messageID")}
    finished = {r["part"]["messageID"] for r in rows if r.get("type") == "step_finish"}
    exported = messages(folder, rows)
    completed = {m["id"] for m in exported if m.get("finish") == "stop" and m.get("time", {}).get("completed")}
    stopped = {r["part"]["messageID"] for r in rows
               if r.get("type") == "step_finish" and r["part"].get("reason") == "stop"}
    in_flight = starts - (finished | completed)
    malformed = any(r.get("type") == "malformed_event" for r in rows)
    if not (completed or stopped) or in_flight or malformed:
        text = None
        if exported:
            text = "".join(p["text"] for m in exported for p in m.get("content", []) if p.get("type") == "text")
        else:
            latest = [r for r in rows if r.get("type") == "text"]
            text = "".join(r["part"]["text"] for r in latest) if latest else None
        reason = ("OpenCode has no completed final answer"
                  if not (completed or stopped) else "OpenCode has a started message with no settlement")
        if malformed:
            reason = "OpenCode stream is malformed; terminal completion needs reconciliation"
        _retain_rejected(folder, reason, text, rows)
        raise ValueError(f"{reason}; see events.jsonl and answer-rejected.json")
    terminal_message = next((m for m in reversed(exported) if m["id"] in completed), None)
    if terminal_message is not None:
        text = "".join(p["text"] for p in terminal_message.get("content", []) if p.get("type") == "text")
    else:
        mid = next((r["part"]["messageID"] for r in reversed(rows)
                    if r.get("type") == "step_finish" and r["part"].get("reason") == "stop"), None)
        text = "".join(r["part"]["text"] for r in rows if r.get("type") == "text" and r["part"].get("messageID") == mid)
    try:
        return json.loads(text), json.loads((folder / "usage.json").read_text())
    except (json.JSONDecodeError, TypeError) as error:
        _retain_rejected(folder, f"the terminal answer is not valid JSON: {error}", text, rows)
        raise ValueError(f"OpenCode terminal answer is not valid JSON: {error}; see answer-rejected.json") from error



def main(argv=None):
    """Small read-only backend pilot, without Anthropic measurement calls."""
    import argparse
    from hopt import agents
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    root = args.out.resolve()
    workspace = root / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    source = workspace / "request.py"
    if not source.exists():
        source.write_text('import time\n\ndef request(question):\n'
                          '    return {"system": f"You are helpful. Time: {time.time()}", "user": question}\n')
    schema = {"type": "object", "properties": {name: {"type": "string"}
                                               for name in ("mechanism", "evidence", "suggested_change")}}
    try:
        answer = agents.ask("opencode", "Read request.py. Identify a potential prompt-prefix cache problem, cite "
                            "the relevant source, and suggest the smallest change. Do not edit files or claim "
                            "measured savings. This is a backend pilot on a toy example, not blind discovery.",
                            schema, root / "agent", workspace, 120, model=MODEL)
    except (agents.AgentProcessError, ValueError) as error:
        print(json.dumps({"status": "failed", "error": str(error), "evidence": str(root / "agent")}, indent=2))
        return 1
    print(json.dumps({"status": "completed", "answer": answer, "evidence": str(root / "agent")}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
