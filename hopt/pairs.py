"""One verification report for a capture pair, from any session: isolation, then the live saving.

A folder holds bug-N.json and fixed-N.json (optionally bug-N.headers.json, betas.json and labels.json, which names
each request, e.g. {"bug": ["main", "fork", ...], "fixed": [...]}). The report says which requests differ and where
(repro.pair_diff), the measured saving overall and per label, its bound, and the basis it was measured on.

A scripted mock (hopt/kit/qwen/mock.mjs) writes req-NNN.json, req-NNN.headers.json and kinds.tsv per run; --from packs
a bug run and a fixed run into FOLDER first. A label is the kind up to its first "-" (main-T1-0 -> main).

Usage: python3 -m hopt.pairs FOLDER [--from BUG_RUN FIXED_RUN] [--key-file PATH] [--wire anthropic-messages]"""

import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil

from hopt import measure
from hopt.repro import pair_diff

FIELDS = ("input", "write", "read", "output")
SIDE_FILES = ("labels.json", "conditions.json", "betas.json")



def pack(bug_run, fixed_run, folder):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    labels = {}
    for arm, run in (("bug", Path(bug_run)), ("fixed", Path(fixed_run))):
        # req-2 before req-10: kinds.tsv labels the requests in the order they were sent
        requests = sorted((p for p in run.glob("req-*.json") if re.fullmatch(r"req-\d+\.json", p.name)),
                          key=lambda p: int(p.stem.split("-")[1]))
        for i, path in enumerate(requests, 1):
            shutil.copy(path, folder / f"{arm}-{i}.json")
            if path.with_suffix(".headers.json").exists():
                shutil.copy(path.with_suffix(".headers.json"), folder / f"{arm}-{i}.headers.json")
        kinds = run / "kinds.tsv"
        if kinds.exists():
            labels[arm] = [line.split("\t")[1].split("-")[0] for line in kinds.read_text().splitlines() if line]
    if labels:
        (folder / "labels.json").write_text(json.dumps(labels) + "\n")
    return folder


def by_label(rows, labels):
    if not isinstance(labels, dict) or not all(isinstance(labels.get(arm), list) for arm in ("bug", "fixed")):
        return {}
    out = {}
    for arm in ("bug", "fixed"):
        for label, row in zip(labels[arm], rows[arm]):
            if not isinstance(label, str):
                continue
            slot = out.setdefault(label, {}).setdefault(arm, dict.fromkeys(FIELDS, 0))
            for field in FIELDS:
                slot[field] += row[field]
            if row.get("write_1h"):  # the one-hour share of write, weighed at its own price (measure.weighted)
                slot["write_1h"] = slot.get("write_1h", 0) + row["write_1h"]
    for arms in out.values():
        if "bug" not in arms or "fixed" not in arms:
            arms["saving_pct"] = None
            continue
        w = {arm: measure.weighted(arms[arm]) for arm in ("bug", "fixed")}
        arms["saving_pct"] = round(100 * (w["bug"] - w["fixed"]) / w["bug"], 1) if w["bug"] else None
    return out


def _safe_by_label(rows, path):
    if not path.exists():
        return {}
    try:
        return by_label(rows, json.loads(path.read_text()))
    except (OSError, ValueError, TypeError, KeyError):
        return {}


def _identity(folder, wire, post, paid):
    files = measure.replay_files(folder)
    counts = {arm: sum(bool(re.fullmatch(rf"{arm}-\d+\.json", name)) for name in files) for arm in ("bug", "fixed")}
    return {"captures": {"sha256": measure.replay_digest(folder), "files": files, "counts": counts},
            "wire_format": wire, "models": list(measure.REPLAY_MODELS or ()),
            "fallback_model": measure.REPLAY_FALLBACK, "paid": bool(paid),
            "transport": measure.ledger_state(post)["transport"],
            "upstream": getattr(post, "provider_endpoint", getattr(post, "upstream", None))}


def replay_identity(folder, wire="anthropic-messages", post=None, paid=True):
    """Exact input bytes and replay settings. A durable outcome is reused only when this identity matches."""
    return _identity(Path(folder), wire, post, paid)


def _archive_report(folder, path):
    """Keep a superseded durable outcome instead of overwriting evidence."""
    history = Path(folder) / "replay-outcomes"
    history.mkdir(parents=True, exist_ok=True)
    data = Path(path).read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    (history / f"pairs-report-{digest[:16]}.json").write_bytes(data)


def saved_outcome(folder, wire="anthropic-messages", post=None, paid=True, extra=()):
    """(report, state): a durable pairs outcome in this folder or an explicitly named legacy location.
    state is match (exact identity), legacy (no stored identity), mismatch, unreadable or absent. Only a report with
    a measurement is a completed outcome; an isolation-only or deferred report is not reused as one."""
    current = _identity(Path(folder), wire, post, paid)
    for location in (Path(folder), *(Path(p) for p in extra)):
        path = location / "pairs-report.json"
        if not path.exists():
            continue
        try:
            report = json.loads(path.read_text())
        except ValueError:
            return None, {"state": "unreadable", "path": str(path)}
        if report.get("measurement") is None:
            continue
        stored = report.get("replay_identity")
        if stored is None:
            return report, {"state": "legacy", "path": str(path)}
        if stored == current:
            return report, {"state": "match", "path": str(path)}
        return None, {"state": "mismatch", "path": str(path), "identity": stored}
    return None, {"state": "absent"}


def deferral_state(state):
    """The shared proof for a refused replay. Verified zero-forward may be retried without reconciliation;
    partial/unknown may not. BudgetDeferred alone proves neither."""
    return measure.deferral_state(state)


def _write_report(folder, report):
    folder = Path(folder)
    pending = folder / "pairs-report.json.tmp"
    pending.write_text(json.dumps(report, indent=1) + "\n")
    pending.replace(folder / "pairs-report.json")


def check(folder, key=None, post=measure.post_json, wire="anthropic-messages", kept=None):
    """kept: generations an earlier replay of these bytes measured, which this one reuses (measure.measure_pair)."""
    folder = Path(folder)
    paid = key is not None
    identity = _identity(folder, wire, post, paid)
    saved, state = saved_outcome(folder, wire, post, paid)
    if saved is not None:
        if state["state"] == "match":
            return saved  # the exact inputs and settings already have a durable outcome: never pay twice
        if not paid:  # an isolation-only pass must not overwrite a measured one
            return saved
    if not paid and state["state"] in ("mismatch", "legacy", "unreadable") and state.get("path"):
        # A measured outcome for other bytes still exists; never erase it with an isolation-only report.
        try:
            return json.loads(Path(state["path"]).read_text())
        except ValueError:
            pass
    if (folder / "pairs-report.json").exists():
        _archive_report(folder, folder / "pairs-report.json")  # preserve refusals too before a proven-safe retry
    report = {"isolation": pair_diff(folder, wire)}
    accounting = {"transport": measure.ledger_state(post)["transport"]}
    if paid and report["isolation"]["comparable"]:
        from hopt.meter import BudgetDeferred
        before = measure.ledger_state(post)
        try:
            result = measure.measure_pair(folder, key, post, wire, kept=kept) if kept else \
                measure.measure_pair(folder, key, post, wire)
        except BudgetDeferred as error:
            # Retain the refusal and its request accounting; if any request was forwarded this is partial spend.
            delta = measure.ledger_delta(before)
            deferred = {"isolation": report["isolation"], "replay_identity": identity,
                        "request_accounting": {**delta, **before}, "replay_status": "deferred",
                        "deferred": f"{type(error).__name__}: {error}"}
            _write_report(folder, deferred)
            raise
        labels_file = folder / "labels.json"
        report["measurement"] = result
        report["by_label"] = _safe_by_label(result["rows"], labels_file)
        conditions_file = folder / "conditions.json"  # which condition each request ran under (warm, cold cache, ...)
        report["by_condition"] = _safe_by_label(result["rows"], conditions_file)
        report["bound"] = result["bound"]
        report["basis"] = {"model": result["model"], "paired": True, "requests": len(result["rows"]["bug"]),
                           "thinking_kept": result["thinking"] is not None,
                           "row_requests": {arm: [p.name for p in measure.captures(folder, arm)]
                                            for arm in ("bug", "fixed")},
                           "row_indexing": "measurement.rows[arm][i] matches row_requests[arm][i], zero-based",
                           "padding_convention": "rows, totals and weighted counts exclude calibrated pad_tokens; cost_usd includes replay padding",
                           "cold_cache_control": "Usage rows do not establish cold-cache control; retain the workload/replay control limitations"}
        accounting = {**measure.ledger_delta(before), **before}
        report["replay_status"] = "measured"
    else:
        report["replay_status"] = "not-comparable" if paid else "not-paid"
    report["replay_identity"] = identity
    report["request_accounting"] = accounting
    _write_report(folder, report)
    return report



def summary(report):
    iso = report["isolation"]
    lines = [f"Requests: bug {iso['counts']['bug']}, fixed {iso['counts']['fixed']}"
             + ("" if iso["comparable"] else " (not comparable)"),
             f"Identical: {iso['identical']}; differing: {len(iso['differing'])}"]
    for row in iso["differing"]:
        where = ", ".join([*row["params"], *(b["where"] for b in row["blocks"][:3])])
        lines.append(f"  request {row['request']}: {where or 'block count or markers'}")
    if "measurement" in report:
        lines.append(report["measurement"]["summary"] + (f" ({report['bound']} bound)" if report["bound"] else ""))
        lines += [f"  {label}: {arms['saving_pct']}%" for label, arms in report["by_label"].items()]
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python3 -m hopt.pairs", description=__doc__.splitlines()[0])
    parser.add_argument("folder", type=Path)
    parser.add_argument("--from", dest="runs", nargs=2, type=Path, metavar=("BUG_RUN", "FIXED_RUN"),
                        help="pack two mock capture runs into FOLDER first")
    parser.add_argument("--key-file", type=Path, help="measure live; without it only isolation is checked")
    parser.add_argument("--wire", default="anthropic-messages")
    args = parser.parse_args(argv)
    key = args.key_file.read_text().strip() if args.key_file else None
    if args.runs:
        pack(*args.runs, args.folder)
    print(summary(check(args.folder, key, wire=args.wire)))


if __name__ == "__main__":
    main()
