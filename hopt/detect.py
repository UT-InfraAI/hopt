"""Detection modes: single session, same-budget single repeats, persona debate."""

import copy
import json
from pathlib import Path
import subprocess

from hopt.agents import ask
from hopt.findings import load_schema, to_candidates
from hopt import events
from hopt.prompts import (MODERATOR_SCHEMA, PLAIN_SYSTEM, REBUTTAL_SCHEMA, REPLY_SCHEMA, deep_prompt, gate_prompt,
                          moderator_prompt, plain_prompt, plain_review_prompt, reply_prompt, SCOUT_SCHEMA, SCOUT_SYSTEM, scout_prompt,
                          scouted_task, skeptic_prompt, static_prompt, task_prompt, WIDE_FOCUS, wide_task)

REPEAT_COUNT = 9
SCOUT_MODEL = "claude-sonnet-5-5"  # breadth is extraction work; judgment stays on Opus
PLAIN_SESSIONS = 10  # enough plain sessions to match wide mode's spend; scoring takes a cost-matched prefix
GATES = [("identity", "claude"), ("materialization", "codex"),
         ("availability", "claude"), ("value", "codex")]
DEEP_TOP = 3
WIDE_SESSIONS = 4  # several uncapped sessions: one capped session missed what a plain agent finds by breadth
DEEP_TOPS = {"wide": None}  # Wide mode traces every group.
TIMEOUTS = {"deep": 1200, "single": 1200, "wide": 1800, "scout": 1200, "gate": 1200, "skeptic": 900, "reply": 600, "moderator": 600}


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          check=True).stdout


def guard_repo(repo):
    before = (_git(repo, "rev-parse", "HEAD"), _git(repo, "status", "--porcelain"))

    def check():
        after = (_git(repo, "rev-parse", "HEAD"), _git(repo, "status", "--porcelain"))
        if after != before:
            raise RuntimeError(f"Repository changed during session: {repo}")
    return check


def guarded_ask(cli, prompt, schema, session_dir, repo, timeout, binaries=None, add_dirs=(), model=None,
                system=None):
    """ask() in the target repo; a session that changed the repo leaves no reusable result."""
    check = guard_repo(repo)
    result = ask(cli, prompt, schema, session_dir, repo, timeout, binaries=binaries, add_dirs=add_dirs, model=model,
                 system=system)
    try:
        check()
    except RuntimeError:
        (Path(session_dir) / "result.json").unlink(missing_ok=True)
        raise
    return result


def rule_ids(rulebook):
    return {rule["id"] for rule in rulebook["rules"]}


def write_candidates(folder, candidates):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "candidates.json").write_text(json.dumps(candidates, ensure_ascii=False, indent=2) + "\n")
    return candidates


def _single_session(repo, harness, folder, mode, index, rulebook, cases_dir, binaries, start):
    session = f"session-{index}"
    result = guarded_ask("claude", task_prompt(repo, rulebook, cases_dir), load_schema(),
                         folder / session, repo, TIMEOUTS["single"], binaries, add_dirs=(cases_dir,),
                         system=static_prompt(rulebook))
    return to_candidates(result, repo, rule_ids(rulebook), harness, mode, session, start)


def run_single(repo, harness, out, rulebook, cases_dir, binaries=None):
    folder = Path(out) / "single"
    candidates = _single_session(repo, harness, folder, "single", 1, rulebook, cases_dir, binaries, 1)
    return write_candidates(folder, candidates)


def run_plain(repo, harness, out, rulebook, cases_dir, binaries=None):
    """Control condition: same model, tools, output contract and session budget as HOpt's detection, but no
    rulebook, case library, provider facts, analysis instructions or deep tracing. rulebook and cases_dir are
    accepted only to share the mode signature."""
    folder = Path(out) / "plain"
    candidates = []
    for index in range(1, PLAIN_SESSIONS + 1):
        result = guarded_ask("claude", plain_prompt(repo), load_schema(), folder / f"session-{index}", repo,
                             TIMEOUTS["single"], binaries, system=PLAIN_SYSTEM)
        candidates += to_candidates(result, repo, set(), harness, "plain", f"session-{index}", len(candidates) + 1)
    return write_candidates(folder, candidates)


def run_plain_review(repo, harness, out, rulebook, cases_dir, binaries=None):
    """Baseline B2: one plain session that reviews, merges and ranks its own candidates before reporting."""
    folder = Path(out) / "plain-review"
    result = guarded_ask("claude", plain_review_prompt(repo), load_schema(), folder / "session-1", repo,
                         TIMEOUTS["single"], binaries, system=PLAIN_SYSTEM)
    return write_candidates(folder, to_candidates(result, repo, set(), harness, "plain-review", "session-1"))


def review_schema():
    """The findings schema plus a required per-row review of the scout inventory."""
    schema = copy.deepcopy(load_schema())
    schema["properties"]["source_review"] = {"type": "array", "items": {
        "type": "object", "additionalProperties": False,
        "required": ["source_id", "varies", "condition", "before_boundary"],
        "properties": {"source_id": {"type": "string"}, "varies": {"type": "string", "enum": ["yes", "no", "conditional"]},
                       "condition": {"type": "string"},
                       "before_boundary": {"type": "string", "enum": ["yes", "no", "unknown"]}}}}
    schema["required"] = [*schema["required"], "source_review"]
    return schema


def scout_inventory(repo, out, binaries=None):
    """Sonnet's map of every source of request content; reused if this harness already has one."""
    folder = Path(out) / "scout"
    if (folder / "inventory.json").exists():
        return json.loads((folder / "inventory.json").read_text())
    inventory = guarded_ask("claude", scout_prompt(repo), SCOUT_SCHEMA, folder / "inventory-session", repo,
                            TIMEOUTS["scout"], binaries, model=SCOUT_MODEL, system=SCOUT_SYSTEM)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "inventory.json").write_text(json.dumps(inventory, ensure_ascii=False, indent=2) + "\n")
    return inventory


def run_scout(repo, harness, out, rulebook, cases_dir, binaries=None):
    """Sonnet maps every source of request content across the whole repository; Opus then reviews each row and
    picks candidates. The inventory is a hint, not evidence: candidates still go through citation checks."""
    folder = Path(out) / "scout"
    inventory = scout_inventory(repo, out, binaries)
    result = guarded_ask("claude", scouted_task(repo, rulebook, cases_dir, inventory), review_schema(),
                         folder / "session-1", repo, TIMEOUTS["single"], binaries, add_dirs=(cases_dir,),
                         system=static_prompt(rulebook))
    return write_candidates(folder, to_candidates(result, repo, rule_ids(rulebook), harness, "scout", "session-1"))


def run_wide(repo, harness, out, rulebook, cases_dir, binaries=None):
    """Breadth, then grouping: uncapped sessions that each start at a different request region, merged and ranked
    by the moderator so that the deep pass traces the strongest groups."""
    folder = Path(out) / "wide"
    candidates = []
    for index in range(1, WIDE_SESSIONS + 1):
        session = f"session-{index}"
        result = guarded_ask("claude", wide_task(repo, rulebook, cases_dir, index - 1), load_schema(),
                             folder / session, repo, TIMEOUTS["wide"], binaries, add_dirs=(cases_dir,),
                             system=static_prompt(rulebook, WIDE_FOCUS))
        candidates += to_candidates(result, repo, rule_ids(rulebook), harness, "wide", session, len(candidates) + 1)
    return write_candidates(folder, moderate(candidates, folder / "moderator", repo, binaries))


def run_single_repeat(repo, harness, out, rulebook, cases_dir, binaries=None):
    folder = Path(out) / "single-repeat"
    candidates = []
    for index in range(1, REPEAT_COUNT + 1):
        candidates += _single_session(repo, harness, folder, "single-repeat", index, rulebook,
                                      cases_dir, binaries, len(candidates) + 1)
    return write_candidates(folder, moderate(candidates, folder / "moderator", repo, binaries))


def moderate(candidates, session_dir, repo, binaries=None):
    """Attach a group to every candidate; never drops or duplicates candidates."""
    if not candidates:
        return []
    result = guarded_ask("claude", moderator_prompt(candidates), MODERATOR_SCHEMA, session_dir, repo,
                         TIMEOUTS["moderator"], binaries)
    ids = [c["id"] for c in candidates]
    members = [m for g in result["groups"] for m in g["member_ids"]]
    missing = [i for i in ids if i not in members]
    duplicate = sorted({m for m in members if members.count(m) > 1})
    unknown = sorted(set(members) - set(ids))
    if missing or duplicate or unknown:
        (Path(session_dir) / "fallback.json").write_text(json.dumps(
            {"missing": missing, "duplicate": duplicate, "unknown": unknown}, indent=2) + "\n")
        return [{**c, "group": f"g-{c['id']}", "group_title": c["finding"]["title"], "group_rank": None}
                for c in candidates]
    ordered = sorted(result["groups"], key=lambda g: g["rank"])
    group_of = {m: (f"g{index}", g["title"], g["rank"])
                for index, g in enumerate(ordered, 1) for m in g["member_ids"]}
    return [{**c, "group": group_of[c["id"]][0], "group_title": group_of[c["id"]][1],
             "group_rank": group_of[c["id"]][2]} for c in candidates]


def debate_status(verdict, concede):
    if verdict == "refuted" and concede:
        return "refuted"
    if verdict in ("refuted", "uncertain"):
        return "contested"
    return "upheld"


def run_debate(repo, harness, out, rulebook, cases_dir, binaries=None):
    folder = Path(out) / "debate"
    candidates, gate_of = [], {}
    for gate, cli in GATES:
        result = guarded_ask(cli, gate_prompt(gate, repo, rulebook, cases_dir), load_schema(),
                             folder / f"gate-{gate}", repo, TIMEOUTS["gate"], binaries, add_dirs=(cases_dir,),
                             system=static_prompt(rulebook))
        new = to_candidates(result, repo, rule_ids(rulebook), harness, "debate", f"gate-{gate}",
                            len(candidates) + 1)
        gate_of.update({c["id"]: (gate, cli) for c in new})
        candidates += new
    rebuttals = {}
    if candidates:
        result = guarded_ask("claude", skeptic_prompt(candidates, repo), REBUTTAL_SCHEMA,
                             folder / "skeptic", repo, TIMEOUTS["skeptic"], binaries)
        rebuttals = {r["candidate_id"]: r for r in result["rebuttals"] if r["candidate_id"] in gate_of}
    replies = {}
    for gate, cli in GATES:
        own = [c for c in candidates if gate_of[c["id"]][0] == gate]
        challenged = [rebuttals[c["id"]] for c in own if c["id"] in rebuttals]
        if not challenged:
            continue
        result = guarded_ask(cli, reply_prompt(gate, own, challenged, repo), REPLY_SCHEMA,
                             folder / f"reply-{gate}", repo, TIMEOUTS["reply"], binaries)
        replies.update({r["candidate_id"]: r for r in result["replies"] if r["candidate_id"] in rebuttals})
    for candidate in candidates:
        rebuttal, reply = rebuttals.get(candidate["id"]), replies.get(candidate["id"])
        verdict = rebuttal["verdict"] if rebuttal else None
        concede = reply["concede"] if reply else None
        candidate["debate"] = {
            "gate": gate_of[candidate["id"]][0], "verdict": verdict,
            "rebuttal": rebuttal["argument"] if rebuttal else None,
            "rebuttal_evidence": rebuttal["evidence"] if rebuttal else [],
            "concede": concede, "reply": reply["argument"] if reply else None,
            "status": debate_status(verdict, concede)}
    return write_candidates(folder, moderate(candidates, folder / "moderator", repo, binaries))


def deep_targets(candidates, top=DEEP_TOP):
    """Rung-0 candidates grouped by moderator group, best-ranked groups first."""
    groups, order = {}, []
    for c in candidates:
        if c["rung"] != 0:
            continue
        key = c.get("group") or c["id"]
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(c)
    rank = lambda key: groups[key][0].get("group_rank") if groups[key][0].get("group_rank") is not None else 1e9
    return [groups[k] for k in sorted(order, key=rank)][:top]


def run_deep(repo, harness, out, rulebook, cases_dir, source_mode, binaries=None, top=0):
    """top=0 takes the mode's default; None traces every group."""
    top = DEEP_TOPS.get(source_mode, DEEP_TOP) if top == 0 else top
    mode = f"{source_mode}+deep"
    folder = Path(out) / mode
    source = json.loads((Path(out) / source_mode / "candidates.json").read_text())
    candidates = []
    groups = deep_targets(source, top)
    for index, targets in enumerate(groups, 1):
        session = f"trace-{index}"
        events.emit("progress", stage=mode, done=index - 1, total=len(groups), item=targets[0]["finding"]["title"])
        result = guarded_ask("claude", deep_prompt(targets, repo, rulebook, cases_dir), load_schema(),
                             folder / session, repo, TIMEOUTS["deep"], binaries, add_dirs=(cases_dir,),
                             system=static_prompt(rulebook))
        new = to_candidates(result, repo, rule_ids(rulebook), harness, mode, session, len(candidates) + 1)
        candidates += [{**c, "deep_of": [t["id"] for t in targets]} for c in new]
    return write_candidates(folder, candidates)
