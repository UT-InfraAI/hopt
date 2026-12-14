"""Per-harness knowledge view that hides the target repository's own past fixes."""

import copy
import json
from pathlib import Path
import re
import shutil


def own_cases(cases_dir, repo):
    if not repo:
        return []
    metas = [json.loads(p.read_text()) for p in sorted(Path(cases_dir).glob("*/meta.json"))]
    return [m for m in metas if (m.get("repo") or "").lower() == repo.lower()]


def library_case(case_id, cases_dir):
    """The library case behind an evaluation case: a CASE-id as is, or "repo#number" matched by its PR URL."""
    if case_id.startswith("CASE-"):
        return case_id
    name, _, number = case_id.rpartition("#")
    for path in sorted(Path(cases_dir).glob("*/meta.json")):
        meta = json.loads(path.read_text())
        if (meta.get("repo") or "").lower().split("/")[-1] == name.lower() \
                and (meta.get("url") or "").rstrip("/").endswith(f"/pull/{number}"):
            return meta["case_id"]
    return None


def _filter_cases_md(text, hidden, urls=()):
    # A case can also be cited in another rule, a transfer table or a footnote.
    references = {ref.casefold() for ref in (*hidden, *urls) if ref}
    out, skipping = [], False
    for line in text.splitlines(keepends=True):
        heading = re.match(r"^(#{2,3}) ", line)
        if heading:
            skipping = line.startswith("### ") and any(line.startswith(f"### {h}.") for h in hidden)
        folded = line.casefold()
        if skipping or any(ref in folded for ref in references):
            continue
        out.append(line)
    return "".join(out)


def blind_view(knowledge, rulebook, repo, view, evaluation=False, target=None):
    """Build view/{cases,cases.md} without repo's own cases; return (view, rulebook copy, hidden metas).

    evaluation: the checkout is a pre-fix commit whose fix must be rediscovered, so the prompt must not
    name the fixes, and rules learned only from the hidden cases are dropped (they would be the answer).
    target: the library case under evaluation. Every rule it supports is dropped, even one other cases also
    support, because the rule's wording was learned from that very fix."""
    knowledge, view = Path(knowledge), Path(view)
    hidden = own_cases(knowledge / "cases", repo)
    hidden_ids = {m["case_id"] for m in hidden}
    if view.exists():
        shutil.rmtree(view)
    (view / "cases").mkdir(parents=True)
    for folder in sorted((knowledge / "cases").iterdir()):
        if folder.is_dir() and folder.name not in hidden_ids:
            shutil.copytree(folder, view / "cases" / folder.name)
    source_md = knowledge / "cases.md"
    text = source_md.read_text() if source_md.exists() else ""
    book = copy.deepcopy(rulebook)
    learned = {r["id"] for r in book["rules"] if target and target in r.get("supporting_case_ids", [])}
    for rule in book["rules"]:
        rule["supporting_case_ids"] = [c for c in rule.get("supporting_case_ids", []) if c not in hidden_ids]
        rule["supporting_sources"] = [s for s in rule.get("supporting_sources", []) if s["case_id"] not in hidden_ids]
        for case_id in hidden_ids:
            rule.get("evidence_roles", {}).pop(case_id, None)
    dropped = set()
    if evaluation:
        dropped = learned | {r["id"] for r in book["rules"] if hidden_ids and not r["supporting_case_ids"]}
        book["rules"] = [r for r in book["rules"] if r["id"] not in dropped]
    else:
        book["target_fixed"] = [m.get("title") or m.get("url") or m["case_id"] for m in hidden]
    (view / "cases.md").write_text(_filter_cases_md(text, hidden_ids | dropped, [m.get("url") for m in hidden]))
    return view, book, hidden
