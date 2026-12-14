"""Append-only evidence records for the investigation loop.

Observations (what a capture or measurement showed) stay separate from interpretations (hypotheses, reviews).
A correction supersedes an earlier record without rewriting it. Every record carries its scope, so reuse in
another round or harness can check whether it still applies."""

import json
from pathlib import Path
import time

TYPES = ("observation", "hypothesis", "variant", "failure", "correction", "question")
FAILURE_CLASSES = ("counterexample", "unreached-trigger", "infrastructure")
LINKS = ("supports", "consumed", "parent", "supersedes", "about")


class Batch:
    """An explicit in-memory graph; append never writes a file when given this object."""
    def __init__(self, raw=b''):
        self.rows = [json.loads(line) for line in raw.splitlines() if line.strip()]
        self.tail = bytearray()

    def append(self, kind, body, **kwargs):
        row = _record(self.rows, kind, body, **kwargs)
        if hasattr(self, 'operation_key'):
            row['ingestion_key'] = self.operation_key
        self.rows.append(row)
        self.tail.extend((json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n").encode())
        return row


def load(path):
    if isinstance(path, Batch):
        return list(path.rows)
    path = Path(path)
    if (path.parent / '.ingestion').exists() and path.name == 'records.jsonl':
        from hopt.ingestion_journal import Journal
        raw = Journal(path.parent).snapshot()['records_bytes']
        return [json.loads(line) for line in raw.splitlines()]
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _record(existing, kind, body, *, round=0, assignment=None, scope=None, links=None, origin=None):
    known = {r['id'] for r in existing}
    links = {k: list(v) for k, v in (links or {}).items() if v}
    if kind not in TYPES:
        raise ValueError(f"Unknown record type {kind!r}")
    if set(links) - set(LINKS):
        raise ValueError(f"Unknown link kinds {sorted(set(links) - set(LINKS))}")
    missing = sorted({i for ids in links.values() for i in ids} - known)
    if missing:
        raise ValueError(f"Links name records that do not exist: {missing}")
    if kind == 'failure' and body.get('class') not in FAILURE_CLASSES:
        raise ValueError(f"A failure needs a class from {FAILURE_CLASSES}")
    if kind == 'correction' and not links.get('supersedes'):
        raise ValueError("A correction must name the record it supersedes")
    return {'id': f'R{len(existing) + 1}', 'type': kind, 'round': round, 'assignment': assignment,
            'scope': scope or {}, 'body': body, 'links': links, 'origin': origin, 'created_at': time.time()}


def append(path, kind, body, **kwargs):
    if isinstance(path, Batch):
        return path.append(kind, body, **kwargs)
    from hopt.ingestion_journal import Journal, atomic_write, read_file, safe
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.name == 'records.jsonl' and (path.parent / '.ingestion').exists():
        store = Journal(path.parent)
        with store.locked():
            for pending in store.pending():
                store._publish(pending)
            raw = read_file(safe(store.root, path.name)) or b''
            batch = Batch(raw)
            row = batch.append(kind, body, **kwargs)
            atomic_write(path, raw + bytes(batch.tail))
            return row
    if path.name == 'records.jsonl' and any((path.parent / name).exists() for name in ('state.json', 'investigation.json')):
        from hopt.ingestion_journal import Conflict
        raise Conflict('legacy investigation needs explicit reconciliation before appending')
    row = _record(load(path), kind, body, **kwargs)
    with path.open('a') as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + '\n')
    return row


def superseded(recs):
    """{superseded id: id of the correction that supersedes it}."""
    return {old: r["id"] for r in recs if r["type"] == "correction" for old in r["links"].get("supersedes", [])}


def obligations(recs):
    """Sibling variants (same parent) that have not yet been checked against a counterexample to one of them.
    Only counterexamples oblige: an infrastructure failure or an unreached trigger says nothing about siblings."""
    parents = {r["id"]: set(r["links"].get("parent", [])) for r in recs if r["type"] == "variant"}
    open_ = []
    for failure in recs:
        if failure["type"] != "failure" or failure["body"].get("class") != "counterexample":
            continue
        for variant in failure["links"].get("about", []):
            for sibling, its_parents in parents.items():
                if sibling == variant or not its_parents & parents.get(variant, set()):
                    continue
                answered = any(sibling in r["links"].get("about", []) and failure["id"] in r["links"].get("consumed", [])
                               for r in recs if r["type"] != "failure" or r["body"].get("class") == "counterexample")
                if not answered:
                    open_.append({"variant": sibling, "counterexample": failure["id"]})
    return open_


def _line(record, replaced):
    body = record["body"]
    summary = str(body.get("summary") or json.dumps(body, ensure_ascii=False))[:300]
    extra = [f"class={body['class']}"] if record["type"] == "failure" else []
    extra += [f"verdict={body['verdict']}"] if body.get("verdict") else []
    extra += [f"{k}={v}" for k, v in record["scope"].items() if k in ("scenario", "config", "revision")]
    links = "; ".join(f"{k} {', '.join(v)}" for k, v in record["links"].items())
    files = [str(f) for k in ("patch", "requests", "files") if body.get(k)
             for f in (body[k] if isinstance(body[k], list) else [body[k]])]
    parts = [f"{record['id']} {record['type']}", f"[{' '.join(extra)}]" if extra else "", summary,
             f"({links})" if links else "", f"files: {', '.join(files)}" if files else "",
             f"(from {record['origin']})" if record.get("origin") else "",
             f"(superseded by {replaced[record['id']]})" if record["id"] in replaced else ""]
    return " ".join(p for p in parts if p)


ANCHORS = ("hypothesis", "variant", "failure")  # always shown: what later questions and their lineage refer to


def digest(recs, limit=40):
    """A bounded text view for an assignment prompt; the full records and their files stay on disk. Hypotheses,
    variants and failures always appear; the limit trims only the other records, oldest first."""
    replaced = superseded(recs)
    keep = {r["id"] for r in recs if r["type"] in ANCHORS} | {r["id"] for r in recs[-limit:]}
    shown = [r for r in recs if r["id"] in keep]
    head = [f"({len(recs) - len(shown)} earlier records omitted)"] if len(recs) > len(shown) else []
    pending = [f"OBLIGATION: variant {o['variant']} must be checked against counterexample {o['counterexample']}"
               for o in obligations(recs)]
    return "\n".join(head + [_line(r, replaced) for r in shown] + pending) or "(no records yet)"


def _json(path, default):
    return json.loads(path.read_text()) if path.exists() else default


def seed(path, run_dir, harness, origin=None):
    """Turn a saved hopt run (candidates, verify, repro, measure) into linked records. origin marks records
    imported from another harness as transferred evidence."""
    run_dir = Path(run_dir).resolve()  # agents read these files from another working directory
    candidates_file = next((run_dir / m / "candidates.json" for m in ("single+deep", "single")
                            if (run_dir / m / "candidates.json").exists()), run_dir / "single" / "candidates.json")
    candidates = {c["id"]: c for c in _json(candidates_file, [])}
    scope = {"harness": harness, "run": str(run_dir)}
    add = lambda kind, body, **links: append(path, kind, body, scope=scope, links=links, origin=origin)
    added, hypothesis, variant = [], {}, {}
    for row in _json(run_dir / "verify.json", []):
        finding = candidates.get(row["candidate"], {}).get("finding", {})
        record = add("hypothesis", {"summary": finding.get("title", row["candidate"]), "candidate": row["candidate"],
                                    "kind": finding.get("kind"), "mechanism": finding.get("mechanism"),
                                    "verdict": row.get("verdict"), "reason": row.get("reason"),
                                    "files": [str(candidates_file), str(run_dir / "verify.json")]})
        hypothesis[row["candidate"]] = record["id"]
        added.append(record)
    for row in _json(run_dir / "repro.json", []):
        supports = [hypothesis[row["candidate"]]] if row["candidate"] in hypothesis else []
        folder = run_dir / row["folder"]
        added.append(add("observation", {
            "summary": f"Reproduced: {row.get('reproduced')}. {row.get('scenario') or ''}".strip(),
            "reproduced": row.get("reproduced"), "wire_format": row.get("wire_format"),
            "prefix_check": (row.get("prefix_check") or {}).get("verdict"), "notes": row.get("notes"),
            "requests": str(folder / "requests")}, supports=supports))
        if (folder / "patch.diff").exists():
            record = add("variant", {"summary": row.get("fix_summary") or "saved fix",
                                     "patch": str(folder / "patch.diff"), "requests": str(folder / "requests")},
                         parent=supports)
            variant[row["candidate"]] = record["id"]
            added.append(record)
    for row in _json(run_dir / "measure.json", []):
        n = len((row.get("requests") or {}).get("bug", []))
        summary = (f"Measured {row['saving_pct']}% weighted input saving over {n} requests"
                   if row.get("status") == "measured" else f"Measurement {row.get('status')}: {row.get('reason')}")
        added.append(add("observation", {"summary": summary, "status": row.get("status"),
                                         "saving_pct": row.get("saving_pct"), "weighted": row.get("weighted"),
                                         "request_count": n, "files": [str(run_dir / "measure.json")]},
                         about=[variant[row["candidate"]]] if row["candidate"] in variant else []))
    return added
