"""Build the CacheLint-miss comparison set: the 24 labeled defects CacheLint's detector missed by design
(prefix-composition-and-rebuild 15, stateful-cross-turn-mutation 9), at their pre-fix commits.

Source data: CacheLint artifact pr_defects.jsonl (arXiv:2610.34817), which is not redistributed here.
Download pr_defects.jsonl from the CacheLint artifact and pass it with --input.
Usage: python3 knowledge/rq2/build_cachelint.py --input /path/to/pr_defects.jsonl  (needs `gh`)"""

import argparse
import json
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
MISSED = ("prefix-composition-and-rebuild", "stateful-cross-turn-mutation")
# A: not a reuse defect or not decidable from requests; B: ordinary multi-turn chat shows it;
# C1: needs a state common across harnesses; C2: needs a project-specific state.
STRATA = {
    "hermes-agent#17729": "A", "openclaw#13514": "A", "openclaw#28548": "A", "openclaw#67767": "A",
    "nanobot#1126": "B", "AutoGPT#12866": "B", "AutoGPT#12758": "B", "openclaw#59054": "B",
    "opencode#5550": "C1", "openclaw#35177": "C1", "goose#8739": "C1", "OpenHands#7781": "C1",
    "nanobot#3711": "C1", "openclaw#60691": "C1", "openclaw#58036": "C1", "openclaw#58038": "C1",
    "openclaw#60603": "C1", "hermes-agent#754": "C1", "openclaw#61236": "C1", "openclaw#61797": "C1",
    "openclaw#34794": "C1",
    "openclaw#48753": "C2", "openclaw#49237": "C2", "openclaw#64468": "C2",
}


def gh(path, jq=None):
    cmd = ["gh", "api", path]
    if jq:
        cmd += ["--jq", jq]
    return json.loads(subprocess.run(cmd, capture_output=True, text=True, check=True).stdout)


def _pr_data(row, pr_cache):
    cached = Path(pr_cache) / f"{row['repo']}-{row['num']}.json" if pr_cache else None
    if cached and cached.exists():
        return json.loads(cached.read_text())
    slug = row.get("full_name") or row.get("repo_slug")
    if not slug:
        raise ValueError(f"missing cached PR metadata at {cached} and no full_name in input row for {row['repo']}#{row['num']}")
    pr = gh(f"repos/{slug}/pulls/{row['num']}")
    files = json.loads(subprocess.run(["gh", "api", "--paginate", f"repos/{slug}/pulls/{row['num']}/files"],
                                      capture_output=True, text=True, check=True).stdout)
    return {"pr": pr, "files": files}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Build CacheLint-miss comparison metadata from pr_defects.jsonl.")
    parser.add_argument("--input", type=Path, required=True, help="Path to CacheLint pr_defects.jsonl (arXiv:2610.34817)")
    parser.add_argument("--pr-cache", type=Path, default=None, help="Optional directory of cached PR JSON responses")
    args = parser.parse_args(argv)

    rows = [json.loads(line) for line in args.input.read_text().splitlines() if line]
    missed = [r for r in rows if r["rc"] in MISSED]
    assert {f"{r['repo']}#{r['num']}" for r in missed} == set(STRATA), "strata and data disagree"
    cases, entries = [], []
    for r in missed:
        key = f"{r['repo']}#{r['num']}"
        bundle = _pr_data(r, args.pr_cache)
        pr = bundle["pr"]
        slug = pr["base"]["repo"]["full_name"]
        merge = pr["merge_commit_sha"]
        try:
            parent, source = gh(f"repos/{slug}/commits/{merge}", "{p: .parents[0].sha}")["p"], "merge-parent"
        except subprocess.CalledProcessError:  # merge commit no longer reachable: use the PR's base
            parent, source = pr["base"]["sha"], "pr-base"
        pre_date = gh(f"repos/{slug}/commits/{parent}", "{d: .commit.committer.date}")["d"][:10]
        language = gh(f"repos/{slug}", "{l: .language}")["l"]
        case = {"key": key, "stratum": STRATA[key], "rc": r["rc"], "repo": slug, "pr": r["num"],
                "url": pr["html_url"], "title": pr["title"], "merged_at": (pr["merged_at"] or "")[:10],
                "fix_commit": merge, "pre_fix_commit": parent, "pre_fix_source": source, "pre_fix_date": pre_date,
                "language": language, "note": r["note"], "fix_files": [f["filename"] for f in bundle["files"]]}
        cases.append(case)
        if case["stratum"] != "A":
            entries.append({"name": f"cl-{r['repo'].lower()}-{r['num']}", "repo": slug,
                            "url": f"https://github.com/{slug}.git", "commit": parent, "language": language,
                            "case_source": True,
                            "eval": {"case_id": key, "before": pre_date, "hide_numbers": [r["num"]],
                                     "through": "verify"}})
    (HERE / "cachelint-misses.json").write_text(json.dumps(cases, ensure_ascii=False, indent=1) + "\n")
    (HERE / "harnesses-cachelint.json").write_text(json.dumps(entries, indent=1) + "\n")
    return cases, entries


if __name__ == "__main__":
    cases, entries = main()
    for c in cases:
        print(c["stratum"], c["key"], c["repo"], c["merged_at"], c["language"], c["title"][:60])
    print(len(entries), "runnable")
