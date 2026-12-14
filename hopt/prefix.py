"""Mechanical prefix checks over captured provider requests: no model judgment involved.

A provider caches a request's prefix in provider order (tools, then system, then messages). If request k+1
does not start with every block of request k, the cache written by request k cannot be read from the first
differing block onward. Cache markers are compared as positions only; they never count as content changes."""

import copy
import json
import re

LOOKBACK = 20  # Anthropic searches about this many positions back from a breakpoint for an earlier entry
RUN_KINDS = ("tool_use", "tool_result")  # a run of consecutive blocks of one of these kinds is one position
EXCERPT_BEFORE, EXCERPT_AFTER = 60, 160


def _strip(value):
    value = copy.deepcopy(value)
    if isinstance(value, dict):
        value.pop("cache_control", None)
    return value


def _block(where, value, group=None, role=None):
    marker = isinstance(value, dict) and "cache_control" in value
    text = value if isinstance(value, str) else json.dumps(_strip(value), sort_keys=True, ensure_ascii=False)
    kind = value.get("type") if isinstance(value, dict) else None
    return {"where": where, "text": text, "marker": marker, "kind": kind, "group": group, "role": role}


def _positions(seq):
    """Lookback positions of a flat block list. Anthropic counts a run of consecutive tool_use blocks, and a run
    of consecutive tool_result blocks, as one position each (confirmed live: a 12-call parallel step on Qwen Code
    still read the previous entry, R68 on 2026-11-13); every other block is its own position."""
    out, position = [], -1
    for i, block in enumerate(seq):
        previous = seq[i - 1] if i else None
        if not (previous and block["kind"] in RUN_KINDS and block["kind"] == previous["kind"]
                and block["group"] == previous["group"]):
            position += 1
        out.append(position)
    return out


def _responses_blocks(body):
    """OpenAI Responses: the cache key routes the request, then tools, instructions and input items."""
    out = [_block("prompt_cache_key", body["prompt_cache_key"])] if "prompt_cache_key" in body else []
    out += [_block(f"tools[{i}]", t) for i, t in enumerate(body.get("tools") or [])]
    if body.get("instructions"):
        out.append(_block("instructions", body["instructions"]))
    items = body.get("input")
    if isinstance(items, str):
        return [*out, _block("input", items)]
    for i, item in enumerate(items or []):
        content = item.get("content")
        role = item.get("role") or item.get("type")
        if isinstance(content, list):
            out += [_block(f"input[{i}].content[{j}] ({item.get('role')})", part, role=item.get("role"))
                    for j, part in enumerate(content)]
        else:
            out.append(_block(f"input[{i}] ({role})", item, role=role))
    return out


def blocks(body, wire):
    """The request as a flat list of content blocks in the order the provider reads them."""
    if wire == "openai-responses":
        return _responses_blocks(body)
    out = [_block(f"tools[{i}]", t) for i, t in enumerate(body.get("tools") or [])]
    if wire == "anthropic-messages":
        system = body.get("system")
        if isinstance(system, str) and system:
            out.append(_block("system[0]", system))
        elif isinstance(system, list):
            out += [_block(f"system[{i}]", b) for i, b in enumerate(system)]
    for i, message in enumerate(body.get("messages") or []):
        role, content = message.get("role"), message.get("content")
        if isinstance(content, list):
            out += [_block(f"messages[{i}].content[{j}] ({role})", part, i, role=role) for j, part in enumerate(content)]
            rest = {k: v for k, v in message.items() if k not in ("content", "role")}
            if rest:
                out.append(_block(f"messages[{i}] ({role}) fields", rest, role=role))
        else:
            label = f"messages[{i}] ({role})" if wire != "anthropic-messages" else f"messages[{i}].content[0] ({role})"
            value = {k: v for k, v in message.items()} if wire != "anthropic-messages" else content
            out.append(_block(label, value, role=role))
    return out


def _excerpt(a, b):
    first = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
    start = max(0, first - EXCERPT_BEFORE)
    return a[start:first + EXCERPT_AFTER], b[start:first + EXCERPT_AFTER]


def first_break(prev, nxt):
    """The first block of prev that nxt does not repeat unchanged, or None when nxt extends prev."""
    for i, block in enumerate(prev):
        if i >= len(nxt):
            return {"index": i, "where": block["where"], "before": block["text"][:EXCERPT_AFTER], "after": "(missing)"}
        if block["text"] != nxt[i]["text"] or block.get("role") != nxt[i].get("role"):
            if block["text"] != nxt[i]["text"]:
                before, after = _excerpt(block["text"], nxt[i]["text"])
            else:
                before = f"role={block.get('role')}: {block['text'][:EXCERPT_AFTER]}"
                after = f"role={nxt[i].get('role')}: {nxt[i]['text'][:EXCERPT_AFTER]}"
            return {"index": i, "where": block["where"], "before": before, "after": after,
                    "where_next": nxt[i]["where"]}
    return None


def differences(prev, nxt, limit=8):
    """Every block of prev that the block at the same position in nxt does not repeat. Only the first one decides
    the cache, but a later one stays hidden behind it otherwise (an earlier, already-known break masks it)."""
    out = []
    for i, block in enumerate(prev[:len(nxt)]):
        if block["text"] != nxt[i]["text"] or block.get("role") != nxt[i].get("role"):
            if block["text"] != nxt[i]["text"]:
                before, after = _excerpt(block["text"], nxt[i]["text"])
            else:
                before = f"role={block.get('role')}: {block['text'][:EXCERPT_AFTER]}"
                after = f"role={nxt[i].get('role')}: {nxt[i]['text'][:EXCERPT_AFTER]}"
            out.append({"where": block["where"], "before": before, "after": after})
    return out[:limit]


def check_sequence(bodies, wire):
    """Prefix breaks, unreachable cache entries and never-read writes across consecutive requests."""
    seq = [blocks(b, wire) for b in bodies]
    report = {"requests": len(seq), "breaks": [], "lookback_misses": [], "unread_writes": []}
    for k in range(len(seq) - 1):
        prev, nxt = seq[k], seq[k + 1]
        found = first_break(prev, nxt)
        pair = [k + 1, k + 2]
        if found:
            report["breaks"].append({"pair": pair, **found, "differences": differences(prev, nxt)})
        shared = found["index"] if found else len(prev)
        written = [i for i in range(shared) if prev[i]["marker"]]
        markers = [j for j, b in enumerate(nxt) if b["marker"]]
        if written and markers:
            p, positions = max(written), _positions(nxt)
            ahead = [positions[m] - positions[p] for m in markers if m >= p]
            if ahead and min(ahead) > LOOKBACK:
                report["lookback_misses"].append({"pair": pair, "written_at": prev[p]["where"],
                                                  "distance": min(ahead)})
    for k in range(len(seq) - 1):
        for p in [i for i, b in enumerate(seq[k]) if b["marker"]]:
            prefix = seq[k][:p + 1]
            if not any(first_break(prefix, later) is None for later in seq[k + 1:]):
                report["unread_writes"].append({"request": k + 1, "marker_at": seq[k][p]["where"]})
    return report


def _shape(text):
    return re.sub(r"\d", "0", text[:24])


def _signature(where, before, after=""):
    """Block kind plus the shape of both versions' openings: the same rewrite on a later turn matches."""
    return re.sub(r"\[\d+\]", "[]", where), _shape(before), _shape(after)


def _diffs(brk):
    return brk.get("differences") or [{"where": brk["where"], "before": brk["before"], "after": brk["after"]}]


def subtract(report, baseline):
    """Signals in report that baseline does not also show, compared by block kind and the shape of both versions'
    openings (indices and digits ignored): a known per-turn break does not drown out a new one."""
    seen = {_signature(d["where"], d["before"], d["after"]) for b in baseline["breaks"] for d in _diffs(b)}
    breaks = []
    for brk in report["breaks"]:
        fresh = [d for d in _diffs(brk) if _signature(d["where"], d["before"], d["after"]) not in seen]
        if fresh:
            breaks.append({**brk, "new_differences": fresh})
    looked = {_signature(m["written_at"], "") for m in baseline["lookback_misses"]}
    kind = lambda u: "helper" if str(u["request"]).startswith("helper") else "main"
    unread = {(kind(u), _signature(u["marker_at"], "")) for u in baseline["unread_writes"]}
    return {**report, "breaks": breaks,
            "lookback_misses": [m for m in report["lookback_misses"]
                                if _signature(m["written_at"], "") not in looked],
            "unread_writes": [u for u in report["unread_writes"]
                              if (kind(u), _signature(u["marker_at"], "")) not in unread]}
