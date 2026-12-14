"""What a finished step or harness produced, read back from its files: one-line step details for progress
displays, and the per-candidate outcome list for summaries and the findings ledger."""

import json
from pathlib import Path

STAGE_FILES = ("triage", "verify", "repro", "measure", "recheck")


def _load(path, default):
    path = Path(path)
    return json.loads(path.read_text()) if path.exists() else default


def stage_rows(out):
    """candidate id -> {stage: row}."""
    rows = {}
    for stage in STAGE_FILES:
        for row in _load(Path(out) / f"{stage}.json", []):
            rows.setdefault(row["candidate"], {})[stage] = row
    return rows


def step_detail(out, step):
    """Counts a progress row shows once a step is done."""
    out = Path(out)
    if step in STAGE_FILES:
        rows = _load(out / f"{step}.json", [])
        if step == "triage":
            return {"candidates": len(rows), "upstream_hits": sum(len(r["upstream_hits"]) for r in rows)}
        if step == "verify":
            return {"keep": sum(r["verdict"] == "keep" for r in rows),
                    "reject": sum(r["verdict"] == "reject" for r in rows)}
        if step == "repro":
            return {"reproduced": sum(r["reproduced"] == "yes" for r in rows), "total": len(rows)}
        if step == "recheck":
            return {"still_present": sum(r["verdict"] == "still present" for r in rows), "total": len(rows)}
        measured = [r for r in rows if r["status"] == "measured"]
        return {"measured": len(measured), "weighted_delta": round(sum(r["weighted_delta"] for r in measured), 1),
                "cost_usd": round(sum(sum(r["cost_usd"].values()) for r in measured), 4)}
    candidates = _load(out / step / "candidates.json", [])
    return {"candidates": sum(c["rung"] == 0 for c in candidates), "unverified": sum(c["rung"] != 0 for c in candidates)}


def outcome(candidate, rows):
    """confirmed (measured) > reproduced > kept > rejected > unverified, with the evidence for each."""
    verify, repro, measure = rows.get("verify"), rows.get("repro"), rows.get("measure")
    recheck = rows.get("recheck")
    from hopt.headlines import load, shorten
    title = candidate["finding"]["title"]
    item = {"id": candidate["id"], "title": title, "kind": candidate["finding"]["kind"], "status": "unverified",
            "headline": (verify or {}).get("headline") or load().get(title) or shorten(title)}
    if verify:
        item.update(status="kept" if verify["verdict"] == "keep" else "rejected", reason=verify["reason"],
                    upstream=verify["upstream"], upstream_ref=verify["upstream_ref"], reachable=verify["reachable"],
                    intended=verify["intended"], mechanism=verify["mechanism_holds"])
    if repro:
        item["reproduced"] = repro["reproduced"]
        item["test_files"] = repro["test_files"]
        if repro.get("default_check"):
            item["defaults"] = repro["default_check"]["verdict"]
        if repro["reproduced"] == "yes":
            item["status"] = "reproduced"
    if recheck:
        item.update(recheck=recheck["verdict"], head=recheck["head"])
    if measure and measure["status"] == "measured":
        item.update(totals=measure["totals"], weighted_delta=measure["weighted_delta"], model=measure["model"],
                    weighted=measure.get("weighted"))
        value, quality = measure.get("value"), measure.get("quality")
        if value:
            item.update(value=value["verdict"], breakeven=value["breakeven_request"])
        if quality:
            item["quality"] = quality.get("equivalent")
        if value and value["verdict"] in ("net_loss", "negligible"):
            item.update(status="rejected", reason=f"measured {value['verdict'].replace('_', ' ')}")
        elif quality and quality.get("equivalent") is False:
            item.update(status="rejected", reason=f"changes answers: {quality.get('why')}")
        elif quality and quality.get("equivalent") is None:
            item.update(status="reproduced", measure_note=f"answer check inconclusive: {quality.get('why')}")
        else:
            item["status"] = "confirmed"
    elif measure:
        item["measure_note"] = measure.get("reason")
    return item


RANK = {"confirmed": 0, "reproduced": 1, "kept": 2, "unverified": 3, "rejected": 4}


def harness_outcomes(out, mode="single"):
    from hopt.triage import final_candidates
    out = Path(out)
    if not (out / mode / "candidates.json").exists():
        return []
    rows = stage_rows(out)
    items = [outcome(c, rows.get(c["id"], {})) for c in final_candidates(out, mode)]
    return sorted(items, key=lambda i: (RANK[i["status"]], -(i.get("weighted_delta") or 0)))
