"""Run stages of the five-harness A/B/C study, with one harness per config.

Run C, then discovery, then A and B concurrently. Assessment and audit follow both arms.
Each stage resumes from what it saved:
  C          HOpt end to end
  discovery  one vanilla Claude Code session, persisted so A can resume it; frozen into a packet for B
  A          the discovery session resumed
  B          the HOpt loop from the frozen packet
Every arm gets the same generous ceiling end to end (CEILING) and stops on its own; A and B share the discovery, so
their continuation gets the ceiling minus what the discovery used. An arm that reaches a ceiling is marked cap-bound.
  assess     blind output-only checks on Haiku 4.5 and 5.5, a read-only judgment, and the claim-accuracy table
  audit      Codex grouping proposal and Codex Astra audit of the anonymous packets (human gates follow)

Config (JSON): root, harness, repo (prepared checkout with dependencies), language, goal, seeds ([[run_dir, harness]]),
commit (the target HEAD the study is pinned to), hopt_base_commit (the HOpt HEAD every harness study runs), optional
ceiling (overrides CEILING), assessment_api_usd, assessment_api_usd_per_item, assessment_not_judged_after and
allow_dirty_hopt. The first stage freezes the versions it runs (hopt.study_version) and every later stage refuses a
drift. Usage:
  python3 -m hopt.study STAGE CONFIG --key-file PATH [--accept-version-change]
  python3 -m hopt.study assess CONFIG --key-file PATH --not-judged FID --reason TEXT

A stage that infrastructure cuts short closes with stopped_by (the exception class) in its stage.json. A stage that
nobody can continue until a person acts (production.OperatorStop) or that is stopped by SIGTERM/SIGINT does not close:
its clock stops (production.mark_stopped) and the next start of that stage resumes it (mark_resumed). Any other
exception that ends a production stage without its closeout stops the clock the same way. A stage that is cut short at
or after its deadline hit the deadline ceiling (stopped_by stays null); one whose own API calls the provider refused at
account level closes with account_errors > 0. An interrupted discovery (its agent turn started, no answer) is never
resumed (interrupted_discovery)."""

import argparse
from collections import Counter
from contextlib import contextmanager, ExitStack
import fcntl
import getpass
import hashlib
import json
import os
from pathlib import Path
import random
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid

from hopt import (agents, containers, evidence_package, loop, measure, meter, opencode, package_check, production, repro,
                  sandbox, study_version, three_arm, v3_eval, vanilla)
from hopt.prompts import BOOLEAN, NO_HOST_TRACES, PINNED_ONLY, STRING, array, obj

AGENT = {"cli": "claude", "model": "claude-opus-5-5", "effort": "high"}
REPLAY_MODELS = ("claude-haiku-4-5", "claude-haiku-5-5")
# Replays only captures both REPLAY_MODELS refuse before paying (measure.REPLAY_FALLBACK; I-53).
REPLAY_FALLBACK = "claude-sonnet-4-6"
# Per arm, end to end. completion_reserve_api_usd: the part of api_usd a loop arm's loop cannot spend, kept for its
# completion turn (decision D3; loop_split).
CEILING = {"sub_usd": 300.0, "api_usd": 10.0, "seconds": 24 * 3600, "rounds": 8, "completion_reserve_api_usd": 1.5}
ASSESSMENT_API_USD = 5.0  # per arm, for the independent replays: the floor of each arm's assessment budget
# D13: an arm's assessment cap is max(ASSESSMENT_API_USD, this x its submitted items that have a package). The floor
# stays because pilot replays cost $0.30 at the median and $1.14 at the 90th percentile: an arm with one to three
# packages could otherwise not measure one expensive package.
ASSESSMENT_API_USD_PER_ITEM = 0.50
RETRY_BOUND = 2  # D17: failed replay attempts are exempt from the cap, but no arm's meter forwards past this x its cap
NOT_JUDGED_AFTER = 2  # D17: runs of assess that stopped on an item before --not-judged may record it as not judged
ITEM = obj(source_id=STRING, title=STRING, mechanism=STRING,
           outcome={"type": "string", "enum": ["ready", "incomplete", "refuted"]}, package=STRING,
           scope=STRING, limitations=STRING, claimed_saving_pct={"type": ["number", "null"]})
COMPLETION = obj(done=BOOLEAN, items=array(ITEM), notes=STRING)
DISCOVERY_SCHEMA = obj(findings=array(obj(**vanilla.SCHEMA["properties"]["findings"]["items"]["properties"],
                                          package=STRING)), notes=STRING)
CONTRACT = (three_arm.CONTRACT
            .replace("subscription-connected Codex session", "subscription-connected CLI session")
            .replace("executable from /work as\nsh .hopt-repro/regression.sh on a clean checkout with only patch.diff applied.",
                     "executable from /work as\nsh .hopt-repro/regression.sh.")) + """
How the independent assessment runs each package, so follow it exactly (the 2026-11-14 pilot lost packages that
did not):
- On a clean checkout of the pinned commit it copies your package's work/ folder into /work/.hopt-repro, then applies
  patch.diff. Keep run.sh, regression.sh and every driver or fixture in work/; patch.diff holds the source change and
  any tests that belong in the upstream PR, never files under .hopt-repro.
- run.sh and regression.sh must be self-contained: no paths outside /work, no files from your scratch areas or the
  reference kit unless copied into work/.
- Each patch.diff must apply alone to the pinned commit. Bug captures always come from the unmodified pinned tree.
  For a stacked change, include all required parent changes in patch.diff. Optional baseline.json and lineage.json
  record ancestry only; the host never applies a declared parent to the readiness baseline.
- Package trees must contain regular files and directories only: symlinks, hard links and special files are refused.
  Copy required fixtures into the package as regular files.
- Each requests/bug-N.json and fixed-N.json is exactly the request body the harness sent (the Messages API JSON,
  nothing wrapped around it), with its HTTP headers beside it in bug-N.headers.json. run.sh writes the same format.
- The label only names the output files. The host swaps the labels between arms, so never put the label inside a
  request or let it change what is sent.
- Workloads with images or documents must embed them inline as base64. Requests with URL media sources are refused
  by the metering proxy and can never be measured.
For every mechanism also set claimed_saving_pct: the weighted input-cost saving you claim from your own evidence, as
a percentage (null when you claim none). The independent assessment compares it with its own measurement.
""" + NO_HOST_TRACES + "\n" + PINNED_ONLY + "\n"
DISCOVERY = ("Work toward the PR-ready contract below from the start. Report your findings when you judge discovery "
             "complete; this same session may then be asked to continue. For each finding set package to the folder "
             "relative to /work/.hopt-repro (e.g. submissions/finding-1), or an empty string if none exists. "
             "These package references are frozen with your findings for independent assessment.\n" + CONTRACT)


def submitting(cfg):
    """The contract for an agent that submits packages: the assessment's free checks come with it."""
    return CONTRACT + package_check.instructions(cfg["repo"], cfg["language"])


LIMITS = ("Work stops when either runs out; partial evidence is kept. These are ceilings, not targets: stopping early "
          "when the work is done is fine.")
ONLY_TURN = ("This is your only turn: when you end it, nobody will ask you to continue, so finish the work and report "
             "every item within this turn, before the deadline.")


def allowance(sub_usd, api_usd):
    """What one session that holds the metering proxy (discovery, A) can spend."""
    return (f"Allowance: ${sub_usd:.2f} of agent usage at API list price (subscription-equivalent) and ${api_usd:.2f} "
            "of paid cache validation. " + LIMITS)


def loop_allowance(sub_usd, api_usd, loop_usd):
    """What a loop arm's loop can spend, for its production_contract, which every loop role reads; none of them holds
    an API key, and only a round-1 Researcher gets a metering proxy (vanilla.api_note says so in its own prompt)."""
    return (f"Allowance: ${sub_usd:.2f} of agent usage at API list price (subscription-equivalent) for the whole arm. "
            "No loop session has an API endpoint or key unless its task gives it a metering proxy, so never call the "
            "model provider yourself: the host runs the paid cache validation (verification and replication replays) "
            f"on the packages the loop leaves. Those replays and any metered Researcher calls can spend ${loop_usd:.2f} "
            f"of the arm's ${api_usd:.2f} paid-API cap; the rest is reserved for the final completion turn. A package "
            "an Executor leaves therefore carries no paid validation evidence of its own (the contract's raw cache and "
            "cost evidence is the host's measurement of that package): say what you could not measure, never estimate "
            "it. " + LIMITS)


def completion_allowance(sub_usd, api_usd, reserve_usd, left_usd):
    """What a loop arm's completion turn can spend: what the loop left of the arm's API cap, at least the reserve."""
    return (ONLY_TURN + f" Allowance: ${sub_usd:.2f} of agent usage at API list price (subscription-equivalent) for "
            f"the whole arm and ${left_usd:.2f} of paid cache validation: what is left of the arm's ${api_usd:.2f} "
            f"paid-API cap, including the ${reserve_usd:.2f} the loop could not spend. " + LIMITS)


def read(path):
    return json.loads(Path(path).read_text())


def new_policy(path, cap, seconds):
    """A production policy (hopt.production) that keeps its first deadline across resumes."""
    path = Path(path)
    if not path.exists():
        started = time.time()
        three_arm.save(path, {"started_at": started, "deadline": started + seconds,
                              "proxy_admission_usd": cap, "sessions": []})
    return path


def spent(policy, ledger):
    """Subscription-equivalent and API spend of one stage. Unknown usage raises: it must never read as zero."""
    return {"sub": production.spent_usd(read(policy)), "api": meter.spent(ledger) if Path(ledger).exists() else 0.0}


def _ceiling(cfg):
    return {**CEILING, **cfg.get("ceiling", {})}


def loop_split(cfg, api_usd):
    """(loop, reserve) of a loop arm whose paid-API cap is api_usd (decision D3): the loop (Researchers' proxies, host
    verification and replication replays) can spend api_usd minus completion_reserve_api_usd, and the completion turn
    up to all of api_usd. When api_usd is at or below the reserve (arm B after a costly discovery) the loop gets
    nothing and the completion turn what is left. Arm A and discovery have no reserve."""
    ceiling = _ceiling(cfg)
    value = ceiling["completion_reserve_api_usd"]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value < ceiling["api_usd"]:
        raise ValueError(f"ceiling.completion_reserve_api_usd must be at least 0 and below api_usd: {value!r}")
    reserve = min(float(value), max(0.0, api_usd))
    return max(0.0, api_usd - reserve), reserve


def caps(cfg):
    """A's and B's continuation: the arm ceiling minus what the shared discovery used (protocol 6.3), never below 0.
    The discovery's time is its active time: like every arm's own deadline, usage-limit pauses are not charged."""
    ceiling = _ceiling(cfg)
    discovery = read(Path(cfg["root"]) / "discovery" / "stage.json")
    if "elapsed_seconds" not in discovery:
        raise ValueError("discovery has no elapsed_seconds; use a fresh study rather than assume unused time")
    d = discovery["spent"]
    if any(d.get(name) is None for name in ("sub", "api")):
        raise production.UnknownUsage("discovery cost is unknown; continuation allowance requires reconciliation")
    used = discovery.get("active_seconds", discovery["elapsed_seconds"])  # old checkpoints have no active_seconds
    return {"sub": max(0.0, ceiling["sub_usd"] - d["sub"]), "api": max(0.0, ceiling["api_usd"] - d["api"]),
            "seconds": max(0.0, ceiling["seconds"] - used)}


def _close_unknown_discovery(cfg, folder):
    """Freeze shared discovery without admitting continuation whose remaining allowance is unknown."""
    root = Path(cfg["root"])
    discovery = read(root / "discovery/stage.json")
    if all(discovery["spent"].get(name) is not None for name in ("sub", "api")):
        return False
    packet = root / "packet"
    three_arm.verify_packet(packet, discovery["packet_sha256"])
    stop = "UnknownUsage: discovery cost requires reconciliation; no continuation admitted"
    output = {"items": [three_arm.incomplete(f, stop, True) for f in three_arm.sources(packet)],
              "stop": stop, "notes": "Preserved shared discovery; continuation not admitted"}
    three_arm.freeze_output(folder / "production", output, packet=packet)
    three_arm.save(folder / "stage.json", {"status": "closed-shared-accounting-unknown", "stopped_by": None,
        "spent": {"sub": 0.0, "api": 0.0},
        "accounting_known": True, "shared_discovery_accounting_known": False, "caps": {"sub": None, "api": None},
        "elapsed_seconds": 0.0, "cap_bound": False, "stop": stop, "continuation_admitted": False})
    return True


def _stage_done(folder):
    """A frozen output cannot silently re-enter production after a partial/manual resume."""
    folder = Path(folder)
    if (folder / "production/freeze-pending.json").exists():
        three_arm.recover_freeze(folder / "production")
    if (folder / "stage.json").exists():
        return True
    if any((folder / "production" / name).exists()
           for name in ("submission.json", "frozen-output-hashes.json")):
        raise RuntimeError(f"frozen output without stage checkpoint: {folder}; preserve the whole arm and "
                           "reconcile closeout before resuming; do not remove only stage.json")
    return False


def _paused_before(timing, finished):
    """Paused time that elapsed before finished: a pause still running when the stage ended counts only up to then.
    Each pause moved the deadline by extended_seconds, the end of [at, until] no earlier pause covered."""
    total = 0.0
    for pause in timing.get("pauses", []):
        extended, until = pause.get("extended_seconds") or 0, pause.get("until")
        total += extended if until is None else max(0.0, min(until, finished) - (until - extended))
    return total


def _recorded_stop(folder):
    """stopped_by saved when the stage (or its completion) caught the error, for a closeout that runs later."""
    for path in (folder / "stopped-by.json", folder / "production" / "stopped-by.json"):
        if path.exists():
            return read(path).get("stopped_by")
    return None


def _finish(folder, policy, ledger, cap_sub, cap_api, stop="", finished_at=None, stopped_by=None, reserve=None, **extra):
    """cap_bound: the stage reached a ceiling (or was stopped for one), so its output may be cut short. stopped_by:
    the class name of the infrastructure error that cut the stage short (three_arm.stopped_by), else None.
    account_errors: how many of the stage's own API calls (agents' included) the provider refused at account level
    (meter rows with failure "account": key, permission, credit, spend limit); the agent is never interrupted.
    reserve (loop arms, loop_split): spend stays reported against the whole cap_api; api_reserve names the reserve,
    the loop's own cap and what the loop phase spent, and the loop reaching its cap ("api-loop", by spend or by a
    meter refusal of the loop phase) is a ceiling hit like the others."""
    folder = Path(folder)
    checkpoint = folder / "closeout.json"
    if finished_at is None and (folder / 'production/freeze-pending.json').exists():
        three_arm.recover_freeze(folder / 'production')
        finished_at = read(folder / 'production/freeze-pending.json')['frozen_at']
    if not checkpoint.exists():
        three_arm.save(checkpoint, {"finished_at": time.time() if finished_at is None else finished_at, "stop": stop,
                                    "stopped_by": stopped_by or _recorded_stop(folder)})
    closing = read(checkpoint)
    used, errors = {}, []
    for name, read_cost in (("sub", lambda: production.spent_usd(read(policy))),
                            ("api", lambda: meter.spent(ledger))):
        try:
            used[name] = read_cost()
        except (production.ProductionStop, ValueError) as error:
            used[name] = None
            errors.append(str(error))
    timing, finished = read(policy), closing["finished_at"]
    stop = closing["stop"]
    logged = meter.rows(ledger)
    refusal_rows = [row for row in logged if row.get("refused")]
    refusals = len(refusal_rows)
    if refusals:
        stop = "; ".join(filter(None, (stop, f"BudgetDeferred: stage meter refused {refusals} request(s) (budget/deadline)")))
    hit = [name for name, cap in (("sub", cap_sub), ("api", cap_api)) if used[name] is not None and used[name] >= cap]
    hit += ["deadline"] * (finished >= timing["deadline"])
    hit += ["api-refusal"] * any(row.get("refusal_kind") in ("budget", "deadline") and not row.get("phase")
                                 for row in refusal_rows)
    if reserve is not None:
        loop_cap = max(0.0, cap_api - reserve)
        loop_spent = sum(row.get("cost_usd") or 0 for row in logged if row.get("phase") == "loop") if not errors else None
        extra["api_reserve"] = {"reserve_usd": reserve, "loop_cap_usd": loop_cap, "loop_spent_usd": loop_spent}
        hit += ["api-loop"] * (any(row.get("phase") == "loop" for row in refusal_rows)
                               or loop_spent is not None and loop_spent >= loop_cap)
    status = "closed-accounting-unknown" if errors else "closed"
    paused = _paused_before(timing, finished)
    stage = {"status": status, "stopped_by": closing.get("stopped_by", stopped_by or _recorded_stop(folder)),
             "spent": used, "caps": {"sub": cap_sub, "api": cap_api},
             "accounting_known": not errors, "accounting_errors": errors,
             "finished_at": finished, "elapsed_seconds": max(0.0, finished - timing["started_at"]),
             "paused_seconds": paused, "active_seconds": max(0.0, finished - timing["started_at"] - paused),
             "cap_bound": bool(hit), "ceilings_hit": sorted(hit),
             "refusals": dict(Counter("-".join(filter(None, (row.get("refusal_kind") or "unspecified", row.get("phase"))))
                                      for row in refusal_rows)),
             "account_errors": sum(row.get("failure") == "account" and row.get("status") != 404 for row in logged), "stop": stop, **extra}
    # A closed arm cannot admit more production; unknown cost does not discard its frozen evidence.
    three_arm.save(folder / "stage.json", stage)
    if errors:
        three_arm.save(folder / "stage-status.json", stage)
    else:
        (folder / "stage-status.json").unlink(missing_ok=True)


def _rounds(inv, ceiling):
    """A loop arm's rounds for its stage checkpoint: rounds run, the configured ceiling, and whether they ran out."""
    try:
        state = read(Path(inv) / "state.json")
    except (OSError, ValueError):
        return {"run": None, "ceiling": ceiling, "exhausted": None}
    run = state.get("round")
    return {"run": run, "ceiling": ceiling,
            "exhausted": None if run is None else run >= ceiling and not state.get("done")}


def finalize_only(cfg, arm):
    """Close a verified frozen checkpoint without executing agents, containers, or API requests."""
    if arm not in ('A', 'B', 'C', 'discovery'):
        raise ValueError('finalize-only requires discovery, A, B, or C')
    root = Path(cfg['root'])
    folder, out = root / arm, root / arm / 'production'
    if (folder / 'stage.json').exists() and read(folder / 'stage.json').get('accounting_known', True):
        return
    if arm == 'discovery':
        packet = root / 'packet'
        manifest = read(packet / 'byte-hashes.json')
        digest = __import__('hashlib').sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
        three_arm.verify_packet(packet, digest)
        for name in ('result.json', 'run.json', 'patch.diff', 'failed.json'):
            frozen, source = packet / ('original-' + name), folder / 'session' / name
            if frozen.exists() and (not source.exists() or frozen.read_bytes() != source.read_bytes()):
                raise ValueError('discovery packet source changed; preserve and reconcile')
        timing = read(packet / 'limitations.json')
        if 'frozen_at' not in timing:
            raise ValueError('discovery packet has no freeze timestamp; reconcile legacy closeout')
        ceiling = _ceiling(cfg)
        return _finish(folder, folder / 'policy.json', folder / 'meter.jsonl', ceiling['sub_usd'], ceiling['api_usd'],
                       packet_sha256=digest, session_id=read(folder / 'session-id.json')['session_id'],
                       finished_at=timing['frozen_at'], closeout='finalize-only; no new discovery')
    if (out / 'freeze-pending.json').exists():
        three_arm.recover_freeze(out)
    if not (out / 'submission.json').exists() or not (out / 'submission' / 'source-checkpoint.json').exists():
        raise RuntimeError('no input-bound frozen checkpoint; reconcile legacy evidence explicitly')
    packet = root / 'packet' if arm in ('A', 'B') else None
    inv = folder / 'inv' if arm in ('B', 'C') else None
    result = three_arm.completion(out, cfg['repo'], packet, inv, None)
    cap = _ceiling(cfg) if arm == 'C' else caps(cfg)
    api = cap['api_usd'] if arm == 'C' else cap['api']
    _finish(folder, folder / 'policy.json', (inv / 'api-ledger.jsonl') if inv else folder / 'meter.jsonl',
            cap['sub_usd'] if arm == 'C' else cap['sub'], api,
            result.get('stop', ''), closeout='finalize-only; no new production',
            **({'rounds': _rounds(inv, _ceiling(cfg)['rounds']), 'reserve': loop_split(cfg, api)[1]} if inv else {}))


def production_agent(cfg):
    agent = dict(cfg.get("agent", AGENT))
    if agent.get("cli") == "opencode":
        agent.setdefault("model", opencode.MODEL)
        agent["opencode_state"] = str(Path(cfg["root"]).resolve() / "opencode-state")
    return agent


def _loop_conf(inv, policy, contract, agent=AGENT, **extra):
    state = loop.load_state(inv)  # recover initialization before checking setup
    conf = read(inv / "investigation.json")
    expected = dict(agent={**agent, "production": str(policy)}, production_contract=contract, hard_budget=True, **extra)
    if any(k in conf and conf[k] != value for k, value in expected.items()):
        raise ValueError("loop production setup changed; preserve and reconcile before resuming")
    missing = set(expected) - set(conf)
    if missing:
        if any(key not in ('initialize', 'paired-packet') for key in state['ingested']):
            raise ValueError("production ran before setup was complete; preserve and reconcile")
        conf.update(expected)
        three_arm.save(inv / "investigation.json", conf)


def _left(proxy):
    """The paid-API allowance a stage meter has left now: its cap minus everything its ledger charged."""
    return max(0.0, proxy.cap_usd - proxy.spent_usd)


def stage_c(cfg, key):
    root, safe = Path(cfg["root"]), _ceiling(cfg)
    agent = production_agent(cfg)
    folder, inv = root / "C", root / "C" / "inv"
    if _stage_done(folder):
        return
    policy = new_policy(folder / "policy.json", safe["sub_usd"], safe["seconds"])
    loop_usd, reserve = loop_split(cfg, safe["api_usd"])
    contract = CONTRACT + loop_allowance(safe["sub_usd"], safe["api_usd"], loop_usd)
    if not (inv / "investigation.json").exists():
        loop.init(inv, cfg["harness"], cfg["repo"], cfg["language"], cfg["goal"],
                  [(Path(d), h) for d, h in cfg.get("seeds", [])], explore={**loop.EXPLORE_DEFAULTS, "attention": True})
    _loop_conf(inv, policy, contract, agent=agent)
    ledger = inv / "api-ledger.jsonl"
    stop, by = "", None
    (folder / "stopped-by.json").unlink(missing_ok=True)  # nothing is frozen yet (_stage_done): a new attempt
    with meter.Meter(key, safe["api_usd"], ledger, upstream=cfg.get("api_upstream"), hard_cap=True, deadline=lambda: read(policy)["deadline"],
                     evidence_dir=inv / "api-ledger-evidence") as proxy:
        proxy.limit_phase("loop", loop_usd)  # every restart: the loop never spends the completion's reserve
        try:
            loop.run(inv, safe["rounds"], key=proxy.token,
                     post=production.guarded_post(proxy.measured_post(), policy), budget=loop_usd)
        except (production.ProductionStop, agents.AgentProcessError, agents.SchemaRecoveryError, subprocess.TimeoutExpired) as error:
            stop, by = f"{type(error).__name__}: {error}", three_arm.stopped_by(error, policy)
            three_arm.record_stop(folder, error, policy)
        proxy.limit_phase(None)
        three_arm.completion(folder / "production", cfg["repo"], None, inv, proxy, policy, agent=agent,
                             language=cfg["language"], schema=COMPLETION, contract=submitting(cfg),
                             allowance=completion_allowance(safe["sub_usd"], safe["api_usd"], reserve, _left(proxy)))
    _finish(folder, policy, ledger, safe["sub_usd"], safe["api_usd"], stop, stopped_by=by,
            rounds=_rounds(inv, safe["rounds"]), reserve=reserve)


def discovery_tag(cfg):
    """The container tag of the discovery session (A resumes it): unique per study root, so two studies of one harness
    never remove each other's container (containers.start removes the tag first)."""
    return f"study-{cfg['harness']}-disc-{three_arm.root_suffix(cfg['root'])}"


class DiscoveryInterrupted(RuntimeError):
    """The discovery's agent turn started and never finished: it is never resumed (interrupted_discovery)."""


def interrupted_discovery(root):
    """Why discovery must not start again, or None: its agent turn started (process.json, events.jsonl or attempts/
    in discovery/session) and left neither result.json nor failed.json, and the stage never closed or froze. A restart
    resets the checkout (deps.clone), so the conversation would go on without the agent's edits; the pre-registered
    rule is that an interrupted discovery is never resumed. A usage-limit wait inside the same process is unaffected."""
    root = Path(root)
    folder = root / "discovery"
    session = folder / "session"
    if (folder / "stage.json").exists() or (root / "packet").exists() \
            or any((session / name).exists() for name in ("result.json", "failed.json")):
        return None
    traces = [name for name in ("process.json", "events.jsonl", "attempts") if (session / name).exists()]
    if not traces:
        return None
    return (f"discovery was interrupted after its agent turn started ({', '.join(traces)} in {session}; no result.json "
            f"or failed.json) and an interrupted discovery is never resumed: preserve it by moving {folder} aside under "
            f"a name you choose (e.g. {folder.name}-interrupted-1), then run discovery again (C stays as it is)")


def stage_discovery(cfg, key):
    root = Path(cfg["root"])
    folder = root / "discovery"
    if _stage_done(folder):
        return
    read(root / "C" / "stage.json")  # protocol order: C first
    if (root / "packet").exists():
        return finalize_only(cfg, "discovery")
    if why := interrupted_discovery(root):
        raise DiscoveryInterrupted(why)
    ceiling = _ceiling(cfg)
    c = {"sub": ceiling["sub_usd"], "api": ceiling["api_usd"]}  # the discovery is part of A's and B's arm
    policy = new_policy(folder / "policy.json", c["sub"], ceiling["seconds"])
    ids = folder / "session-id.json"
    if not ids.exists():
        three_arm.save(ids, {"session_id": str(uuid.uuid4()), "tag": discovery_tag(cfg)})
    sid, tag = read(ids)["session_id"], read(ids)["tag"]
    agent = {**production_agent(cfg), "production": str(policy)}
    conf = {"goal": cfg["goal"], "language": cfg["language"], "agent": agent}
    ledger = folder / "meter.jsonl"
    with meter.Meter(key, c["api"], ledger, upstream=cfg.get("api_upstream"), hard_cap=True, deadline=lambda: read(policy)["deadline"]) as proxy:
        vanilla.run_session(conf, vanilla.entry_for(cfg["repo"]), folder / "session", folder / "workspace", tag,
                            assets="none", instruction=DISCOVERY + package_check.instructions(cfg["repo"], cfg["language"])
                            + allowance(c["sub"], c["api"]), model=agent,
                            label="discovery", meter=proxy, clone_from=cfg["repo"], session_id=sid,
                            on_repo=repro.prepare, schema=DISCOVERY_SCHEMA, timeout=production.remaining(policy))
    if not (folder / "session" / "result.json").exists():
        raise RuntimeError(f"discovery produced no findings; A and B cannot start: {folder / 'session'}")
    references = folder / "references"
    references.mkdir(exist_ok=True)
    three_arm.save(references / "rulebook.json", vanilla.rulebook_for(loop.RULEBOOK, exclude=cfg["harness"]))
    digest = three_arm.freeze_packet(folder / "session", root / "packet", references)
    _finish(folder, policy, ledger, c["sub"], c["api"], packet_sha256=digest, session_id=sid)


def _submission(folder, output, packet):
    """Bind package paths inside the snapshot and keep every discovery finding, done or not."""
    output = {**output, "items": three_arm.normalize_packages(output["items"],
              folder / "submission" / "work", prefix="work/")}
    present = {i["source_id"] for i in output["items"]}
    output["items"] += [three_arm.incomplete(f, output.get("stop") or "Not completed in the submitted result", True)
                        for f in three_arm.sources(packet) if f["source_id"] not in present]
    output["input_count"] = len(three_arm.sources(packet))
    return three_arm.freeze_output(folder, output, packet=packet)


def stage_a(cfg, key, binaries=None):
    """The discovery session itself continues: same Claude session id, same workspace, checkout and container name.
    It ends when the agent ends its turn; nobody asks it to keep going."""
    root = Path(cfg["root"])
    cli, options = agents.agent_options(production_agent(cfg))
    folder, out = root / "A", root / "A" / "production"
    if _stage_done(folder):
        return
    if _close_unknown_discovery(cfg, folder):
        return
    cap = caps(cfg)
    disc = read(root / "discovery" / "stage.json")
    three_arm.verify_packet(root / "packet", disc["packet_sha256"])
    run = read(root / "discovery" / "session" / "run.json")
    workspace, repo = Path(run["workspace"]), Path(run["repo"])
    tag = read(root / "discovery" / "session-id.json")["tag"]
    policy = new_policy(folder / "policy.json", cap["sub"], cap["seconds"])
    ledger = folder / "meter.jsonl"
    result, stop = {"done": False, "items": [], "notes": ""}, ""
    cached = out / "turn01/result.json"
    if cached.exists():
        result = read(cached)
        agents.check_shape(result, COMPLETION)
        (out / "submission").mkdir(parents=True, exist_ok=True)
        repro.snapshot_and_revert(repo, out / "submission")
        three_arm.verify_packet(root / "packet", disc["packet_sha256"])
        _submission(out, {"items": result["items"], "notes": result["notes"], "stop": ""}, root / "packet")
        _finish(folder, policy, ledger, cap["sub"], cap["api"], "")
        return
    keyfile, by, interrupted = workspace / "anthropic.key", None, False
    (folder / "stopped-by.json").unlink(missing_ok=True)  # a new attempt
    with meter.Meter(key, cap["api"], ledger, upstream=cfg.get("api_upstream"), hard_cap=True, deadline=lambda: read(policy)["deadline"]) as proxy:
        try:
            if cap["sub"] <= 0 or cap["api"] <= 0:
                raise production.ProductionStop("the discovery used the whole arm ceiling; preserving discovery output")
            if production.remaining(policy) <= 0:
                raise production.ProductionStop("active production deadline reached; preserving discovery output")
            keyfile.write_text(proxy.token + "\n")
            containers.start(tag, repo, cfg["language"])
            prompt = ("Continue this same session: complete your findings into PR-ready submissions under the contract "
                      "below, then report every mechanism as an item. " + ONLY_TURN + " " + production.deadline_note(policy)
                      + "\n" + submitting(cfg) + allowance(cap["sub"], cap["api"])
                      + f"\nThe metering proxy has moved: {proxy.host_url} on the host and {proxy.container_url} in "
                        f"the container; the key is in {keyfile}. Set package relative to /work/.hopt-repro "
                        "(e.g. submissions/finding-1) and include each finding's source_id (finding-N, in the order "
                        "you reported them).")
            result = agents.ask(cli, prompt, COMPLETION, out / "turn01", workspace, production.remaining(policy),
                                binaries=binaries, tools="Read,Grep,Glob,Edit,Write,Bash", **options,
                                production=str(policy), resume=disc["session_id"])
        except (three_arm.StageStopped, production.OperatorStop):
            interrupted = True  # A resumes this same session and checkout later: no snapshot, no closeout
            raise
        except (production.ProductionStop, agents.AgentProcessError, subprocess.TimeoutExpired, ValueError) as error:
            stop, by = f"{type(error).__name__}: {error}", three_arm.stopped_by(error, policy)
            three_arm.record_stop(folder, error, policy)
        finally:
            keyfile.unlink(missing_ok=True)
            containers.stop(tag)
            if not interrupted:
                (out / "submission").mkdir(parents=True, exist_ok=True)
                repro.snapshot_and_revert(repo, out / "submission")
    three_arm.verify_packet(root / "packet", disc["packet_sha256"])
    _submission(out, {"items": result["items"], "notes": result["notes"], "stop": stop}, root / "packet")
    _finish(folder, policy, ledger, cap["sub"], cap["api"], stop, stopped_by=by)


def stage_b(cfg, key):
    root = Path(cfg["root"])
    agent = production_agent(cfg)
    folder, inv, packet = root / "B", root / "B" / "inv", root / "packet"
    if _stage_done(folder):
        return
    digest = read(root / "discovery" / "stage.json")["packet_sha256"]
    three_arm.verify_packet(packet, digest)
    if _close_unknown_discovery(cfg, folder):
        return
    cap = caps(cfg)
    policy = new_policy(folder / "policy.json", cap["sub"], cap["seconds"])
    loop_usd, reserve = loop_split(cfg, cap["api"])
    contract = CONTRACT + loop_allowance(cap["sub"], cap["api"], loop_usd)
    if not (inv / "investigation.json").exists():
        loop.init(inv, cfg["harness"], cfg["repo"], cfg["language"], cfg["goal"],
                  rulebook=packet / "references" / "rulebook.json", explore=loop.EXPLORE_DEFAULTS)
    _loop_conf(inv, policy, contract, agent=agent, continuation_packet=str(packet))
    three_arm.ingest_packet(inv, packet)
    ledger = inv / "api-ledger.jsonl"
    stop, by = "", None
    (folder / "stopped-by.json").unlink(missing_ok=True)  # nothing is frozen yet (_stage_done): a new attempt
    with meter.Meter(key, cap["api"], ledger, upstream=cfg.get("api_upstream"), hard_cap=True, deadline=lambda: read(policy)["deadline"],
                     evidence_dir=inv / "api-ledger-evidence") as proxy:
        proxy.limit_phase("loop", loop_usd)  # loop_usd is 0 when the discovery left no more than the reserve
        try:
            if cap["sub"] <= 0 or cap["api"] <= 0:
                raise production.ProductionStop("the discovery used the whole arm ceiling; preserving discovery output")
            if production.remaining(policy) <= 0:
                raise production.ProductionStop("active production deadline reached; preserving discovery output")
            loop.run(inv, _ceiling(cfg)["rounds"], key=proxy.token, post=production.guarded_post(proxy.measured_post(), policy),
                     budget=loop_usd)
        except (production.ProductionStop, agents.AgentProcessError, agents.SchemaRecoveryError, subprocess.TimeoutExpired) as error:
            stop, by = f"{type(error).__name__}: {error}", three_arm.stopped_by(error, policy)
            three_arm.record_stop(folder, error, policy)
        proxy.limit_phase(None)
        if cap["api"] <= 0:
            three_arm.freeze_output(folder / "production", {
                "items": [three_arm.incomplete(f, stop, True) for f in three_arm.sources(packet)],
                "stop": stop, "notes": "Discovery-only output: API allowance exhausted"}, inv, packet)
        else:
            three_arm.completion(folder / "production", cfg["repo"], packet, inv, proxy, policy, agent=agent,
                                 language=cfg["language"], schema=COMPLETION, contract=submitting(cfg),
                                 allowance=completion_allowance(cap["sub"], cap["api"], reserve, _left(proxy)))
    three_arm.verify_packet(packet, digest)
    _finish(folder, policy, ledger, cap["sub"], cap["api"], stop, stopped_by=by,
            rounds=_rounds(inv, _ceiling(cfg)["rounds"]), reserve=reserve)


ACCOUNTING = ("Production cost (agent subscription usage and API spend) is recorded centrally for every arm; it is not "
              "part of readiness.")
JUDGE = ("The package/ folder contains exact frozen evidence; host/replay contains the host-rebuilt input actually measured. "
         "Evidence bytes are not redacted, so package structure may reveal provenance: this assessment is partially blind. "
         "Assess this frozen anonymous submission against the PR-ready contract below. Read report.json, the package "
         "patch, work, tests and PR draft, and the pinned target source. Check the actual independent patch, original "
         "real-code reproduction, behavioral regression coverage, trustworthy cache/cost benefit in the declared scope "
         "(measured on two model generations; either may carry it), raw usage/model/regime/padding limits, "
         "applicability/tradeoffs and the PR draft. A passing exit code alone is not a meaningful test. Never edit "
         "anything. Refuted requires positive contradictory evidence; missing files, infrastructure or budget cannot "
         "refute. Ready requires every item supported. Cite anonymous files.\n")


def claim_accuracy(rows):
    """Per mechanism: the arm's own claimed saving against the assessment's measured one (protocol 4.7 and 11)."""
    out = []
    for row in rows:
        live = (row.get("checks") or {}).get("live") or {}
        measured = (live.get("measurement") or {}).get("saving_pct")
        claimed = row.get("claimed_saving_pct")
        out.append({"fid": row["fid"], "family": row["family"], "claimed_saving_pct": claimed,
                    "measured_saving_pct": measured,
                    "gap_points": None if claimed is None or measured is None else round(claimed - measured, 1)})
    return out


def host_prefixes(cfg):
    """The host paths of this study that anonymous reports scrub (v3_eval.scrubber): its root and run dir (and their
    realpaths), the target checkout, the HOpt checkout, the home folder and the work folder under it."""
    root, repo = Path(cfg["root"]), Path(cfg["repo"])
    paths = [root, root.parent, repo, study_version.CHECKOUT, Path.home(), vanilla.GENERIC_WORK, package_check.WORK_ROOT]
    return sorted({str(p) for path in paths for p in (path, path.resolve())})


def assessment_budgets(cfg, rows):
    """{arm: budget} (D13, D17): cap_usd = max(assessment_api_usd, assessment_api_usd_per_item x the arm's submitted
    items that have a package); bound_usd = RETRY_BOUND x cap_usd, the hard limit on all the arm's assessment spend
    with retries; retry spend is exempted from the cap in exempt_log (meter.exempted reads it)."""
    floor = cfg.get("assessment_api_usd", ASSESSMENT_API_USD)
    per_item = cfg.get("assessment_api_usd_per_item", ASSESSMENT_API_USD_PER_ITEM)
    out = {}
    for arm in ("A", "B", "C"):
        packages = 0
        for family, _, folder, item in rows:
            try:
                packages += family == arm and bool(item["package"]) and \
                    three_arm.contained(folder / "submission", item["package"]).is_dir()
            except ValueError:
                pass  # an escaping path is assessed as no package
        cap = round(max(floor, per_item * packages), 6)
        out[arm] = {"cap_usd": cap, "floor_usd": floor, "per_item_usd": per_item, "packages": packages,
                    "bound_usd": round(RETRY_BOUND * cap, 6),
                    "exempt_log": str(Path(cfg["root"]) / "assessment-private" / arm / "retry-exemptions.jsonl")}
    return out


def request_not_judged(cfg, rows, fid, reason, who=None):
    """D17c: the operator's logged decision to record item fid as not judged; the assessment then finalizes it
    (three_arm.operator_not_judged). Refused unless the assessment stopped on the item (InfrastructureDown) in at least
    assessment_not_judged_after runs by its own count (three_arm.stop_runs), and for an item with final checks or an
    interrupted replay. Says nothing of the item's arm. Appends who/when/why/runs to assessment-private/not-judged.jsonl
    (once per item)."""
    root = Path(cfg["root"])
    after = cfg.get("assessment_not_judged_after", NOT_JUDGED_AFTER)
    match = re.fullmatch(r"F(\d{3,})", fid or "")
    if not match or not 1 <= int(match[1]) <= len(rows):
        raise ValueError(f"--not-judged {fid}: no such assessment item (F001 to F{len(rows):03d})")
    if not (reason or "").strip():
        raise ValueError("--not-judged needs --reason")
    out, log = root / "assessment-private" / "checks" / fid, root / "assessment-private" / "not-judged.jsonl"
    if any(row.get("fid") == fid for row in meter.rows(log)):
        return  # already recorded; the assessment finalizes it
    stops = three_arm.stop_runs(out)
    if len(stops) < after:
        raise ValueError(f"--not-judged {fid} refused: the assessment stopped on it in {len(stops)} run(s); "
                         f"{after} are required (assessment_not_judged_after)")
    if not three_arm.unfinished(out):
        raise ValueError(f"--not-judged {fid} refused: it already has final checks")
    if (out / "replay-started.json").exists():
        raise ValueError(f"--not-judged {fid} refused: an interrupted replay must be recovered first (run assess)")
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a") as stream:
        stream.write(json.dumps({"time": time.time(), "fid": fid, "who": who or getpass.getuser(),
                                 "reason": reason.strip(), "runs": len(stops), "after": after,
                                 "stops": [row.get("time") for row in stops]}) + "\n")


def assess(cfg, key, binaries=None, sleep=time.sleep, not_judged=None):
    """Blind output-only assessment of the three frozen submissions. Nothing flows back to production. A host that
    cannot work (three_arm.infrastructure_down) or an account that refuses every request (production.OperatorStop)
    aborts the assessment instead of becoming one item's infrastructure check; re-run it once fixed. Each run that
    stops on an item that way is counted for that item; not_judged = (fid, reason) records it as not judged first
    (request_not_judged). Each arm's budget is assessment_budgets, saved as assessment-private/ARM/budget.json."""
    root = Path(cfg["root"])
    prefixes = host_prefixes(cfg)
    assessor_agent = dict(cfg.get("assessor", AGENT))
    assessor_cli, assessor_options = agents.agent_options(assessor_agent)
    rows, bindings = [], {}
    for family in ("A", "B", "C"):
        folder = root / family / "production"
        if not (root / family / "stage.json").exists():
            raise ValueError(f"freeze {family} before assessment")
        bindings[family] = three_arm.frozen_submission(folder)
        rows += [(family, i, folder, item) for i, item in enumerate(read(folder / "submission.json")["items"], 1)]
    random.Random(0).shuffle(rows)
    if not_judged:
        request_not_judged(cfg, rows, *not_judged)
    given_up = {row["fid"]: row for row in meter.rows(root / "assessment-private" / "not-judged.jsonl")}
    budgets = assessment_budgets(cfg, rows)
    for f, budget in budgets.items():
        three_arm.save(root / "assessment-private" / f / "budget.json", budget)
    private, table, cache = {}, [], {}
    meters = {f: meter.Meter(key, budgets[f]["cap_usd"], root / "assessment-private" / f / "api-ledger.jsonl",
                             upstream=cfg.get("api_upstream"), hard_cap=True, exempt_log=budgets[f]["exempt_log"],
                             bound_usd=budgets[f]["bound_usd"])
              for f in ("A", "B", "C")}
    for m in meters.values():
        m.__enter__()
    try:
        for n, (family, index, folder, item) in enumerate(rows, 1):
            fid = f"F{n:03d}"
            public = root / "anonymous-outputs" / fid
            public.mkdir(parents=True, exist_ok=True)
            try:
                package = three_arm.contained(folder / "submission", item["package"]) if item["package"] else None
            except ValueError:
                package = None
            out = root / "assessment-private" / "checks" / fid
            checks = {"required_files": {}}
            if package and package.is_dir() and fid in given_up and three_arm.unfinished(out):
                checks = three_arm.operator_not_judged(out, given_up[fid], three_arm.assessment_identity(
                    package, cfg["repo"], cfg["language"], meters[family].token), cfg["repo"])
            elif package and package.is_dir():
                try:
                    checks = three_arm.assess_package(package, cfg["repo"], out,
                                                      meters[family].measured_post(), meters[family].token,
                                                      cfg["language"], cache=cache.setdefault(family, {}),
                                                      retry_deferred=not (public / evidence_package.MANIFEST).exists(),
                                                      sleep=sleep)
                except (three_arm.AssessmentStateError, three_arm.InfrastructureDown, production.OperatorStop) as error:
                    if isinstance(error, three_arm.InfrastructureDown):
                        # A stop because the machine cannot work is not the item's (its --not-judged count).
                        three_arm.record_stop_run(out, error, host=error.host)
                    raise
                except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
                    if why := three_arm.infrastructure_down(error, root):
                        stop = three_arm.InfrastructureDown(f"assessment of {fid} aborted: {why}")
                        three_arm.record_stop_run(out, stop, host=True)
                        raise stop from error
                    # Saved as this item's final checks: a later run of assess must not assess it afresh (paying
                    # for a replay the published evidence would not hold) and reach a different outcome.
                    checks.update(infrastructure=f"{type(error).__name__}: {error}")
                    try:
                        checks["identity"] = three_arm.assessment_identity(package, cfg["repo"], cfg["language"],
                                                                           meters[family].token)
                    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
                        pass  # no identity can be bound: the item stays as it was before this checkpoint existed
                    else:
                        out.mkdir(parents=True, exist_ok=True)
                        three_arm.save(out / "checks.json", checks)
            digest = evidence_package.publish(package if package and package.is_dir() else None,
                                               Path(checks.get("reused_from") or out), public)
            if three_arm.frozen_submission(folder) != bindings[family]:
                raise three_arm.AssessmentStateError("frozen submission changed during assessment")
            checks = three_arm.production_budget_checks(item, checks, read(root / family / "stage.json"),
                                                        package if package and package.is_dir() else None)
            if (missing := three_arm.unjudged_generations(checks)) and not checks.get("infrastructure"):
                checks["infrastructure"] = "replay incomplete: " + "; ".join(missing)  # never refuted (not judged)
            report = {"index": index, "accounting": ACCOUNTING, "finding": {k: item[k] for k in ("title", "mechanism", "scope", "limitations")},
                      "package": "package" if (public / "package").is_dir() else None, "status": "prepared", "checks": checks,
                      "reasons": [], "measurement": checks.get("live", {}).get("measurement")}
            judgment = {"outcome": "incomplete", "why": "Missing prescribed frozen-output evidence", "evidence": []}
            if checks.get("live", {}).get("measurement"):
                assessor = root / "assessment-private" / "assessor" / fid
                identity = {"report": report, "agent": assessor_agent, "instructions": JUDGE + three_arm.RUBRIC,
                            "evidence_manifest_sha256": digest, "submission_binding": bindings[family]}
                saved = assessor / "input.json"
                if saved.exists():
                    if read(saved) != identity:
                        raise ValueError(f"assessment evidence changed for {fid}; cannot reuse its judgment")
                elif (assessor / "result.json").exists():
                    raise ValueError(f"saved judgment for {fid} has no evidence identity")
                else:
                    three_arm.save(saved, identity)
                three_arm.save(public / "report.json", {**v3_eval.anonymous_report(report, fid, prefixes), "package": report["package"]})
                judged_report = (public / "report.json").read_bytes()
                judgment = agents.ask(assessor_cli, JUDGE + three_arm.RUBRIC, three_arm.ASSESSMENT,
                                      assessor, public, 1200, binaries=binaries,
                                      add_dirs=[cfg["repo"]], **assessor_options)
                if (public / "report.json").read_bytes() != judged_report:
                    raise three_arm.AssessmentStateError("judge input report changed during assessment")
            errors = evidence_package.verify_published(public)
            if errors:
                raise evidence_package.EvidenceError(errors)
            if three_arm.frozen_submission(folder) != bindings[family]:
                raise three_arm.AssessmentStateError("frozen submission changed during judgment")
            outcome = three_arm.assessment_outcome(checks, judgment)
            report.update(outcome=outcome, judgment=judgment, reasons=[judgment["why"]],
                          status="verified" if outcome == "ready" else "rejected" if outcome == "refuted" else "prepared")
            three_arm.save(public / "report.json", {**v3_eval.anonymous_report(report, fid, prefixes), "package": report["package"]})
            private[fid] = {"family": family, "index": index, "source_id": item["source_id"],
                            "production": str(folder), "ready": outcome == "ready", "outcome": outcome,
                            "submission_binding": bindings[family], "provenance": item.get("provenance"),
                            "attribution": discovery_attribution(root, family, folder, item)}
            table.append({"fid": fid, "family": family, "claimed_saving_pct": item.get("claimed_saving_pct"),
                          "checks": checks})
    finally:
        for m in meters.values():
            m.__exit__(None, None, None)
    for family, binding in bindings.items():
        if three_arm.frozen_submission(root / family / "production") != binding:
            raise three_arm.AssessmentStateError("frozen submission changed before assessment closeout")
    three_arm.save(root / "assessment-private" / "identity.json", private)
    three_arm.save(root / "assessment-private" / "claim-accuracy.json", claim_accuracy(table))
    _packets(root, private)


# Re-exported: the definition lives where hopt.loop can import it without importing hopt.study.
from hopt.patch_identity import HUNK, MARKERS, TEST_DIRS, is_test_path, source_change, source_change_sha256  # noqa: E402,F401


def _patch_identity(package):
    """(patch_sha256, source_change_sha256) of a package; None for what it does not have (or an empty source change)."""
    patch = package / "patch.diff" if package and package.is_dir() else None
    if not patch or not patch.is_file():
        return None, None
    data = patch.read_bytes()
    return hashlib.sha256(data).hexdigest(), source_change_sha256(data.decode(errors="replace"))


def _evidence_hashes(package):
    """The package's files that a frozen packet keeps (evidence_package.EVIDENCE), so both sides compare alike."""
    return {path: value for path, value in three_arm.hashes(package).items()
            if Path(path).parts[0] in evidence_package.EVIDENCE}


def discovery_attribution(root, family, folder, item):
    """Attribute inherited evidence without claiming that a modified package is a new discovery. Kinds, strongest
    first: inherited_discovery_exact (the packet's evidence files, byte for byte), inherited_discovery_same_patch
    (the same patch.diff), inherited_discovery_same_source_change (the same non-test changed lines; is_test_path),
    discovery_continued (same source_id, different change), arm_produced. Every comparison is evidence, whatever
    the source_id (loop-harvested items are loop:NN)."""
    if family == "C":
        return {"kind": "end_to_end", "discovery_ids": []}
    packet = Path(root) / "packet"
    if not (packet / "discovery.json").exists():
        return {"kind": "unavailable", "discovery_ids": []}
    discovery = read(Path(root) / "discovery/stage.json")
    three_arm.verify_packet(packet, discovery["packet_sha256"])
    sources = three_arm.sources(packet)
    try:
        package = three_arm.contained(Path(folder) / "submission", item["package"]) if item.get("package") else None
    except ValueError:
        package = None
    patch_sha, change_sha = _patch_identity(package)
    exact, same_patch, same_change = [], [], []
    own = _evidence_hashes(package) if package and package.is_dir() else None
    for source in sources:
        if not source.get("package"):
            continue
        theirs = three_arm.contained(packet, source["package"])
        their_patch, their_change = _patch_identity(theirs)
        if own is not None and _evidence_hashes(theirs) == own:
            exact.append(source["source_id"])
        if patch_sha and their_patch == patch_sha:
            same_patch.append(source["source_id"])
        if change_sha and their_change == change_sha:
            same_change.append(source["source_id"])
    evidence = {"patch_sha256": patch_sha, "source_change_sha256": change_sha,
                "same_patch_as_discovery": same_patch, "same_source_change_as_discovery": same_change}
    if exact:
        return {"kind": "inherited_discovery_exact", "discovery_ids": exact, **evidence}
    continued = [source["source_id"] for source in sources if source["source_id"] == item["source_id"]]
    kind, ids = next(((k, ids) for k, ids in (("inherited_discovery_same_patch", same_patch),
                                              ("inherited_discovery_same_source_change", same_change),
                                              ("discovery_continued", continued)) if ids), ("arm_produced", []))
    return {"kind": kind, "discovery_ids": ids, **evidence,
            "incremental_readiness": "unknown_without_independent_discovery_assessment"}


def _packets(root, private):
    """Anonymous grouping listing and the audit sample: every ready item plus up to 10 fixed-seed others."""
    grouping, audit = root / "anonymous-grouping", root / "anonymous-audit"
    listing = []
    for fid in private:
        report = read(root / "anonymous-outputs" / fid / "report.json")
        listing.append({"id": fid, "title": report["finding"]["title"], "mechanism": report["finding"]["mechanism"]})
        evidence_package.copy_published(root / "anonymous-outputs" / fid, grouping / fid)
    three_arm.save(grouping / "listing.json", listing)
    evidence_package.seal_packet(grouping, "listing.json")
    ready = [f for f, r in private.items() if r["ready"]]
    other = [f for f, r in private.items() if not r["ready"]]
    chosen = ready + random.Random(0).sample(other, min(10, len(other)))
    random.Random(0).shuffle(chosen)
    items, key = [], {}
    for i, fid in enumerate(chosen, 1):
        aid = f"A{i:03d}"
        report = read(root / "anonymous-outputs" / fid / "report.json")
        evidence_package.copy_published(root / "anonymous-outputs" / fid, audit / aid)
        items.append({"id": aid, "title": report["finding"]["title"], "mechanism": report["finding"]["mechanism"],
                      "status": report["status"], "package": f"{aid}/package" if report["package"] else None})
        key[aid] = {"fid": fid, "ready": private[fid]["ready"]}
    three_arm.save(audit / "items.json", items)
    evidence_package.seal_packet(audit, "items.json")
    three_arm.save(root / "assessment-private" / "audit-key.json", key)


def audit(cfg):
    root = Path(cfg["root"])
    v3_eval.group_packet(root / "anonymous-grouping", root / "assessment-private" / "grouping-agent")
    v3_eval.judge_packet(root / "anonymous-audit", root / "assessment-private" / "auditor", three_arm.RUBRIC)
    key = read(root / "assessment-private" / "audit-key.json")
    verdicts = read(root / "anonymous-audit" / "independent-verdicts.json")
    three_arm.save(root / "human-adjudication-packet.json", {
        "mechanism_map": str(root / "anonymous-grouping" / "proposed-map.json"),
        "audit_verdicts": str(root / "anonymous-audit" / "independent-verdicts.json"),
        "required_audit_ids": v3_eval.human_audit_ids(key, verdicts),
        "questions": ["Approve or correct the anonymous mechanism map.",
                      "Judge each required audit item correct or wrong; when wrong, give the corrected outcome."],
        "approved_by_user": False})


STAGES = {"C": stage_c, "discovery": stage_discovery, "A": stage_a, "B": stage_b, "assess": assess}


def freeze_version(cfg, root, stage, accept_change=False, strict=True, snap=None):
    """Freeze the study version at the first stage, verify it at every later one (hopt.study_version). Pre-freeze
    problems block the first freeze unless accepted; a finalize-only closeout, which starts no work, records them and
    the next stage re-checks them. Every stage but audit (and a finalize-only closeout) needs the docker daemon."""
    return study_version.ensure(cfg, root, stage, accept_change, snap=snap, strict=strict,
                                docker=strict and stage.split()[0] != "audit")


SIGNALLED = ("C", "discovery", "A", "B")  # stages a signal stops unclosed, to resume later
GRACE = 30  # seconds a signalled stage gets to unwind (its finally blocks) before it is stopped at once


def stage_tags(cfg, arm):
    """Substrings of the names of every container the stage starts: its loop's tag (Researchers, Executors,
    replications), its completion's, or the discovery session's (which A resumes)."""
    root = Path(cfg["root"])
    if arm in ("discovery", "A"):
        ids = root / "discovery" / "session-id.json"
        return [read(ids)["tag"] if ids.exists() else discovery_tag(cfg)]
    return [loop._tag(root / arm / "inv", {"harness": cfg["harness"]}),
            f"pr-{arm}-production-{three_arm.root_suffix(root / arm / 'production')}"]


def _stage_keys(cfg, arm):
    """The session-token files a stage writes for its agents (dead once the meter is gone, removed all the same)."""
    root = Path(cfg["root"])
    run = root / "discovery" / "session" / "run.json"
    if arm == "discovery":
        return [root / "discovery" / "workspace" / "anthropic.key"]
    if arm == "A":
        return [Path(read(run)["workspace"]) / "anthropic.key"] if run.exists() else []
    return [root / arm / "production" / "workspace" / "session-token.key",
            *vanilla.GENERIC_WORK.glob(f"explore-{stage_tags(cfg, arm)[0]}-s*/anthropic.key")]


def _live_agents():
    """Children of this process that lead their own process group: the agents (agents.run_agent starts each in its
    own session)."""
    try:
        listing = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,pgid="], capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    rows = [line.split()[:3] for line in listing.splitlines()]
    return [int(pid) for pid, ppid, pgid in (row for row in rows if len(row) == 3 and all(map(str.isdigit, row)))
            if int(ppid) == os.getpid() and pgid == pid]


def _remove_containers(tags):
    """docker rm -f every container whose name contains one of the tags (each ends in a hash of its study folder)."""
    try:
        names = subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}"], capture_output=True, text=True,
                               timeout=60).stdout.split()
        mine = [name for name in names if any(tag in name for tag in tags)]
        if mine:
            subprocess.run(["docker", "rm", "-f", *mine], capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        pass


def _clock(folder, change):
    """Stop or resume an unclosed stage's deadline clock (production.mark_stopped / mark_resumed; both idempotent)."""
    policy = Path(folder) / "policy.json"
    if policy.exists() and not (Path(folder) / "stage.json").exists():
        change(policy)


def _stop_stage(cfg, arm, exit_code=None):
    """Leave nothing of a stopped stage running, as hopt.web stop does: remove its containers and key files, stop its
    clock, and terminate its agents. With exit_code, exit at once after killing the agents, before any worker thread
    can record its killed agent as a failure."""
    agents_alive = _live_agents()
    _remove_containers(stage_tags(cfg, arm))
    for path in _stage_keys(cfg, arm):
        Path(path).unlink(missing_ok=True)
    _clock(Path(cfg["root"]) / arm, production.mark_stopped)
    agents_alive = sorted({*agents_alive, *_live_agents()})
    if exit_code is not None:
        sys.setswitchinterval(1000)  # keep the GIL from here to the exit
    for pid in agents_alive:
        try:
            os.killpg(pid, signal.SIGTERM)
        except OSError:
            pass
    if exit_code is not None:
        os._exit(exit_code)


@contextmanager
def _stoppable(cfg, arm, grace=None):
    """SIGTERM or SIGINT raises three_arm.StageStopped in the main thread, so the stage's finally blocks run
    (containers stopped, key files removed) and nothing freezes or closes; then _stop_stage. OperatorStop ends the
    same way. A main thread waiting on worker threads cannot unwind: after GRACE seconds, or at a second signal, the
    stage is stopped at once (_stop_stage with an exit code). The next start of the stage resumes its clock."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    done, hurry, got = threading.Event(), threading.Event(), []

    def hard_stop():
        hurry.wait(GRACE if grace is None else grace)
        if not done.is_set():
            _stop_stage(cfg, arm, 128 + got[0])

    def handler(signum, frame):
        if got:
            hurry.set()
            return
        got.append(signum)
        threading.Thread(target=hard_stop, daemon=True).start()
        stopped = three_arm.StageStopped(f"stage {arm} stopped by {signal.Signals(signum).name}; it resumes on its "
                                         "next start")
        stopped.signum = signum
        raise stopped
    previous = {number: signal.signal(number, handler) for number in (signal.SIGTERM, signal.SIGINT)}
    try:
        yield
    except (three_arm.StageStopped, production.OperatorStop):
        _stop_stage(cfg, arm)
        raise
    finally:
        done.set()
        for number, value in previous.items():
            signal.signal(number, value)


def _run(cfg, args, parser):
    if args.finalize_only:
        return finalize_only(cfg, args.stage)
    # Every replay, the agents' own measure tool included, runs on both generations (protocol 7).
    os.environ["HOPT_REPLAY_MODELS"] = ",".join(REPLAY_MODELS)
    measure.REPLAY_MODELS = REPLAY_MODELS
    os.environ["HOPT_REPLAY_FALLBACK"] = REPLAY_FALLBACK
    measure.REPLAY_FALLBACK = REPLAY_FALLBACK
    if args.stage == "audit":
        return audit(cfg)
    if args.key_file is None:
        parser.error(f"{args.stage} needs --key-file")
    key = args.key_file.read_text().strip()
    if args.not_judged:
        return assess(cfg, key, not_judged=(args.not_judged, args.reason))
    if args.stage not in SIGNALLED:
        return STAGES[args.stage](cfg, key)
    folder = Path(cfg["root"]) / args.stage
    _clock(folder, production.mark_resumed)  # a stopped stage's downtime is not its time
    try:
        with _stoppable(cfg, args.stage):
            return STAGES[args.stage](cfg, key)
    except BaseException:
        _clock(folder, production.mark_stopped)  # no closeout: the time until someone restarts it is not the arm's
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python3 -m hopt.study")
    parser.add_argument("stage", choices=[*STAGES, "audit"])
    parser.add_argument("config", type=Path)
    parser.add_argument("--key-file", type=Path)
    parser.add_argument("--finalize-only", action="store_true", help="Close an input-bound frozen output without new work")
    parser.add_argument("--accept-version-change", action="store_true",
                        help="Run although the study version differs from version.json (or cannot be frozen cleanly); "
                             "re-baselines version.json to this run's version; for pilots only")
    parser.add_argument("--not-judged", metavar="FID", help="assess only: record item FID as not judged after the "
                        "assessment stopped on it in assessment_not_judged_after runs (logged; needs --reason)")
    parser.add_argument("--reason", help="why --not-judged gives the item up (logged)")
    args = parser.parse_args(argv)
    if args.not_judged and (args.stage != "assess" or not (args.reason or "").strip()):
        parser.error("--not-judged is for the assess stage and needs --reason")
    cfg = read(args.config)
    root = Path(cfg["root"])
    root.mkdir(parents=True, exist_ok=True)
    continuation = args.stage in ("A", "B")
    with ExitStack() as locks:
        lock = locks.enter_context((root / "study.lock").open("a"))
        fcntl.flock(lock, (fcntl.LOCK_SH if continuation else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        if continuation:
            # Both arms consume the frozen discovery packet. Each arm has one writer.
            arm = root / args.stage
            arm.mkdir(exist_ok=True)
            arm_lock = locks.enter_context((arm / "stage.lock").open("a"))
            fcntl.flock(arm_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        label, snap = args.stage + " --finalize-only" * args.finalize_only, study_version.snapshot(cfg)
        freeze_version(cfg, root, label, args.accept_version_change, strict=not args.finalize_only, snap=snap)
        # Decision D9: every agent this stage starts sees only its own arm. Checked before any work or spend.
        isolation = sandbox.policy(cfg, args.stage)
        if isolation and not args.finalize_only:
            sandbox.check(isolation, docker=args.stage != "audit")
        sandbox.activate(isolation)
        checkpoint = root / args.stage / "stage.json"
        existed = checkpoint.exists()
        try:
            return _run(cfg, args, parser)
        finally:
            # A stage runs for up to a day while agents run the live checkout's package_check: say if HOpt moved.
            drift = study_version.record_end(root, label, snap["hopt"])
            if drift and not existed and checkpoint.exists():
                three_arm.save(checkpoint, {**read(checkpoint), "version_drift_during_stage": drift})


if __name__ == "__main__":
    try:
        main()
    except three_arm.StageStopped as stopped:
        print(f"hopt.study: {stopped}", file=sys.stderr)
        sys.exit(128 + getattr(stopped, "signum", signal.SIGTERM))
