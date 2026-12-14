"""Score recall runs: did a pre-fix scan rediscover the known fix, and how far did that lead get?

A lead counts as a hit when a judge says it names the same root cause as the fix. Citing a file the fix
changed is recorded alongside as a cheap, independent signal; every hit still needs a human check.
Usage: python3 -m hopt.recall runs/<run-id> [--anthropic-key-file PATH]"""

import argparse
import hashlib
import json
from pathlib import Path

from hopt import ROOT
from hopt.knowledge import GH_ERRORS, default_gh, fetch_diff, is_test_path
from hopt.measure import ask_text, post_json

DIFF_CHARS = 6000
JUDGE = """A static-analysis lead was produced by scanning a repository at the commit just before a known fix.
Decide whether the lead identifies the same root cause that the fix addresses (the same mechanism in the
same code path), not merely the same general topic such as "prompt caching". Reply with JSON only, in this
key order: {"why": "<one sentence>", "same_cause": true or false}

KNOWN FIX
Title: %s
Note: %s
Diff (truncated):
%s

LEAD
Title: %s
Mechanism: %s
Cited files: %s"""


def norm(path):
    return path.strip().lstrip("./")


def source_files(paths):
    return {norm(p) for p in paths if not is_test_path(p)}


def cites(finding, fix_files):
    return any(norm(e["path"]) in fix_files for e in finding.get("evidence", []))


def _read_or_fetch_diff(path, url, gh=None):
    """Read a cached local diff, or fetch it on demand from GitHub when third-party diffs are not vendored."""
    if path.exists():
        return path.read_text()
    if gh is not None and url:
        try:
            diff = fetch_diff(url, gh)
        except GH_ERRORS as error:
            raise FileNotFoundError(
                f"missing local diff {path} and failed to fetch {url}: {error}. "
                "Run `python3 -m hopt.knowledge fetch-diffs --cachelint` with an authenticated `gh` CLI."
            ) from error
        if diff is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(diff)
            return diff
    raise FileNotFoundError(
        f"missing local diff {path}. Upstream diffs are not vendored; run "
        "`python3 -m hopt.knowledge fetch-diffs --cachelint` to fetch them from GitHub."
    )


def case_index(gh=default_gh):
    """case_id -> {title, note, fix_files, diff} for both evaluation sets."""
    rq2 = ROOT / "knowledge" / "rq2"
    index = {}
    for row in json.loads((rq2 / "cachelint-misses.json").read_text()):
        repo_short, num = row["key"].split("#")
        diff_path = rq2 / "cachelint-fixes" / f"{repo_short}-{num}.diff"
        index[row["key"]] = {"title": row["title"], "note": row["note"], "fix_files": source_files(row["fix_files"]),
                             "diff": _read_or_fetch_diff(diff_path, row.get("url"), gh)}
    catalog = {}  # older cases carry their one-line mechanism only in the cases.md catalog table
    for line in (ROOT / "knowledge" / "cases.md").read_text().splitlines():
        cols = [c.strip() for c in line.split("|")]
        if len(cols) > 4 and cols[1].startswith("CASE-"):
            catalog[cols[1].split()[0]] = cols[3]
    for row in json.loads((rq2 / "eval-set.json").read_text())["cases"]:
        meta = json.loads((ROOT / "knowledge" / "cases" / row["case_id"] / "meta.json").read_text())
        diff_path = ROOT / "knowledge" / "cases" / row["case_id"] / "fix.diff"
        index[row["case_id"]] = {"title": meta.get("title") or catalog.get(row["case_id"], row["url"]),
                                 "note": meta.get("mechanism") or catalog.get(row["case_id"], ""),
                                 "fix_files": source_files(row["fix_files"]),
                                 "diff": _read_or_fetch_diff(diff_path, meta.get("url") or row.get("url"), gh)}
    return index


def leads(out, mode="single", session=None):
    """Every citation-checked lead from the mode and its deep pass, keyed by candidate id. session limits the leads
    to one session name or a set of them: one session of a multi-session baseline is a single-agent baseline."""
    keep = {session} if isinstance(session, str) else session
    found = {}
    for name in (mode, f"{mode}+deep"):
        path = out / name / "candidates.json"
        for c in json.loads(path.read_text()) if path.exists() else []:
            if c.get("rung") == 0 and (keep is None or keep & set(c.get("sessions") or [])):
                found[c["id"]] = c
    return found


def session_costs(out, mode):
    """[(session name, cost)] in session order."""
    folders = sorted((out / mode).glob("session-*"), key=lambda p: int(p.name.rsplit("-", 1)[1]))
    return [(f.name, json.loads((f / "usage.json").read_text()).get("total_cost_usd") or 0)
            for f in folders if (f / "usage.json").exists()]


def cost_matched(costs, target):
    """The shortest prefix of sessions whose spend reaches target (all sessions if none does)."""
    chosen, spent = [], 0.0
    for name, cost in costs:
        if spent >= target:
            break
        chosen.append(name)
        spent += cost
    return set(chosen), round(spent, 2)


def judgment_key(cid, finding):
    """A judgment belongs to a lead's content, not its id: a rerun reuses ids for different findings, and the old
    id-only key carried stale verdicts onto the opencode#5550 and hermes#754 reruns."""
    text = json.dumps([finding.get("title"), finding.get("mechanism"),
                       sorted({e["path"] for e in finding.get("evidence", [])})], ensure_ascii=False)
    return f"{cid}#{hashlib.sha256(text.encode()).hexdigest()[:12]}"


def judge(case, finding, key, post):
    files = ", ".join(sorted({e["path"] for e in finding.get("evidence", [])}))
    text = ask_text(JUDGE % (case["title"], case["note"], case["diff"][:DIFF_CHARS], finding["title"],
                             finding.get("mechanism", ""), files), key, post, 300)
    try:
        return json.loads(text[text.index("{"):text.rindex("}") + 1])
    except ValueError:
        return {"same_cause": None, "why": text[:300]}


def score_harness(out, case, key, post, cache, mode="single", session=None):
    from hopt.triage import final_candidates
    pool = leads(out, mode, session)
    final = {c["id"] for c in final_candidates(out, mode)} if (out / mode / "candidates.json").exists() else set()
    verify_path = out / "verify.json"
    kept = {v["candidate"] for v in json.loads(verify_path.read_text()) if v.get("verdict") == "keep"} \
        if verify_path.exists() else set()
    rows = []
    for cid, c in pool.items():
        slot = judgment_key(cid, c["finding"])
        if slot not in cache:
            cache[slot] = judge(case, c["finding"], key, post)
        rows.append({"candidate": cid, "title": c["finding"]["title"], "cites_fix_file": cites(c["finding"], case["fix_files"]),
                     "same_cause": cache[slot].get("same_cause"), "why": cache[slot].get("why"),
                     "final": cid in final, "verified": cid in kept})
    hit = [r for r in rows if r["same_cause"]]
    if session is None:
        patterns = ["**/usage.json"]
    elif isinstance(session, str):
        patterns = [f"{session}/usage.json"]
    else:
        patterns = [f"{s}/usage.json" for s in session]
    spent = sum(json.loads(u.read_text()).get("total_cost_usd") or 0
                for folder in (mode, f"{mode}+deep") for p in patterns for u in (out / folder).glob(p))
    return {"leads": len(rows), "detect_cost_usd": round(spent, 2), "detected": bool(hit), "after_triage": any(r["final"] for r in hit),
            "after_verify": any(r["verified"] for r in hit), "cites_fix_file": any(r["cites_fix_file"] for r in rows),
            "rows": rows}


def score_run(run_dir, key, post=post_json, mode="single", session=None, match_cost=None):
    """match_cost: case id -> spend of the method being compared; each case then scores the shortest prefix of
    this run's sessions that spends at least as much."""
    run_dir = Path(run_dir)
    cases = case_index()
    cache_path = run_dir / "recall-judgments.json"
    cache = json.loads(cache_path.read_text()) if cache_path.exists() else {}
    results = []
    for entry in json.loads((run_dir / "harnesses.json").read_text()):
        out = run_dir / entry["name"]
        status = json.loads((out / "status.json").read_text()) if (out / "status.json").exists() else {"modes": {}}
        case_id = entry["eval"]["case_id"]
        base = {"case": case_id, "harness": entry["name"], "steps": status["modes"]}
        # A baseline has no deep pass; HOpt is scored only once its deep pass has finished.
        if status["modes"].get(f"{mode}+deep" if mode in ("single", "single-repeat", "debate", "scout", "wide") else mode) != "done":
            results.append({**base, "scored": False})
            continue
        chosen = session
        if match_cost is not None:
            chosen, spent = cost_matched(session_costs(out, mode), match_cost.get(case_id, 0))
            base = {**base, "sessions": sorted(chosen, key=lambda s: int(s.rsplit("-", 1)[1])), "matched_to": match_cost.get(case_id)}
        results.append({**base, "scored": True, **score_harness(out, cases[case_id], key, post, cache, mode, chosen)})
        cache_path.write_text(json.dumps(cache, ensure_ascii=False, indent=1) + "\n")
    name = "recall-cost-matched.json" if match_cost is not None else f"recall-{session}.json" if session else "recall.json"
    (run_dir / name).write_text(json.dumps(results, ensure_ascii=False, indent=1) + "\n")
    return results


def main():
    parser = argparse.ArgumentParser(prog="python3 -m hopt.recall")
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("--mode", default="single", help="detection mode the run used (plain for the baseline)")
    parser.add_argument("--session", help="score only the leads of one session, for example session-1")
    parser.add_argument("--match-cost", nargs="+", type=Path, metavar="RECALL_JSON",
                        help="recall.json files of the compared method; score the session prefix that matches its spend")
    parser.add_argument("--anthropic-key-file", type=Path, default=Path.home() / ".config/hopt/anthropic.key")
    args = parser.parse_args()
    match = None
    if args.match_cost:
        match = {r["case"]: r["detect_cost_usd"] for f in args.match_cost for r in json.loads(f.read_text())
                 if r.get("scored")}
    results = score_run(args.run_dir, args.anthropic_key_file.read_text().strip(), mode=args.mode,
                        session=args.session, match_cost=match)
    scored = [r for r in results if r["scored"]]
    for r in results:
        if r["scored"]:
            print(f"{r['case']:<22} leads {r['leads']:>2}  ${r['detect_cost_usd']:<6} detected {r['detected']!s:<5}  "
                  f"triage {r['after_triage']!s:<5}  verify {r['after_verify']!s:<5}  cites-fix-file {r['cites_fix_file']}")
        else:
            print(f"{r['case']:<22} not finished: {r['steps']}")
    for stage in ("detected", "after_triage", "after_verify"):
        print(f"{stage}: {sum(r[stage] for r in scored)}/{len(scored)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
