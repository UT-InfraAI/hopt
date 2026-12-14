"""Run claude/codex CLI sessions with one resumable folder per session."""

from datetime import datetime, timedelta
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import uuid
import sys
import threading
import time
from zoneinfo import ZoneInfo

from hopt import opencode
from hopt import sandbox as arm_isolation  # `sandbox` is also ask()'s Codex write mode

CLAUDE_MODEL = "claude-opus-5-5"
CODEX_MODEL = "gpt-6-astra"
EFFORT = "medium"
LIMIT_FALLBACK = 30 * 60
LIMIT_MAX_WAITS = 12
LIMIT_MARGIN = 60
WATCH_SECONDS = 2  # how often a capped session's streamed usage is re-read
_SECRET = re.compile(r"(API_KEY|SECRET|PASSWORD|ACCESS_TOKEN|AUTH_TOKEN)$")
_sleep = time.sleep
RESUME_PROMPT = (
    "This session was interrupted (a usage limit, a stop, or a restart of the run) and is continuing now. Carry on "
    "with the same task from where you left off; do not redo work that is already finished. The container and the "
    "working tree may have been restarted or reset in the meantime: check the current state (for example git status "
    "and git diff) before relying on earlier edits or running processes, and redo whatever is missing. End with the "
    "final answer in the required format.")
_LIMIT = re.compile(r"usage_limit_reached|usage limit|hit your [\w -]*limit", re.I)
_RESET_AT = re.compile(r"resets (\d{1,2})(?::(\d{2}))?\s*([ap]m)\s*\(([^)]+)\)", re.I)
_RETRY_IN = re.compile(r"try again in (\d+)\s*(second|minute|hour)", re.I)


class AgentProcessError(RuntimeError):
    def __init__(self, returncode, output=None):
        self.returncode = returncode
        self.stop_reason = "observed_exit"
        message = f"Agent exited {returncode}"
        if output is not None:
            message += f"; see {output / 'stderr.log'} and events.jsonl"
        super().__init__(message)


class BudgetStop(AgentProcessError):
    """The session was stopped mid-run because the production ceiling was reached."""

    def __init__(self, reason, output=None):
        super().__init__(-signal.SIGTERM, output)
        self.stop_reason = "budget"
        self.args = (f"{reason}; partial evidence and streamed usage kept in {output}",)


def check_shape(value, schema, location="result"):
    types = {"object": dict, "array": list, "string": str, "integer": int,
             "boolean": bool, "number": (int, float), "null": type(None)}
    allowed = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
    matched = next((t for t in allowed if type(value) is types[t] or
                    (t == "number" and type(value) in types[t])), None)
    if matched is None:
        raise ValueError(f"{location}: expected {schema['type']}")
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError(f"{location}: unsupported value")
    if matched == "string" and "pattern" in schema and not re.search(schema["pattern"], value):
        raise ValueError(f"{location}: string does not match required pattern")
    if matched == "object":
        if set(value) != set(schema["properties"]):
            raise ValueError(f"{location}: missing or unexpected fields")
        for key, child in schema["properties"].items():
            check_shape(value[key], child, f"{location}.{key}")
    elif matched == "array":
        for i, item in enumerate(value):
            check_shape(item, schema["items"], f"{location}[{i}]")


def write_json(path, value):
    pending = path.with_suffix(path.suffix + ".tmp")
    pending.write_text(json.dumps(value, indent=2) + "\n")
    pending.replace(path)


MAX_SCHEMA_RECOVERY = 1  # one admitted re-ask after a cached answer fails the schema


class SchemaRecoveryError(ValueError):
    """The answer failed the schema and the bounded recovery allowance is spent. The invalid answer is archived,
    never deleted, so the stage can close out with this recorded stop instead of an endless traceback."""


def _schema_recovery(session_dir):
    path = Path(session_dir) / "schema-recovery.json"
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def _save_schema_recovery(session_dir, state):
    write_json(Path(session_dir) / "schema-recovery.json", state)


def _archive_invalid(session_dir, filename, label):
    """Keep one invalid answer under an immutable archive name. A cached result.json is moved (recovery must not read
    it again); answer.json is copied so the documented retained-answer path stays available. Nothing is deleted."""
    session_dir = Path(session_dir)
    source = session_dir / filename
    if not source.exists():
        return None
    taken = {int(match.group(1)) for path in session_dir.glob(f"invalid-{label}-*.json")
             if (match := re.fullmatch(rf"invalid-{label}-(\d+)\.json", path.name))}
    destination = session_dir / f"invalid-{label}-{max(taken, default=0) + 1:03d}.json"
    if filename == "result.json":
        shutil.move(str(source), str(destination))
    else:
        shutil.copy2(source, destination)
    return str(destination)


def _record_schema_failure(session_dir, error, label, status):
    state = _schema_recovery(session_dir)
    state.setdefault("archives", [])
    state.setdefault("errors", [])
    state["failures"] = state.get("failures", 0) + 1
    state["status"] = status
    state["errors"].append(f"{label}: {error}")
    for filename in ("result.json", "answer.json"):
        archived = _archive_invalid(session_dir, filename, "result" if filename == "result.json" else "answer")
        if archived:
            state["archives"].append(archived)
            state["last_archive"] = archived
    _save_schema_recovery(session_dir, state)
    return state



@contextmanager
def usage_lock(folder):
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "usage.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _drain(pgid, seconds=10):
    """Wait until nothing of the process group is left, then kill what still is. An isolated session is started
    through bwrap, whose launcher dies at SIGTERM before the CLI inside has written the end of its stream (its usage
    is read only after that), and the launcher's exit says nothing about a CLI that ignores SIGTERM: the group does."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            os.killpg(pgid, 0)
        except OSError:
            return
        time.sleep(0.1)
    try:
        os.killpg(pgid, signal.SIGKILL)  # the sandbox's init dies with it, and with the init everything inside
    except OSError:
        return
    for _ in range(50):
        try:
            os.killpg(pgid, 0)
        except OSError:
            return
        time.sleep(0.1)


def run_agent(command, prompt, output, timeout, cwd=None, env=None, watch=None, finalize=None):
    """watch, when given, is polled every WATCH_SECONDS while the agent runs; a returned reason stops it."""
    started_at = time.time()
    began = time.monotonic()
    with (output / "events.jsonl").open("w") as events, (output / "stderr.log").open("w") as errors:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=events,
                                   stderr=errors, text=True, start_new_session=True, cwd=cwd, env=env)
        metadata = {"pid": process.pid, "pgid": process.pid, "started_at": started_at}
        stop_reason = "observed_exit"
        stopped, finished = [], threading.Event()

        def watcher():
            while not finished.wait(WATCH_SECONDS):
                try:
                    reason = watch()
                except Exception as exc:  # never silently disable ceiling enforcement
                    reason = f"budget watcher error: {type(exc).__name__}: {exc}"
                if reason:
                    stopped.append(reason)
                    try:
                        os.killpg(process.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        return
                    if not finished.wait(10):
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    return
        try:
            write_json(output / "process.json", metadata)
            if watch:
                threading.Thread(target=watcher, daemon=True).start()
            process.communicate(prompt, timeout=timeout)
            stop_reason = "budget" if stopped else "completed" if process.returncode == 0 else "observed_exit"
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
            stop_reason = "timeout" if isinstance(exc, subprocess.TimeoutExpired) else "keyboard_interrupt"
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
            raise
        finally:
            finished.set()
            if arm_isolation.active() and process.returncode is not None and process.returncode < 0:
                _drain(process.pid)
            with usage_lock(output):
                if finalize:
                    finalize()
                metadata.update(elapsed_seconds=time.monotonic() - began, returncode=process.returncode,
                                stop_reason=stop_reason)
                write_json(output / "process.json", metadata)
    if stopped:
        raise BudgetStop(stopped[0], output)
    if process.returncode:
        raise AgentProcessError(process.returncode, output)


def limit_wait_seconds(text, now=None):
    """Seconds to wait when text reports a subscription usage limit, else None."""
    if not _LIMIT.search(text):
        return None
    if match := _RESET_AT.search(text):
        hour, minute, half, zone = match.groups()
        try:
            tz = ZoneInfo(zone)
        except (KeyError, ValueError):
            return LIMIT_FALLBACK
        now = (now or datetime.now(tz)).astimezone(tz)
        reset = now.replace(hour=int(hour) % 12 + (12 if half.lower() == "pm" else 0),
                            minute=int(minute or 0), second=0, microsecond=0)
        if reset <= now:
            reset += timedelta(days=1)
        return int((reset - now).total_seconds()) + LIMIT_MARGIN
    if match := _RETRY_IN.search(text):
        unit = {"second": 1, "minute": 60, "hour": 3600}[match.group(2).lower()]
        return int(match.group(1)) * unit + LIMIT_MARGIN
    return LIMIT_FALLBACK


_FAILURE_EVENTS = ("error", "turn.failed")


def _failure_text(session_dir):
    """What the CLI itself said about why the session failed: stderr, its error events and a failed result. The
    rest of the stream is the agent's work (tool results quoting the harness under study, its own prose) and can
    mention a usage limit without the session having hit one."""
    parts = []
    stderr, stream = session_dir / "stderr.log", session_dir / "events.jsonl"
    if stderr.exists():
        parts.append(stderr.read_text(errors="replace"))
    for line in stream.read_text(errors="replace").splitlines() if stream.exists() else []:
        try:
            event = json.loads(line)
        except ValueError:
            parts.append(line)  # not an event: the CLI printed it
            continue
        if isinstance(event, dict) and (event.get("type") in _FAILURE_EVENTS
                                        or event.get("type") == "result" and event.get("is_error")):
            parts.append(line)
    return "\n".join(parts)


def claude_resume_target(session_dir):
    """(session id, whether it got past its first turn) of the latest interrupted Claude attempt in session_dir, or
    (None, False). The CLI tags every stream event with its session id once the session exists, so an attempt that
    died before that has nothing to resume."""
    session_dir = Path(session_dir)
    attempts = sorted((session_dir / "attempts").glob("*"), reverse=True) if (session_dir / "attempts").exists() else []
    for stream in [session_dir / "events.jsonl", *(a / "events.jsonl" for a in attempts)]:
        if not stream.exists():
            continue
        sid, progressed = None, False
        for line in stream.read_text(errors="replace").splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                sid = event.get("session_id") or sid
                progressed = progressed or event.get("type") == "assistant"
        if sid:
            return sid, progressed
    return None, False


def _session_limit_wait(session_dir):
    return limit_wait_seconds(_failure_text(session_dir))


def claude_command(schema, binary="claude", tools="Read,Grep,Glob", add_dirs=(), allowed=None, model=None,
                   system=None, effort=None, session_id=None, resume=None):
    """allowed narrows tools with permission rules, e.g. "Edit(./**),Bash(docker exec c *)".
    system is appended to the CLI's system prompt, sharing its cache entry across sessions.
    session_id persists the session under that id so a later call can continue it with resume=that id."""
    extra = [arg for d in add_dirs for arg in ("--add-dir", str(d))]
    extra += ["--append-system-prompt", system] if system else []
    persistence = (["--resume", resume] if resume else ["--session-id", session_id] if session_id
                   else ["--no-session-persistence"])
    return [binary, *extra, "-p", "--model", model or CLAUDE_MODEL, "--effort", effort or EFFORT, "--safe-mode",
            *persistence, "--permission-mode", "dontAsk",
            "--tools", tools, "--allowedTools", allowed or tools,
            "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
            "--output-format", "stream-json", "--verbose",
            "--json-schema", json.dumps(schema)]


def agent_options(model=None):
    """An explicit per-run configuration; legacy callers can still pass a Claude model string."""
    config = model if isinstance(model, dict) else {"model": model}
    return config.get("cli", "claude"), {k: v for k, v in config.items() if k != "cli"}


def check_resume(folder, cli, model=None, effort=None, **options):
    metadata = Path(folder) / "session.json"
    if cli in ("codex", "opencode") and metadata.exists():
        saved = json.loads(metadata.read_text())
        default_model = opencode.MODEL if cli == "opencode" else CODEX_MODEL
        default_effort = "default" if cli == "opencode" else EFFORT
        if (saved.get("cli"), saved.get("model"), saved.get("effort")) != (cli, model or default_model, effort or default_effort):
            raise ValueError("Cannot resume an agent with different model/effort; use a fresh session path")


def codex_command(schema_path, output, cwd, binary="codex", web_search=False, model=None, effort=None,
                  sandbox="read-only", add_dirs=()):
    extra = [arg for path in add_dirs for arg in ("--add-dir", str(path))]
    return [binary, "exec", "--ignore-user-config", "--ephemeral", "--sandbox", sandbox, *extra,
            "--skip-git-repo-check", "-c", 'approval_policy="never"',
            "-c", f'web_search="{"live" if web_search else "disabled"}"',
            "-c", "features.apps=false", "-c", "skills.include_instructions=false",
            "-c", "sandbox_workspace_write.network_access=true",
            "-c", f'model_reasoning_effort="{effort or EFFORT}"',
            "--model", model or CODEX_MODEL, "--cd", str(cwd), "--color", "never", "--json",
            "--output-schema", str(schema_path), "--output-last-message", str(output), "-"]


def _events(session_dir):
    path = session_dir / "events.jsonl"
    events = []
    for line in path.read_text().split("\n"):
        if line.strip().startswith("{"):
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                events.append({"type": "malformed_event", "raw": line})
    return events


def claude_stream_usage(session_dir, model=None):
    """Usage and API-equivalent cost so far, from the assistant messages streamed into events.jsonl. A message is
    repeated once per content block, so each id counts once (its last copy). A partial last line is ignored.
    One-hour cache writes cost twice the input price."""
    from hopt import measure
    messages = {}
    path = Path(session_dir) / "events.jsonl"
    for line in (path.read_text(errors="replace").split("\n") if path.exists() else []):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        message = event.get("message") if isinstance(event, dict) and event.get("type") == "assistant" else None
        if isinstance(message, dict) and isinstance(message.get("usage"), dict):
            messages[message.get("id") or len(messages)] = message
    totals = dict.fromkeys(("input", "write_5m", "write_1h", "read", "output"), 0)
    cost = 0.0
    for message in messages.values():
        u = message["usage"]
        split = u.get("cache_creation") if isinstance(u.get("cache_creation"), dict) else {}
        hour = split.get("ephemeral_1h_input_tokens") or 0
        total_write = u.get("cache_creation_input_tokens") or (split.get("ephemeral_5m_input_tokens") or 0) + hour
        hour = min(hour, total_write)
        row = {"input": u.get("input_tokens") or 0, "write_1h": hour, "read": u.get("cache_read_input_tokens") or 0,
               "write_5m": max(0, total_write - hour), "output": u.get("output_tokens") or 0}
        used_model = message.get("model") or model or CLAUDE_MODEL
        p = measure.price_of(used_model)
        factor = measure.long_context_factor(used_model, {"input": row["input"], "write": total_write, "read": row["read"]})
        cost += factor * (row["input"] * p["input"] + row["write_5m"] * p["write"] + row["write_1h"] * 2 * p["input"]
                          + row["read"] * p["read"] + row["output"] * p["output"])
        for k in totals:
            totals[k] += row[k]
    return {"usage": totals, "total_cost_usd": cost, "messages": len(messages), "cost_status": "stream-estimate",
            "cost_basis": "API list price of each streamed assistant message; excludes requests the CLI makes "
                          "outside the stream"}


def _claude_result(session_dir):
    terminal = next((e for e in reversed(_events(session_dir)) if e.get("type") == "result"), None)
    if not terminal or terminal.get("is_error"):
        raise ValueError(f"Claude did not finish successfully; see {session_dir / 'events.jsonl'}")
    result = terminal.get("structured_output")
    if result is None:
        result = json.loads(terminal["result"])
    return result, json.loads((session_dir / "usage.json").read_text())


def claude_usage(session_dir, model=None, final=False):
    """One accounting basis for running, stopped and completed attempts, including all retries."""
    usage = claude_stream_usage(session_dir, model)
    current = usage["total_cost_usd"] if usage["messages"] or not final else None
    if current is None and _session_limit_wait(session_dir) is not None:
        current = 0.0  # refused by the usage limit before any message: nothing was billed, and the run may resume
    prior = []
    for attempt in sorted((session_dir / "attempts").glob("*")):
        path = attempt / "usage.json"
        value = json.loads(path.read_text()) if path.exists() else {}
        prior.append(value.get("attempt_cost_usd", value.get("total_cost_usd")))
    costs = [*prior, current]
    usage.update(attempt_cost_usd=current, attempts=len(costs),
                 total_cost_usd=sum(costs) if all(c is not None for c in costs) else None)
    if usage["total_cost_usd"] is None:
        usage["cost_status"] = "unknown"
    if final:
        terminal = next((e for e in reversed(_events(session_dir)) if e.get("type") == "result"), {})
        usage["terminal_cost_usd"] = terminal.get("total_cost_usd")
    return usage


def record_usage(session_dir, cli, model):
    if cli == "claude":
        usage = claude_usage(session_dir, model, final=True)
    elif cli == "opencode":
        usage = opencode.usage(session_dir, final=True)
    else:
        usage = codex_usage(session_dir, model or CODEX_MODEL)
        usage["attempt_cost_usd"] = usage["total_cost_usd"]
        prior = []
        for attempt in sorted((session_dir / "attempts").glob("*")):
            path = attempt / "usage.json"
            value = json.loads(path.read_text()) if path.exists() else {}
            prior.append(value.get("attempt_cost_usd", value.get("total_cost_usd")))
        costs = [*prior, usage["attempt_cost_usd"]]
        usage.update(attempts=len(costs), total_cost_usd=sum(costs) if all(c is not None for c in costs) else None)
        usage["cost_status"] = "known" if usage["total_cost_usd"] is not None else "unknown"
    write_json(session_dir / "usage.json", usage)


def codex_usage(session_dir, model):
    """exec emits one aggregate usage per completed turn, not one per tool call."""
    events = _events(session_dir)
    terminal = [e for e in events if e.get("type") in ("turn.completed", "turn.failed")]
    turns = [e["usage"] for e in events
             if e.get("type") in ("turn.completed", "turn.failed") and e.get("usage")]
    usage = {key: sum(t.get(key, 0) for t in turns) for key in set().union(*(set(t) for t in turns))}
    complete = (bool(turns) and len(turns) == len(terminal)
                and not any(e.get("type") == "malformed_event" for e in events)
                and all("input_tokens" in t and "output_tokens" in t for t in turns))
    # shortcut: subscription exec has no per-request context lengths or cache TTL; freeze short-context/30m proxy.
    rates = {"gpt-6.1-sol": (2, .1, 2.5, 10), "gpt-6-astra": (10, 1, 12.5, 50)}.get(model)
    cost = None
    if complete and rates:
        i, cached, write, out = rates
        read = usage.get("cached_input_tokens", 0)
        writes = usage.get("cache_write_input_tokens", 0)
        ordinary = usage["input_tokens"] - read - writes
        if ordinary < 0:
            raise ValueError("Codex cache usage exceeds input usage")
        cost = (ordinary * i + read * cached + writes * write + usage["output_tokens"] * out) / 1e6
    return {"usage": usage or None, "total_cost_usd": cost, "cost_status": "known" if cost is not None else "unknown",
            "cost_basis": "API-equivalent token proxy, Standard short-context, 30m writes; not subscription billing",
            "pricing_source": "https://developers.openai.com/api/docs/pricing", "pricing_date": "2026-11-13",
            "model": model, "turns": len(turns),
            "limitations": "No per-request long-context classification, cache TTL, invisible failed/retried requests or tool fees. "
                           "Reasoning tokens are included in output, not added again."}


def _codex_result(session_dir):
    raw = session_dir / "raw.json"
    if not raw.exists():
        raise ValueError(f"Codex wrote no result; see {session_dir / 'events.jsonl'}")
    model = json.loads((session_dir / "session.json").read_text())["model"]
    return json.loads(raw.read_text()), codex_usage(session_dir, model)


def session_cost(folder):
    path = Path(folder) / "usage.json"
    usage = json.loads(path.read_text()) if path.exists() else {}
    value = usage.get("total_cost_usd")
    if value is None:
        from hopt.production import UnknownUsage
        raise UnknownUsage(f"Unknown agent cost: {folder}")
    return value


def tree_cost(root):
    """Every invocation, including failed attempts, must have an explicit known cost before scoring."""
    sessions = []
    for path in Path(root).rglob("session.json"):
        metadata = json.loads(path.read_text())
        if isinstance(metadata, dict) and metadata.get("cli") in ("claude", "codex", "opencode"):
            sessions.append(path)
    return sum(session_cost(path.parent) for path in sessions)


def codex_isolation(command, session_dir, readable, cwd, sandbox, writable):
    """Use Codex's native filesystem profile; nested macOS sandbox-exec cannot launch tool sandboxes."""
    paths = {":minimal": "read", "/opt/homebrew": "read", "/usr/local": "read", "/tmp": "write", "/private/tmp": "write"}
    paths.update({str(Path(p).resolve()): "read" for p in [session_dir, *readable]})
    paths[str(Path(cwd).resolve())] = "write" if sandbox == "workspace-write" else "read"
    paths.update({str(Path(p).resolve()): "write" for p in writable})
    if writable:
        paths[str(Path.home() / ".docker")] = {".": "read", "run": "write"}
        docker_bin = shutil.which("docker")
        if docker_bin:
            paths[str(Path(docker_bin).resolve().parent)] = "read"
        paths[str((Path.home() / ".docker/run/docker.sock").resolve().parent)] = "write"
    paths[str(Path.home() / ".config/hopt")] = "deny"
    # No implicit whole-filesystem read grant: replicated Executors cannot inspect the original workload.
    filesystem = "{" + ", ".join(f"{json.dumps(k)} = " + (json.dumps(v) if isinstance(v, str) else
                         '{ "." = "read", "run" = "write" }') for k, v in paths.items()) + "}"
    (session_dir / "permissions.json").write_text(json.dumps(paths, indent=2) + "\n")
    cleaned = []
    i = 0
    while i < len(command):
        if command[i] in ("--sandbox", "--add-dir") or (command[i] == "-c" and command[i+1].startswith("sandbox_workspace_write.")):
            i += 2
        else:
            cleaned.append(command[i])
            i += 1
    extra = ["-c", 'default_permissions="hopt"', "-c", f"permissions.hopt.filesystem={filesystem}",
             "-c", f"permissions.hopt.network.enabled={'true' if sandbox == 'workspace-write' else 'false'}",
             "-c", "features.shell_snapshot=false", "-c", "allow_login_shell=false", "--ignore-rules",
             "-c", "features.multi_agent=false", "-c", "agents.enabled=false"]
    extra += [arg for feature in ("memories", "plugins", "hooks", "skill_search", "browser_use", "computer_use", "image_generation")
              for arg in ("-c", f"features.{feature}=false")]
    extra += ["-c", "features.skip_host_skill_discovery=true"]
    return [*cleaned[:-1], *extra, cleaned[-1]]


def _recover_opencode_answer(folder, schema, model):
    """Recover a settled process's terminal answer before admission or propagation of its exit error."""
    process = folder / "process.json"
    if not process.exists() or not isinstance(json.loads(process.read_text()).get("returncode"), int):
        return None
    try:
        if not (folder / "usage.json").exists():
            record_usage(folder, "opencode", model)
        result, _ = opencode.result(folder)
        check_shape(result, schema)
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        return None
    write_json(folder / "answer.json", result)
    write_json(folder / "result.json", result)
    write_json(folder / "answer-recovery.json", {"source": "settled terminal stream", "new_process": False})
    return result


def ask(cli, prompt, schema, session_dir, cwd, timeout, web_search=False, binaries=None, add_dirs=(),
        tools=None, allowed=None, model=None, system=None, effort=None, sandbox="read-only", writable_dirs=(),
        isolate=False, production=None, session_id=None, resume=None, opencode_state=None, format_repair=True):
    """Run one CLI session unless session_dir/result.json already exists."""
    session_dir = Path(session_dir)
    done = session_dir / "result.json"
    check_resume(session_dir, cli, model, effort)
    if done.exists():
        try:
            result = json.loads(done.read_text())
            check_shape(result, schema)
        except (ValueError, OSError) as error:
            # A cached answer is immutable evidence, not a terminal verdict. Archive it, then allow one bounded,
            # admitted re-ask. Never move the archive out of the session folder or delete it.
            state = _record_schema_failure(session_dir, error, "cached result", "recovering")
            if cli != "opencode":
                # Claude/Codex enforce the schema provider-side; a cached violation is treated as a recorded stop,
                # not silently re-paid. The archived bytes stay available for review.
                state["status"] = "exhausted"
                _save_schema_recovery(session_dir, state)
                raise SchemaRecoveryError(
                    f"cached answer fails the schema ({error}); archived at "
                    f"{state.get('last_archive')} in {session_dir}"
                ) from error
            if state.get("attempts", 0) >= MAX_SCHEMA_RECOVERY:
                state["status"] = "exhausted"
                _save_schema_recovery(session_dir, state)
                raise SchemaRecoveryError(
                    f"cached answer still fails the schema after recovery; archived at {state.get('last_archive')} "
                    f"in {session_dir}") from error
            state["attempts"] = state.get("attempts", 0) + 1
            _save_schema_recovery(session_dir, state)
        else:
            return result
    else:
        state = _schema_recovery(session_dir)
        if state.get("status") == "exhausted":
            raise SchemaRecoveryError(
                f"schema recovery is exhausted for {session_dir}; archived evidence: {state.get('archives')}")

    if cli == "opencode" and not done.exists():
        recovered = _recover_opencode_answer(session_dir, schema, model)
        if recovered is not None:
            return recovered

    if production:
        from hopt.production import admit, over_ceiling
        timeout = min(timeout, admit(production, session_dir))
    session_dir.mkdir(parents=True, exist_ok=True)
    previous = session_dir / "session.json"
    previous_metadata = previous.read_text() if previous.exists() else None
    binary = (binaries or {}).get(cli, cli)
    schema_path = session_dir / "schema.json"
    opencode_env = None
    if cli == "claude":
        command = claude_command(schema, binary, tools or "Read,Grep,Glob", add_dirs, allowed, model, system, effort,
                                 session_id, resume)
    elif cli == "codex":
        prompt = f"{system}\n{prompt}" if system else prompt
        command = codex_command(schema_path, session_dir / "raw.json", cwd, binary, web_search,
                                model, effort, sandbox, writable_dirs)
        if isolate:
            command = codex_isolation(command, session_dir, [cwd, *add_dirs], cwd, sandbox, writable_dirs)
            prompt += ("\nRole boundary: read only the target and the evidence paths explicitly provided above. "
                   "Never read unrelated runs, prior findings, the user's configuration or credentials. "
                   "Use Docker only to exec commands in the named container; never inspect other containers, "
                   "use its API directly, or start new containers. Read-only roles must not edit any evidence or target. "
                   "No web or upstream search except the Selector's explicitly allowed gh search/view commands.")
    elif cli == "opencode":
        if effort not in (None, "default"):
            raise ValueError("OpenCode backend uses the model's default variant; effort is not mapped to Claude settings")
        command, opencode_env, contract = opencode.prepare(session_dir, cwd, schema, model or opencode.MODEL,
            tools, allowed, add_dirs, opencode_state, session_id, resume, binary)
        prompt = (f"{system}\n" if system else "") + prompt + contract
    else:
        raise ValueError(f"Unknown CLI: {cli}")
    (session_dir / "prompt.txt").write_text(prompt)
    schema_path.write_text(json.dumps(schema, indent=2))
    write_json(session_dir / "session.json",
        {"cli": cli, "model": model or (opencode.MODEL if cli == "opencode" else CODEX_MODEL if cli == "codex" else CLAUDE_MODEL),
         "effort": effort or ("default" if cli == "opencode" else EFFORT),
         "sandbox": ("native hopt permission profile" if isolate else sandbox) if cli == "codex" else
                    "OpenCode tool permissions, not OS isolation" if cli == "opencode" else "Claude tool permissions",
         "role_write_mode": sandbox,
         "command": command, "started_at": time.time()})
    for attempt in range(LIMIT_MAX_WAITS + 1):
        if production:
            timeout = min(timeout, admit(production, session_dir))
        archive = session_dir / "attempts"
        with usage_lock(session_dir):
            if (session_dir / "events.jsonl").exists():
                archive.mkdir(exist_ok=True)
                dest = archive / f"{len(list(archive.iterdir())) + 1:03d}"
                dest.mkdir()
                if previous_metadata:
                    (dest / "invocation.json").write_text(previous_metadata)
                for name in ("events.jsonl", "stderr.log", "process.json", "raw.json", "usage.json", "export.json", "export-error.log"):
                    if (session_dir / name).exists():
                        shutil.move(session_dir / name, dest / name)
        run_prompt = prompt
        if cli == "claude":
            # Every Claude session is persisted, so an interrupted one (usage limit, stop, restart) continues its
            # conversation instead of starting over.
            target, progressed = claude_resume_target(session_dir)
            if target:
                command = claude_command(schema, binary, tools or "Read,Grep,Glob", add_dirs, allowed, model, system, effort,
                                         None, target)
                run_prompt = RESUME_PROMPT if progressed else prompt
            else:
                command = claude_command(schema, binary, tools or "Read,Grep,Glob", add_dirs, allowed, model, system, effort,
                                         None if resume else (session_id or str(uuid.uuid4())), resume)
            saved = json.loads((session_dir / "session.json").read_text())
            write_json(session_dir / "session.json", {**saved, "command": command, "resumed_from": target,
                                                      "started_at": saved.get("started_at") or time.time()})
        try:
            try:
                # Claude never gets a key: with one in its environment the CLI bills the API, not the subscription.
                env = opencode_env if cli == "opencode" else ({k: v for k, v in os.environ.items() if not _SECRET.search(k)}
                       if isolate or cli == "claude" else None)
                launch = command
                if isolation := arm_isolation.active():
                    # Decision D9: the CLI runs in a mount namespace that holds nothing its arm must not read.
                    if cli == "opencode":  # its state folder and exports are not mapped into the namespace yet
                        raise arm_isolation.SandboxUnavailable("isolation does not support the OpenCode CLI as agent")
                    env = {**(os.environ if env is None else env), **arm_isolation.env()}
                    launch = arm_isolation.wrap(command, cwd, [*add_dirs, *writable_dirs], session_dir,
                                                share_session=cli != "claude")
                    write_json(session_dir / "sandbox.json", {**arm_isolation.describe(isolation), "command": launch})
                watch = (lambda: over_ceiling(production)) if production and cli in ("claude", "opencode") else None
                def finalize():
                    if cli == "opencode":
                        opencode.capture(session_dir, command, env, cwd)
                    record_usage(session_dir, cli, model)
                run_agent(launch, run_prompt, session_dir, timeout, cwd=cwd, env=env, watch=watch,
                          finalize=finalize)
            finally:
                previous_metadata = (session_dir / "session.json").read_text()
            break
        except (AgentProcessError, subprocess.TimeoutExpired) as error:
            if isinstance(error, subprocess.TimeoutExpired) and cli != "opencode":
                raise
            if cli == "opencode":
                recovered = _recover_opencode_answer(session_dir, schema, model)
                if recovered is not None:
                    return recovered
            if cli == "opencode":
                raise  # OpenCode keeps its own session state; its limits are not waited out here
            wait = _session_limit_wait(session_dir)
            if wait is None or attempt == LIMIT_MAX_WAITS:
                raise
            if production:
                # The wait does not count against the run's deadline: the policy moves it and records the pause.
                from hopt.production import pause
                pause(production, wait, "usage limit")
            print(f"[usage limit] {cli} {session_dir}: waiting {wait // 60} min, then resuming", file=sys.stderr, flush=True)
            from hopt import events
            events.emit("wait", cli=cli, seconds=wait, until=round(time.time() + wait))
            _sleep(wait)
    try:
        result, usage = (opencode.result if cli == "opencode" else _claude_result if cli == "claude" else _codex_result)(session_dir)
        # Retain the received answer even when schema validation fails.
        write_json(session_dir / "answer.json", result)
        try:
            check_shape(result, schema)
        except ValueError as error:
            if cli == "opencode" and format_repair:
                from hopt import submission
                elapsed = json.loads((session_dir / "process.json").read_text())["elapsed_seconds"]
                try:
                    result = submission.repair(result, schema, session_dir, model=model or opencode.MODEL,
                                               timeout=timeout - elapsed, production=production, binaries=binaries)
                except ValueError as repair_error:
                    state = _record_schema_failure(session_dir, repair_error, "format repair", "exhausted")
                    raise SchemaRecoveryError(
                        f"{cli} answer is not repairable ({repair_error}); archived at "
                        f"{state.get('last_archive')} in {session_dir}"
                    ) from repair_error
            else:
                state = _record_schema_failure(session_dir, error, "answer", "exhausted")
                raise SchemaRecoveryError(
                    f"{cli} answer fails the schema ({error}); archived at "
                    f"{state.get('last_archive')} in {session_dir}"
                ) from error

    except (KeyError, TypeError, IndexError, json.JSONDecodeError) as error:
        raise ValueError(f"Unreadable {cli} output in {session_dir}: {error.__class__.__name__}: {error}") from error
    if state := _schema_recovery(session_dir):
        state["status"] = "recovered"
        _save_schema_recovery(session_dir, state)
    write_json(done, result)
    return result
