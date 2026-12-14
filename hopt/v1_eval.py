"""Score the pre-registered v1 comparison.

arms.json names each arm (one run) and its verification folders (NN/report.json from hopt.verification):
  {"arms": {"G": {"kind": "baseline", "sessions": {"s1": DIR, ...}, "replication": [DIR, ...]},
            "V1a": {"kind": "v1", "sessions": {}, "followup": DIR, "replication": [DIR, DIR-a2]}}}
Replication folders are listed in attempt order; a later attempt's outcome replaces an earlier one.

1. `listing` writes every finding with arm and session removed and the order shuffled (listing.json), plus the key
   back to them (private.json). A blind agent clusters the listing into mechanism ids; the user approves the map.
2. `score` joins the map back and applies the registered rules: verified mechanisms, the exact expected union over
   session subsets, false claims, interventions, known-answer recall, and decisions D1 and D2.

Usage:
  python3 -m hopt.v1_eval listing ARMS.json --out DIR
  python3 -m hopt.v1_eval score ARMS.json --private P --mechanisms M [--interventions I] [--known ID] [--resolved N]"""

import argparse
from itertools import combinations
import json
from pathlib import Path
import random

FALSE_CLAIM_OWN = 5.0  # a session claimed at least this saving ...
FALSE_CLAIM_KINDS = ("saving", "review", "reproduction")  # ... and VERIFY rejected it for one of these reasons
MIN_GAIN = 2  # the standing rule: at least 2 cases changed, none lost


def _reports(arms):
    for arm, spec in arms["arms"].items():
        phases = [(s, d) for s, d in spec["sessions"].items()] + ([("followup", spec["followup"])]
                                                                 if spec.get("followup") else [])
        for session, folder in phases:
            for path in sorted(Path(folder).glob("*/report.json")):
                report = json.loads(path.read_text())
                yield arm, session, report, path


def listing(arms_path, seed=0):
    arms = json.loads(Path(arms_path).read_text())
    rows = list(_reports(arms))
    random.Random(seed).shuffle(rows)
    public, private = [], {}
    for n, (arm, session, report, path) in enumerate(rows, 1):
        fid = f"F{n:03d}"
        public.append({"id": fid, "title": report["finding"]["title"], "mechanism": report["finding"]["mechanism"]})
        private[fid] = {"arm": arm, "session": session, "index": report["index"], "report": str(path)}
    return public, private


def _expected_union(sets):
    out = {}
    for n in range(1, len(sets) + 1):
        subsets = list(combinations(sets, n))
        out[str(n)] = round(sum(len(set().union(*s)) for s in subsets) / len(subsets), 2)
    return out


def _replications(spec, private, mechanisms):
    """Final replication outcome per verified mechanism of one arm, mapped through the report it replicated."""
    from hopt.loop import replication_outcome
    by_report = {row["report"]: mechanisms[fid] for fid, row in private.items()}
    final = {}
    for folder in spec.get("replication") or []:
        for path in sorted(Path(folder).glob("*/report.json")):
            report = json.loads(path.read_text())
            source = str(Path(report["finding"].get("source_report") or "").resolve())
            mechanism = next((m for r, m in by_report.items() if str(Path(r).resolve()) == source), None)
            if mechanism is not None:
                final[mechanism] = replication_outcome(report)
    return final


def score(arms, private, mechanisms, interventions=(), known=None, resolved=0):
    """Apply the registered counting rules. mechanisms maps listing ids to mechanism ids."""
    reports = {(row["arm"], row["session"], row["index"]): json.loads(Path(row["report"]).read_text()) | {"id": fid}
               for fid, row in private.items()}
    touched = {(i["arm"], i["session"], i["index"]) for i in interventions}
    out = {}
    for arm, spec in arms["arms"].items():
        mine = {k: r for k, r in reports.items() if k[0] == arm}
        verified = {k: mechanisms[r["id"]] for k, r in mine.items() if r["status"] == "verified"}
        sessions = {s: {m for k, m in verified.items() if k[1] == s} for s in spec["sessions"]}
        round1 = set().union(*sessions.values()) if sessions else set()
        followup = {m for k, m in verified.items() if k[1] == "followup"}
        from_research = {m for k, m in verified.items() if k[1] == "followup"
                         and str(mine[k]["finding"].get("origin", "")).startswith("r01-explore")}
        replicated = _replications(spec, private, mechanisms)
        out[arm] = {
            "kind": spec["kind"], "findings": len(mine),
            "statuses": {s: sum(r["status"] == s for r in mine.values()) for s in sorted({r["status"] for r in mine.values()})},
            "verified_mechanisms": sorted(set(verified.values())),
            "session_mechanisms": {s: sorted(m) for s, m in sessions.items()},
            "expected_union": _expected_union(list(sessions.values())),
            "false_claims": sum((r["claims"]["own"] or 0) >= FALSE_CLAIM_OWN and r["status"] == "rejected"
                                and r["reason_kind"] in FALSE_CLAIM_KINDS for r in mine.values()),
            "interventions": sum(k in touched for k in mine),
            "auto_decided_share": round(sum(k not in touched for k in mine) / len(mine), 2) if mine else None,
            "known_found_in": sorted(s for s, m in sessions.items() if known in m) if known else None,
            "followup_added": sorted(followup - round1),
            # verified only through questions the loop itself raised (Synthesis, Reviewer), not a Researcher finding
            "loop_added": sorted(followup - from_research - round1),
            "replication": {o: sum(v == o for v in replicated.values()) for o in sorted(set(replicated.values()))},
            "replicated_mechanisms": sorted(m for m, o in replicated.items() if o == "replicated"),
            "conversion": round(sum(o == "replicated" for o in replicated.values()) / len(set(verified.values())), 2)
            if verified else None}
    out_decisions = decisions(arms, out, resolved)
    return {"arms": out, "decisions": out_decisions}


def decisions(arms, scored, resolved=0):
    """D1 and D2 as registered in protocol v2 (spec part B): counted at the end of the pipeline, per run."""
    base = [a for a in scored.values() if a["kind"] == "baseline"]
    v1 = [a for a in scored.values() if a["kind"] == "v1"]
    d1 = {"baseline_runs": len(base), "v1_runs": len(v1)}
    if base and v1:
        d1["baseline_mean"] = round(sum(len(a["verified_mechanisms"]) for a in base) / len(base), 2)
        d1["v1_mean"] = round(sum(len(a["verified_mechanisms"]) for a in v1) / len(v1), 2)
        counts = {}
        for a in base:
            for mechanisms in a["session_mechanisms"].values():
                for m in mechanisms:
                    counts[m] = counts.get(m, 0) + 1
        v1_all = set().union(*(set(a["verified_mechanisms"]) for a in v1))
        d1["lost"] = sorted(m for m, c in counts.items() if c >= 2 and m not in v1_all)
        d1["keep"] = d1["v1_mean"] - d1["baseline_mean"] >= MIN_GAIN and not d1["lost"]
    added = sum(len(a["loop_added"]) for a in v1)
    d2 = {"loop_added": added, "disagreements_resolved": resolved, "keep": added >= MIN_GAIN or resolved >= MIN_GAIN}
    return {"D1": d1, "D2": d2}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python3 -m hopt.v1_eval")
    sub = parser.add_subparsers(dest="command", required=True)
    lst = sub.add_parser("listing")
    lst.add_argument("arms", type=Path)
    lst.add_argument("--out", type=Path, required=True)
    sc = sub.add_parser("score")
    sc.add_argument("arms", type=Path)
    sc.add_argument("--private", type=Path, required=True)
    sc.add_argument("--mechanisms", type=Path, required=True)
    sc.add_argument("--interventions", type=Path)
    sc.add_argument("--known")
    sc.add_argument("--resolved", type=int, default=0, help="disagreements a follow-up round resolved")
    args = parser.parse_args(argv)
    if args.command == "listing":
        public, private = listing(args.arms)
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / "listing.json").write_text(json.dumps(public, indent=1) + "\n")
        (args.out / "private.json").write_text(json.dumps(private, indent=1) + "\n")
        print(f"{len(public)} findings listed in {args.out / 'listing.json'}")
    else:
        interventions = ([json.loads(line) for line in args.interventions.read_text().splitlines() if line.strip()]
                         if args.interventions else [])
        print(json.dumps(score(json.loads(args.arms.read_text()), json.loads(args.private.read_text()),
                               json.loads(args.mechanisms.read_text()), interventions, args.known, args.resolved),
                         indent=1))


if __name__ == "__main__":
    main()
