"""Harness candidate research, popularity metrics, and documented selection."""

from datetime import datetime, timedelta
import json
from pathlib import Path
import re

from hopt import ROOT
from hopt.agents import ask
from hopt.knowledge import GH_ERRORS
from hopt.prompts import HARNESS_RESEARCH_SCHEMA, harness_research_prompt

LANGUAGES = ("Python", "TypeScript", "Rust")
PUSH_DAYS = 183
MERGE_DAYS = 90
MID_RANGE = (1000, 30000)
CRITERIA = [
    "The project itself runs a multi-turn LLM loop (research session judgment).",
    "Metrics were retrievable from the GitHub API.",
    "Not archived.",
    "Not a fork.",
    f"Primary GitHub language is one of {', '.join(LANGUAGES)}.",
    f"Pushed within {PUSH_DAYS} days.",
    f"At least one merged pull request within {MERGE_DAYS} days (accepts contributions).",
    "Large tier: top 30 by GitHub stars among eligible projects.",
    f"Mid tier: top 30 by GitHub stars among the remaining eligible projects with "
    f"{MID_RANGE[0]:,}-{MID_RANGE[1]:,} stars (more likely to merge outside PRs).",
]


def repo_from_url(url):
    match = re.match(r"^https://github\.com/([^/]+)/([^/]+?)(?:\.git)?(?:/.*)?$", url.strip())
    return f"{match.group(1)}/{match.group(2)}" if match else None


def fetch_metrics(repo, gh, today):
    info = json.loads(gh(["api", f"repos/{repo}"]))
    since = (today - timedelta(days=MERGE_DAYS)).isoformat()
    merged = json.loads(gh(["api", f"search/issues?q=repo:{repo}+is:pr+is:merged+merged:>={since}"]))
    head = json.loads(gh(["api", f"repos/{repo}/commits/{info['default_branch']}"]))
    return {"stars": info["stargazers_count"], "forks": info["forks_count"], "language": info["language"],
            "archived": info["archived"], "fork": info["fork"], "pushed_at": info["pushed_at"],
            "default_branch": info["default_branch"], "merged_prs_90d": merged["total_count"],
            "commit": head["sha"]}


def _reason(row, today):
    m = row["metrics"]
    if not row["multi_turn_agent"]:
        return "not a multi-turn agent"
    if "error" in m:
        return "metrics error"
    if m["archived"]:
        return "archived"
    if m["fork"]:
        return "fork"
    if m["language"] not in LANGUAGES:
        return f"language {m['language']}"
    pushed = datetime.fromisoformat(m["pushed_at"].replace("Z", "+00:00")).date()
    if (today - pushed).days > PUSH_DAYS:
        return f"no push in {PUSH_DAYS} days"
    if m["merged_prs_90d"] < 1:
        return f"no merged PR in {MERGE_DAYS} days"
    return None


def select_harnesses(rows, today, n=30):
    unique = {}
    for row in rows:
        unique.setdefault(row["repo"].lower(), row)
    eligible, excluded = [], []
    for row in unique.values():
        reason = _reason(row, today)
        (excluded.append({**row, "excluded_reason": reason}) if reason else eligible.append(row))
    eligible.sort(key=lambda r: r["metrics"]["stars"], reverse=True)
    excluded += [{**r, "excluded_reason": f"below top {n} by stars"} for r in eligible[n:]]
    return eligible[:n], excluded


def select_tiered(rows, today, n_large=30, n_mid=30, mid_range=MID_RANGE):
    large, rest = select_harnesses(rows, today, n_large)
    low, high = mid_range
    eligible = [{k: v for k, v in r.items() if k != "excluded_reason"}
                for r in rest if r["excluded_reason"].startswith("below top")]
    excluded = [r for r in rest if not r["excluded_reason"].startswith("below top")]
    in_band = [r for r in eligible if low <= r["metrics"]["stars"] < high]
    excluded += [{**r, "excluded_reason": f"outside mid star range {low}-{high}"}
                 for r in eligible if r not in in_band]
    mid = in_band[:n_mid]
    excluded += [{**r, "excluded_reason": f"below top {n_mid} mid by stars"} for r in in_band[n_mid:]]
    return [{**r, "tier": "large"} for r in large] + [{**r, "tier": "mid"} for r in mid], excluded


def write_selection(selected, excluded, case_repos, harness_path, doc_path, today):
    lowered = {r.lower() for r in case_repos}
    entries = [{"name": r["repo"].lower().replace("/", "__"), "title": r["name"], "tier": r.get("tier", "large"),
                "url": f"https://github.com/{r['repo']}.git", "repo": r["repo"], "commit": r["metrics"]["commit"],
                "language": r["metrics"]["language"], "stars": r["metrics"]["stars"],
                "forks": r["metrics"]["forks"], "merged_prs_90d": r["metrics"]["merged_prs_90d"],
                "case_source": r["repo"].lower() in lowered} for r in selected]
    Path(harness_path).write_text(json.dumps(entries, indent=2) + "\n")
    lines = [f"# Harness selection ({today.isoformat()})", "", "## Criteria", ""]
    lines += [f"{i}. {c}" for i, c in enumerate(CRITERIA, 1)]
    lines += ["", f"## Selected ({len(entries)})", "", "| # | Tier | Repository | Language | Stars | Merged PRs (90d) | Case source |",
              "|---|---|---|---|---|---|---|"]
    lines += [f"| {i} | {e['tier']} | {e['repo']} | {e['language']} | {e['stars']} | {e['merged_prs_90d']} | "
              f"{'yes' if e['case_source'] else ''} |" for i, e in enumerate(entries, 1)]
    lines += ["", f"## Excluded ({len(excluded)})", "", "| Repository | Reason |", "|---|---|"]
    lines += [f"| {r['repo']} | {r['excluded_reason']} |"
              for r in sorted(excluded, key=lambda r: (r["excluded_reason"], r["repo"]))]
    Path(doc_path).write_text("\n".join(lines) + "\n")


def build_harness_list(gh, today, binaries=None, n=30, root=ROOT):
    root = Path(root)
    session = root / "runs" / "harnesses" / "research"
    metas = [json.loads(p.read_text()) for p in (root / "knowledge" / "cases").glob("*/meta.json")]
    case_repos = {m["repo"] for m in metas if m.get("repo")}
    first = ask("codex", harness_research_prompt(case_repos), HARNESS_RESEARCH_SCHEMA, session,
                session.parent, 1800, web_search=True, binaries=binaries)
    seen = {repo_from_url(c["url"]) for c in first["candidates"]} - {None}
    mid = ask("codex", harness_research_prompt(case_repos, MID_RANGE, seen), HARNESS_RESEARCH_SCHEMA,
              session.parent / "research-mid", session.parent, 1800, web_search=True, binaries=binaries)
    rows = []
    for candidate in first["candidates"] + mid["candidates"]:
        repo = repo_from_url(candidate["url"])
        if repo is None:
            continue
        try:
            metrics = fetch_metrics(repo, gh, today)
        except GH_ERRORS as error:
            metrics = {"error": f"{error.__class__.__name__}: {error}"}
        rows.append({**candidate, "repo": repo, "metrics": metrics})
    selected, excluded = select_tiered(rows, today, n, n)
    (session / "rows.json").write_text(json.dumps(rows, indent=2) + "\n")
    write_selection(selected, excluded, case_repos, root / "harnesses.json",
                    root / "docs" / "harness-selection.md", today)
    return {"selected": len(selected), "large": sum(r["tier"] == "large" for r in selected),
            "mid": sum(r["tier"] == "mid" for r in selected), "excluded": len(excluded)}
