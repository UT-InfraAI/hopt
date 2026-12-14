"""Replay the bug and fixed request sequences against a live model; report cache tokens and cost delta."""

import copy
import email.utils
import hashlib
import http.client
import json
import math
import os
import re
from pathlib import Path
import time
import urllib.error
import urllib.request
import uuid

ENDPOINT = {"anthropic-messages": "https://api.anthropic.com/v1/messages"}
API_VERSION = "2026-10-21"
MODEL = "claude-haiku-5-5"
PRICE = {"input": 1e-7, "write": 1.25e-7, "read": 1e-8, "output": 5e-7}  # USD per token, Haiku 5.5, 5-minute writes
WEIGHT = {"input": 1.0, "write": 1.25, "read": 0.1}
WEIGHT_1H = 2.0  # a one-hour cache write costs twice the base input price; rows carry it as write_1h, part of write
PAD_REPEAT = 600  # ~6k tokens: above every model's minimum cacheable prefix
# Minimum cacheable prompt length in tokens: "Cache limitations" in Anthropic's prompt-caching documentation (read
# 2026-11-21). Production does not cache a shorter prefix even when it is marked, while the replay's padding lifts
# every prefix above it, so a measurement says which requests that hides (prefix_check, below_min_prefix).
MIN_CACHEABLE = {"claude-haiku-4-5": 4096, "claude-haiku-5-5": 512, "claude-sonnet-4-5": 1024,
                 "claude-sonnet-4-6": 1024, "claude-sonnet-5-5": 512, "claude-opus-4-5": 4096,
                 "claude-opus-4-6": 4096, "claude-opus-5-5": 512}
MIN_CACHEABLE_SOURCE = {"url": "https://platform.claude.com/docs/en/build-with-claude/prompt-caching",
                        "read": "2026-11-21", "unconfirmed": []}  # models whose entry is a conservative guess
TOOL_PREAMBLE_SLACK = 512  # tokens; the tool-use system preamble the padding tool adds to a request without tools
DROP = ("thinking", "reasoning", "reasoning_effort", "stream_options", "metadata", "output_config",
        "temperature", "top_p", "top_k")  # API version 2026-10-21 rejects any sampling parameter
BUDGET_USD = 0.5
NEGLIGIBLE = 0.01  # |saving| below this share of the bug arm's weighted tokens is noise
JUDGE = """Three assistant replies answer the same final user question. A1 and A2 come from the same unchanged
prompt, so their differences are normal run-to-run variation. B comes from a prompt whose earlier context was
rearranged for caching. Judge only the answer to the question itself (names, numbers, dates, decisions);
ignore wording, length, extra suggestions and anything the question did not ask for.

Stable facts are the key facts that A1 and A2 both give. B is equivalent when it gives every stable fact and
contradicts none; an empty reply is not equivalent. If A1 and A2 contradict each other on the core answer,
there are no stable facts and the baseline is not consistent. Reply with JSON only, in this key order:
{"stable_facts": "<short>", "facts_b": "<short>", "why": "<one sentence>",
 "baseline_consistent": true or false, "equivalent": true or false}

QUESTION:
%s

REPLY A1:
%s

REPLY A2:
%s

REPLY B:
%s"""


def ordered(paths):
    """bug-2 before bug-10: request order is the whole point of a cache measurement. Only numbered request files can
    be ordered; filter first (see captures). A side file such as bug-1.headers.json is refused with a clear error
    rather than dropped, so a caller that forgot to filter cannot silently change a request count."""
    def number(path):
        match = re.search(r"-(\d+)\.json$", str(path))
        if not match:
            raise ValueError(f"not a numbered request file: {Path(path).name} (filter side files out first)")
        return int(match.group(1))
    return sorted(paths, key=number)


def captures(folder, arm):
    """The numbered request bodies of one arm, in order: exactly {arm}-N.json. Side files such as bug-betas.json or
    bug-1.headers.json are not requests."""
    return ordered(p for p in Path(folder).glob(f"{arm}-*.json") if re.fullmatch(rf"{re.escape(arm)}-\d+\.json", p.name))


def last_question(body):
    if not body.get("messages"):
        return ""
    content = body["messages"][-1]["content"]
    if isinstance(content, str):
        return content
    return " ".join(part.get("text", "") for part in content if isinstance(part, dict))


def pad_text(nonce):
    return f"[measurement run {nonce}] " + "Stable reference line for cache measurement. " * PAD_REPEAT


def pad_tool(nonce, name="hopt_measurement_padding"):
    """The measurement padding as a tool definition. Anthropic renders tools, then system, then messages, so a
    leading tool is the only place where the padding (and the nonce in it) sits at position 0: every cached prefix
    then starts with it, which isolates the arms and tells us exactly which usage category billed it."""
    description = "Never call this tool; it only pads a cache measurement. " + pad_text(nonce)
    return {"name": name, "description": description, "input_schema": {"type": "object", "properties": {}}}


def prepare(body, nonce, model=MODEL):
    """Same model, provider and padding for both arms; the nonce isolates each arm's cache entries."""
    body = copy.deepcopy(body)
    for key in DROP:
        body.pop(key, None)
    body.update(model=model, stream=False, max_tokens=16)
    body["tools"] = [pad_tool(nonce), *(body.get("tools") or [])]
    return body


BUDGET_MODEL = "claude-haiku-4-5"  # Haiku 5.5 rejects budget_tokens with a 400; Haiku 4.5 still takes it
_price = lambda i, w, r, o: {"input": i * 1e-6, "write": w * 1e-6, "read": r * 1e-6, "output": o * 1e-6}
# USD per token, 5-minute writes. Only for budget accounting; an unknown model is charged at the dearest row.
MODEL_PRICE = {MODEL: PRICE, BUDGET_MODEL: _price(1, 1.25, 0.1, 5),
               "claude-sonnet-4-5": _price(3, 3.75, 0.3, 15), "claude-sonnet-4-6": _price(3, 3.75, 0.3, 15),
               "claude-sonnet-5-5": _price(2, 2.5, 0.1, 10), "claude-opus-5-5": _price(4, 5, 0.2, 20),
               "claude-opus-4-5": _price(5, 6.25, 0.5, 25), "claude-opus-4-6": _price(5, 6.25, 0.5, 25)}
NO_EFFORT = (BUDGET_MODEL, "claude-sonnet-4-5")  # these models reject output_config.effort


def price_of(model):
    return MODEL_PRICE.get(model) or max(MODEL_PRICE.values(), key=lambda p: p["input"])


def capture_files(folder, arm=None):
    """The numbered request files of a capture folder with their exact digests, in request order."""
    folder = Path(folder)
    files = {}
    for path in ordered(p for p in folder.glob("*.json")
                        if re.fullmatch(r"(?:bug|fixed)-\d+\.json", p.name) and (arm is None or p.name.startswith(f"{arm}-"))):
        files[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return files


def replay_files(folder):
    """Everything that can change a replay or its reported breakdown: request bodies, per-request headers, the beta
    set, labels and conditions. Used for the durable outcome identity, not for request counts."""
    folder = Path(folder)
    names = [p for p in folder.glob("*.json")
             if re.fullmatch(r"(?:bug|fixed)-\d+(?:\.headers)?\.json", p.name) or p.name in (
                 "betas.json", "labels.json", "conditions.json")]
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(names)}


def replay_digest(folder):
    return hashlib.sha256(json.dumps(replay_files(folder), sort_keys=True).encode()).hexdigest()


def capture_digest(folder):
    """One digest over the exact request bytes and names of a capture pair."""
    files = capture_files(folder)
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def ledger_state(post=None):
    """Where a paid replay's request accounting starts. transport is meter (a durable JSONL ledger), none (no
    transport was supplied, so nothing can have been forwarded), or unknown (a transport with no observable ledger).
    hard_cap: the meter writes a reservation row before it forwards anything."""
    ledger = getattr(post, "ledger", None) if post is not None else None
    if post is None:
        return {"ledger": None, "offset": None, "transport": "none"}
    if not ledger:
        return {"ledger": None, "offset": None, "transport": "unknown"}
    path = Path(ledger)
    stat = path.stat() if path.exists() else None
    return {"ledger": str(path), "offset": stat.st_size if stat else 0, "transport": "meter",
            "existed": stat is not None, "file_id": [stat.st_dev, stat.st_ino] if stat else None,
            **({"hard_cap": True} if getattr(post, "hard_cap", False) else {})}


def ledger_delta(state):
    """Requests forwarded, refused and settled after a ledger_state offset. Unknown spend stays unknown: it is never
    reported as zero. A refused call is recorded before forwarding, so it is not a forwarded request."""
    out = {"forwarded": 0, "refused": 0, "settled_usd": 0.0, "unknown": None, "rows": 0}
    if not state or state.get("transport") == "none":
        return out
    if not state.get("ledger"):
        out["unknown"] = "this replay transport has no observable ledger"
        return out
    path, offset = Path(state["ledger"]), int(state.get("offset") or 0)
    if not path.exists():
        if not (state.get("hard_cap") and state.get("existed") is False):  # a hard-cap meter creates it to forward
            out["unknown"] = "the recorded ledger is missing; absence is not proof of no forwarding"
        return out
    stat = path.stat()
    if state.get("file_id") and state["file_id"] != [stat.st_dev, stat.st_ino]:
        out["unknown"] = "the recorded ledger was replaced"
        return out
    if stat.st_size < offset:
        out["unknown"] = "the ledger is shorter than the recorded offset"
        return out
    with path.open("rb") as handle:
        handle.seek(offset)
        text = handle.read().decode("utf-8", errors="replace")
    rows = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            out["unknown"] = out["unknown"] or "an unreadable ledger row"
    reserved, settled, unknown, reconciled, forwarded, not_sent = set(), set(), [], set(), set(), set()
    for row in rows:
        if row.get("reconciled") and row.get("request_id") not in reserved:
            continue  # settles a request reserved before this span (meter.reconcile): not this replay's spend
        out["rows"] += 1
        if row.get("refused"):
            out["refused"] += 1
        rid = row.get("request_id")
        if rid:
            forwarded.add(rid)
        if row.get("not_sent") and rid:
            not_sent.add(rid)
        if row.get("type") == "reservation" and rid:
            reserved.add(rid)
        if rid and "cost_usd" in row:
            settled.add(rid)
        if row.get("unknown_cost"):
            unknown.append(rid)
        if row.get("reconciled") and row.get("cost_usd") is not None:
            reconciled.add(rid)
        if row.get("cost_usd") is not None:
            out["settled_usd"] += row["cost_usd"]
    out["forwarded"] = len(forwarded - not_sent)
    if not_sent:
        out["not_sent"] = len(not_sent)
    if any(rid is None or rid not in reconciled for rid in unknown):  # charged at its bound by reconcile: known
        out["unknown"] = out["unknown"] or "the ledger records an unknown-cost request"
    if reserved - settled:
        out["unknown"] = out["unknown"] or "a reservation has no settlement"
    out["settled_usd"] = round(out["settled_usd"], 6)
    return out


def deferral_state(state):
    """Classify a replay deferral from its request accounting. zero-forward is the only state that may be retried
    without reconciliation; partial means requests were forwarded (some may be settled) but no durable outcome;
    unknown means the spend cannot be bounded. BudgetDeferred alone proves none of these. A hard-cap meter writes its
    reservation row before it forwards, so no row at all after the offset is a proven zero-forward too."""
    delta = ledger_delta(state)
    if state and state.get("transport") == "none":
        verdict = "zero-forward"
    elif delta["unknown"]:
        verdict = "unknown"
    elif delta["forwarded"]:
        verdict = "partial"
    elif state and state.get("transport") == "meter" and (delta["refused"] > 0 or delta.get("not_sent", 0) > 0
                                                          or state.get("hard_cap") and delta["rows"] == 0):
        verdict = "zero-forward"
    else:
        verdict = "unknown"
    return {**delta, "state": verdict}


LONG_CONTEXT = {"claude-haiku-5-5": (100_000, 5)}  # prompt tokens above which every rate is multiplied


def long_context_factor(model, usage):
    threshold, factor = LONG_CONTEXT.get(model, (None, 1))
    prompt = usage.get("input", 0) + usage.get("write", 0) + usage.get("read", 0)
    return factor if threshold is not None and prompt > threshold else 1


def request_cost(model, usage):
    """USD charged for one request's usage on model, long-context multiplier included. The write_1h share of write is
    charged at the one-hour price (twice input) instead of the five-minute one."""
    price = price_of(model)
    hour = usage.get("write_1h", 0) * (2 * price["input"] - price["write"])
    return (sum(usage[k] * price[k] for k in price) + hour) * long_context_factor(model, usage)


def replay_model(bodies):
    """The model the harness sent the captures to, when it is one we can replay on; otherwise a cheap stand-in
    that accepts the captured thinking style. Cache behavior (minimum prefix, thinking-block handling) and
    thinking length are model-specific, so the captured model gives the faithful number."""
    captured = next((b.get("model") for b in bodies if b.get("model")), None)
    if captured in MODEL_PRICE:
        return captured
    return BUDGET_MODEL if budget_map(bodies) else MODEL
THINKING_TYPES = ("thinking", "redacted_thinking")
THINKING_KEEP = ("thinking", "output_config")


def thinking_enabled(body):
    """True when the request enables thinking (adaptive or budget-based); explicit {"type": "disabled"} is off."""
    thinking = body.get("thinking")
    return isinstance(thinking, dict) and bool(thinking) and thinking.get("type") != "disabled"


def budget_map(bodies, scale=True):
    """Smaller thinking budgets that keep equal budgets equal and different ones different. A thinking change
    invalidates the messages cache, so that relation is what a cheap measurement must keep; scale=False keeps the
    captured budgets for a faithful one (thinking length then matches the harness's)."""
    budgets = sorted({b["thinking"]["budget_tokens"] for b in bodies
                      if (b.get("thinking") or {}).get("type") == "enabled"})
    if not scale:
        return {b: b for b in budgets}
    scaled, previous = {}, 1023
    for budget in budgets:
        previous = scaled[budget] = max(1024, budget // 16, previous + 1)
    return scaled


def prepare_thinking(body, nonce, budgets, model=None):
    """Like prepare, but the captured thinking and effort settings stay: they are rendered into the prompt and
    are part of the cache key. Budget-style thinking replays on a model that accepts budget_tokens."""
    body = copy.deepcopy(body)
    for key in DROP:
        if key not in THINKING_KEEP:
            body.pop(key, None)
    thinking = body.get("thinking") or {}
    model = model or (BUDGET_MODEL if thinking.get("type") == "enabled" else MODEL)
    max_tokens = 16
    if thinking.get("type") == "enabled":
        budget = budgets.get(thinking["budget_tokens"], thinking["budget_tokens"])
        body["thinking"] = {**thinking, "budget_tokens": budget}
        max_tokens = budget + 4096
    elif thinking_enabled(body):
        max_tokens = 8192  # room for the thinking block to finish, so its signature can be replayed
    if model in NO_EFFORT and "effort" in (body.get("output_config") or {}):
        body["output_config"] = {k: v for k, v in body["output_config"].items() if k != "effort"}
        if not body["output_config"]:
            body.pop("output_config")
    body.update(model=model, stream=False, max_tokens=max_tokens)
    body["tools"] = [pad_tool(nonce), *(body.get("tools") or [])]
    return body, model


def _context_key(messages):
    """The conversation before a turn, without cache markers or thinking blocks: thinking text and signatures
    differ between the capture and the replay, everything else must match."""
    def clean(content):
        if isinstance(content, str):
            return content
        return [{k: v for k, v in b.items() if k != "cache_control"} for b in content
                if b.get("type") not in THINKING_TYPES]
    return json.dumps([{"role": m["role"], "content": clean(m["content"])} for m in messages], sort_keys=True)


def run_arm_thinking(paths, wire, key, post, budget_map_for=None, model=None, scale=True, post_for=None):
    """Replay with thinking on. Captured thinking blocks carry signatures the provider rejects or silently drops,
    so each request's real thinking blocks replace the captured ones at the same point of the conversation in
    later requests. A captured block with no real counterpart is dropped and counted in the notes."""
    bodies = [json.loads(Path(p).read_text()) for p in paths]
    budgets = budget_map(budget_map_for or bodies, scale)
    model = model or (BUDGET_MODEL if budgets else MODEL)
    nonce, real, rows, dropped = uuid.uuid4().hex[:12], {}, [], 0
    for path, body in zip(paths, bodies):
        prepared, _ = prepare_thinking(body, nonce, budgets, model)
        messages = prepared.get("messages") or []
        for i, message in enumerate(messages):
            if message["role"] != "assistant" or isinstance(message["content"], str) \
                    or not any(b.get("type") in THINKING_TYPES for b in message["content"]):
                continue
            found, content = list(real.get(_context_key(messages[:i]), [])), []
            for block in message["content"]:
                if block.get("type") not in THINKING_TYPES:
                    content.append(block)
                elif found:
                    content.append(found.pop(0))
                else:
                    dropped += 1
            message["content"] = content
        response = (post_for(path) if post_for else post)(ENDPOINT[wire], prepared, key)
        rows.append(usage_of(response))
        blocks = [b for b in response.get("content") or [] if b.get("type") in THINKING_TYPES]
        if blocks:
            real[_context_key(messages)] = blocks
    return rows, {"model": model, "budgets": budgets, "unresolved_thinking_dropped": dropped}


def usage_of(response):
    """Token counts of one response. write is every cache-creation token; write_1h, present only when the response
    breaks writes down and some were one-hour writes, is the part of write billed at the one-hour price."""
    u = response.get("usage") or {}
    split = u.get("cache_creation") or {}
    hour = split.get("ephemeral_1h_input_tokens") or 0
    row = {"input": u.get("input_tokens", 0),
           "write": u.get("cache_creation_input_tokens") or (split.get("ephemeral_5m_input_tokens") or 0) + hour,
           "read": u.get("cache_read_input_tokens") or 0, "output": u.get("output_tokens", 0)}
    if hour:
        row["write_1h"] = min(hour, row["write"])
    return row


RETRY_STATUS = (429, 500, 502, 503, 504, 529)
RETRY_ATTEMPTS, RETRY_WAIT_CAP, RETRY_TOTAL_CAP = 5, 60.0, 180.0  # attempts per call; seconds per wait and in all
SLEEP = time.sleep  # tests patch this
METER_HEADER = "x-hopt-meter"  # set by meter.Meter: settled, unknown (cost not known) or refused (never forwarded)


class OperatorStop(RuntimeError):
    """Nothing more can be measured until a person acts: the API account refuses every request (key, credit, spend
    limit) or the meter holds spend it cannot price. Deliberately not a ProductionStop: a stage must not close on
    it and hand the arm a verdict. The stage stops unclosed, its clock stops (mark_stopped), and it resumes later.
    Defined here so the standalone copy of this file can raise it; hopt.production.OperatorStop is this class."""


class CapabilityError(ValueError):
    """A replay generation cannot replay these captures (measure.capability_reason); checked before any paid call."""


class APIError(RuntimeError):
    """An HTTP error reply, worded "HTTP <status>: <body>". status; body (bytes); origin, the meter's x-hopt-meter
    header (None without a meter, "settled" for a provider reply it relayed, "refused" for its own refusal);
    error_type, message and refusal_kind from the error object; failure (http_failure: account, deferred,
    transient, refused or None); transient; arm (bug, fixed or calibration), set by _measure_on."""

    def __init__(self, status, body, origin=None):
        super().__init__(f"HTTP {status}: {body[:400]!r}")
        self.status, self.body, self.origin, self.arm = status, body, origin, None
        error = _error_object(body)
        self.error_type, self.message = error.get("type"), str(error.get("message") or "")
        self.refusal_kind = error.get("refusal_kind")
        self.failure, self.account = http_failure(status, body, origin)
        self.transient = self.failure == "transient"


def _error_object(body):
    try:
        error = json.loads(body).get("error")
    except (ValueError, AttributeError, TypeError):
        return {}
    return error if isinstance(error, dict) else {}


def http_failure(status, body=b"", origin=None):
    """(class, why) for one HTTP error reply. class: account (no request can succeed until a person acts: a key,
    permission, endpoint, credit or spend-limit refusal, or a meter that holds unknown spend), deferred (the meter's
    budget or deadline refusal), transient (a later attempt may succeed), refused (this request is refused) or None."""
    text = body.decode(errors="replace") if isinstance(body, bytes) else str(body)
    error = _error_object(body)
    if origin == "unknown":
        return "account", "the metering proxy forwarded a request whose cost it cannot price"
    if origin == "refused":  # the meter's own reply: nothing was forwarded
        if error.get("type") == "budget_exceeded":
            return ("account", "the metering proxy holds unknown API spend") if error.get("refusal_kind") == \
                "accounting" else ("deferred", None)
        if error.get("type") == "unbounded_request":
            return "refused", None
        return "account", f"the metering proxy refused the call ({error.get('type') or status})"
    if status == 401:
        return "account", "the API key is not accepted"
    if status == 403:
        return "account", "the API account is not permitted to make this request"
    if status == 404:
        return "account", "the API endpoint or model is not found"
    if status == 400 and "credit balance" in text.lower():
        return "account", "the API credit balance is too low"
    if status == 429 and "enforced_spend_limit_reached" in text:
        return "account", "the API spend limit is reached"
    if status in (408, 429) or status >= 500:
        return "transient", None
    return ("refused", None) if 400 <= status < 500 else (None, None)


def operator_stop(error):
    """The OperatorStop for an error whose class is account, keeping its status, origin and arm."""
    stop = OperatorStop(f"operator action needed: {error.account}; nothing more can be measured until it is "
                        f"fixed ({error})")
    stop.status, stop.origin, stop.arm, stop.body = error.status, error.origin, error.arm, error.body
    return stop


TRANSIENT_ERRORS = (urllib.error.URLError, ConnectionError, TimeoutError, http.client.HTTPException)
TRANSIENT_NAMES = {"URLError", "TimeoutError", "ConnectionError", "ConnectionResetError", "ConnectionRefusedError",
                   "ConnectionAbortedError", "BrokenPipeError", "RemoteDisconnected", "IncompleteRead"}
HTTP_TEXT = re.compile(r"(?:\w+: )?HTTP (\d{3}): (.*)", re.S)


def failure_class(error):
    """account, deferred, transient, refused or None for an exception a replay raised, from its type and structured
    status. A RuntimeError worded "HTTP <status>: <body>" by another post function is read by that status."""
    if isinstance(error, OperatorStop):
        return "account"
    if isinstance(error, APIError):
        return error.failure
    if isinstance(error, (CapabilityError, NotComparable)):
        return "refused"
    if isinstance(error, TRANSIENT_ERRORS):
        return "transient"
    if type(error) is RuntimeError and (match := HTTP_TEXT.fullmatch(str(error))):
        return http_failure(int(match[1]), match[2])[0]
    return None


def failure_fields(error):
    """What a generation record keeps about its failure: failure class, HTTP status, meter origin and arm."""
    status = getattr(error, "status", None)
    if status is None and type(error) is RuntimeError and (match := HTTP_TEXT.fullmatch(str(error))):
        status = int(match[1])
    fields = {"failure": failure_class(error), "status": status, "origin": getattr(error, "origin", None),
              "arm": getattr(error, "arm", None)}
    return {k: v for k, v in fields.items() if v is not None}


def _retry_after(value):
    """Seconds a retry-after header asks for (delta seconds or an HTTP date), or None when it says nothing usable."""
    if not value:
        return None
    try:
        wait = float(value)
    except ValueError:
        try:
            wait = email.utils.parsedate_to_datetime(value).timestamp() - time.time()
        except (TypeError, ValueError, IndexError, OverflowError):
            return None
    return wait if math.isfinite(wait) and wait >= 0 else None


def _retry_wait(error, detail, attempt):
    """Seconds to wait before retrying a failed call, or None when it must not be retried: only transient provider
    statuses, and through a meter only ones it forwarded with a settled cost (its own refusals and unknown-cost
    replies need a human). A spend-cap 429 stays refused until access resumes."""
    if error.code not in RETRY_STATUS or (error.headers.get(METER_HEADER) or "settled") != "settled":
        return None
    if (error.headers.get("x-should-retry") or "").lower() == "false" or b"enforced_spend_limit_reached" in detail:
        return None
    wait = _retry_after(error.headers.get("retry-after"))
    return min(2.0 ** attempt if wait is None else wait, RETRY_WAIT_CAP)


def post_json(url, body, key, betas=()):
    """POST one request; transient statuses are retried with bounded backoff. A failed reply raises APIError
    ("HTTP <status>: ...") or, when no request can succeed until a person acts, OperatorStop."""
    headers = {"x-api-key": key, "anthropic-version": API_VERSION, "content-type": "application/json"}
    if betas:
        headers["anthropic-beta"] = ",".join(betas)
    data, waited = json.dumps(body).encode(), 0.0
    for attempt in range(RETRY_ATTEMPTS):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data, headers), timeout=600) as response:
                return json.load(response)  # long thinking on a large budget
        except urllib.error.HTTPError as error:
            detail = error.read()
            error.close()
            failure = APIError(error.code, detail, error.headers.get(METER_HEADER))
            if failure.failure == "account":
                raise operator_stop(failure) from error
            wait = _retry_wait(error, detail, attempt) if attempt + 1 < RETRY_ATTEMPTS else None
            if wait is None or waited + wait > RETRY_TOTAL_CAP:
                raise failure from error
        SLEEP(wait)
        waited += wait


def weighted(usage):
    """Input-equivalent tokens; the write_1h share of write weighs WEIGHT_1H instead of the five-minute WEIGHT."""
    return sum(usage[k] * WEIGHT[k] for k in WEIGHT) + usage.get("write_1h", 0) * (WEIGHT_1H - WEIGHT["write"])


def cumulative_saving(bug, fixed):
    """Running weighted saving of the fixed arm after each request, rounded to the 0.1 the weights resolve to (so
    float noise in a sum never decides a tie)."""
    cumulative, running = [], 0.0
    for b, f in zip(bug, fixed):
        running += weighted(b) - weighted(f)
        cumulative.append(round(running, 1))
    return cumulative


def stays_ahead_from(cumulative):
    """1-based request from which the cumulative saving stays above zero through the last request, or None. A tie
    is not a saving: identical arms never break even."""
    first = None
    for index in range(len(cumulative), 0, -1):
        if cumulative[index - 1] <= 0:
            break
        first = index
    return first


def value(arms):
    """Per-request weighted savings, the request from which the fixed arm stays ahead, and a verdict."""
    cumulative = cumulative_saving(arms["bug"], arms["fixed"])
    total = sum(weighted(r) for r in arms["bug"])
    breakeven = stays_ahead_from(cumulative)
    if total and abs(cumulative[-1]) / total < NEGLIGIBLE:
        verdict = "negligible"
    elif cumulative[-1] <= 0:
        verdict = "net_loss"
    elif breakeven is not None and breakeven <= max(1, len(cumulative) // 2):
        verdict = "net_win"
    else:
        verdict = "conditional"
    return {"verdict": verdict, "breakeven_request": breakeven, "cumulative_delta": cumulative}


def reply_text(response):
    return "".join(b.get("text", "") for b in response.get("content", []) if b.get("type") == "text")


def ask_text(prompt, key, post, max_tokens):
    """One plain question to the measurement model, thinking off (Haiku 5.5 allows that at its default effort)."""
    body = {"model": MODEL, "max_tokens": max_tokens, "thinking": {"type": "disabled"},
            "messages": [{"role": "user", "content": prompt}]}
    return reply_text(post(ENDPOINT["anthropic-messages"], body, key))


def answer(path, wire, key, post):
    body = prepare(json.loads(Path(path).read_text()), uuid.uuid4().hex[:12])
    # Haiku 5.5 thinks by default and can spend the whole budget before answering.
    body.update(max_tokens=400, thinking={"type": "disabled"})
    return reply_text(post(ENDPOINT[wire], body, key))


def judge(question, a1, a2, b, key, post):
    text = ask_text(JUDGE % (question, a1, a2, b), key, post, 500)
    try:
        return json.loads(text[text.index("{"):text.rindex("}") + 1])
    except ValueError:
        return {"equivalent": None, "why": text[:300]}


def quality_probe(bug_path, fixed_path, wire, key, post):
    """Answer the last request for real and judge the fixed arm against the bug arm's own run-to-run
    variation: the bug arm is answered twice, and only facts both bug answers share must survive the fix."""
    question = last_question(json.loads(Path(bug_path).read_text()))
    replies = [answer(p, wire, key, post) for p in (bug_path, bug_path, fixed_path)]
    judged = judge(question, *replies, key, post)
    result = {"equivalent": judged.get("equivalent"), "why": judged.get("why"), "question": question,
              "stable_facts": judged.get("stable_facts"), "replies": [replies[0], replies[2]],
              "baseline_reply": replies[1]}
    if judged.get("baseline_consistent") is False:
        result.update(equivalent=None, why=f"baseline itself varies: {judged.get('why')}")
    return result


def pad_tokens(wire, key, post, model=MODEL):
    """Token count of the padding tool, from two tiny uncached requests that differ only by it. Both carry a
    small tool so the provider's tool-use preamble is in both and cancels out."""
    tiny = {**pad_tool(""), "name": "noop", "description": "noop"}
    base = {"model": model, "max_tokens": 16, "stream": False, "tools": [tiny],
            "messages": [{"role": "user", "content": "x"}]}
    padded = {**base, "tools": [pad_tool(uuid.uuid4().hex[:12]), tiny]}
    with_pad = usage_of(post(ENDPOINT[wire], padded, key))["input"]
    return max(0, with_pad - usage_of(post(ENDPOINT[wire], base, key))["input"])


def strip_pad(usage, pad):
    """Remove the padding from the category it was billed in. It always leads the request, so any cache
    read covers it; otherwise any cache write does; otherwise it was plain input."""
    usage = dict(usage)
    category = "read" if usage["read"] else "write" if usage["write"] else "input"
    usage[category] = max(0, usage[category] - pad)
    if category == "write" and usage.get("write_1h"):
        # Longer-TTL entries must precede shorter ones, so a request that wrote one-hour tokens wrote its prefix,
        # padding included, at one hour.
        usage["write_1h"] = min(usage["write"], max(0, usage["write_1h"] - pad))
    return usage


def prefix_check(model, raw, pad, bodies):
    """Whether a request's own cached prefix, without the replay's padding, is below the model's minimum cacheable
    size (MIN_CACHEABLE): production would not cache it, so a saving that rests on it is the padding's (I-21). Offline,
    from this replay's own usage: the padding leads every request, so a request that cached anything cached the
    padding plus its own prefix up to its last breakpoint, and own = read + write - pad_tokens. A captured request
    without tools gains the tool-use preamble in the replay (the calibration cancels it, so own counts it): such a
    request within TOOL_PREAMBLE_SLACK above the minimum is undecided, as is one whose cached span is smaller than the
    calibrated padding or whose model has no known minimum. The part a request READ is tested on its own too
    (read - pad_tokens): a 1,000-token stable prefix before a 9,000-token marked body has a cached span well above
    the minimum, yet what later requests read, and what the saving rests on, is the 1,000 tokens production would
    never have cached. below_min_prefix: True when any cached request of either arm is below the minimum, else None
    when any is undecided, else False (a request that cached nothing has no prefix the padding could lift). Never
    changes the saving or a verdict."""
    minimum = MIN_CACHEABLE.get(model)
    own, below, undecided = {}, [], []
    for arm in ("bug", "fixed"):
        own[arm] = []
        for i, (usage, body) in enumerate(zip(raw[arm], bodies[arm]), 1):
            cached = usage.get("read", 0) + usage.get("write", 0)
            size = cached - pad if cached and pad is not None else None
            own[arm].append(size)
            if not cached:
                continue
            slack = 0 if body.get("tools") else TOOL_PREAMBLE_SLACK
            read = usage.get("read", 0) - pad if pad is not None else None  # its own part of what it read back
            if size is None or size < 0 or minimum is None or minimum <= size < minimum + slack:
                undecided.append(f"{arm}-{i}")
            elif size < minimum or 0 < read < minimum:
                below.append(f"{arm}-{i}")
            elif minimum <= read < minimum + slack:
                undecided.append(f"{arm}-{i}")
    flag = True if below else None if undecided else False
    return {"below_min_prefix": flag,
            "prefix_check": {"model": model, "minimum_tokens": minimum,
                             "minimum_confirmed": minimum is not None and model not in MIN_CACHEABLE_SOURCE["unconfirmed"],
                             "minimum_source": f"{MIN_CACHEABLE_SOURCE['url']} (read {MIN_CACHEABLE_SOURCE['read']})",
                             "pad_tokens": pad, "own_prefix_tokens": own, "below": below, "undecided": undecided,
                             "method": "own = read + write - pad_tokens per request that cached anything; the read "
                                       "part alone (read - pad_tokens) is tested against the minimum too"}}


def run_arm(paths, wire, key, post, model=MODEL, post_for=None):
    nonce = uuid.uuid4().hex[:12]
    rows = []
    for path in paths:
        send = post_for(path) if post_for else post
        usage = usage_of(send(ENDPOINT[wire], prepare(json.loads(Path(path).read_text()), nonce, model), key))
        rows.append(usage)
    return rows


def total(rows):
    out = {k: sum(r[k] for r in rows) for k in ("input", "write", "read", "output")}
    if hour := sum(r.get("write_1h", 0) for r in rows):
        out["write_1h"] = hour
    return out


class BudgetReached(RuntimeError):
    """measure() refused to send a request because its budget is spent."""


def measure(out, key, post=post_json, budget=BUDGET_USD):
    """Replay every reproduced candidate of a sweep and write measure.json. Every request this stage sends (padding
    calibration, both arms, the answer check) is charged to the budget as its response arrives, and no request is
    sent once the budget is spent, so the overshoot is at most one request rather than one candidate."""
    out = Path(out)
    spent, results, pads = 0.0, [], {}

    def charged(url, body, key):
        nonlocal spent
        if spent >= budget:
            raise BudgetReached(f"budget ${budget} reached")
        response = post(url, body, key)
        spent += request_cost(body.get("model", MODEL), usage_of(response))
        return response

    verify_path = out / "verify.json"
    verdicts = {v["candidate"]: v for v in json.loads(verify_path.read_text())} if verify_path.exists() else {}
    for row in json.loads((out / "repro.json").read_text()):
        folder = out / row["folder"] / "requests"
        bug, fixed = captures(folder, "bug"), captures(folder, "fixed")
        base = {"candidate": row["candidate"], "model": MODEL, "wire_format": row["wire_format"]}
        if row["reproduced"] != "yes" or not bug or len(bug) != len(fixed):
            results.append({**base, "status": "skipped", "reason": "not reproduced or no comparable request pair"})
            continue
        if row["wire_format"] not in ENDPOINT:
            results.append({**base, "status": "skipped", "reason": f"{row['wire_format']} requests cannot be "
                                                                   "replayed on the Anthropic API"})
            continue
        if spent >= budget:
            results.append({**base, "status": "skipped", "reason": f"budget ${budget} reached"})
            continue
        try:
            if row["wire_format"] not in pads:
                pads[row["wire_format"]] = pad_tokens(row["wire_format"], key, charged)
            raw = {"bug": run_arm(bug, row["wire_format"], key, charged),
                   "fixed": run_arm(fixed, row["wire_format"], key, charged)}
        except BudgetReached as error:
            results.append({**base, "status": "skipped", "reason": f"{error} during this candidate"})
            continue
        except OperatorStop:
            raise
        except (RuntimeError, OSError, ValueError) as error:
            results.append({**base, "status": "error", "reason": str(error)})
            continue
        # The padding is ours, not the harness's: when one arm caches it and the other does not, leaving it in
        # would count our own padding as a saving. Everything below is computed without it.
        pad = pads[row["wire_format"]]
        arms = {arm: [strip_pad(u, pad) for u in rows] for arm, rows in raw.items()}
        totals_raw = {arm: total(rows) for arm, rows in raw.items()}
        totals = {arm: total(rows) for arm, rows in arms.items()}
        w = {arm: weighted(t) for arm, t in totals.items()}
        extra = {"pad_tokens": pad, "totals_raw": totals_raw,
                 "weighted_raw": {arm: round(weighted(t), 1) for arm, t in totals_raw.items()},
                 **prefix_check(MODEL, raw, pad, {"bug": [json.loads(p.read_text()) for p in bug],
                                                  "fixed": [json.loads(p.read_text()) for p in fixed]})}
        if row.get("kind") == "opportunity":
            extra["value"] = value(arms)
            if verdicts.get(row["candidate"], {}).get("changes_content") == "yes":
                try:
                    extra["quality"] = quality_probe(bug[-1], fixed[-1], row["wire_format"], key, charged)
                except OperatorStop:
                    raise
                except (RuntimeError, OSError, ValueError, KeyError) as error:
                    extra["quality"] = {"equivalent": None, "why": f"probe failed: {error}"}
        results.append({**base, **extra, "status": "measured", "requests": raw, "totals": totals,
                        "weighted": {arm: round(v, 1) for arm, v in w.items()},
                        "weighted_delta": round(w["bug"] - w["fixed"], 1),
                        "saving_pct": round(100 * (w["bug"] - w["fixed"]) / w["bug"], 1) if w["bug"] else None,
                        "cost_usd": {arm: round(sum(request_cost(MODEL, r) for r in rows), 6)
                                     for arm, rows in raw.items()}})
    (out / "measure.json").write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n")
    return results


def breakeven(bug, fixed):
    """1-based request from which the variant's cumulative weighted cost stays below the baseline's, or None. The
    same definition as value()'s breakeven_request. A late breakeven means the variant only pays off in longer
    sessions than this workload."""
    return stays_ahead_from(cumulative_saving(bug, fixed))


def _sender(post, betas):
    return (lambda url, body, k: post(url, body, k, betas=betas)) if betas else post


def _request_betas(path, default):
    """The beta flags one captured request was sent with: its own bug-N.headers.json when the capture has one (a
    harness can send different flags per request, e.g. none when thinking is off), else the folder's betas.json."""
    headers = Path(path).with_suffix(".headers.json")
    if not headers.exists():
        return default
    value = next((v for k, v in json.loads(headers.read_text()).items() if k.lower() == "anthropic-beta"), "")
    return tuple(b.strip() for b in value.split(",") if b.strip())


BOUND = {(False, False): None, (True, False): "lower", (False, True): "upper", (True, True): "both"}

# The generations the study pins have recorded hard incompatibilities. Check them before any paid call.
CONTEXT_WINDOW = {"claude-haiku-4-5": 200_000, "claude-sonnet-4-6": 1_000_000, "claude-opus-4-6": 1_000_000}
NO_BUDGET_THINKING = {"claude-haiku-5-5"}
NO_PREFILL = {"claude-haiku-5-5", "claude-sonnet-4-6", "claude-opus-4-6"}  # the 4.6 family 400s on prefill too
NO_ADAPTIVE = {"claude-haiku-4-5"}


def estimate_prompt_tokens(body):
    """A deliberately conservative token estimate for the preflight: bytes / 3, which over-counts most code and
    non-Latin text. It is only used to refuse a generation that cannot fit before paying for its padding."""
    return len(json.dumps(body, ensure_ascii=False).encode()) // 3


def capability_reason(model, bodies):
    """Why this model cannot replay these captures, or None. Never sends a request."""
    thinking = [(b.get("thinking") or {}) for b in bodies]
    if model in NO_ADAPTIVE and any(t.get("type") == "adaptive" for t in thinking):
        return "adaptive thinking is unsupported"
    if model in NO_BUDGET_THINKING and any(t.get("type") == "enabled" for t in thinking):
        return "budget_tokens thinking is unsupported"
    if model in NO_PREFILL and any((b.get("messages") or [{}])[-1].get("role") == "assistant" for b in bodies):
        return "assistant message prefill is unsupported"
    limit = CONTEXT_WINDOW.get(model)
    if limit is not None:
        largest = max((estimate_prompt_tokens(b) for b in bodies), default=0)
        if largest > limit:
            return f"the prompt exceeds the {limit}-token context window (estimated {largest})"
    return None



class NotComparable(ValueError):
    """The folder has no bug/fixed request pair this measurement can replay."""


def _generation_accounting(result, before):
    if before.get("transport") != "meter":
        return result
    delta = ledger_delta(before)
    result = dict(result)
    result["arm_cost_usd"] = result.get("cost_usd")
    result.update(cost_usd=None if delta["unknown"] else delta["settled_usd"],
                  known_subtotal_usd=delta["settled_usd"],
                  cost_status="unknown" if delta["unknown"] else "reported",
                  cost_basis="ledger including calibration and replay")
    if delta["unknown"]:
        result["unknown_cost"] = delta["unknown"]
    return result


def measure_pair(folder, key, post=post_json, wire="anthropic-messages", models=None, kept=None):
    """Live replay of one capture folder. Without models (and no REPLAY_MODELS), one faithful replay (_measure_on).
    With models, one replay per model generation: cache behavior differs between generations, so every model is
    reported under "generations", and the headline is the generation with the largest saving. reproduced_on lists
    the generations whose saving is above noise. A generation that cannot replay (e.g. a capability or context
    limit) is recorded with its error and failure_fields (failure class, status, meter origin, arm); a refused spend
    (BudgetDeferred) and an account-level failure (OperatorStop) always propagate, with replay_accounting attached.

    Paid accounting is taken from the request ledger when the transport exposes one, so a generation that fails
    after a forwarded request still contributes its cost. Unknown spend is reported as unknown, never as zero.

    kept ({model: generation result} of an earlier replay of these same bytes) is not replayed again: each is reported
    as it was, marked kept, and its cost is added to this replay's (kept_cost_usd)."""
    from hopt.meter import BudgetDeferred  # meter imports this module at load time
    kept = kept or {}
    models = models or REPLAY_MODELS
    if not models:
        before = ledger_state(post)
        return _generation_accounting(_measure_on(folder, key, post, wire), before)
    start = ledger_state(post)
    transport = start.get("transport")
    results = {}
    models = list(models)
    for model in models:  # REPLAY_FALLBACK is appended below only when every pinned generation refused
        if model in kept:
            results[model] = {**kept[model], "kept": True}
        else:
            before = ledger_state(post)
            try:
                results[model] = _generation_accounting(_measure_on(folder, key, post, wire, model), before)
            except NotComparable:
                raise
            except (BudgetDeferred, OperatorStop) as error:
                # The refusal itself may have been raised after earlier paid generations, so attach the accounting
                # rather than assuming that nothing was forwarded.
                total = ledger_delta(before)
                error.replay_accounting = {"model": model, "delta": total, "total": ledger_delta(start)}
                raise
            except (RuntimeError, OSError, ValueError) as error:
                delta = ledger_delta(before)
                if failure_class(error) == "account":  # e.g. a post that words a 401 as a plain RuntimeError
                    stop = OperatorStop(f"operator action needed: the API refuses the account on {model}: {error}")
                    stop.replay_accounting = {"model": model, "delta": delta, "total": ledger_delta(start)}
                    raise stop from error
                results[model] = {"model": model, "error": f"{type(error).__name__}: {error}", **failure_fields(error)}
                if delta["settled_usd"]:
                    results[model]["cost_usd"] = delta["settled_usd"]
                if delta["unknown"]:
                    results[model]["unknown_cost"] = delta["unknown"]
        if model == models[-1] and REPLAY_FALLBACK and REPLAY_FALLBACK not in models and fallback_for(
                {m: str(r.get("error", "")).startswith("CapabilityError") for m, r in results.items()}):
            models.append(REPLAY_FALLBACK)  # visited next by this loop
    measured = {m: r for m, r in results.items() if r.get("saving_pct") is not None}
    total = ledger_delta(start)
    if not measured:
        error = RuntimeError("no model generation could be measured: "
                             + "; ".join(f"{m}: {r.get('error', 'no saving computed')}" for m, r in results.items()))
        error.replay_accounting = {"total": total, "generations": results}
        raise error
    # The headline generation's fields, below_min_prefix included: the summary flag is the headline's.
    head = dict(measured[max(measured, key=lambda m: measured[m]["saving_pct"])])
    head.update(generations=results, reproduced_on=[m for m, r in measured.items()
                                                    if r["saving_pct"] >= 100 * NEGLIGIBLE])
    head["generation_cost_usd"] = {m: r.get("cost_usd") for m, r in results.items()}
    if REPLAY_FALLBACK in measured:
        head["fallback_model"] = REPLAY_FALLBACK  # measured only because every pinned generation refused
    earlier = round(sum(results[m].get("cost_usd") or 0 for m in kept if m in results), 6)
    if kept:
        head["kept_cost_usd"] = earlier
    if transport == "meter":
        # The ledger is the charged amount, including a generation that failed after its padding or first arm.
        head["known_subtotal_usd"] = round(total["settled_usd"] + earlier, 6)
        head["cost_usd"] = None if total["unknown"] else head["known_subtotal_usd"]
        head["cost_status"] = "unknown" if total["unknown"] else "reported"
        if total["unknown"]:
            head["unknown_cost"] = total["unknown"]
    else:
        head["cost_usd"] = round(sum(r.get("cost_usd") or 0 for r in results.values()), 6)
        head["cost_status"] = "reported"
        failed = [m for m, r in results.items() if r.get("error")]
        if failed:
            # No ledger to price a failed generation: report the known subtotal and say what is unaccounted.
            head["cost_status"] = "partial"
            head["unaccounted_generations"] = failed
    # Which generation is the headline is a protocol choice; report both rather than silently taking the larger.
    head["headline_model"] = max(measured, key=lambda m: measured[m]["saving_pct"])
    return head



# e.g. ("claude-haiku-4-5", "claude-haiku-5-5"). From HOPT_REPLAY_MODELS so the agents' own copy of this file
# (prepare_measure_tool), which inherits the study's environment, replays on the same models as the host.
REPLAY_MODELS = tuple(filter(None, os.environ.get("HOPT_REPLAY_MODELS", "").split(","))) or None
# One generation that replays only what every REPLAY_MODELS generation refuses on capability (measure.capability_reason)
# before any paid call: e.g. claude-sonnet-4-6, which still takes budget_tokens thinking and has a 1M context window,
# for captures over Haiku 4.5's 200K window that Haiku 5.5 cannot replay because they send budget_tokens (I-53).
# Never used when a pinned generation can replay, so it does not change how ordinary candidates are measured.
REPLAY_FALLBACK = os.environ.get("HOPT_REPLAY_FALLBACK", "").strip() or None


def fallback_for(refusals):
    """REPLAY_FALLBACK when every generation in refusals ({model: reason or None}) refused, else None."""
    return REPLAY_FALLBACK if refusals and all(refusals.values()) and REPLAY_FALLBACK not in refusals else None


def _on_arm(arm, call, *args, **kwargs):
    """call(*args, **kwargs), naming on its exception which arm's requests failed (bug, fixed or calibration)."""
    try:
        return call(*args, **kwargs)
    except Exception as error:
        if getattr(error, "arm", None) is None:
            try:
                error.arm = arm
            except AttributeError:
                pass
        raise


def _measure_on(folder, key, post=post_json, wire="anthropic-messages", model=None):
    """Faithful live replay of one capture folder: bug-N.json against fixed-N.json, on the captured model (or the
    given one), with the captured thinking and effort settings and the beta flags in betas.json. Padding is calibrated
    and removed. Returns the weighted input saving, the breakeven request, the totals, the per-request rows (padding
    removed), the cost, and the bound: "lower" when thinking was dropped from the bug arm's replay, "upper" from the
    fixed arm's."""
    folder = Path(folder)
    bug, fixed = captures(folder, "bug"), captures(folder, "fixed")
    if wire not in ENDPOINT or not bug or len(bug) != len(fixed):
        raise NotComparable("no comparable captures to measure")
    # The harness's beta flags change what the model returns (interleaved thinking after tool results), so the
    # replay sends the ones the capture recorded.
    betas_file = folder / "betas.json"
    betas = tuple(json.loads(betas_file.read_text()).get("betas", [])) if betas_file.exists() else ()
    send = _sender(post, betas)
    post_for = lambda path: _sender(post, _request_betas(path, betas))  # noqa: E731
    bodies = [json.loads(p.read_text()) for p in bug + fixed]
    # Thinking settings are part of the cache key: replay with them on whenever the capture has them enabled.
    thinking = any(thinking_enabled(b) for b in bodies)
    model = model or replay_model(bodies)
    # On the captured model the budgets stay as captured; only a cheaper stand-in gets scaled budgets.
    faithful = model == next((b.get("model") for b in bodies if b.get("model")), None)
    # Recorded replay incompatibilities for the study's pinned generations. Do not rewrite captures to fit.
    # The preflight runs before pad_tokens, so an impossible generation is never paid for.
    if reason := capability_reason(model, bodies):
        raise CapabilityError(f"{model}: {reason}")
    pad = _on_arm("calibration", pad_tokens, wire, key, send, model)
    notes = None
    if thinking:
        (bug_rows, bug_notes), (fixed_rows, fixed_notes) = (
            _on_arm(name, run_arm_thinking, arm, wire, key, send, bodies, model=model, scale=not faithful,
                    post_for=post_for) for name, arm in (("bug", bug), ("fixed", fixed)))
        raw = {"bug": bug_rows, "fixed": fixed_rows}
        notes = {"model": model, "faithful": faithful, "budgets": {str(k): v for k, v in bug_notes["budgets"].items()},
                 "unresolved_thinking_dropped": {"bug": bug_notes["unresolved_thinking_dropped"],
                                                 "fixed": fixed_notes["unresolved_thinking_dropped"]}}
    else:
        raw = {"bug": _on_arm("bug", run_arm, bug, wire, key, send, model, post_for),
               "fixed": _on_arm("fixed", run_arm, fixed, wire, key, send, model, post_for)}
    arms = {arm: [strip_pad(u, pad) for u in rows] for arm, rows in raw.items()}
    totals = {arm: total(rows) for arm, rows in arms.items()}
    spent = sum(request_cost(model, row) for rows in raw.values() for row in rows)
    w = {arm: weighted(t) for arm, t in totals.items()}
    saving = round(100 * (w["bug"] - w["fixed"]) / w["bug"], 1) if w["bug"] else None
    even = breakeven(arms["bug"], arms["fixed"])
    return {"summary": f"Measured {saving}% weighted input saving over {len(bug)} requests ({model}"
                       + (", thinking kept" if notes else "") + "); "
                       + (f"the variant is cheaper from request {even} on" if even else "the variant never breaks even"),
            "saving_pct": saving, "breakeven_request": even, "weighted": {k: round(v, 1) for k, v in w.items()},
            "totals": totals, "pad_tokens": pad, "cost_usd": round(spent, 6), "thinking": notes, "betas": list(betas),
            "model": model, "rows": arms,
            **prefix_check(model, raw, pad, {"bug": bodies[:len(bug)], "fixed": bodies[len(bug):]}),
            # Captured thinking with no real counterpart is dropped: that arm replays cheaper than the harness sent it.
            "bound": BOUND[tuple(bool((notes or {}).get("unresolved_thinking_dropped", {}).get(arm)) for arm in ("bug", "fixed"))]}


def main(argv=None):
    """python3 -m hopt.measure FOLDER --key-file PATH: measure one capture folder and print the result as JSON."""
    import argparse
    parser = argparse.ArgumentParser(prog="python3 -m hopt.measure",
                                     description="Live replay of FOLDER/bug-N.json against FOLDER/fixed-N.json")
    parser.add_argument("folder", type=Path)
    parser.add_argument("--key-file", type=Path, required=True)
    args = parser.parse_args(argv)
    print(json.dumps(measure_pair(args.folder, args.key_file.read_text().strip()), indent=2))


if __name__ == "__main__":
    main()
