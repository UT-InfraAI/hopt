"""Compare detection arms by distinct confirmed root causes per dollar.

Gather each arm's reports, screen them with the same triage and verification stages while hiding the arm,
and group the surviving reports by root cause.

Usage: python3 -m hopt.pilot {deep,screen,score,audit}"""

import argparse
import json
from pathlib import Path
import random

from hopt import ROOT

PILOT = ROOT / "runs" / "rq2-pilot"
CASES = ["cl-opencode-5550", "cl-goose-8739", "cl-openhands-7781", "cl-hermes-agent-754", "cl-openclaw-58038",
         "cl-autogpt-12866", "cl-nanobot-3711"]
PILOT_WORK = ROOT / "work" / "pilot"
SEED = 20261112
AUDIT_REJECTS = 15
ARMS = ("H", "B1", "B2")


def _load(path, default):
    return json.loads(Path(path).read_text()) if Path(path).exists() else default


def _cost(paths):
    return round(sum((_load(p, {}).get("total_cost_usd") or 0) for p in paths), 4)


def wide_dir(name, runs=ROOT / "runs"):
    """The wide run folder for a case: the one whose deep pass is done."""
    for run in sorted(runs.glob("rq2-wide-*")):
        status = _load(run / name / "status.json", {"modes": {}})
        if status["modes"].get("wide+deep") == "done":
            return run / name
    return None


def plain_dir(name, runs=ROOT / "runs"):
    return runs / "rq2-cachelint-plain" / name.replace("cl-", "pl-cl-", 1)


def deep_complete(out):
    """Every wide group has a finished trace (the protocol's H rule needs all of them, not the old top six)."""
    groups = {c.get("group") or c["id"] for c in _load(out / "wide" / "candidates.json", []) if c["rung"] == 0}
    traced = len([t for t in (out / "wide+deep").glob("trace-*") if (t / "result.json").exists()])
    return traced >= len(groups)


def arm_reports(arm, name, runs=ROOT / "runs"):
    """(reports, detection cost) for one arm on one case, following section 3 of the protocol."""
    if arm == "H":
        out = wide_dir(name, runs)
        if out is None or not deep_complete(out):
            return None
        rows = [c for c in _load(out / "wide+deep" / "candidates.json", [])
                if c["rung"] == 0 and c["finding"].get("confidence") == "high"]
        cost = _cost([*(out / "wide").glob("session-*/usage.json"), out / "wide" / "moderator" / "usage.json",
                      *(out / "wide+deep").glob("trace-*/usage.json")])
        return rows, cost
    if arm == "B1":
        out = plain_dir(name, runs)
        rows = [c for c in _load(out / "plain" / "candidates.json", []) if c["rung"] == 0 and "session-1" in c["sessions"]]
        return rows, _cost([out / "plain" / "session-1" / "usage.json"])
    out = runs / "rq2-pilot-b2" / name
    if not (out / "plain-review" / "candidates.json").exists():
        return None
    rows = [c for c in _load(out / "plain-review" / "candidates.json", []) if c["rung"] == 0]
    return rows, _cost([out / "plain-review" / "session-1" / "usage.json"])


def blind(name, by_arm, seed=SEED):
    """One shuffled list with neutral ids and mode, and the id -> (arm, original id) map kept apart from it."""
    pooled = [(arm, c) for arm in ARMS for c in by_arm.get(arm, [])]
    random.Random(f"{seed}:{name}").shuffle(pooled)
    reports, arms = [], {}
    for index, (arm, c) in enumerate(pooled, 1):
        rid = f"{name}:report:{index}"
        reports.append({"id": rid, "harness": name, "mode": "report", "finding": c["finding"], "rung": 0,
                        "rung_reason": None, "sessions": [], "debate": None, "group": None})
        arms[rid] = {"arm": arm, "source": c["id"]}
    return reports, arms


def verdicts(out):
    """report id -> confirmed / refuted / unresolved (3-way, section 4)."""
    rows = {r["candidate"]: r for r in _load(out / "verify.json", [])}
    return {rid: ("confirmed" if rows[rid]["verdict"] == "keep" else "refuted") if rid in rows else "unresolved"
            for rid in _load(out / "arms.json", {})}


def screening_costs(out):
    """report id -> cost of its verify session; verify folders follow the order of the reports."""
    reports = _load(out / "report" / "candidates.json", [])
    return {r["id"]: _cost([out / "verify" / f"candidate-{i}" / "usage.json"]) for i, r in enumerate(reports, 1)}


def score_case(out):
    arms = _load(out / "arms.json", {})
    detection = _load(out / "detection_costs.json", {})
    verdict, spend = verdicts(out), screening_costs(out)
    group = {c["id"]: c.get("group") or c["id"] for c in _load(out / "grouped.json", [])}
    rows = {}
    for arm in ARMS:
        mine = [rid for rid, a in arms.items() if a["arm"] == arm]
        confirmed = [rid for rid in mine if verdict[rid] == "confirmed"]
        refuted = [rid for rid in mine if verdict[rid] == "refuted"]
        cost = (detection.get(arm) or 0) + sum(spend.get(rid, 0) for rid in mine)
        causes = len({group.get(rid, rid) for rid in confirmed})
        rows[arm] = {"reports": len(mine), "confirmed": len(confirmed), "refuted": len(refuted),
                     "unresolved": len(mine) - len(confirmed) - len(refuted), "distinct_confirmed": causes,
                     "detection_cost": detection.get(arm), "total_cost": round(cost, 4),
                     "wasted_screening": round(sum(spend.get(rid, 0) for rid in refuted), 4),
                     "per_dollar": round(causes / cost, 4) if cost else None}
    return rows


def audit_rows(out, seed=SEED, rejects=AUDIT_REJECTS):
    """All confirmed reports plus up to `rejects` refuted ones per arm, blind to arm and verdict."""
    arms, verdict = _load(out / "arms.json", {}), verdicts(out)
    rng = random.Random(f"{seed}:audit:{out.name}")
    chosen = [rid for rid in arms if verdict[rid] == "confirmed"]
    for arm in ARMS:
        refuted = sorted(rid for rid in arms if arms[rid]["arm"] == arm and verdict[rid] == "refuted")
        chosen += rng.sample(refuted, min(rejects, len(refuted)))
    rng.shuffle(chosen)
    by_id = {r["id"]: r for r in _load(out / "report" / "candidates.json", [])}
    return [{"id": rid, "title": by_id[rid]["finding"]["title"], "mechanism": by_id[rid]["finding"].get("mechanism"),
             "evidence": [f"{e['path']}:{e['start_line']}-{e['end_line']}" for e in by_id[rid]["finding"]["evidence"]]}
            for rid in chosen]


def _context(name):
    """Checkout, rulebook and cases folder for a case, as the sweep prepares them."""
    from hopt.sweep import checkout
    entry = next(e for e in json.loads((ROOT / "knowledge" / "rq2" / "harnesses-cachelint.json").read_text())
                 if e["name"] == name)
    cases_dir = ROOT / "knowledge" / "cases"
    repo = checkout(entry, PILOT_WORK)  # own folder: the sweeps delete a finished case's checkout under work/
    out = wide_dir(name)
    rulebook = json.loads((out.parent / "rulebook.json").read_text()) if out else None
    return entry, repo, cases_dir, rulebook, out


def cmd_deep(names):
    """Trace every group of the wide pass; the first traces are reused."""
    from hopt.detect import run_deep
    from hopt.knowledge_view import blind_view, library_case
    for name in names:
        entry, repo, cases_dir, rulebook, out = _context(name)
        if out is None:
            print(f"{name}: wide not finished", flush=True)
            continue
        view, book, _ = blind_view(cases_dir.parent, rulebook, entry["repo"], out / "knowledge-view", evaluation=True,
                                   target=library_case(entry["eval"]["case_id"], cases_dir))
        rows = run_deep(repo, name, out, book, view / "cases", "wide", top=None)
        print(f"{name}: {len(rows)} deep leads", flush=True)


def cmd_screen(names):
    from hopt.detect import moderate
    from hopt.knowledge import default_gh
    from hopt.triage import triage
    from hopt.verify import verify
    for name in names:
        got = {arm: arm_reports(arm, name) for arm in ARMS}
        if any(v is None for v in got.values()):
            print(f"{name}: not all arms finished: {[a for a, v in got.items() if v is None]}", flush=True)
            continue
        entry, repo, _, _, _ = _context(name)
        out = PILOT / name
        if not (out / "arms.json").exists():
            reports, arms = blind(name, {arm: rows for arm, (rows, _) in got.items()})
            (out / "report").mkdir(parents=True, exist_ok=True)
            (out / "report" / "candidates.json").write_text(json.dumps(reports, ensure_ascii=False, indent=1) + "\n")
            (out / "arms.json").write_text(json.dumps(arms, indent=1) + "\n")
            (out / "detection_costs.json").write_text(json.dumps({arm: cost for arm, (_, cost) in got.items()}) + "\n")
        reports = _load(out / "report" / "candidates.json", [])
        if not (out / "triage.json").exists():
            triage(out, repo, entry["repo"], default_gh, mode="report", evaluation=entry["eval"])
        if not (out / "verify.json").exists():
            verify(out, repo, mode="report")
        if not (out / "grouped.json").exists() and reports:
            (out / "grouped.json").write_text(json.dumps(moderate(reports, out / "moderator", repo), indent=1) + "\n")
        print(f"{name}: screened {len(reports)} reports", flush=True)


def cmd_score(names):
    table = {name: score_case(PILOT / name) for name in names if (PILOT / name / "verify.json").exists()}
    total = {arm: {"distinct_confirmed": sum(t[arm]["distinct_confirmed"] for t in table.values()),
                   "reports": sum(t[arm]["reports"] for t in table.values()),
                   "confirmed": sum(t[arm]["confirmed"] for t in table.values()),
                   "total_cost": round(sum(t[arm]["total_cost"] for t in table.values()), 2)} for arm in ARMS}
    for arm, t in total.items():
        t["per_dollar"] = round(t["distinct_confirmed"] / t["total_cost"], 4) if t["total_cost"] else None
    (PILOT / "score.json").write_text(json.dumps({"cases": table, "total": total}, indent=1) + "\n")
    for arm, t in total.items():
        print(f"{arm}: {t}", flush=True)


def cmd_audit(names):
    rows = [{**r, "case": name} for name in names if (PILOT / name / "verify.json").exists() for r in audit_rows(PILOT / name)]
    lines = ["| # | case | report | mechanism | evidence | label (defect / optimization / not real / cannot tell) |",
             "| --- | --- | --- | --- | --- | --- |"]
    for i, r in enumerate(rows, 1):
        clean = lambda t: " ".join(str(t or "").split()).replace("|", "/")
        lines.append(f"| {i} | {r['case']} | {clean(r['title'])} | {clean(r['mechanism'])[:600]} | "
                     f"{'<br>'.join(r['evidence'])} | |")
    (PILOT / "audit.md").write_text("\n".join(lines) + "\n")
    (PILOT / "audit-key.json").write_text(json.dumps([{"n": i, "id": r["id"]} for i, r in enumerate(rows, 1)], indent=1) + "\n")
    print(f"{len(rows)} rows -> {PILOT / 'audit.md'}", flush=True)


def main():
    parser = argparse.ArgumentParser(prog="python3 -m hopt.pilot")
    parser.add_argument("step", choices=["deep", "screen", "score", "audit"])
    parser.add_argument("--cases", nargs="*", default=CASES)
    args = parser.parse_args()
    {"deep": cmd_deep, "screen": cmd_screen, "score": cmd_score, "audit": cmd_audit}[args.step](args.cases)


if __name__ == "__main__":
    main()
