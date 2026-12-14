#!/usr/bin/env python3
"""Fake claude/codex CLI driven by the JSON script in FAKE_CLI_SCRIPT.

Mode follows argv (codex when argv[1] is "exec"). Script keys: result (dict) or results (list, consumed in
call order), exit, sleep, cost, touch (path created during the run).
"""
import json
import fcntl
import os
from pathlib import Path
import sys
import time

script_path = Path(os.environ["FAKE_CLI_SCRIPT"])
script = json.loads(script_path.read_text())
if sys.argv[1:3] == ["session", "export"]:
    if script.get("export_error"):
        sys.exit(1)
    print(script_path.with_suffix(".export.json").read_text())
    sys.exit(0)
prompt = sys.stdin.read()
log = os.environ.get("FAKE_CLI_LOG")
if log:
    with open(log, "a") as handle:
        handle.write(json.dumps({"argv": sys.argv[1:], "prompt": prompt,
                                 "pwd": os.environ.get("PWD"), "config_home": os.environ.get("XDG_CONFIG_HOME"),
                                 "api_key_in_env": "ANTHROPIC_API_KEY" in os.environ}) + "\n")
counter = script_path.with_suffix(".count")
with script_path.with_suffix(".lock").open("a") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    index = int(counter.read_text()) if counter.exists() else 0
    counter.write_text(str(index + 1))
if "exit_from_call" in script and index + 1 >= script["exit_from_call"]:
    sys.exit(1)
# session_events: like the real Claude CLI, tag the stream with the session id (--session-id or --resume).
argv = sys.argv[1:]
session = next((argv[i + 1] for i, a in enumerate(argv[:-1]) if a in ("--session-id", "--resume")), "fixture-session")
if script.get("session_events") and "exec" not in argv[:1]:
    print(json.dumps({"type": "system", "subtype": "init", "session_id": session}), flush=True)
if index < script.get("limit_calls", 0):
    if script.get("limit_after_progress"):  # the session worked a while before the limit hit
        print(json.dumps({"type": "assistant", "session_id": session, "message": {"id": "halfway", "model": "claude-opus-5-5", "content": [{"type": "text", "text": "halfway"}],
                                                                           "usage": {"input_tokens": 1000, "output_tokens": 10}}}), flush=True)
    message = script.get("limit_message", "You've hit your 5-hour limit · resets 1:10am (America/Chicago)")
    if "exec" in sys.argv[1:2]:
        print(json.dumps({"type": "error", "message": message}))
    else:
        print(json.dumps({"type": "result", "is_error": True, "api_error_status": 429,
                          "api_error": "usage_limit_reached", "result": message}))
    sys.exit(1)
if "results" in script:
    result = script["results"][min(index, len(script["results"]) - 1)]
else:
    result = script.get("result", {})
for path in ([script["touch"]] if isinstance(script.get("touch"), str) else script.get("touch", [])):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text("changed\n")
for event in script.get("early_events", []):  # streamed before the sleep, like usage arriving mid-session
    print(json.dumps(event), flush=True)
if sys.argv[1:2] not in (["exec"], ["run"]) and not any(e.get("type") == "assistant" for e in
                                          script.get("early_events", []) + script.get("events", [])):
    # Default fixtures price ordinary Opus input at $4/M; explicit streams test divergent terminal costs.
    print(json.dumps({"type": "assistant", "message": {"id": "fixture", "model": "claude-opus-5-5",
                      "usage": {"input_tokens": round(script.get("cost", 0) / 0.000004), "output_tokens": 0}}}), flush=True)
time.sleep(script.get("sleep", 0))
for event in script.get("events", []):
    print(json.dumps(event), flush=True)
if script.get("exit", 0):
    sys.exit(script["exit"])
if sys.argv[1:2] == ["run"]:
    sid = sys.argv[sys.argv.index("--session") + 1] if "--session" in sys.argv else "ses_fixture"
    part = {"messageID": f"msg_fixture_{index}", "sessionID": sid}
    print(json.dumps({"type": "step_start", "sessionID": sid, "part": part}))
    print(json.dumps({"type": "text", "sessionID": sid, "part": {**part, "text": json.dumps(result)}}))
    if script.get("omit_finish"):
        export = script_path.with_suffix(".export.json")
        data = json.loads(export.read_text()) if export.exists() else {"info": {"id": sid}, "messages": []}
        data["messages"].append({"id": part["messageID"], "type": "assistant", "finish": "stop",
            "time": {"completed": 1}, "cost": script.get("cost", 0), "tokens": {"input": 10, "output": 5},
            "content": [{"type": "text", "text": json.dumps(result)}]})
        export.write_text(json.dumps(data))
    else:
        print(json.dumps({"type": "step_finish", "sessionID": sid, "part": {**part, "reason": "stop",
                          "cost": script.get("cost", 0), "tokens": {"input": 10, "output": 5}}}))
elif "exec" not in sys.argv[1:2]:
    print(json.dumps({"type": "result", "is_error": False, "structured_output": result,
                      "total_cost_usd": script.get("cost", 0.0), "usage": {}}))
else:
    out = sys.argv[sys.argv.index("--output-last-message") + 1]
    Path(out).write_text(json.dumps(result))
    print(json.dumps({"type": "turn.completed", "usage": script.get("usage", {"input_tokens": 1, "output_tokens": 0})}))
