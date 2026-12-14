"""Case collection from GitHub, researched-case intake, and rulebook updates."""

import copy
import json
from pathlib import Path, PurePosixPath
import re
import subprocess

from hopt import ROOT
from hopt.agents import ask
from hopt.prompts import CASE_RESEARCH_SCHEMA, case_research_prompt

DIFF_ACCEPT = "Accept: application/vnd.github.diff"
SOURCE = re.compile(r"^https://github\.com/([^/]+/[^/]+)/(pull|commit)/([0-9A-Za-z]+)")
GH_ERRORS = (subprocess.CalledProcessError, json.JSONDecodeError, KeyError, IndexError, TypeError)


def default_gh(args):
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout


def parse_source(url):
    match = SOURCE.match(url)
    if not match:
        return None
    repo, kind, ref = match.groups()
    if kind == "pull":
        return {"kind": "pull", "repo": repo, "number": int(ref)} if ref.isdigit() else None
    return {"kind": "commit", "repo": repo, "sha": ref}


def is_test_path(path):
    parts = PurePosixPath(path).parts
    name = parts[-1] if parts else ""
    return (any(p in ("test", "tests", "__tests__") for p in parts[:-1]) or name.startswith("test_")
            or any(marker in name for marker in ("_test.", ".test.", ".spec.")))


def _files(raw):
    return [{"path": f["filename"], "additions": f["additions"], "deletions": f["deletions"],
             "is_test": is_test_path(f["filename"])} for f in raw]


def fetch_diff(url, gh=default_gh):
    """Fetch an upstream pull-request or commit diff on demand via gh."""
    source = parse_source(url or "")
    if source is None:
        return None
    repo = source["repo"]
    path = f"repos/{repo}/pulls/{source['number']}" if source["kind"] == "pull" else f"repos/{repo}/commits/{source['sha']}"
    return gh(["api", "-H", DIFF_ACCEPT, path])


def fetch_case(case_id, url, gh):
    source = parse_source(url)
    meta = {"case_id": case_id, "url": url, "repo": None, "kind": None, "fix_commit": None,
            "pre_fix_commit": None, "merged": None, "files": [], "has_test": False,
            "diff_lines": 0, "diff": None}
    if source is None:
        return meta
    repo = source["repo"]
    meta.update(repo=repo, kind=source["kind"])
    if source["kind"] == "pull":
        base = f"repos/{repo}/pulls/{source['number']}"
        pull = json.loads(gh(["api", base]))
        meta["merged"] = bool(pull["merged"])
        meta["files"] = _files(json.loads(gh(["api", "--paginate", f"{base}/files"])))
        meta["diff"] = gh(["api", "-H", DIFF_ACCEPT, base])
        if meta["merged"]:
            merge = pull["merge_commit_sha"]
            try:
                commit = json.loads(gh(["api", f"repos/{repo}/commits/{merge}"]))
                meta.update(fix_commit=merge, pre_fix_commit=commit["parents"][0]["sha"])
            except subprocess.CalledProcessError:
                meta.update(fix_commit=pull["head"]["sha"], pre_fix_commit=pull["base"]["sha"],
                            commit_note=f"merge commit {merge} unreachable; using PR head and base")
    else:
        path = f"repos/{repo}/commits/{source['sha']}"
        commit = json.loads(gh(["api", path]))
        meta.update(merged=True, fix_commit=source["sha"], pre_fix_commit=commit["parents"][0]["sha"],
                    files=_files(commit.get("files", [])))
        meta["diff"] = gh(["api", "-H", DIFF_ACCEPT, path])
    meta["has_test"] = any(f["is_test"] for f in meta["files"])
    meta["diff_lines"] = len(meta["diff"].splitlines())
    return meta


def write_case(meta, out):
    folder = out / meta["case_id"]
    folder.mkdir(parents=True, exist_ok=True)
    diff = meta.get("diff")
    if diff:
        (folder / "fix.diff").write_text(diff)
    record = {k: v for k, v in meta.items() if k != "diff"}
    (folder / "meta.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n")
    return record


def case_sources(rulebook):
    sources = {}
    for rule in rulebook["rules"]:
        for source in rule["supporting_sources"]:
            sources.setdefault(source["case_id"], source["primary_url"])
    return sources


def collect_cases(rulebook, out, gh):
    metas = []
    for case_id, url in case_sources(rulebook).items():
        existing = out / case_id / "meta.json"
        if existing.exists() and "error" not in json.loads(existing.read_text()):
            metas.append(json.loads(existing.read_text()))
            continue
        try:
            meta = fetch_case(case_id, url, gh)
        except GH_ERRORS as error:
            meta = {"case_id": case_id, "url": url, "error": f"{error.__class__.__name__}: {error}"}
        metas.append(write_case(meta, out))
    return metas


def source_key(url):
    source = parse_source(url)
    if source is None:
        return None
    return (source["repo"].lower(), source.get("number") or source.get("sha"))


def verify_new_cases(proposals, known_urls, gh, next_id):
    known = {source_key(u) for u in known_urls} - {None}
    accepted, rejected = [], []
    for proposal in proposals:
        key = source_key(proposal["url"])
        reason = None
        if key is None:
            reason = "not a GitHub pull or commit URL"
        elif key in known:
            reason = "already known"
        else:
            try:
                meta = fetch_case(f"CASE-{next_id:03d}", proposal["url"], gh)
            except GH_ERRORS as error:
                reason = f"gh lookup failed: {error.__class__.__name__}"
            else:
                if not meta["merged"]:
                    reason = "not merged"
        if reason:
            rejected.append({**proposal, "reason": reason})
            continue
        known.add(key)
        meta.update(title=proposal["title"], mechanism=proposal["mechanism"],
                    language=proposal["language"], rule_ids=proposal["rule_ids"],
                    proposed_rule=proposal["proposed_rule"], source="research")
        accepted.append(meta)
        next_id += 1
    return accepted, rejected


def apply_new_cases(rulebook, accepted):
    book = copy.deepcopy(rulebook)
    rules = {rule["id"]: rule for rule in book["rules"]}
    proposed = []
    for case in accepted:
        for rule_id in case["rule_ids"]:
            if rule_id in rules:
                rules[rule_id]["supporting_case_ids"].append(case["case_id"])
                rules[rule_id]["supporting_sources"].append(
                    {"case_id": case["case_id"], "primary_url": case["url"]})
        if case.get("proposed_rule"):
            proposed.append({"case_id": case["case_id"], "proposed_rule": case["proposed_rule"]})
    book["case_count"] = book.get("case_count", 0) + len(accepted)
    book["schema_version"] = "2.0"
    return book, proposed


def _next_case_id(cases_dir):
    numbers = [int(p.name.split("-")[1]) for p in cases_dir.glob("CASE-*") if p.name.split("-")[1].isdigit()]
    return max([100, *numbers]) + 1


def research_cases(out, gh, binaries=None, runs=None):
    out = Path(out)
    cases_dir = out / "cases"
    session = Path(runs or ROOT / "runs") / "knowledge" / "case-research"
    rulebook = json.loads((out / "rulebook.json").read_text())
    known = [json.loads(m.read_text()).get("url") for m in cases_dir.glob("*/meta.json")]
    known_urls = {u for u in known if u}
    result = ask("codex", case_research_prompt(rulebook, known_urls), CASE_RESEARCH_SCHEMA,
                 session, session.parent, 1800, web_search=True, binaries=binaries)
    accepted, rejected = verify_new_cases(result["cases"], known_urls, gh, _next_case_id(cases_dir))
    for meta in accepted:
        write_case(meta, cases_dir)
    book, proposed = apply_new_cases(rulebook, accepted)
    (out / "rulebook.json").write_text(json.dumps(book, ensure_ascii=False, indent=2) + "\n")
    for name, value in (("proposed-rules.json", proposed), ("research-rejected.json", rejected)):
        (out / name).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    return {"accepted": len(accepted), "rejected": len(rejected), "proposed_rules": len(proposed)}


def fetch_local_diffs(root=None, gh=default_gh, include_cachelint=False):
    """Download upstream fix diffs into local gitignored paths from case metadata URLs."""
    base = Path(root or ROOT) / "knowledge"
    fetched, skipped, failed = 0, 0, []
    for meta_path in sorted((base / "cases").glob("*/meta.json")):
        diff_path = meta_path.with_name("fix.diff")
        if diff_path.exists():
            skipped += 1
            continue
        meta = json.loads(meta_path.read_text())
        url = meta.get("url")
        if parse_source(url or "") is None:
            skipped += 1
            continue
        try:
            diff = fetch_diff(url, gh)
            if diff:
                diff_path.write_text(diff)
                fetched += 1
            else:
                skipped += 1
        except GH_ERRORS as error:
            failed.append((meta_path.parent.name, f"{error.__class__.__name__}: {error}"))
    if include_cachelint:
        misses = base / "rq2" / "cachelint-misses.json"
        out_dir = base / "rq2" / "cachelint-fixes"
        out_dir.mkdir(parents=True, exist_ok=True)
        for row in json.loads(misses.read_text()) if misses.exists() else []:
            repo_short, num = row["key"].split("#")
            diff_path = out_dir / f"{repo_short}-{num}.diff"
            if diff_path.exists():
                skipped += 1
                continue
            try:
                diff = fetch_diff(row.get("url"), gh)
                if diff:
                    diff_path.write_text(diff)
                    fetched += 1
                else:
                    skipped += 1
            except GH_ERRORS as error:
                failed.append((row["key"], f"{error.__class__.__name__}: {error}"))
    return {"fetched": fetched, "skipped": skipped, "failed": failed}


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Fetch upstream case diffs on demand via gh.")
    parser.add_argument("command", choices=["fetch-diffs"])
    parser.add_argument("--cachelint", action="store_true",
                        help="Also fetch diffs for knowledge/rq2/cachelint-misses.json")
    args = parser.parse_args()
    summary = fetch_local_diffs(include_cachelint=args.cachelint)
    print(json.dumps(summary, indent=2))
