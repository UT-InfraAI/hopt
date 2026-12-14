"""Build the RQ2 evaluation set (fixed cache defects at their pre-fix commits) from knowledge/cases.

Labels are hand-assigned from each case's title and mechanism.
Usage: python3 knowledge/rq2/build.py  (needs `gh` for fix dates and parent checks)"""

import glob
import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CUTOFF = "2026-07-01"  # detector model (Opus 5.5) knowledge cutoff is June 2026

DEFECT, OPPORTUNITY = "defect", "opportunity"
LABELS = {
    # Existing behaviour breaks or wastes reuse: a detector should flag the pre-fix code.
    "CASE-001": DEFECT, "CASE-003": DEFECT, "CASE-004": DEFECT, "CASE-007": DEFECT, "CASE-008": DEFECT,
    "CASE-010": DEFECT, "CASE-014": DEFECT, "CASE-015": DEFECT, "CASE-016": DEFECT, "CASE-017": DEFECT,
    "CASE-018": DEFECT, "CASE-020": DEFECT, "CASE-026": DEFECT, "CASE-027": DEFECT, "CASE-030": DEFECT,
    "CASE-031": DEFECT, "CASE-101": DEFECT, "CASE-102": DEFECT, "CASE-103": DEFECT, "CASE-108": DEFECT,
    "CASE-109": DEFECT, "CASE-111": DEFECT, "CASE-112": DEFECT, "CASE-113": DEFECT, "CASE-114": DEFECT,
    "CASE-115": DEFECT, "CASE-116": DEFECT, "CASE-117": DEFECT, "CASE-118": DEFECT, "CASE-119": DEFECT,
    "CASE-120": DEFECT, "CASE-121": DEFECT,
    # Working-as-designed code that a workflow change makes cheaper.
    "CASE-006": OPPORTUNITY, "CASE-009": OPPORTUNITY, "CASE-012": OPPORTUNITY, "CASE-013": OPPORTUNITY,
    "CASE-024": OPPORTUNITY, "CASE-025": OPPORTUNITY, "CASE-029": OPPORTUNITY, "CASE-104": OPPORTUNITY,
}
EXCLUDED = {
    "CASE-002": "merged into a feature branch, not the default branch",
    "CASE-005": "engineering report without a public diff",
    "CASE-019": "closed unmerged",
    "CASE-022": "reverted the next day",
    "CASE-011": "new tool-discovery feature across 60 files; no single pre-fix defect",
    "CASE-034": "provider-aware planner rewrite across 39 files; no single pre-fix defect",
    "CASE-105": "new Gemini explicit-cache feature",
    "CASE-106": "repairs the feature added by CASE-105",
    "CASE-107": "new Gemini prefix-reuse feature across 34 files",
    "CASE-122": "new structured-instruction API across 30 files",
    "CASE-123": "new OpenRouter cache-point support",
    "CASE-124": "exposes settings; nothing was broken",
    "CASE-035": "exposes new TTL options; nothing was broken",
    "CASE-110": "new cache-key policy API",
    "CASE-021": "new cache-key routing policy across two releases",
    "CASE-023": "warmer request correctness (one-token loop), not reuse",
    "CASE-028": "API error on fallback routes, not reuse",
    "CASE-032": "API error on an unsupported endpoint, not reuse",
    "CASE-033": "request validation warnings, not reuse",
}


def size(files):
    src = sum(1 for f in files if not f.get("is_test"))
    return "localized" if src <= 3 else "medium" if src <= 10 else "broad"


def commit(repo, sha):
    raw = subprocess.run(["gh", "api", f"repos/{repo}/commits/{sha}", "--jq",
                          "{parents: [.parents[].sha], date: .commit.committer.date}"],
                         capture_output=True, text=True, check=True).stdout
    return json.loads(raw)


def entry(row):
    """A sweep harness entry that checks out the pre-fix commit with evaluation-mode leakage controls."""
    number = re.search(r"/pull/(\d+)", row["url"])
    return {"name": f"{row['case_id'].lower()}__{row['repo'].lower().replace('/', '__')}",
            "repo": row["repo"], "url": f"https://github.com/{row['repo']}.git", "commit": row["pre_fix_commit"],
            "language": row["language"], "case_source": True,
            "eval": {"case_id": row["case_id"], "before": row["pre_fix_date"],
                     "hide_numbers": [int(number.group(1))] if number else [], "through": "verify"}}


def main():
    metas = {m["case_id"]: m for m in (json.loads(Path(f).read_text())
                                       for f in glob.glob(str(ROOT / "knowledge/cases/*/meta.json")))}
    assert set(LABELS) | set(EXCLUDED) == set(metas), set(metas) - set(LABELS) - set(EXCLUDED)
    known = {h["repo"].lower(): h.get("language") for h in json.loads((ROOT / "harnesses.json").read_text())}
    rows = []
    for case_id in sorted(LABELS):
        m = metas[case_id]
        fix = commit(m["repo"], m["fix_commit"])
        date, parent_ok = fix["date"][:10], m["pre_fix_commit"] in fix["parents"]
        pre_date = commit(m["repo"], m["pre_fix_commit"])["date"][:10]
        rows.append({"case_id": case_id, "label": LABELS[case_id], "repo": m["repo"], "url": m["url"],
                     "pre_fix_commit": m["pre_fix_commit"], "fix_commit": m["fix_commit"], "fixed_on": date, "pre_fix_date": pre_date,
                     "pre_fix_is_parent": parent_ok, "post_cutoff": date >= CUTOFF, "size": size(m["files"]),
                     "fix_files": [f["path"] for f in m["files"] if not f.get("is_test")],
                     "language": m.get("language") or known.get(m["repo"].lower())})
    out = {"cutoff": CUTOFF, "cases": rows,
           "excluded": [{"case_id": k, "reason": v} for k, v in sorted(EXCLUDED.items())]}
    (ROOT / "knowledge/rq2/eval-set.json").write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n")
    core = [entry(r) for r in rows if r["post_cutoff"] and r["pre_fix_is_parent"]]
    (ROOT / "knowledge/rq2/harnesses-core.json").write_text(json.dumps(core, indent=1) + "\n")
    return out


if __name__ == "__main__":
    out = main()
    for r in out["cases"]:
        print(r["case_id"], r["label"], r["repo"], r["fixed_on"], "post" if r["post_cutoff"] else "pre",
              r["size"], "" if r["pre_fix_is_parent"] else "PARENT-MISMATCH", r["language"])
