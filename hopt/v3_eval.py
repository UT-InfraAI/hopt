"""Score the v3 comparison of HOpt and repeated plain Claude Code sessions at equal cost.

arms.json (built by `arms`):
  {"arms": {"vanilla": {"kind": "vanilla", "sessions": {"s01": VERIFICATION_DIR, ...},
                        "session_dirs": {"s01": SESSION_DIR, ...}, "replication": [DIR, ...]},
            "hopt-a": {"kind": "hopt", "investigation": INV, "sessions": {...}, "followup": DIR,
                       "replication": [DIR, ...]}}}

Steps: `hopt.v1_eval listing` (blind mechanism map, user-approved), `audit` (blind audit packet), then `score`.

Usage:
  python3 -m hopt.v3_eval arms --vanilla OUT --hopt INV [INV ...] --out ARMS.json
  python3 -m hopt.v3_eval audit ARMS.json --out DIR
  python3 -m hopt.v3_eval score ARMS.json --private P --mechanisms M --audit A [--interventions I] [--known ID]"""

import argparse
from itertools import combinations, count
import json
from math import comb, floor
from pathlib import Path
import random
import re
import shutil

from hopt import agents, evidence_package, meter, v1_eval
from hopt.prompts import STRING, array, obj

PRIMARY_GAIN = 2  # each hopt run: at least this many more replicated mechanisms than vanilla at its cost
FALSE_CLAIM_OWN = 5.0  # a vanilla claim of at least this saving ...
FALSE_CLAIM_KINDS = ("saving",)  # ... that the live replay contradicted. A failed reproduction may be HOpt's failure.
UNCONFIRMED_KINDS = ("reproduction", "review", "rerun", "infrastructure", "unmeasurable", "replay-transient", "isolation", "workload", "patch", "budget-deferred")
AUDIT_REJECTED = 10  # rejected reports sampled into the audit
AUDIT_WRONG_LIMIT = 0.2  # the verifier is invalid when more than this share of audited replicated changes is wrong
SUBSETS = 5000  # exact union over subsets up to this many per size, a fixed-seed sample beyond
GROUP_SCHEMA = obj(groups=array(obj(id=STRING, mechanism=STRING, findings=array(STRING), rationale=STRING)))
AUDITOR_SCHEMA = obj(verdicts=array(obj(id=STRING,
    verdict={"type": "string", "enum": ["correct", "wrong", "unsure"]}, why=STRING, evidence=array(STRING))))


def _json(path, default=None):
    path = Path(path)
    return json.loads(path.read_text()) if path.exists() else default


def session_cost(folder):
    """A vanilla session's cost: its agent session plus its metered API calls."""
    return round(agents.session_cost(folder) + meter.spent(Path(folder) / "meter.jsonl"), 6)


def run_cost(inv):
    """A hopt run's cost: every agent session plus every API call of the whole pipeline (Researchers, Executors,
    verification, replication). Vanilla's cost leaves out its verification, which favors vanilla."""
    state = _json(Path(inv) / "state.json", {})
    conf = _json(Path(inv) / "investigation.json", {})
    if conf.get("agent", {}).get("cli") == "codex":
        return round(agents.tree_cost(inv) + meter.spent(Path(inv) / "api-ledger.jsonl"), 6)
    return round((state.get("agent_cost_usd") or 0) + (state.get("spent_usd") or 0), 6)


def arms(vanilla_out, invs):
    vanilla_out = Path(vanilla_out)
    sessions = sorted(p for p in vanilla_out.iterdir() if (p / "result.json").exists() or (p / "failed.json").exists())
    out = {"vanilla": {"kind": "vanilla", "sessions": {p.name: str(p / "verification") for p in sessions},
                       "session_dirs": {p.name: str(p) for p in sessions},
                       "replication": [str(p / d) for p in sessions for d in ("replication", "replication-a2")
                                       if (p / d).exists()]}}
    for n, inv in enumerate(invs):
        inv = Path(inv)
        research = sorted((inv / "assignments").glob("r01-explore-*/verification"))
        out[f"hopt-{chr(ord('a') + n)}"] = {
            "kind": "hopt", "investigation": str(inv), "sessions": {p.parent.name: str(p) for p in research},
            "followup": str(inv / "verification" / "followup"),
            "replication": [str(inv / "verification" / d) for d in ("replication", "replication-a2")]}
    return {"arms": out}


def reconcile(vanilla_out, invs):
    """Preregistered cost-only stopping rule; findings are never read to decide another batch."""
    costs = {}
    for inv in invs:
        state = _json(Path(inv) / "state.json", {})
        if not state.get("done") and state.get("round", 0) < 4:
            raise ValueError(f"hopt run is unfinished: {inv}")
        costs[str(inv)] = run_cost(inv)
    sessions = sorted(p for p in Path(vanilla_out).glob("s[0-9][0-9]")
                      if (p / "result.json").exists() or (p / "failed.json").exists())
    discovery = sum(session_cost(p) for p in sessions)
    target = max(costs.values())
    more = discovery < target and len(sessions) < 24
    return {"hopt_costs": costs, "target_usd": target, "vanilla_discovery_usd": discovery,
            "sessions": len(sessions), "cost_matched": discovery >= target,
            "next_batch": list(range(len(sessions)+1, min(len(sessions)+3, 24)+1)) if more else []}


def _outcomes(spec):
    """Final replication outcome per replicated report path (a later attempt replaces an earlier one)."""
    from hopt.loop import replication_outcome
    final = {}
    for folder in spec.get("replication") or []:
        for path in sorted(Path(folder).glob("*/report.json")):
            report = json.loads(path.read_text())
            source = report["finding"].get("source_report")
            if source:
                final[str(Path(source).resolve())] = replication_outcome(report)
    return final


def _union_curve(sets):
    """Expected number of distinct mechanisms in k sessions, k = 1..N, over all subsets of size k (sampled with a fixed
    seed when there are more than SUBSETS)."""
    rng, curve = random.Random(0), {}
    for k in range(1, len(sets) + 1):
        picks = (combinations(sets, k) if comb(len(sets), k) <= SUBSETS
                 else (rng.sample(sets, k) for _ in range(SUBSETS)))
        sizes = [len(set().union(*p)) for p in picks]
        curve[k] = sum(sizes) / len(sizes)
    return curve


def at_cost(curve, mean_cost, cost):
    """Vanilla's expected count at a given cost, interpolated between whole sessions; None when the registered
    vanilla sessions do not reach that cost."""
    k = cost / mean_cost
    if k > max(curve):
        return None
    points, low = {0: 0.0, **curve}, floor(k)
    high = min(low + 1, max(curve))
    return round(points[low] + (k - low) * (points[high] - points[low]), 2)


def audit(arms_spec, seed=0):
    """The blind audit packet: every replicated report of every arm and AUDIT_REJECTED sampled rejected reports, in a
    shuffled order with arms removed. Returns (public items, private key)."""
    rows = []
    for arm, spec in arms_spec["arms"].items():
        outcomes = _outcomes(spec)
        for _, _, report, path in v1_eval._reports({"arms": {arm: spec}}):
            outcome = outcomes.get(str(Path(path).resolve()))
            rows.append((arm, report, path, outcome))
    rng = random.Random(seed)
    replicated = [r for r in rows if r[3] == "replicated"]
    rejected = [r for r in rows if r[1]["status"] == "rejected"]
    picked = replicated + rng.sample(rejected, min(AUDIT_REJECTED, len(rejected)))
    rng.shuffle(picked)
    public, private = [], {}
    for n, (arm, report, path, outcome) in enumerate(picked, 1):
        aid = f"A{n:03d}"
        package = report.get("package")
        public.append({"id": aid, "title": report["finding"]["title"], "mechanism": report["finding"]["mechanism"],
                       "status": report["status"], "reasons": report.get("reasons"),
                       "saving_pct": (report.get("measurement") or {}).get("saving_pct"),
                       "package": f"{aid}/package" if package else None,  # copied: a source path names the arm
                       "question": "Is this verdict right? Does the patch reduce repeated-input cost on the stated "
                                   "workload without changing behavior, and does the package show it?"})
        private[aid] = {"arm": arm, "report": str(path), "replicated": outcome == "replicated", "package": package}
    return public, private


# Home folders on any host. Generic /tmp, /var and /mnt paths stay: inside a container (rerun logs, captured
# requests) they are evidence; a host's own are scrubbed by the known prefixes passed to anonymous_report.
PATH_CHARS = r"[^\s\"\\<>;,)']"
HOST_PATH = re.compile(rf"(?<![\w.-])/(?:Users|users|home)/{PATH_CHARS}+")
# Relative paths and names that say which arm or pipeline produced the evidence: a study arm's folder
# (<study>/A/production/..., discovery/session/...), loop record names (loop:07, verification/followup/07,
# work/harvest/07) and discovery packet or fallback paths (packages/finding-1, work/discovery/finding-1).
ARM_PATH = re.compile(r"(?<![\w.-])(?:[\w.-]+/)?(?:A|B|C|discovery)/(?:production|inv|session|workspace|submission|"
                      r"references|turn\d+|policy\.json|stage\.json|meter\.jsonl)\b[^\s\"\\<>;,)']*")
LOOP_NAME = re.compile(r"\bloop:\d+\b|(?<![\w.-])(?:[\w.-]+/)*(?:verification/(?:followup|replication[\w-]*)|"
                       r"work/harvest|work/discovery)/[\w.-]+[^\s\"\\<>;,)']*|packages/finding-\d+[^\s\"\\<>;,)']*")


# Container names that embed an arm or a loop: pr-B-production-<hash>, <harness>-inv-<hash>[-x1], <h>-disc-<hash>.
CONTAINER = re.compile(r"\bpr-(?:A|B|C|discovery)-[\w.-]*|[\w.-]*-(?:inv|disc)-[0-9a-f]{12}[\w.-]*")
# Every provenance token (assignment, record and source ids, loop names, arm names) becomes the same placeholder:
# distinct ones would say which arm wrote the text.
REF = "[ref]"
LABELS = ((re.compile(r"\br\d{2}-(?:explore|execute|select|synthesize|review|replicate)-[A-Za-z0-9-]+"), REF),
          (re.compile(r"(?<![\w.-])R\d{1,5}\b"), REF),  # loop record ids (R135, submissions/R221-...)
          (re.compile(r"\bfinding-\d+\b"), REF),  # discovery source ids
          (re.compile(r"\bloop[- ]record\b", re.I), REF),
          (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"), "[id]"),  # session ids
          # arm names; V1/V1a/V1b only as a capitalized word, never v1 in /v1/messages, a model id or a path
          (re.compile(r"\b(?i:hopt-[ab]|vanilla)\b|(?<![\w/.-])V1[ab]?(?![\w/.-])"), REF))


def scrubber(prefixes=()):
    """A function that removes arm-identifying text from one string: the known host prefixes of this study (its root
    and realpath, run dir, HOpt checkout, home, work folders), any home-folder path, arm folders, loop names,
    arm-specific container names, record, source, assignment and session ids."""
    known = sorted({str(p).rstrip("/") for p in prefixes if p and str(p).rstrip("/")}, key=len, reverse=True)
    host = re.compile(rf"(?<![\w.-])(?:{'|'.join(map(re.escape, known))})(?![\w.-]){PATH_CHARS}*") if known else None

    def scrub(text):
        if host:
            text = host.sub("[source-path]", text)
        text = ARM_PATH.sub("[source-path]", HOST_PATH.sub("[source-path]", text))
        text = CONTAINER.sub("[container]", LOOP_NAME.sub(REF, text))
        for pattern, label in LABELS:
            text = pattern.sub(label, text)
        return text
    return scrub


def _scrubbed(value, scrub):
    if isinstance(value, str):
        return scrub(value)
    if isinstance(value, dict):  # keys that scrub alike are numbered in order ("[ref] #2"): no entry is ever lost
        out = {}
        for k, v in value.items():
            key = scrub(k) if isinstance(k, str) else k
            if key in out:
                key = next(f"{key} #{n}" for n in count(2) if f"{key} #{n}" not in out)
            out[key] = _scrubbed(v, scrub)
        return out
    if isinstance(value, list):
        return [_scrubbed(v, scrub) for v in value]
    return value


def anonymous_report(report, aid, prefixes=()):
    """Keep verdict evidence while removing what identifies an arm, in every string of the report (checks and rerun
    logs included; each parsed value, so escapes cannot shield a path): see scrubber. Fields that only exist to say
    where an item came from (its position in its arm's submission, the finding it reused checks from) are dropped,
    and the one sentence the pipeline writes for carried-forward packages is blanked."""
    from hopt.three_arm import PRESERVED
    data = _scrubbed({k: v for k, v in report.items() if k != "index"}, scrubber(prefixes))
    if isinstance(data.get("checks"), dict):
        data["checks"].pop("reused_from", None)
    data["finding"].pop("source_report", None)
    data["finding"].pop("origin", None)
    if report["finding"].get("limitations") == PRESERVED:
        data["finding"]["limitations"] = ""
    data["package"] = f"{aid}/package" if report.get("package") else None
    return data


def copy_anonymous_package(package, destination):
    """LEGACY (v3 audit only): only experimental evidence, not agent prompts, usage logs or session identity files.
    It rewrites evidence bytes (paths and source tokens, including inside patches and captures), so the judge would
    not read what was assessed. Five-harness assessment uses hopt.evidence_package.publish instead."""
    source, destination = Path(package), Path(destination)
    for name in ("patch.diff", "requests", "work", "result.json"):
        path = source / name
        if path.is_dir():
            shutil.copytree(path, destination / name, dirs_exist_ok=True)
        elif path.is_file():
            destination.mkdir(parents=True, exist_ok=True)
            shutil.copy(path, destination / name)
    for path in destination.rglob("*"):
        if path.is_file() and path.suffix in (".json", ".sh", ".py", ".js", ".ts", ".mjs", ".md", ".txt", ".log", ".diff"):
            text = path.read_text(errors="replace")
            # Drivers use /work paths at runtime; absolute host paths in their notes reveal the source arm.
            text = re.sub(r"/Users/[^\s\"'<>;,)]+", "[source-path]", text)
            text = re.sub(r"\b(?:hopt-[ab]|vanilla|V1[ab]?)\b", "[source]", text, flags=re.I)
            text = re.sub(r"r0[1-9]-(?:explore|execute|select|synthesize)-[A-Za-z0-9-]+", "[assignment]", text)
            path.write_text(text)


def _bound_evidence(public, when, listing_name=None, expected=None):
    """Require the sealed child set and preserve its exact binding across an agent invocation."""
    errors = evidence_package.verify_published_children(public, listing_name)
    if errors:
        raise evidence_package.EvidenceError([f"{when}: {e}" for e in errors])
    binding = (Path(public) / evidence_package.PACKET_MANIFEST).read_bytes()
    if expected is not None and binding != expected:
        raise evidence_package.EvidenceError([f"{when}: packet evidence seal changed"])
    return binding


def group_packet(public, session):
    """Cluster only the anonymous listing/evidence; the identity key stays outside this readable directory."""
    public = Path(public).resolve()
    binding = _bound_evidence(public, "before grouping", "listing.json")
    listing = _json(public / "listing.json")
    result = agents.ask("codex", f"Read {public}/listing.json and its anonymous F*/report.json evidence. "
        "Group findings by underlying causal mechanism, not wording, report count, patch count or measured scenario. "
        "Assign each F id exactly once. Give stable M001-style group ids, mechanism descriptions and the evidence "
        "for merging or separating reports. Do not infer experimental arms. Read only this packet. The user will "
        "approve or correct the proposed mechanism map; you cannot approve it.", GROUP_SCHEMA, Path(session), public,
        1800, model="gpt-6.1-sol", effort="high", isolate=True)
    _bound_evidence(public, "after grouping", "listing.json", binding)
    ids = [fid for g in result["groups"] for fid in g["findings"]]
    if len(ids) != len(set(ids)) or set(ids) != {row["id"] for row in listing}:
        raise ValueError("Grouping must assign every anonymous finding exactly once")
    mapping = {fid: g["id"] for g in result["groups"] for fid in g["findings"]}
    (public / "proposed-groups.json").write_text(json.dumps(result, indent=2) + "\n")
    (public / "proposed-map.json").write_text(json.dumps(mapping, indent=2) + "\n")
    return mapping


def judge_packet(public, session, contract=""):
    """Independent preregistered Astra auditor. No identity key or discovery outputs are readable."""
    public = Path(public).resolve()
    binding = _bound_evidence(public, "before audit", "items.json")
    result = agents.ask("codex", f"Audit every item in {public}/items.json independently, reading its A*/report.json "
        "and package evidence. Determine whether the verifier verdict is correct: does the unchanged patch reduce "
        "repeated-input cost on a fair stated workload while preserving behavior? Check the reproduction, patch, "
        "rerun binding, request comparisons, measurement, conditions and adverse cases. A rejected finding can be "
        "wrongly rejected. Mark wrong or unsure whenever the evidence warrants it and explain with anonymous file "
        "citations. Do not run paid API calls, edit evidence or infer arms. Judge every id exactly once.\n" + contract,
        AUDITOR_SCHEMA, Path(session), public, 2700, model="gpt-6-astra", effort="medium", isolate=True)
    _bound_evidence(public, "after audit", "items.json", binding)
    ids = [r["id"] for r in result["verdicts"]]
    if len(ids) != len(set(ids)) or set(ids) != {r["id"] for r in _json(public / "items.json")}:
        raise ValueError("Auditor must judge every anonymous audit item exactly once")
    verdicts = {r["id"]: {"by": "codex-astra", **{k: v for k, v in r.items() if k != "id"}}
                for r in result["verdicts"]}
    (public / "independent-verdicts.json").write_text(json.dumps(verdicts, indent=2) + "\n")
    return verdicts


def human_audit_ids(audit_private, verdicts, seed=0):
    """All independent wrong/unsure judgments plus five fixed-seed others, selected before user overrides."""
    flagged = []
    for aid in sorted(audit_private):
        entries = verdicts.get(aid, [])
        entries = entries if isinstance(entries, list) else [entries]
        independent = next((e for e in entries if e.get("by") != "user"), {})
        if independent.get("verdict") in ("wrong", "unsure"):
            flagged.append(aid)
    others = sorted(set(audit_private) - set(flagged))
    return sorted(flagged + random.Random(seed).sample(others, min(5, len(others))))


def verifier_validity(audit_private, verdicts, require_user=False):
    """verdicts: {id: {"by": ..., "verdict": "correct" | "wrong" | "unsure"}} or lists of them; the user's verdict
    overrides Codex's on the same item."""
    final = {}
    for aid, entries in verdicts.items():
        entries = entries if isinstance(entries, list) else [entries]
        final[aid] = next((e for e in entries if e.get("by") == "user"), entries[0])["verdict"]
    replicated = [aid for aid, row in audit_private.items() if row["replicated"] and aid in final]
    wrong = sum(final[a] == "wrong" for a in replicated)
    rejected = [aid for aid, row in audit_private.items() if not row["replicated"] and aid in final]
    missed = sum(final[a] == "wrong" for a in rejected)
    share = wrong / len(replicated) if replicated else None
    unaudited = sorted(a for a in audit_private if a not in final)
    pending_user = []
    if require_user:
        for aid in human_audit_ids(audit_private, verdicts):
            entries = verdicts.get(aid, [])
            entries = entries if isinstance(entries, list) else [entries]
            if not any(e.get("by") == "user" and e.get("verdict") in ("correct", "wrong") for e in entries):
                pending_user.append(aid)
        unaudited += sorted(a for a, verdict in final.items() if verdict == "unsure")
    return {"replicated_audited": len(replicated), "replicated_wrong": wrong, "wrong_share": share,
            "rejected_audited": len(rejected), "rejected_wrongly": missed, "unaudited": unaudited,
            "pending_user": pending_user,
            "valid": not unaudited and not pending_user and (share is None or share <= AUDIT_WRONG_LIMIT)}


def score(arms_spec, private, mechanisms, audit_private, verdicts, interventions=(), known=None):
    if arms_spec.get("require_human_audit") and not arms_spec.get("mechanism_map_approved_by_user"):
        raise ValueError("The user must approve the anonymous mechanism map before scoring")
    by_report = {str(Path(row["report"]).resolve()): mechanisms[fid] for fid, row in private.items()}
    touched = {(i["arm"], i["session"], i["index"]) for i in interventions}
    out, vanilla = {}, None
    for arm, spec in arms_spec["arms"].items():
        outcomes = _outcomes(spec)
        rows = list(v1_eval._reports({"arms": {arm: spec}}))
        verified, replicated, per_session = set(), set(), {}
        for _, session, report, path in rows:
            mechanism = by_report[str(Path(path).resolve())]
            if report["status"] == "verified":
                verified.add(mechanism)
                per_session.setdefault(session, {"verified": set(), "replicated": set()})["verified"].add(mechanism)
                if outcomes.get(str(Path(path).resolve())) == "replicated":
                    replicated.add(mechanism)
                    per_session[session]["replicated"].add(mechanism)
        known_found = known in verified if known else None
        verified.discard(known)
        replicated.discard(known)
        for session in per_session.values():
            session["verified"].discard(known)
            session["replicated"].discard(known)
        result = {"kind": spec["kind"], "reports": len(rows), "verified_mechanisms": sorted(verified),
                  "replicated_mechanisms": sorted(replicated),
                  "conversion": round(len(replicated) / len(verified), 2) if verified else None,
                  "interventions": sum((arm, s, r["index"]) in touched for _, s, r, _ in rows),
                  "known_found": known_found}
        if spec["kind"] == "vanilla":
            names = sorted(spec["session_dirs"])
            costs = {s: session_cost(spec["session_dirs"][s]) for s in names}
            claims = [r for _, _, r, _ in rows]
            measured_claims = [r for r in claims if (r["claims"]["own"] or 0) >= FALSE_CLAIM_OWN]
            sets = {kind: [per_session.get(s, {}).get(kind, set()) for s in names] for kind in ("verified", "replicated")}
            result.update(
                sessions=len(names), costs=costs, mean_cost=round(sum(costs.values()) / len(names), 4),
                curve={kind: _union_curve(sets[kind]) for kind in sets},
                session_counts={kind: {m: sum(m in s for s in sets[kind]) for m in set().union(*sets[kind])}
                                for kind in sets},
                # as delivered: every claim in every report is something a human would have to check
                claims_to_check=len(claims),
                false_claims=sum(r["status"] == "rejected" and r["reason_kind"] in FALSE_CLAIM_KINDS
                                 for r in measured_claims),
                false_claim_rate=round(sum(r["status"] == "rejected" and r["reason_kind"] in FALSE_CLAIM_KINDS
                                           for r in measured_claims) / len(measured_claims), 2)
                if measured_claims else None,
                unconfirmed=sum(r["reason_kind"] in UNCONFIRMED_KINDS for r in claims))
            vanilla = result
        else:
            result.update(cost=run_cost(spec["investigation"]), claims_to_check=len(replicated))
        out[arm] = result
    validity = verifier_validity(audit_private, verdicts, arms_spec.get("require_human_audit", False))
    decision = decisions(out, vanilla)
    decision["primary"]["void"] = not validity["valid"]
    if not validity["valid"]:
        decision["primary"]["keep"] = False
    return {"arms": out, "validity": validity, "decisions": decision}


def decisions(scored, vanilla):
    """Primary: each hopt run has at least PRIMARY_GAIN more replicated mechanisms than vanilla at its own cost, and
    no mechanism vanilla verified in two or more sessions is missing from both hopt runs."""
    runs = {a: r for a, r in scored.items() if r["kind"] == "hopt"}
    rows = {}
    for arm, run in runs.items():
        baseline = at_cost(vanilla["curve"]["replicated"], vanilla["mean_cost"], run["cost"])
        rows[arm] = {"cost": run["cost"], "replicated": len(run["replicated_mechanisms"]),
                     "vanilla_at_cost": baseline,
                     "gain": None if baseline is None else round(len(run["replicated_mechanisms"]) - baseline, 2)}
    found = set().union(*(set(r["verified_mechanisms"]) for r in runs.values())) if runs else set()
    lost = sorted(m for m, n in vanilla["session_counts"]["verified"].items() if n >= 2 and m not in found)
    matched = all(r["gain"] is not None for r in rows.values())
    primary = {"runs": rows, "lost": lost, "cost_matched": matched,
               "keep": matched and bool(rows) and all(r["gain"] >= PRIMARY_GAIN for r in rows.values()) and not lost}
    trust = {"vanilla_false_claim_rate": vanilla["false_claim_rate"], "vanilla_claims_to_check": vanilla["claims_to_check"],
             "hopt_claims_to_check": {a: r["claims_to_check"] for a, r in runs.items()}}
    return {"primary": primary, "trust": trust}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python3 -m hopt.v3_eval")
    sub = parser.add_subparsers(dest="command", required=True)
    a = sub.add_parser("arms")
    a.add_argument("--vanilla", type=Path, required=True)
    a.add_argument("--hopt", type=Path, nargs="+", required=True)
    a.add_argument("--out", type=Path, required=True)
    rec = sub.add_parser("reconcile", help="cost-only decision whether another vanilla batch is required")
    rec.add_argument("--vanilla", type=Path, required=True)
    rec.add_argument("--hopt", type=Path, nargs="+", required=True)
    au = sub.add_parser("audit")
    au.add_argument("arms", type=Path)
    au.add_argument("--out", type=Path, required=True)
    for name in ("group", "judge"):
        task = sub.add_parser(name)
        task.add_argument("public", type=Path, help="anonymous packet directory, without an identity key")
        task.add_argument("--session", type=Path, required=True)
    sc = sub.add_parser("score")
    sc.add_argument("arms", type=Path)
    sc.add_argument("--private", type=Path, required=True)
    sc.add_argument("--mechanisms", type=Path, required=True)
    sc.add_argument("--audit", type=Path, required=True, help="the audit folder: private.json and verdicts.json")
    sc.add_argument("--interventions", type=Path)
    sc.add_argument("--known")
    args = parser.parse_args(argv)
    if args.command == "arms":
        args.out.write_text(json.dumps(arms(args.vanilla, args.hopt), indent=1) + "\n")
    elif args.command == "reconcile":
        print(json.dumps(reconcile(args.vanilla, args.hopt), indent=2))
    elif args.command == "audit":
        public, private = audit(json.loads(args.arms.read_text()))
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / "items.json").write_text(json.dumps(public, indent=1) + "\n")
        (args.out / "private.json").write_text(json.dumps(private, indent=1) + "\n")
        for aid, row in private.items():
            report = _json(row["report"])
            folder = args.out / aid
            folder.mkdir(exist_ok=True)
            (folder / "report.json").write_text(json.dumps(anonymous_report(report, aid), indent=2) + "\n")
            if row["package"] and Path(row["package"]).is_dir():
                copy_anonymous_package(row["package"], folder / "package")
        print(f"{len(public)} items to audit in {args.out / 'items.json'}")
    elif args.command in ("group", "judge"):
        if (args.public / "private.json").exists():
            parser.error("identity key must be outside the agent-readable packet")
        (group_packet if args.command == "group" else judge_packet)(args.public, args.session)
    else:
        interventions = ([json.loads(line) for line in args.interventions.read_text().splitlines() if line.strip()]
                         if args.interventions else [])
        print(json.dumps(score(json.loads(args.arms.read_text()), json.loads(args.private.read_text()),
                               json.loads(args.mechanisms.read_text()),
                               json.loads((args.audit / "private.json").read_text()),
                               json.loads((args.audit / "verdicts.json").read_text()), interventions, args.known),
                         indent=1, default=sorted))


if __name__ == "__main__":
    main()
