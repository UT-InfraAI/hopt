"""Read-only JSON view of one investigation-loop folder for the live web page (web/).

`snapshot(inv)` maps the folder onto the page's model: agent sessions from assignments/, one host-verification node
per executor from verification/followup/, one replication node per executor from verification/replication*/, and
the evidence records. Times are minutes since the first session started. `transcript(inv, id)` turns a session's
events.jsonl (OpenCode or Claude stream-json) into the page's transcript entries.

    python3 -m hopt.web serve INV [--port 8790]
"""

import argparse
import hashlib
import json
import mimetypes
import os
import signal
import re
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from hopt import records as records_mod
from hopt import registry, targets
from hopt.key_file import read_key

NAME = re.compile(r"^r(\d+)-(explore|investigate|select|execute|synthesize|review)-(.+)$")
LENS = {"knowledge": "knowledge lens", "code": "code lens", "execution": "execution lens"}
RECORD_TYPES = {"observation", "question", "hypothesis", "variant", "failure"}
REPLICATION = re.compile(r"^REPLICATION (\w[\w ]*?):")
# Weighted input cost of one request, in input-token units: what the host measurement reports as "weighted".
# write_1h is the one-hour share of write: it costs 2x input, so 0.75 on top of the 1.25 already counted.
WEIGHTS = {"read": 0.1, "write": 1.25, "input": 1.0, "write_1h": 0.75}
OUTPUT_LIMIT = 4000
# The host's checks in the order verification.decide applies them.
HOST_CHECKS = ("Reproduced on the pinned tree", "Patch applies alone", "Swapped-label rerun matches",
               "Requests comparable and long enough", "Paid API cache replay", "Saving holds", "Independent review")
REASON_STEP = {"reproduction": 0, "patch": 1, "unfixed": 1, "rerun": 2, "conditions": 3, "isolation": 3, "workload": 3,
               "replay": 4, "replay-transient": 4, "unmeasurable": 4, "infrastructure": 4, "budget-deferred": 4, "no-key": 4, "saving": 5, "review": 6, "not-reviewed": 6}
# Reasons that say the check could not run, not that the change failed it.
UNCHECKED = {"replay", "replay-transient", "unmeasurable", "infrastructure", "unfixed", "budget-deferred", "no-key", "not-reviewed"}
TOOL_KIND = {"shell": "shell", "bash": "shell", "read": "read", "grep": "grep", "glob": "grep", "edit": "edit",
             "multiedit": "edit", "patch": "edit", "write": "write"}


def _json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def _jsonl(path):
    rows = []
    try:
        lines = Path(path).read_text().splitlines()
    except OSError:
        return rows
    for line in lines:
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue  # a line still being written
    return rows


def _attempts(folder):
    """Earlier interrupted attempts of a session, oldest first; the folder itself holds the latest one."""
    return sorted(p for p in (folder / "attempts").glob("*") if p.is_dir()) if (folder / "attempts").exists() else []


def _times(folder):
    """(start, end) in epoch seconds from the first attempt to the latest; end is None while the session runs."""
    proc = _json(folder / "process.json", {})
    latest = proc.get("started_at") or (_json(folder / "session.json", {}) or {}).get("started_at")
    if latest is None:
        return None, None
    starts = [latest] + [(_json(a / "process.json", {}) or {}).get("started_at") for a in _attempts(folder)]
    elapsed = proc.get("elapsed_seconds")
    return min(x for x in starts if x is not None), (latest + elapsed if elapsed is not None else None)


def _reported(usage):
    """The cost one usage.json reports for its own attempt. A reservation for interrupted requests is an upper bound
    kept for budgeting, not money spent, so it is left out."""
    if "reported_cost_usd" in usage:
        return float(usage.get("reported_cost_usd") or 0)
    if "attempt_cost_usd" in usage:
        return max(0.0, float(usage.get("attempt_cost_usd") or 0) - float(usage.get("attempt_reserved_unknown_cost_usd") or 0))
    return max(0.0, float(usage.get("total_cost_usd") or 0) - float(usage.get("reserved_unknown_cost_usd") or 0))


def _usage(folder):
    """(reported cost of the session and its earlier attempts and format repairs, whether part of it is unknown)."""
    files = [folder / "usage.json", *(a / "usage.json" for a in _attempts(folder)), folder / "format-repair" / "usage.json"]
    usages = [u for u in (_json(p) for p in files if p.exists()) if isinstance(u, dict)]
    unknown = any(float(u.get("reserved_unknown_cost_usd") or 0) > 0 or u.get("cost_status") not in (None, "reported") for u in usages)
    return sum(_reported(u) for u in usages), unknown


def _activity(folder):
    """The latest tool call of a running session, for its card."""
    for e in reversed(_jsonl(folder / "events.jsonl")[-200:]):
        if e.get("type") == "tool_use" and "part" in e:
            return f"{e['part'].get('tool', 'tool')}: {_arg((e['part'].get('state') or {}).get('input'))}"[:120]
        if e.get("type") == "assistant":
            for block in reversed((e.get("message") or {}).get("content") or []):
                if block.get("type") == "tool_use":
                    return f"{block.get('name', 'tool')}: {_arg(block.get('input'))}"[:120]
    return None


PREFIX = re.compile(r"^(Reproduce, then test a fix for|Reproduce and fix|Investigate): ", re.I)


def _title(text):
    """A question's summary without the executor-instruction prefix the selector adds."""
    return PREFIX.sub("", text or "").strip()


def _final(folder, kind):
    proc = _json(folder / "process.json", {})
    stopped = proc.get("stop_reason") not in (None, "completed") or proc.get("returncode") not in (None, 0)
    result = _json(folder / "result.json")
    if stopped or result is None:
        return "failed"
    if kind == "execute" and result.get("outcome") == "failed":
        return "failed"
    return "done"


def _mix(measurement):
    """Before/after weighted input split into cache read, write and uncached, scaled so before totals 100."""
    totals = (measurement or {}).get("totals") or {}
    bug, fixed = totals.get("bug"), totals.get("fixed")
    if not bug or not fixed:
        return None
    part = lambda t: {"read": t.get("read", 0) * WEIGHTS["read"], "write": t.get("write", 0) * WEIGHTS["write"] + t.get("write_1h", 0) * WEIGHTS["write_1h"],
                      "miss": t.get("input", 0) * WEIGHTS["input"]}
    before, after = part(bug), part(fixed)
    scale = 100 / (sum(before.values()) or 1)
    return {"before": {k: round(v * scale, 2) for k, v in before.items()},
            "after": {k: round(v * scale, 2) for k, v in after.items()}}


def _reason(report):
    """The kind of stop, including the ones decide reports by status: no key, not reviewed, budget deferred."""
    if report.get("budget_deferred"):
        return "budget-deferred"
    if report.get("status") == "prepared":
        return "no-key"
    if report.get("status") == "measured":
        return "not-reviewed"
    return report.get("reason_kind") or "review"


MIN_REQUESTS = 12


def _checks(report):
    """The host's checks for one report, in order. A step is passed only when its own evidence says so, failed when
    it is the stop (or its evidence failed), and None when it never ran: decide treats a missing rerun as passing."""
    c = report.get("checks")
    if report.get("status") == "verified":
        # decide passes a package with no rerun recorded; that step did not run, so it is not shown as passed.
        skipped = isinstance(c, dict) and c and not c.get("rerun")
        return [{"label": label, "ok": None if skipped and i == 2 else True} for i, label in enumerate(HOST_CHECKS)]
    if isinstance(c, dict) and c:
        iso, m, review = c.get("isolation") or {}, report.get("measurement") or {}, report.get("review") or {}
        fail = REASON_STEP.get(_reason(report), None)
        own = [
            {"yes": True, "no": False}.get(c.get("reproduced")),
            (c.get("patch") or {}).get("ok") if c.get("patch") else None,
            (c.get("rerun") or {}).get("ok") if c.get("rerun") else None,
            (bool(iso.get("comparable")) and (c.get("requests") or 0) >= MIN_REQUESTS and (c.get("conditions") or {"ok": True}).get("ok", True)) if iso else None,
            True if m else None,
            (m.get("saving_pct") is not None and m["saving_pct"] >= 1) if m else None,
            (review.get("verdict") == "supported") if review.get("verdict") else None,
        ]
        if fail is not None:
            own[fail] = False
            # decide reaches a step only after passing the ones before it; a rerun it skipped stays unknown.
            own = [True if ok is None and i < fail and i != 2 else ok for i, ok in enumerate(own)]
        # Nothing after the stop ran, whatever an earlier report left behind.
        first = next((i for i, ok in enumerate(own) if ok is False), None)
        return [{"label": label, "ok": None if first is not None and i > first else ok} for i, (label, ok) in enumerate(zip(HOST_CHECKS, own))]
    fail = REASON_STEP.get(_reason(report), len(HOST_CHECKS) - 1)
    return [{"label": label, "ok": True if i < fail else False if i == fail else None} for i, label in enumerate(HOST_CHECKS)]


PYDICT = re.compile(r"\{('[^']*': [^,}]+(?:, '[^']*': [^,}]+)*)\}")


def _plain(text):
    """Python reprs in a reason ({'bug': 0, 'fixed': 0}) as words (bug 0, fixed 0)."""
    return PYDICT.sub(lambda m: re.sub(r"'([^']*)': ", r"\1 ", m.group(1)), text)


REASON_WORDS = (
    (re.compile(r"^saving (-?[\d.]+)% is below ([\d.]+)%"), lambda m: f"The change saved nothing measurable ({float(m[1]) + 0:g}%, under {m[2]}%)."),
    (re.compile(r"^review: needs evidence\.?\s*", re.I), lambda m: "The reviewer asked for more evidence: "),
    (re.compile(r"^review: (\w[\w ]*)\.\s*", re.I), lambda m: f"The reviewer judged it {m[1]}: "),
    (re.compile(r"^arms not comparable: (.*)"), lambda m: f"The bug and fixed requests could not be compared ({m[1]})."),
    (re.compile(r"^the captures do not rebuild from the patch: "), lambda m: "Rebuilding from the patch gave different requests: "),
    (re.compile(r"^workload too short: (\d+) < (\d+)"), lambda m: f"Too few requests to measure ({m[1]}, at least {m[2]} needed)."),
    (re.compile(r"^patch: "), lambda m: "The patch did not apply: "),
    (re.compile(r"^the claim did not reproduce"), lambda m: "The problem did not reproduce"),
)


def _sentence(text):
    """A host reason as a sentence a watcher can read."""
    text = _plain(text)
    for pattern, words in REASON_WORDS:
        m = pattern.search(text)
        if m:
            return words(m) + text[m.end():]
    return text[:1].upper() + text[1:] if re.match(r"[a-z]+ ", text) else text  # not ids like "bug-1:"


def _why(report):
    reasons = report.get("reasons") or []
    if report.get("budget_deferred"):
        return "Not measured: the paid API budget was spent."
    text = reasons[0] if reasons and isinstance(reasons[0], str) else (report.get("reason_kind") or "")
    return _sentence(text)[:300]


class _Folder:
    def __init__(self, inv):
        self.inv = Path(inv)
        try:
            loaded = records_mod.load(self.inv / "records.jsonl")
        except ValueError:  # a line still being written
            loaded = _jsonl(self.inv / "records.jsonl")
        self.records = [r for r in loaded if isinstance(r, dict)]
        self.by_id = {r["id"]: r for r in self.records}
        self.state = _json(self.inv / "state.json", {})
        self.conf = _json(self.inv / "investigation.json", {})

    def assignments(self):
        root = self.inv / "assignments"
        return sorted(p for p in root.iterdir() if p.is_dir() and NAME.match(p.name)) if root.exists() else []

    def reports(self, kind):
        """[(index, report, created_at of its record)] for followup or replication reports, oldest first."""
        out = []
        for base in sorted((self.inv / "verification").glob(f"{kind}*")):
            for folder in sorted(p for p in base.iterdir() if p.is_dir()):
                report = _json(folder / "report.json")
                if report:
                    out.append((base.name, folder, report))
                elif kind == "replication" and folder.name.isdigit() and (folder / "execute").is_dir():
                    # A replication still under way has no report yet; its folder is named after the variant it retests.
                    out.append((base.name, folder, {"index": int(folder.name)}))
        return out

    def executor_of_variant(self, rid, depth=0):
        """The execute assignment that made variant rid, following verified-copy parents."""
        rec = self.by_id.get(rid)
        if not rec or depth > 8:
            return None
        if rec.get("assignment") and NAME.match(rec["assignment"]) and "-execute-" in rec["assignment"]:
            return rec["assignment"]
        for parent in (rec.get("links") or {}).get("parent") or []:
            found = self.executor_of_variant(parent, depth + 1)
            if found:
                return found
        return None

    def record_time(self, assignment, about):
        hits = [r["created_at"] for r in self.records if r.get("assignment") == assignment and about in ((r.get("links") or {}).get("about") or [])]
        return max(hits) if hits else None


def snapshot(inv, now=None):
    f = _Folder(inv)
    now = time.time() if now is None else now
    sessions, edges = [], []
    by_name = {}

    for folder in f.assignments():
        m = NAME.match(folder.name)
        rnd, kind, who = int(m.group(1)), m.group(2), m.group(3)
        kind = "explore" if kind == "investigate" else kind  # the first loop design named its researchers investigators
        start, end = _times(folder)
        if start is None:
            continue
        asg = _json(folder / "assignment.json", {})
        question = None
        if kind == "execute":
            qid = asg.get("question") or _dispatched(f, rnd, who)
            q = f.by_id.get(qid) if qid else None
            question = {"title": _title(((q or {}).get("body") or {}).get("summary")) or f"Executor {who}, no question recorded",
                        "outcome": "failed", "recordId": qid, "variantId": None}
        if kind == "explore":
            lens = (_json(folder / "lens.json", {}) or {}).get("focus", "")
            row = int(who[1:]) - 1 if who[1:].isdigit() else (ord(who[0]) - ord("A") if who[:1].isalpha() else 0)
            label = LENS.get(lens, f"{lens} lens" if lens else f"Researcher {who}")
        elif kind == "execute":
            row = int(re.sub(r"\D", "", who) or 1) - 1
            label = f"Executor {who}"
        elif kind == "review":
            row = 0
            label = f"Investigator {who}"
        else:
            row = 1
            label = f"Investigator {who}"
        session = {
            "id": folder.name, "round": rnd, "role": kind, "kind": "agent", "who": label,
            "text": "", "question": question, "start": start, "end": end, "final": "done" if end is None else _final(folder, kind),
            "row": row, "usageUsd": round(_usage(folder)[0], 6), "usageUnknown": _usage(folder)[1], "apiUsd": 0.0,
            "produced": [r["id"] for r in f.records if r.get("assignment") == folder.name],
            "read": [c for c in asg.get("consumed") or [] if c in f.by_id],
            "activity": _activity(folder) if end is None else None,
        }
        result = _json(folder / "result.json", {}) or {}
        if question is not None:
            question["outcome"] = "failed" if session["final"] == "failed" else "verified"
            if session["final"] == "failed":
                question["why"] = _stop_reason(folder, start, end)
        n = len(session["produced"])
        session["text"] = {"explore": f"Exploring ({label})" if end is None else f"Reported {n} {'record' if n == 1 else 'records'} ({label})",
                           "select": "Ranking open questions", "review": "Reviewing the variant",
                           "synthesize": "Connecting this round's evidence" if end is None else f"Connected the evidence into {n} records"}.get(kind, "")
        if kind == "select" and result.get("choices"):
            session["text"] = f"Dispatched {', '.join(result['choices'])}"
        sessions.append(session)
        by_name[folder.name] = session

    # A study arm is over once its stage.json is closed (production may end it after the loop's state.json last said otherwise).
    stage = _json(f.inv.parent / "stage.json")
    closed = isinstance(stage, dict) and stage.get("status") == "closed"
    done = bool(f.state.get("done")) or closed
    # Host verification: every followup report about a variant an executor made, grouped per executor.
    hosts = {}
    for _, folder, report in f.reports("followup"):
        index = report.get("index")
        executor = f.executor_of_variant(f"R{index}")
        exe = by_name.get(executor)
        if not exe:
            continue
        hosts.setdefault(executor, []).append((index, folder, report, f.record_time("followup", f"R{index}")))
    for executor, attempts in hosts.items():
        exe = by_name[executor]
        attempts.sort(key=lambda a: (a[3] is None, a[3] or 0))
        index, folder, report, done_at = attempts[-1]
        measurement = report.get("measurement") or {}
        saving = measurement.get("saving_pct")
        open_ = report.get("status") not in ("verified", "rejected") and not report.get("budget_deferred") and not done
        final = _host_final(report) if not open_ else "done"
        q = dict(exe["question"] or {})
        q.update(outcome=report.get("status") if not open_ else "verified", variantId=f"R{index}",
                 savingPct=-float(saving) if saving is not None and report.get("status") == "verified" else None,
                 pairs=(report.get("checks") or {}).get("requests"), why=_why(report) if final in ("rejected", "unchecked") else None,
                 mix=_mix(measurement) if report.get("status") == "verified" else None, checks=_checks(report))
        exe["question"] = {**(exe["question"] or {}), "variantId": f"R{index}", "outcome": q["outcome"]}
        api = sum(float(((a[2].get("measurement") or {}).get("cost_usd")) or 0) for a in attempts)
        sid = executor.replace("-execute-", "-verify-")
        host = {
            "id": sid, "round": exe["round"], "role": "host", "kind": "host", "who": "Host check" + (f", {len(attempts)} attempts" if len(attempts) > 1 else ""),
            "text": q.get("title", ""), "question": q, "start": exe["end"] or exe["start"], "end": None if open_ else (done_at or exe["end"]),
            "final": final, "row": exe["row"], "apiUsd": round(api, 6),
            "usageUsd": round(sum(_usage(a[1] / "review")[0] for a in attempts), 6),
            "usageUnknown": any(_usage(a[1] / "review")[1] for a in attempts),
            "produced": [r["id"] for r in f.records if r.get("assignment") == "followup" and any(f"R{a[0]}" in ((r.get("links") or {}).get("about") or []) for a in attempts)],
            "read": [f"R{a[0]}" for a in attempts if f"R{a[0]}" in f.by_id],
            "attempts": [{"variantId": f"R{a[0]}", "status": _host_final(a[2]), "why": _why(a[2]), "folder": str(a[1].relative_to(f.inv)),
                          "end": a[3]} for a in attempts],
        }
        sessions.append(host)
        by_name[sid] = host
    # An executor that submitted a variant is being checked even before the host writes its first report.
    for exe in [s for s in sessions if s["role"] == "execute"]:
        sid = exe["id"].replace("-execute-", "-verify-")
        made = any(r.get("assignment") == exe["id"] and r.get("type") == "variant" for r in f.records)
        later = any(s["round"] > exe["round"] for s in sessions) or any(s["round"] == exe["round"] and s["role"] == "review" for s in sessions)
        if sid not in by_name and made and exe["end"] is not None and exe["final"] == "done" and not done and f.conf.get("explore") and not later:
            q = {**(exe["question"] or {}), "outcome": "verified", "checks": [{"label": c, "ok": None} for c in HOST_CHECKS]}
            by_name[sid] = {"id": sid, "round": exe["round"], "role": "host", "kind": "host", "who": "Host check", "text": q.get("title", ""),
                            "question": q, "start": exe["end"], "end": None, "final": "done", "row": exe["row"], "usageUsd": 0.0,
                            "usageUnknown": False, "apiUsd": 0.0, "produced": [], "read": [], "attempts": []}
            sessions.append(by_name[sid])

    # Replication: every attempt on a verified copy of an executor's variant, grouped per executor.
    reps = {}
    for base, folder, report in f.reports("replication"):
        executor = f.executor_of_variant(f"R{report.get('index')}")
        if executor in by_name:
            reps.setdefault(executor, []).append((base, folder, report))
    for executor, attempts in reps.items():
        exe = by_name[executor]
        times = [_times(folder / "execute") for _, folder, _ in attempts]
        starts = [s for s, _ in times if s is not None]
        if not starts:
            continue
        ends = [e for _, e in times]
        outcomes = [REPLICATION.match(r["body"].get("summary", "")) for r in f.records
                    if (r.get("assignment") or "").startswith("replication") and r.get("type") == "observation"
                    and f.executor_of_variant(((r.get("links") or {}).get("about") or [None])[0]) == executor]
        outcomes = [m.group(1).strip() for m in outcomes if m]
        outcome = outcomes[-1] if outcomes else "pending"
        final = {"replicated": "replicated", "conditional": "conditional", "contested": "contested",
                 "inconclusive": "inconclusive", "pending": "pending", "not run": "unmeasured"}.get(outcome, "inconclusive")
        last_report = attempts[-1][2]
        if final == "pending" and (last_report.get("budget_deferred") or done):
            final = "unmeasured"  # the replay never ran: the API budget was spent, or the run ended first
        running = any(e is None for e in ends) and not done
        last = attempts[-1]
        decided = [r["created_at"] for r in f.records if (r.get("assignment") or "").startswith("replication") and r.get("created_at")
                   and f.executor_of_variant(((r.get("links") or {}).get("about") or [None])[0]) == executor]
        measured = next((r for _, _, r in reversed(attempts) if r.get("measurement")), {}) or {}
        m = measured.get("measurement") or {}
        retest = None
        if m.get("saving_pct") is not None:
            accepted = measured.get("status") == "verified"
            conds = [{"name": k, "savingPct": -float(v["saving_pct"])} for k, v in (m.get("by_condition") or {}).items()
                     if isinstance(v, dict) and v.get("saving_pct") is not None]
            retest = {"savingPct": -float(m["saving_pct"]), "conditions": conds, "accepted": accepted,
                      "holds": ((measured.get("review") or {}).get("conditions") or "")[:400] if accepted else _why(measured)}
        sid = executor.replace("-execute-", "-replicate-")
        host = by_name.get(executor.replace("-execute-", "-verify-"), {})
        rep = {
            "id": sid, "round": exe["round"], "role": "replicate", "kind": "agent", "who": "Blind" + (f", {len(attempts)} attempts" if len(attempts) > 1 else ""),
            "text": (host.get("question") or {}).get("title", ""), "question": host.get("question"), "start": min(starts),
            "end": None if running else max([e for e in ends if e is not None] + decided, default=max(starts)), "final": "done" if running else final, "row": exe["row"],
            "usageUsd": round(sum(_usage(folder / "execute")[0] + _usage(folder / "review")[0] for _, folder, _ in attempts), 6),
            "usageUnknown": any(_usage(folder / "execute")[1] or _usage(folder / "review")[1] for _, folder, _ in attempts),
            "apiUsd": round(sum(float(((r.get("measurement") or {}).get("cost_usd")) or 0) for _, _, r in attempts), 6),
            "produced": [r["id"] for r in f.records if (r.get("assignment") or "").startswith("replication")
                         and f.executor_of_variant(((r.get("links") or {}).get("about") or [None])[0]) == executor],
            "read": [], "transcriptOf": [str((folder / "execute").relative_to(f.inv)) for _, folder, _ in attempts],
            "attempts": [{"variantId": base, "status": r.get("status") or "", "why": _why(r) if r.get("status") != "verified" else "",
                          "folder": str((folder / "execute").relative_to(f.inv)), "start": t[0], "end": t[1]}
                         for (base, folder, r), t in zip(attempts, times)],
        }
        if retest:
            rep["question"] = {**(rep["question"] or {}), "retest": retest}
        if host.get("question") is not None:
            host["question"]["replication"] = rep["final"]
            if retest:
                host["question"]["retest"] = retest
            host["replicaId"] = sid
        sessions.append(rep)
        by_name[sid] = rep

    # A study's loop ends with one production session that turns the evidence into the final submission.
    production = _production(f, sessions)
    if production:
        sessions.append(production)
        by_name[production["id"]] = production

    _serialize_hosts(sessions, by_name)
    paused = _paused(f.inv.parent / "policy.json", now)
    stopped = _stopped(f, now) or (None if done or paused else _idle(f, now))  # a paused loop is quiet, not gone
    if stopped:
        # Finished, failed, or silent: nothing is running any more, whatever the folder last said.
        done = True
        for s in sessions:
            if s["end"] is None:
                s["end"], s["final"] = stopped["at"], "failed"
    origin = min([s["start"] for s in sessions] or [now])
    # A finished run ends at its last trace: sessions, records, or paid calls made while it wrapped up.
    trail = [r.get("created_at") for r in f.records if r.get("created_at")]
    trail += [r["time"] for r in _jsonl(f.inv / "api-ledger.jsonl") if "status" in r and "time" in r][-1:]
    last = max([s["end"] or now for s in sessions] + (trail if done else []) or [now])
    minutes = lambda t: None if t is None else round((t - origin) / 60, 4)
    for s in sessions:
        s["start"], s["end"] = minutes(s["start"]), minutes(s["end"])
        s["open"] = s["end"] is None
        for a in s.get("attempts") or []:
            a["start"], a["end"] = minutes(a.get("start")), minutes(a.get("end"))
        if s["open"]:
            s["end"] = None
    sessions.sort(key=lambda s: (s["round"], ["explore", "select", "execute", "host", "review", "replicate", "synthesize"].index(s["role"]), s["row"]))

    # Edges follow the loop: researchers or the previous synthesis → selector → executors → host → replication → synthesis.
    def link(a, b):
        if a in by_name and b in by_name:
            end_b, start_a = by_name[b]["end"], by_name[a]["start"]
            if end_b is not None and start_a is not None and start_a > end_b:
                return  # e.g. a re-test after the synthesis it would otherwise appear to feed
            edges.append({"id": f"{a}->{b}", "source": a, "target": b})
    rounds = sorted({s["round"] for s in sessions})
    for r in rounds:
        ss = [s for s in sessions if s["round"] == r]
        select = next((s for s in ss if s["role"] == "select"), None)
        synth = next((s for s in ss if s["role"] == "synthesize"), None)
        prev = [s for s in sessions if s["round"] == r - 1 and s["role"] == "synthesize"] or [s for s in ss if s["role"] == "explore"]
        if select:
            for p in prev:
                link(p["id"], select["id"])
        reviews = [s["id"] for s in ss if s["role"] == "review"]
        for exe in (s for s in ss if s["role"] == "execute"):
            chain = [exe["id"], exe["id"].replace("-execute-", "-verify-"), exe["id"].replace("-execute-", "-replicate-")]
            chain = [c for c in chain if c in by_name] + reviews
            if select:
                link(select["id"], chain[0])
            for a, b in zip(chain, chain[1:]):
                link(a, b)
            if synth:
                link(chain[-1], synth["id"])

    if production:
        synths = [x for x in sessions if x["round"] == production["round"] and x["role"] == "synthesize" and x is not production]
        for x in synths:
            link(x["id"], production["id"])

    records = [{"id": r["id"], "type": r["type"] if r.get("type") in RECORD_TYPES else "observation",
                "text": ((r.get("body") or {}).get("summary") or "")[:600], "at": minutes(r.get("created_at") or origin),
                "by": r.get("assignment") or ""} for r in f.records]
    study_cfg = _study_config(f)
    harness = f.conf.get("harness") or study_cfg.get("harness") or ""
    owner, _, repo = harness.partition("__")
    agent = f.conf.get("agent") or study_cfg.get("agent") or {}
    model = agent.get("model", "") if isinstance(agent, dict) else str(agent)
    spend = _spend(f, sessions, origin, now, done)
    return {
        "spend": spend,
        "run": {"target": repo or harness, "repoUrl": f"https://github.com/{owner}/{repo}" if repo else "", "commit": (_commit(f) or study_cfg.get("commit") or "")[:7],
                "agentModel": model.split("/")[-1], "agentRoute": agent.get("cli", "") if isinstance(agent, dict) else "",
                "replayModels": _replay_models(f), **_limits(f), "why": (stopped or {}).get("why") or f.state.get("why", "") or (stage.get("stop") or "" if closed else ""), "phase": _phase(f),
                "paused": None if stopped else paused},
        "sessions": sessions, "edges": edges, "records": records,
        "now": minutes(last if done else now), "takenAt": round(now * 1000), "done": done,
        "stopped": bool(stopped and stopped.get("why")),
        "lastSessionEnd": max([s["end"] for s in sessions if s["end"] is not None] or [0]),
    }


def _paused(policy, now):
    """{until, reason} while the stage's sessions wait out a usage limit (production.pause), else None."""
    conf = _json(policy, {}) or {}
    until = conf.get("paused_until")
    if not isinstance(until, (int, float)) or until <= now:
        return None
    reason = next((p.get("reason") for p in reversed(conf.get("pauses") or []) if p.get("until") == until), None) or "usage limit"
    return {"until": until, "reason": reason}


def _host_final(report):
    """verified, rejected (the change failed a check), or unchecked (the check itself could not run)."""
    if report.get("status") == "verified":
        return "verified"
    counts = ((report.get("checks") or {}).get("isolation") or {}).get("counts") or {}
    empty = report.get("reason_kind") == "isolation" and counts and not any(counts.values())
    return "unchecked" if _reason(report) in UNCHECKED or empty else "rejected"


HEARTBEAT_STALE = 120


def _serialize_hosts(sessions, by_name):
    """The host checks one package at a time, between replications, so an attempt starts when its executor has
    finished and the check or replication before it was decided, not when its executor finished."""
    hosts = [s for s in sessions if s["role"] == "host" and s.get("attempts")]
    marks = sorted({a["end"] for h in hosts for a in h["attempts"] if a.get("end")} |
                   {s["end"] for s in sessions if s["role"] == "replicate" and s["end"]})
    for h in hosts:
        exe = by_name.get(h["id"].replace("-verify-", "-execute-"))
        floor = (exe or {}).get("end") or h["start"]
        for a in h["attempts"]:
            end = a.get("end")
            before = [m for m in marks if m < end] if end else marks
            a["start"] = max([floor, *(before[-1:] if before else [])])
            floor = end or floor
        h["start"] = h["attempts"][0]["start"]


IDLE = 30 * 60


PRODUCTION_SESSION = Path("production") / "turn01"


def _production(f, sessions):
    """The study's production session (study/<arm>/production/turn01) as a card under the last round's synthesis:
    it runs after the loop and writes production/submission.json. None when the stage has not started."""
    folder = f.inv.parent / PRODUCTION_SESSION
    start, end = _times(folder) if folder.is_dir() else (None, None)
    if start is None or not sessions:
        return None
    submission = _json(f.inv.parent / "production" / "submission.json")
    n = len(submission.get("items") or []) if isinstance(submission, dict) else None
    last = max(s["round"] for s in sessions)
    row = max([s["row"] for s in sessions if s["round"] == last and s["role"] == "synthesize"] or [-1]) + 1
    usage, unknown = _usage(folder)
    text = ("Writing the final submission" if end is None else
            f"Submitted {n} {'item' if n == 1 else 'items'}" if n is not None else "Stopped without a submission")
    return {"id": "production", "round": last, "role": "synthesize", "label": "Submit", "kind": "agent", "who": "Production",
            "text": text, "question": None, "start": start, "end": end,
            "final": "done" if end is None or n is not None else "failed", "row": row,
            "usageUsd": round(usage, 6), "usageUnknown": unknown, "apiUsd": 0.0, "produced": [], "read": [],
            "activity": _activity(folder) if end is None else None,
            "transcriptOf": [str(Path("..") / PRODUCTION_SESSION)]}


def _idle(f, now):
    """A folder with no status.json whose files stopped changing long ago is not running, whatever state.json says."""
    # Host verification and replication sessions write only under verification/, so they count as activity too.
    sessions = [*f.inv.glob("assignments/*/events.jsonl"), *f.inv.glob("verification/*/*/*/events.jsonl"),
                *f.inv.parent.glob("production/turn*/events.jsonl")]
    paths = [f.inv / "records.jsonl", f.inv / "state.json", f.inv / "api-ledger.jsonl", *sessions]
    times = [p.stat().st_mtime for p in paths if p.exists()]
    if not times or _phase(f):
        return None
    last, wall = max(times), time.time()  # file times are wall-clock, whatever `now` the snapshot is taken at
    open_session = any((p.parent / "process.json").exists() and (_json(p.parent / "process.json", {}) or {}).get("elapsed_seconds") is None
                       for p in sessions)
    if wall - last > (IDLE // 2 if open_session else IDLE):
        return {"why": f"No activity in this folder for {_ago(wall - last)}; the loop is not running.", "at": last}
    return None


def _ago(seconds):
    h, m = int(seconds // 3600), int(seconds % 3600 // 60)
    return f"{h // 24} days" if h >= 48 else f"{h}h {m:02d}m" if h else f"{m}m"


def _stop_reason(folder, start, end):
    """Why a session stopped, in words: timed out, hit its budget, or exited with a code."""
    proc = _json(folder / "process.json", {}) or {}
    took = f" after {_ago(end - start)}" if start and end else ""
    reason = proc.get("stop_reason")
    if reason == "timeout":
        return f"Timed out{took}."
    if reason == "budget":
        return f"Stopped at its budget{took}."
    if proc.get("returncode") not in (None, 0):
        return f"Exited with code {proc['returncode']}{took}."
    return f"Finished without an answer{took}."


def _stopped(f, now):
    """{why, at} when a run started from a link has failed or its worker stopped beating; else None."""
    phase = _phase(f)
    if not phase:
        return None
    if phase["failed"]:
        return {"why": phase["text"], "at": phase.get("at") or now}
    if phase["text"] == "Finished":
        return {"why": "", "at": phase.get("at") or now}
    beat = phase.get("beat")
    if beat and phase["text"] != "Finished" and now - beat > HEARTBEAT_STALE:
        return {"why": f"The run's worker stopped responding {int((now - beat) // 60)} minutes ago.", "at": beat}
    return None


def _spend(f, sessions, origin, now, done=False):
    """Cumulative spend over time: agent usage from every session of this run (not copied evidence), and the
    paid API from the meter's ledger, which also counts researchers' calls and failed replays. A finished run's
    paid calls after its last session (wrap-up, retries) are folded into that session's end and reported apart."""
    minutes = lambda t: round((t - origin) / 60, 3)
    agent = sorted((s["end"], s["usageUsd"]) for s in sessions if s["usageUsd"] and s["end"] is not None)
    series = lambda pts: [[m, round(c, 6)] for m, c in _cumulative(pts)]
    ledger = [(r["time"], float(r.get("cost_usd") or 0)) for r in _jsonl(f.inv / "api-ledger.jsonl") if "status" in r and "time" in r]
    points = sorted((minutes(t), c) for t, c in ledger if c)
    ends = [s["end"] for s in sessions if s["end"] is not None]
    late = None
    if done and ends and points and points[-1][0] > max(ends) + 1:
        last = max(ends)
        after = [(m, c) for m, c in points if m > last]
        late = {"usd": round(sum(c for _, c in after), 6), "minutes": round(points[-1][0] - last, 3)}
        points = [(min(m, last), c) for m, c in points]
    api = series(points) if ledger else None
    if api is None and f.state.get("spent_usd"):
        # An older folder without a ledger records only the total.
        last = max([s["end"] for s in sessions if s["end"] is not None] or [0])
        api = [[last, float(f.state["spent_usd"])]]
    in_checks = sum(s["apiUsd"] for s in sessions)
    return {"agent": series(agent) if agent else [],
            "api": api, "apiInChecks": round(in_checks, 6), "apiLate": late, "agentUnknown": any(s.get("usageUnknown") for s in sessions)}


def _cumulative(points):
    total, out = 0.0, []
    for at, cost in points:
        total += cost
        if out and out[-1][0] == at:
            out[-1] = (at, total)
        else:
            out.append((at, total))
    return out


def _replay_models(f):
    names = set()
    for _, _, report in f.reports("followup"):
        names |= set(((report.get("measurement") or {}).get("generations") or {}).keys())
    pretty = lambda n: n.replace("claude-", "").replace("-", " ", 1).replace("-", ".").title().replace("Haiku ", "Haiku ")
    return [pretty(n) for n in sorted(names)] or ["Haiku 4.5", "Haiku 5.5"]


def _dispatched(f, rnd, who):
    """The question a selector handed to executor slot `who` (A1 is the first choice), when the executor did not record it."""
    slot = re.sub(r"\D", "", who)
    for folder in f.assignments():
        m = NAME.match(folder.name)
        if m and int(m.group(1)) == rnd and m.group(2) == "select":
            choices = (_json(folder / "result.json", {}) or {}).get("choices") or []
            if slot and int(slot) <= len(choices):
                return choices[int(slot) - 1]
    return None


def _study_config(f):
    """The study config above the folder (a study's config.json, or the one `hopt.web start` writes); before that
    exists, the launch.json `start` wrote first, so the target and limits show during setup."""
    for parent in list(f.inv.resolve().parents)[:4]:
        cfg = _json(parent / "config.json")
        if isinstance(cfg, dict) and ("ceiling" in cfg or "harness" in cfg):
            return cfg
        launch = _json(parent / "launch.json")
        if isinstance(launch, dict) and launch.get("owner"):
            return {"harness": f"{launch['owner']}__{launch['repo']}", "ceiling": launch.get("ceiling") or {}, "agent": launch.get("agent") or {}}
    return {}


def _limits(f):
    """Round and API limits: limits.json beside the folder, else the study config's ceiling, else unknown.
    The loop itself does not record them."""
    limits = _json(f.inv / "limits.json", {}) or _study_config(f).get("ceiling")
    if not isinstance(limits, dict) or not limits:
        return {"maxRounds": None, "apiCapUsd": None, "maxHours": None}
    seconds = _number(limits.get("seconds"), float)
    return {"maxRounds": _number(limits.get("rounds"), int), "apiCapUsd": _number(limits.get("api_usd"), float),
            "maxHours": round(seconds / 3600, 2) if seconds else None}


def _number(value, kind):
    """A configured limit, or None when the folder does not record it; the page then shows no "of N"."""
    try:
        return kind(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _commit(f):
    for folder in f.assignments():
        commit = (_json(folder / "run.json", {}) or {}).get("commit")
        if commit:
            return commit
    for _, _, report in f.reports("followup"):
        if report.get("commit"):
            return report["commit"]
    return ""


def _clip(text):
    text = _scrub(text if isinstance(text, str) else json.dumps(text, ensure_ascii=False))
    return text if len(text) <= OUTPUT_LIMIT else text[:OUTPUT_LIMIT] + f"\n… {len(text) - OUTPUT_LIMIT} more characters"


DOCKER = re.compile(r"^docker exec (?:-\S+ (?:\S+ )?)*\S+ (?:ba)?sh -l?c (['\"])(.*)\1$", re.S)


ROOTS = re.compile(r"^.*?/(?:repos|target)/[^/]+/|^.*?/study/[^/]+/inv/|^.*?/harness-optimization[^/]*/")
INNER = re.compile(r"/(?:[\w.-]+/)*?(?:repos|target)/[\w.-]+/|/(?:[\w.-]+/)*?study/[\w.-]+/inv/|/(?:[\w.-]+/)*?harness-optimization[\w.-]*/")


def _short(value):
    """An absolute path inside a checkout or the run folder, shown from that root."""
    return ROOTS.sub("", value) if value.startswith("/") else value


def _scrub(text):
    """Paths anywhere in a text, shown from their checkout or run root, and the home folder as ~."""
    if not isinstance(text, str):
        return text
    return INNER.sub("", text).replace(str(Path.home()), "~")


CD_PREFIX = re.compile(r"^cd \S+ && ")  # every command an agent runs starts in its checkout; the cd is noise


def _arg(tool_input):
    if not isinstance(tool_input, dict):
        return str(tool_input)[:300]
    for key in ("command", "filePath", "file_path", "path", "pattern"):
        if tool_input.get(key):
            value = str(tool_input[key])
            inner = DOCKER.match(value.strip()) if key == "command" else None
            shown = _scrub(_short(inner.group(2) if inner else value))
            return CD_PREFIX.sub("", shown)[:300] if key == "command" else shown[:300]
    return json.dumps(tool_input, ensure_ascii=False)[:300]


def _is_answer(text):
    """The agent's final JSON answer, shown once as the final entry from result.json."""
    try:
        return isinstance(json.loads(text.strip().removeprefix("```json").removesuffix("```")), dict)
    except ValueError:
        return False


def _entry(kind, at, head="", arg="", text="", output="", usage=None):
    return {"kind": kind, "at": at, "head": head, "arg": arg, "text": text, "output": output, "usage": usage}


def _usage_of(tokens, cost):
    tokens = tokens or {}
    cache = tokens.get("cache") or {}
    k = lambda n: f"{n / 1000:.1f}k"
    return {"input": k(tokens.get("input", 0)), "output": int(tokens.get("output", 0)), "cacheRead": k(cache.get("read", 0)),
            "costUsd": None if cost is None else f"{float(cost):.4f}"}


def _events(folder, start, end, origin):
    """Entries from every attempt's events.jsonl, with a marker where an interrupted attempt was resumed."""
    out = []
    for attempt in _attempts(folder):
        out += _attempt_events(attempt, start, end, origin)
        proc = _json(attempt / "process.json", {}) or {}
        stopped = (proc.get("started_at") or start) + (proc.get("elapsed_seconds") or 0)
        out.append(_entry("task", round((stopped - origin) / 60, 4), head=f"Attempt {attempt.name.lstrip('0') or attempt.name} stopped ({proc.get('stop_reason', 'unknown')}), resumed in the same session"))
    return out + _attempt_events(folder, start, end, origin)


def _attempt_events(folder, start, end, origin):
    """Transcript entries from one events.jsonl; OpenCode events carry timestamps, Claude stream-json does not."""
    minutes = lambda ms: round((ms / 1000 - origin) / 60, 4)
    out, pending = [], {}
    rows = _jsonl(folder / "events.jsonl")
    for e in rows:
        t = e.get("type")
        if t in ("tool_use", "text", "step_finish") and "part" in e:  # OpenCode
            at = minutes(e["timestamp"]) if e.get("timestamp") else None
            part = e["part"]
            if t == "tool_use":
                state = part.get("state") or {}
                out.append(_entry(TOOL_KIND.get(str(part.get("tool", "")).lower(), "shell"), at, arg=_arg(state.get("input")),
                                  output=_clip(state.get("output") or "")))
            elif t == "text" and part.get("text") and not _is_answer(part["text"]):
                out.append(_entry("text", at, text=_clip(part["text"])))
            elif t == "step_finish" and out and out[-1]["usage"] is None:
                out[-1]["usage"] = _usage_of(part.get("tokens"), part.get("cost"))
        elif t == "assistant":  # Claude stream-json
            msg = e.get("message") or {}
            for block in msg.get("content") or []:
                if block.get("type") == "text" and block.get("text") and not _is_answer(block["text"]):
                    out.append(_entry("text", None, text=_clip(block["text"])))
                elif block.get("type") == "tool_use":
                    entry = _entry(TOOL_KIND.get(str(block.get("name", "")).lower(), "shell"), None, arg=_arg(block.get("input")))
                    pending[block.get("id")] = entry
                    out.append(entry)
            if out and msg.get("usage"):
                u = msg["usage"]
                out[-1]["usage"] = _usage_of({"input": u.get("input_tokens", 0) + u.get("cache_creation_input_tokens", 0),
                                              "output": u.get("output_tokens", 0),
                                              "cache": {"read": u.get("cache_read_input_tokens", 0)}}, None)
        elif t == "user":
            for block in (e.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("tool_use_id") in pending:
                    content = block.get("content")
                    if isinstance(content, list):
                        content = "\n".join(c.get("text", "") for c in content if isinstance(c, dict))
                    pending[block["tool_use_id"]]["output"] = _clip(content or "")
    # Entries without timestamps are spread evenly over the session so far.
    s0 = round((start - origin) / 60, 4)
    s1 = round(((end or time.time()) - origin) / 60, 4)
    missing = [e for e in out if e["at"] is None]
    for i, e in enumerate(missing):
        e["at"] = round(s0 + (s1 - s0) * (i + 1) / (len(missing) + 1), 4)
        e["approx"] = True  # Claude stream-json has no timestamps: spread over the session, shown as approximate
    return out


# What each host step does, in one plain sentence, shown above its result.
HOST_EXPLAIN = {
    "package": "The executor submitted a package: a patch, paired bug/fixed request captures, a rerun script and a PR draft.",
    "Reproduced on the pinned tree": "The bug captures must come from the unmodified pinned commit, so the problem is real before any fix.",
    "Patch applies alone": "The patch must apply on its own to a clean checkout of the pinned commit, with no hidden dependencies.",
    "Swapped-label rerun matches": "The host rebuilds both arms from the patch in a fresh container with the labels swapped; the rebuilt requests must match what the executor submitted.",
    "Requests comparable and long enough": "Bug and fixed requests may differ only where the patch is meant to change them, over at least 12 requests; anything else would make the saving meaningless.",
    "Paid API cache replay": "The host sends every paired request to the Anthropic API and reads the real cache reads and writes.",
    "Saving holds": "The fixed arm must cost less in weighted input over the whole workload, and the saving must start early enough to matter.",
    "Independent review": "A separate agent that did not write the package reads the patch, the captures and the measurement, and judges whether the scenario is fair.",
}
WEIGHT_NOTE = "weighted = uncached input + 1.25 × cache write + 0.1 × cache read"


def _weighted(row):
    return sum(row.get(k, 0) * w for k, w in WEIGHTS.items())


def _replay_table(measurement):
    """Per-request token rows of the paid replay, bug against fixed, as a fixed-width table."""
    rows = measurement.get("rows") or {}
    bug, fixed = rows.get("bug") or [], rows.get("fixed") or []
    if not bug or len(bug) != len(fixed):
        return ""
    lines = [f"{'req':>3}  {'bug write/read/input':>24}  {'fixed write/read/input':>24}  {'weighted':>17}",]
    for i, (b, f) in enumerate(zip(bug, fixed), 1):
        cell = lambda r: f"{r.get('write', 0):,}/{r.get('read', 0):,}/{r.get('input', 0):,}"
        lines.append(f"{i:>3}  {cell(b):>24}  {cell(f):>24}  {_weighted(b):>8,.0f} → {_weighted(f):,.0f}")
    total = measurement.get("weighted") or {}
    if total:
        lines.append(f"all  {'':>24}  {'':>24}  {total.get('bug', 0):>8,.0f} → {total.get('fixed', 0):,.0f}")
    return "\n".join(lines) + f"\n({WEIGHT_NOTE})"


def _differences(isolation):
    diffs = isolation.get("differing") or []
    head = f"{isolation.get('identical', 0)} requests identical, {len(diffs)} differ"
    lines = [head]
    for d in diffs[:12]:
        for b in (d.get("blocks") or [])[:2]:
            short = lambda v: (v or "").replace("\n", " ")[:140]
            lines.append(f"request {d.get('request')}, {b.get('where', '')}:\n  before {short(b.get('before'))}\n  after  {short(b.get('after'))}")
        for p in (d.get("params") or [])[:2]:
            lines.append(f"request {d.get('request')}, parameter {p}")
    if len(diffs) > 12:
        lines.append(f"… {len(diffs) - 12} more requests differ")
    return "\n".join(lines)


def _check_output(label, report):
    checks = report.get("checks") or {}
    execution = report.get("execution") or {}
    if label == "Reproduced on the pinned tree":
        obs = execution.get("observations") or []
        first = (obs[0] or {}).get("summary", "") if obs and isinstance(obs[0], dict) else ""
        return f"reproduced: {checks.get('reproduced') or execution.get('reproduced') or 'unknown'}" + (f"\n{first[:600]}" if first else "")
    if label == "Patch applies alone":
        patch = checks.get("patch") or {}
        return "applies cleanly" if patch.get("ok") else f"does not apply: {patch.get('detail', '')}".strip()
    if label == "Requests comparable and long enough":
        return _differences(checks.get("isolation") or {})
    if label == "Swapped-label rerun matches":
        rerun = checks.get("rerun") or {}
        if rerun.get("ok"):
            return f"rebuilt requests match the submission ({checks.get('requests', '?')} requests, {rerun.get('mismatches', 0)} mismatches)" + _rerun_log(report)
        return (rerun.get("detail") or _why(report)) + _rerun_log(report)
    return ""


def _rerun_log(report):
    """What each rebuild printed in its container (recorded by newer hosts; older reports have none)."""
    log = ((report.get("checks") or {}).get("rerun") or {}).get("log") or []
    parts = [f"\n\n$ {e.get('command', '')}   # {e.get('arm')} arm built as \"{e.get('label')}\", exit {e.get('returncode')}\n"
             f"{(e.get('output') or '').strip()[-1500:]}" for e in log if isinstance(e, dict)]
    return "".join(parts)


def _host_timeline(f, session, origin, start, end):
    """The host's log, attempt by attempt. Only some steps are timed: an attempt's start (when the host got to
    it), the reviewer's session, and the decision. The checks before the replay are untimed and marked approx."""
    minutes = lambda t: round((t - origin) / 60, 4)
    to_epoch = lambda m: origin + m * 60
    out = [_entry("task", minutes(start), head="Host verification started",
                  text="Code decides this step. It checks the executor's package in a clean copy, replays it on the paid API, "
                       "and only then asks a separate agent to review it. The host checks one package at a time.")]
    for a in session.get("attempts") or []:
        report = _json(f.inv / a["folder"] / "report.json", {}) or {}
        t0 = to_epoch(a["start"]) if a.get("start") is not None else start
        t1 = to_epoch(a["end"]) if a.get("end") is not None else (end or time.time())
        review_dir = f.inv / a["folder"] / "review"
        review_start, review_end = _times(review_dir) if (review_dir / "process.json").exists() else (None, None)
        package = (report.get("execution") or {}).get("package") or {}
        detail = "\n".join(f"{k.replace('_', ' ')}: {v}" for k, v in package.items() if v)
        out.append(_entry("host", minutes(t0), arg=f"package {a['variantId']}", text=HOST_EXPLAIN["package"], output=_clip(detail)))
        reasons = "\n".join(_sentence(r) for r in report.get("reasons") or [] if isinstance(r, str)) or _why(report)
        m = report.get("measurement") or {}
        for c in _checks(report):
            if c["ok"] is None:
                continue
            label = c["label"]
            failed = c["ok"] is False
            if label == "Paid API cache replay":
                gens = m.get("generations") or {}
                spent = sum(float(g.get("cost_usd") or 0) for g in gens.values() if isinstance(g, dict)) or float(m.get("cost_usd") or 0)
                summary = "\n".join(f"{g}: {v.get('summary', '')}" for g, v in gens.items()) or m.get("summary", "")
                head = f"paid replay, {(m.get('basis') or {}).get('requests') or '?'} request pairs, ${spent:.2f}" if m else "paid replay"
                body = f"{summary}\n\n{_replay_table(m)}".strip() if m else reasons
                out.append({**_entry("host", minutes(review_start or t1), arg=head + (" — failed" if failed else ""),
                                     text=HOST_EXPLAIN[label], output=_clip(body if not failed else reasons)), "approx": True})
            elif label == "Saving holds":
                lose = [k for k, v in (m.get("by_condition") or {}).items() if isinstance(v, dict) and (v.get("saving_pct") or 0) < 0]
                holds = (f"saving {m.get('saving_pct')}% over {(m.get('basis') or {}).get('requests', '?')} requests"
                         + (f"; cheaper from request {m['breakeven_request']} on" if m.get("breakeven_request") else "")) if m.get("saving_pct") is not None else "no saving measured"
                out.append({**_entry("host", minutes(review_start or t1), arg=label + (" — failed" if failed else ""), text=HOST_EXPLAIN[label],
                                     output=(reasons if failed else holds) + (f"\nloses under: {', '.join(lose)}" if lose else "")), "approx": True})
            elif label == "Independent review":
                if review_start:
                    out.append(_entry("task", minutes(review_start), head="Independent review by a separate agent", text=HOST_EXPLAIN[label]))
                    out += [e for e in _attempt_events(review_dir, review_start, review_end, origin) if e["kind"] != "task"]
                review = report.get("review") or {}
                if review.get("verdict"):
                    issues = "\n".join(f"- {i}" for i in review.get("issues") or [])
                    nxt = review.get("next_experiment") or {}
                    text = f"{review['verdict']}{'' if review.get('scenario_fair', True) else ' (scenario judged unfair)'}\n\n{review.get('why', '')}"
                    if issues:
                        text += f"\n\nIssues:\n{issues}"
                    if review.get("conditions"):
                        text += f"\n\nHolds when: {review['conditions']}"
                    if nxt.get("goal"):
                        text += f"\n\nNext experiment ({nxt.get('kind', '')}): {nxt['goal']}"
                    out.append(_entry("host", minutes(review_end or t1), arg="review verdict" + (" — failed" if failed else ""), output=_clip(_scrub(text))))
                elif failed:
                    out.append({**_entry("host", minutes(t1), arg=label + " — failed", text=HOST_EXPLAIN[label], output=reasons), "approx": True})
            else:
                out.append({**_entry("host", minutes(t0), arg=label + (" — failed" if failed else ""), text=HOST_EXPLAIN[label],
                                     output=_clip(reasons + (_rerun_log(report) if label == "Swapped-label rerun matches" else "")
                                                  if failed else _check_output(label, report))), "approx": True})
            if failed:
                break
        if a.get("end") is not None or session.get("end") is not None:
            final = _host_final(report)
            word = {"verified": "verified", "rejected": "rejected", "unchecked": "could not be checked"}[final]
            out.append(_entry("final", minutes(t1), head=f"Decision for {a['variantId']}: {word}",
                              output=_clip(reasons if final != "verified" else "all checks passed")))
    return out


_CACHE = {}


def _cached_snapshot(inv, now=None, ttl=2.0):
    """One snapshot per folder every few seconds: transcript polls should not rebuild it each time."""
    if now is not None:
        return snapshot(inv, now)
    hit = _CACHE.get(str(inv))
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    snap = snapshot(inv)
    _CACHE[str(inv)] = (time.time(), snap)
    return snap


def transcript(inv, session_id, now=None, since=0):
    """A session's entries from index `since` on (earlier entries do not change while it runs)."""
    entries = _transcript(Path(inv), session_id, now)
    return None if entries is None else entries[since:]


def _transcript(inv, session_id, now=None):
    snap = _cached_snapshot(inv, now)
    session = next((s for s in snap["sessions"] if s["id"] == session_id), None)
    if session is None:
        return None
    origin = min(_times(p)[0] for p in _Folder(inv).assignments() if _times(p)[0] is not None)
    to_epoch = lambda m: origin + m * 60
    start = to_epoch(session["start"])
    end = None if session["open"] else to_epoch(session["end"])
    if session["kind"] == "host":
        return _host_timeline(_Folder(inv), session, origin, start, end)
    folders = [inv / p for p in (session.get("transcriptOf") or [f"assignments/{session_id}"])]
    return _agent_entries(folders, origin, start, end)


def _agent_entries(folders, origin, start, end):
    """An agent session's entries, one task and final answer per attempt folder."""
    entries = []
    for n, folder in enumerate(folders, 1):
        a_start, a_end = _times(folder)
        a_start, a_end = a_start or start, a_end if a_end is not None else end
        prompt = (folder / "prompt.txt").read_text(errors="replace") if (folder / "prompt.txt").exists() else ""
        head = "Task" if len(folders) == 1 else f"Attempt {n} of {len(folders)}: task"
        entries.append(_entry("task", round((a_start - origin) / 60, 4), head=head, output=_clip(prompt)))
        entries += _events(folder, a_start, a_end, origin)
        result = _json(folder / "result.json")
        if result is not None and a_end is not None:
            entries.append(_entry("final", round((a_end - origin) / 60, 4), head="Final answer" if len(folders) == 1 else f"Attempt {n}: final answer",
                                  output=_clip(json.dumps(result, ensure_ascii=False, indent=1))))
    return entries


ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "web" / "dist"
MISSING_BUILD = (b"<!doctype html><meta charset=utf-8><title>HOpt</title><body style='font:15px system-ui;margin:40px'>"
                 b"<p>The page is not built yet. Run <code>cd web &amp;&amp; npm install &amp;&amp; npm run build</code>, "
                 b"or <code>npm run dev</code> for development.</p>")


class _Handler(BaseHTTPRequestHandler):
    inv = Path(".")
    dist = DIST

    def do_GET(self):
        url = urlparse(self.path)
        if not url.path.startswith("/api/"):
            return self._static(url.path)
        try:
            if url.path == "/api/snapshot":
                body = _cached_snapshot(self.inv, ttl=1.0)
            elif url.path == "/api/transcript":
                query = parse_qs(url.query)
                since = int((query.get("since") or ["0"])[0] or 0)
                body = transcript(self.inv, (query.get("id") or [""])[0], since=max(0, since))
                if body is None:
                    return self._send(404, {"error": "no such session"})
            else:
                return self._send(404, {"error": "not found"})
            data = json.dumps(body, ensure_ascii=False, allow_nan=False).encode()
        except Exception as exc:  # the page shows the message instead of hanging
            return self._send(500, {"error": f"{type(exc).__name__}: {exc}"})
        self._raw(200, data, "application/json; charset=utf-8")

    def _static(self, path):
        """The built page (web/dist); unknown paths fall back to index.html, as the page has a single route."""
        root = self.dist.resolve()
        target = (root / path.lstrip("/")).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            target = root / "index.html"
        if not target.is_file():
            return self._raw(200, MISSING_BUILD, "text/html; charset=utf-8")
        kind = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        self._raw(200, target.read_bytes(), kind + ("; charset=utf-8" if kind.startswith("text/") or kind.endswith("javascript") else ""),
                  cache="no-cache" if target.name == "index.html" else "max-age=31536000, immutable")

    def _raw(self, code, data, kind, cache="no-store"):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Cache-Control", cache)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send(self, code, body):
        self._raw(code, json.dumps(body, ensure_ascii=False, allow_nan=False).encode(), "application/json; charset=utf-8")

    def log_message(self, *args):
        pass


def bind(inv, port=8790, host="127.0.0.1", tries=20):
    """A server for the folder on `port`, or the next free port: a busy port must not stop a run that is starting."""
    handler = type("Handler", (_Handler,), {"inv": Path(inv).resolve()})
    for candidate in range(port, port + tries):
        try:
            return ThreadingHTTPServer((host, candidate), handler)
        except OSError:
            continue
    raise SystemExit(f"hopt web: ports {port}-{port + tries - 1} are all in use")


def serve(inv, port=8790, host="127.0.0.1", open_browser=False, server=None):
    server = server or bind(inv, port, host)
    host, port = server.server_address[:2]
    url = f"http://{host}:{port}/"
    print(f"hopt web: {Path(inv).resolve()}\n  open {url}" + ("" if DIST.joinpath("index.html").exists() else
          "\n  (the page is not built: cd web && npm ci && npm run build)"), flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nhopt web: stopped serving (a started run keeps going in the background)")


# ---------- single-session stages of a study: discovery and arm A ----------

# A study's stages that are one plain agent session, not a loop: where the session runs, and how it is described.
STAGES = {
    "discovery": {"session": Path("session"), "role": "explore", "label": "Discovery",
                  "running": "Looking for cache defects as plain Claude Code, without HOpt",
                  "done": "Reported {n} {findings}", "items": "findings"},
    "A": {"session": Path("production") / "turn01", "role": "execute", "label": "Arm A",
          "running": "Continuing the discovery session into PR-ready submissions",
          "done": "Submitted {n} {findings}", "items": "items"},
}


def _alive_pid(proc):
    pid = proc.get("pid") if isinstance(proc, dict) else None
    return bool(pid) and _alive(pid)


def stage_snapshot(folder, now=None):
    """The live page's view of a one-session stage (study/discovery or study/A): one agent session, its paid API
    calls from the stage's meter, its caps from policy.json and stage.json, and how many findings it handed in."""
    folder = Path(folder)
    spec = STAGES[folder.name]
    f = _Folder(folder)
    now = time.time() if now is None else now
    policy = _json(folder / "policy.json", {}) or {}
    stage = _json(folder / "stage.json")
    session_dir = folder / spec["session"]
    start, end = _times(session_dir)
    result = _json(session_dir / "result.json")
    n = len(result.get(spec["items"]) or []) if isinstance(result, dict) else None
    stop = (stage or {}).get("stop") or ""
    proc = _json(session_dir / "process.json", {}) or {}
    why = ""
    touched = max([p.stat().st_mtime for p in (session_dir / "events.jsonl", session_dir / "process.json") if p.exists()] or [now])
    if stage is None and start is not None and end is None and proc.get("pid") and not _alive_pid(proc):
        why = "The agent process is gone and the stage never closed."
    elif stage is None and start is not None and end is None and not _paused(folder / "policy.json", now) and time.time() - touched > IDLE:  # file times are wall-clock
        why = f"No activity for {_ago(time.time() - touched)}; the session is not running."
    done = stage is not None or bool(why)
    sessions = []
    if start is not None:
        if done and end is None:
            end = (stage or {}).get("finished_at") or now
        # A stop (a cap, a deadline) is the run's; the session failed only if it never handed in an answer.
        failed = bool(why) or (done and result is None)
        usage, unknown = _usage(session_dir)
        agent = (_study_config(f).get("agent") or {})
        model = agent.get("model", "") if isinstance(agent, dict) else ""
        sessions.append({
            "id": f"stage-{folder.name}", "round": 1, "role": spec["role"], "kind": "agent",
            "who": f"Plain {'Claude Code' if (agent or {}).get('cli', 'claude') == 'claude' else agent.get('cli')}" + (f", {model.split('/')[-1]}" if model else ""),
            "text": spec["done"].format(n=n, findings="finding" if n == 1 else "findings") if n is not None else spec["running"],
            "question": None, "start": start, "end": end, "final": "failed" if failed else "done", "row": 0,
            "usageUsd": round(((stage or {}).get("spent") or {}).get("sub") or usage, 6), "usageUnknown": unknown,
            "apiUsd": 0.0, "produced": [], "read": [], "activity": _activity(session_dir) if end is None else None,
        })
    origin = start if start is not None else now
    minutes = lambda t: None if t is None else round((t - origin) / 60, 4)
    ledger = [(r["time"], float(r.get("cost_usd") or 0)) for r in _jsonl(folder / "meter.jsonl") if "status" in r and "time" in r]
    api = [[m, round(c, 6)] for m, c in _cumulative(sorted((max(0.0, minutes(t)), c) for t, c in ledger if c))]
    for s in sessions:
        s["start"], s["end"] = minutes(s["start"]), minutes(s["end"])
        s["open"] = s["end"] is None
    caps = (stage or {}).get("caps") or {}
    seconds = (policy.get("deadline") - policy["started_at"]) if policy.get("deadline") and policy.get("started_at") else None
    cfg = _study_config(f)
    harness = cfg.get("harness") or ""
    owner, _, repo = harness.partition("__")
    agent = cfg.get("agent") or {}
    last = max([s["end"] for s in sessions if s["end"] is not None] or [0])
    return {
        "spend": {"agent": [[s["end"], s["usageUsd"]] for s in sessions if s["end"] is not None and s["usageUsd"]],
                  "api": api, "apiInChecks": 0.0, "apiLate": None, "agentUnknown": any(s["usageUnknown"] for s in sessions)},
        "run": {"target": repo or harness, "repoUrl": f"https://github.com/{owner}/{repo}" if repo else "",
                "commit": (cfg.get("commit") or "")[:7], "agentModel": (agent.get("model", "") if isinstance(agent, dict) else "").split("/")[-1],
                "agentRoute": agent.get("cli", "") if isinstance(agent, dict) else "", "replayModels": [],
                "maxRounds": 1, "apiCapUsd": _number(caps.get("api") if caps else (cfg.get("ceiling") or {}).get("api_usd"), float),
                "maxHours": round(seconds / 3600, 2) if seconds else None, "why": why or stop,
                "phase": None if start is not None else {"text": f"Starting {spec['label'].lower()}", "failed": False},
                "paused": None if done else _paused(folder / "policy.json", now)},
        "sessions": sessions, "edges": [], "records": [],
        "now": last if done else minutes(now), "takenAt": round(now * 1000), "done": done,
        "stopped": bool(why or stop), "lastSessionEnd": last,
        "stage": {"name": folder.name, "label": spec["label"], "findings": n, "capBound": bool((stage or {}).get("cap_bound"))},
    }


def stage_transcript(folder, session_id, now=None, since=0):
    folder = Path(folder)
    if session_id != f"stage-{folder.name}":
        return None
    session_dir = folder / STAGES[folder.name]["session"]
    start, end = _times(session_dir)
    if start is None:
        return []
    snap = stage_snapshot(folder, now)
    end = None if snap["sessions"][0]["open"] else start + snap["sessions"][0]["end"] * 60
    return _agent_entries([session_dir], start, start, end)[since:]


# ---------- every run in one place: the runs dashboard ----------

RUN_ID = re.compile(r"^[\w][\w.-]*$")
INV = Path("study") / "C" / "inv"


def _is_loop(inv):
    return inv.is_dir() and any((inv / name).exists() for name in ("investigation.json", "assignments", "records.jsonl"))


def _arms(root):
    """A run folder's loops as (arm, inv): every study/ARM/inv that is a loop, and C before it exists when the run
    was started with `start` (it is still setting up)."""
    arms = [(inv.parent.name, inv) for inv in sorted(root.glob("study/*/inv")) if _is_loop(inv)]
    if not any(arm == "C" for arm, _ in arms) and (root / "launch.json").exists():
        arms.append(("C", root / INV))
    # One-session stages show once they start (policy.json), and stay listed once closed (stage.json).
    arms += [(name, root / "study" / name) for name in STAGES
             if (root / "study" / name / "policy.json").exists() or (root / "study" / name / "stage.json").exists()]
    return arms


def _run_id(root, arm):
    """The C arm is the run itself, as `hopt watch` starts only C; another arm is RUN.ARM."""
    return root.name if arm == "C" else f"{root.name}.{arm}"


def discover(bases, registered=None):
    """Every loop to list: each arm of each run folder in `bases`, then each registered loop not found there.
    [{id, inv, root, arm, at}], newest first; an id seen twice keeps the first."""
    found, seen = [], set()

    def add(run_id, inv, root, arm, at=None):
        key = str(Path(inv).resolve())
        if key in seen or any(f["id"] == run_id for f in found) or not RUN_ID.match(run_id):
            return
        seen.add(key)
        found.append({"id": run_id, "inv": Path(inv), "root": root, "arm": arm, "at": at,
                      "kind": "stage" if arm in STAGES and Path(inv).name == arm else "loop"})

    for base in map(Path, bases):
        if not base.is_dir():
            continue
        for root in sorted(base.iterdir()):
            if root.is_dir() and RUN_ID.match(root.name):
                for arm, inv in _arms(root):
                    add(_run_id(root, arm), inv, root, arm)
    for inv, at in (registry.loops() if registered is None else registered):
        inv = Path(inv)
        if inv.name == "inv" and inv.parent.parent.name == "study":
            root, arm = inv.parent.parent.parent, inv.parent.name
            add(_run_id(root, arm), inv, root, arm, at)
        else:
            add(f"{inv.parent.name}-{hashlib.sha256(str(inv.resolve()).encode()).hexdigest()[:6]}", inv, None, None, at)
    for item in found:
        item["at"] = _started_at(item)
    return sorted(found, key=lambda f: f["at"], reverse=True)


def _started_at(item):
    """When the loop started: its first session, else its launch or registration, else the folder's time."""
    inv, root = item["inv"], item["root"]
    if item.get("kind") == "stage":
        start = _times(inv / STAGES[inv.name]["session"])[0] or (_json(inv / "policy.json", {}) or {}).get("started_at")
        if isinstance(start, (int, float)):
            return start
    elif inv.is_dir():
        starts = [t for t in (_times(p)[0] for p in _Folder(inv).assignments()) if t is not None]
        if starts:
            return min(starts)
    launch = (_json(root / "launch.json", {}) or {}) if root else {}
    at = launch.get("started_at") if isinstance(launch, dict) else None
    if isinstance(at, (int, float)):
        return at
    if isinstance(item.get("at"), (int, float)):
        return item["at"]
    return (inv if inv.exists() else root or inv.parent).stat().st_mtime


def _run_snapshot(inv, kind="loop"):
    """A run's snapshot: rebuilt every couple of seconds while it runs, and rarely once it is done."""
    hit = _CACHE.get(str(inv))
    if hit and time.time() - hit[0] < (60.0 if hit[1].get("done") else 2.0):
        return hit[1]
    snap = stage_snapshot(inv) if kind == "stage" else snapshot(inv)
    _CACHE[str(inv)] = (time.time(), snap)
    return snap


def runs(bases, registered=None):
    """Every loop for the dashboard: its id, arm, when it started, and its snapshot (or why there is none)."""
    out = []
    for item in discover(bases, registered):
        row = {"id": item["id"], "arm": item["arm"], "kind": item["kind"], "startedAt": item["at"], "snapshot": None, "error": None}
        try:
            row["snapshot"] = _run_snapshot(item["inv"], item["kind"])
        except Exception as exc:  # one unreadable run must not blank the others
            row["error"] = f"{type(exc).__name__}: {exc}"
        out.append(row)
    return out


def find_run(bases, run_id, registered=None):
    """The listed item `run_id` ({id, inv, kind, ...}), or None; never a path that is not listed."""
    if not RUN_ID.match(run_id or ""):
        return None
    return next((item for item in discover(bases, registered) if item["id"] == run_id), None)


class _RunsHandler(_Handler):
    """The dashboard: /api/runs lists every run, and /api/runs/ID/{snapshot,transcript} serve one run's live page."""
    bases = ()

    def do_GET(self):
        url = urlparse(self.path)
        if url.path in ("", "/"):
            self.send_response(302)
            self.send_header("Location", "/runs" + (f"?{url.query}" if url.query else ""))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return None
        if not url.path.startswith("/api/"):
            return self._static(url.path)
        parts = url.path.strip("/").split("/")
        try:
            if parts == ["api", "runs"]:
                body = runs(self.bases)
            elif len(parts) == 4 and parts[:2] == ["api", "runs"] and parts[3] in ("snapshot", "transcript"):
                item = find_run(self.bases, parts[2])
                if item is None:
                    return self._send(404, {"error": "no such run"})
                if parts[3] == "snapshot":
                    body = _run_snapshot(item["inv"], item["kind"])
                else:
                    query = parse_qs(url.query)
                    since, sid = max(0, int((query.get("since") or ["0"])[0] or 0)), (query.get("id") or [""])[0]
                    body = (stage_transcript(item["inv"], sid, since=since) if item["kind"] == "stage"
                            else transcript(item["inv"], sid, since=since))
                    if body is None:
                        return self._send(404, {"error": "no such session"})
            else:
                return self._send(404, {"error": "not found"})
            data = json.dumps(body, ensure_ascii=False, allow_nan=False).encode()
        except Exception as exc:
            return self._send(500, {"error": f"{type(exc).__name__}: {exc}"})
        self._raw(200, data, "application/json; charset=utf-8")


def bind_runs(bases, port=8790, host="127.0.0.1", tries=20):
    handler = type("RunsHandler", (_RunsHandler,), {"bases": tuple(Path(b).resolve() for b in bases)})
    for candidate in range(port, port + tries):
        try:
            return ThreadingHTTPServer((host, candidate), handler)
        except OSError:
            continue
    raise SystemExit(f"hopt web: ports {port}-{port + tries - 1} are all in use")


def dashboard(bases, port=8790, host="127.0.0.1", open_browser=False):
    """Serve the runs dashboard: every run in `bases` (default work/live), each opening its own live page."""
    server = bind_runs(bases, port, host)
    host, port = server.server_address[:2]
    url = f"http://{host}:{port}/runs"
    print(f"hopt web: runs in {', '.join(str(Path(b).resolve()) for b in bases)}\n  open {url}" + ("" if DIST.joinpath("index.html").exists() else
          "\n  (the page is not built: cd web && npm ci && npm run build)"), flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nhopt web: stopped serving (running loops keep going in the background)")


# ---------- starting a run from a GitHub link ----------

LANGUAGE_FILES = (("tsconfig.json", "TypeScript"), ("package.json", "TypeScript"), ("pyproject.toml", "Python"),
                  ("setup.py", "Python"), ("requirements.txt", "Python"), ("go.mod", "Go"), ("Cargo.toml", "Rust"))
GOAL = ("Find and complete reproducible prompt-prefix cache optimizations or correctness fixes in the target harness, "
        "with real-code evidence, regression checks, and measured cost claims.")
DEFAULT_KEY = Path.home() / ".config" / "hopt" / "anthropic.key"


def parse_repo(text):
    """Accept the same repository roots as scan, plus the catalog's short names."""
    text = text.strip()
    if "/" in text:
        owner, repo = targets.parse_repo(text).split("/")
        return owner, repo
    for entry in _json(ROOT / "harnesses.json", []) or []:
        names = {entry.get("name", ""), entry.get("title", "").lower(), (entry.get("repo") or "/").split("/")[1].lower()}
        if text.lower() in names and entry.get("repo"):
            owner, repo = entry["repo"].split("/", 1)
            return owner, repo
    raise ValueError(f"not a GitHub repository: {text!r} (use a github.com link or owner/repo)")


def detect_language(checkout, name=None):
    """The language harnesses.json lists for this harness, else the first marker file at the checkout root."""
    for entry in _json(ROOT / "harnesses.json", []) or []:
        if name and entry.get("name") == name and entry.get("language"):
            return entry["language"]
    for marker, language in LANGUAGE_FILES:
        if (Path(checkout) / marker).exists():
            return language
    raise ValueError("could not tell the language from the checkout root")


def _phase(f):
    """The setup step a starting run is in (cloning, installing, running, failed), from its status.json, with the
    worker's last heartbeat from beat.json beside it."""
    for parent in [f.inv, *list(f.inv.resolve().parents)[:3]]:
        status = _json(parent / "status.json")
        if isinstance(status, dict) and status.get("phase"):
            beat = (_json(parent / "beat.json", {}) or {}).get("at") or status.get("at")
            return {"text": status["phase"], "failed": bool(status.get("failed")), "at": status.get("at"), "beat": beat}
    return None


def _status(root, phase, failed=False):
    now = time.time()
    _write(Path(root) / "status.json", {"phase": phase, "failed": failed, "at": now})
    _write(Path(root) / "beat.json", {"at": now})


def _heartbeat(root, stop):
    """While the worker lives it rewrites beat.json, a file of its own, so a beat never overwrites a new phase and the
    page can tell a dead worker from a slow step."""
    while not stop.wait(30):
        _write(Path(root) / "beat.json", {"at": time.time(), "pid": os.getpid()})


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    # A temporary file per writer: the heartbeat thread and the worker both rewrite beat.json.
    tmp = path.with_name(f"{path.name}.{os.getpid()}-{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, indent=1) + "\n")
    tmp.replace(path)


def prepare(root, launch):
    """Clone and pin the repository, install its dependencies once, and write the study config for one C arm."""
    root = Path(root)
    owner, repo = launch["owner"], launch["repo"]
    harness = f"{owner}__{repo}"
    checkout = root / "target" / harness
    expected = launch.get("commit")
    if not (checkout / ".git").exists():
        _status(root, f"Cloning github.com/{owner}/{repo}")
        cloned = subprocess.run(["git", "clone", "--quiet", f"https://github.com/{owner}/{repo}.git", str(checkout)],
                                capture_output=True, text=True)
        if cloned.returncode != 0:
            raise RuntimeError(f"git clone failed: {cloned.stderr.strip()[:400]}")
        if expected:
            # The default branch may advance between confirmation and checkout.
            pin = subprocess.run(["git", "-C", str(checkout), "checkout", "--quiet", "--detach", expected],
                                 capture_output=True, text=True)
            if pin.returncode:
                raise RuntimeError(f"Cannot check out {expected} in {owner}/{repo}. Check that the commit is available.")
    commit = subprocess.run(["git", "-C", str(checkout), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    if expected and commit != expected:
        raise RuntimeError(f"Checkout is at {commit}, expected {expected}. Start a new run or restore the pinned commit.")
    language = launch.get("language") or detect_language(checkout, harness)
    _status(root, f"Installing {repo}'s dependencies ({language}, {commit[:7]})")
    from hopt import deps
    dep_result = deps.install(checkout, harness, language, root / "deps.json")
    if dep_result.get("returncode") in (None, 0):
        inv_deps = root / "study" / "C" / "inv" / "deps.json"
        if not inv_deps.exists():
            _write(inv_deps, dep_result)
    cfg = {"root": str(root / "study"), "harness": harness, "repo": str(checkout), "language": language, "goal": GOAL,
           "seeds": launch.get("seeds") or [], "agent": launch.get("agent") or {"cli": "claude", "model": "claude-opus-5-5", "effort": "high"},
           "ceiling": launch["ceiling"], "commit": commit}
    _write(root / "config.json", cfg)
    return cfg


def work(root):
    """The background worker of `start`: prepare, then run the C arm (HOpt end to end) with its meter and caps."""
    root = Path(root)
    launch = _json(root / "launch.json")
    stop = threading.Event()
    threading.Thread(target=_heartbeat, args=(root, stop), daemon=True).start()
    try:
        key = read_key(launch["key_file"])
        cfg = prepare(root, launch)
        _status(root, "Running the loop")
        from hopt import study
        study.stage_c(cfg, key)
        _status(root, "Finished")
    except Exception as exc:  # the page shows why the run stopped
        _status(root, f"Stopped during setup or run: {type(exc).__name__}: {str(exc)[:400]}", failed=True)
        raise
    finally:
        stop.set()


def _alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


def running_runs(owner, repo, runs=None):
    """Folders of runs on this repository whose worker is still alive."""
    base = Path(runs or ROOT / "work" / "live")
    out = []
    for launch in sorted(base.glob(f"{owner}__{repo}-*/launch.json")):
        data = _json(launch, {}) or {}
        status = _json(launch.parent / "status.json", {}) or {}
        if data.get("pid") and _alive(data["pid"]) and not status.get("failed") and status.get("phase") != "Finished":
            out.append(launch.parent)
    return out


def _kill_group(pid, expected_pgid=None):
    try:
        pgid = os.getpgid(int(pid))
        if expected_pgid is not None and pgid != int(expected_pgid):
            return False
        os.killpg(pgid, signal.SIGTERM)
        return True
    except (OSError, TypeError, ValueError):
        return False


def _remote_head(owner, repo):
    """Resolve the commit before asking the user to start a paid run."""
    url = f"https://github.com/{owner}/{repo}.git"
    try:
        found = subprocess.run(["git", "ls-remote", url, "HEAD"], capture_output=True, text=True, timeout=60,
                               env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError(f"cannot reach {owner}/{repo}: {error}") from error
    if found.returncode or not found.stdout.strip():
        raise ValueError(f"cannot resolve HEAD for {owner}/{repo}: {found.stderr.strip()[:300] or 'no commits'}")
    return targets.commit_sha(found.stdout.split()[0])


def _own_containers(root, launch, names, installing=False):
    """The running containers that belong to this run and to no other. Every loop container carries the
    investigation's tag, which ends in a hash of its folder; a second run on the same repository, or a repository
    whose name merely starts with this one's, has another tag. The dependency-install container has no such tag,
    so it is only ours while our own worker was still installing."""
    from hopt.containers import container_name
    from hopt.loop import _tag
    from hopt.three_arm import root_suffix
    harness = f"{launch.get('owner')}__{launch.get('repo')}"
    tag = _tag(Path(root) / "study" / "C" / "inv", {"harness": harness})
    prod = f"pr-C-production-{root_suffix(Path(root) / 'study' / 'C' / 'production')}"
    return [n for n in names if tag in n or prod in n or (installing and n == container_name(f"{harness}-deps"))]


def stop(root):
    """Stop a run started with `start`: the worker, every agent still running (each runs in its own process group,
    recorded in its process.json), and the run's containers; then mark it stopped on the page."""
    root = Path(root)
    launch = _json(root / "launch.json")
    if not isinstance(launch, dict):
        raise SystemExit(f"hopt web: {root} is not a run started with `hopt.web start` (no launch.json)")
    killed = []
    if launch.get("pid") and _alive(launch["pid"]) and _kill_group(launch["pid"]):
        killed.append("worker")
    for proc in root.rglob("process.json"):
        info = _json(proc, {}) or {}
        if (info.get("elapsed_seconds") is None and info.get("pgid") and _alive(info.get("pid"))
                and _kill_group(info["pid"], expected_pgid=info["pgid"])):
            killed.append(proc.parent.name)
    try:
        names = subprocess.run(["docker", "ps", "--format", "{{.Names}}"], capture_output=True, text=True, timeout=20).stdout.split()
        mine = _own_containers(root, launch, names, installing="worker" in killed and not (root / "deps.json").exists())
        if mine:
            subprocess.run(["docker", "rm", "-f", *mine], capture_output=True, timeout=60)
            killed += mine
    except (OSError, subprocess.SubprocessError):
        pass
    if not killed:
        print(f"hopt web: nothing was running in {root}")
        return []
    from hopt import production
    for policy in _open_policies(root):
        production.mark_stopped(policy)  # resume gives this time back to the deadline
    _status(root, "Stopped by the user", failed=True)
    print(f"hopt web: stopped {', '.join(killed)}\n  continue it with  python3 -m hopt.web resume {root}")
    return killed


def _open_policies(root):
    """The deadline policies of the run's stages that have not closed (no stage.json beside them)."""
    return [p for p in sorted(Path(root).glob("study/*/policy.json")) if not (p.parent / "stage.json").exists()]


def _spawn_worker(root):
    with (Path(root) / "run.log").open("a") as log:
        worker = subprocess.Popen([sys.executable, "-m", "hopt.web", "work", str(root)], cwd=ROOT, stdout=log, stderr=log,
                                  stdin=subprocess.DEVNULL, start_new_session=True)
    _write(Path(root) / "launch.json", {**_json(Path(root) / "launch.json"), "pid": worker.pid})
    return worker


def resume(root):
    """Start a stopped run again where it stopped, on the code as it is now: finished sessions and rounds are kept,
    an interrupted Claude session continues its conversation, and the time it stood stopped is given back to its
    deadline."""
    root = Path(root)
    launch = _json(root / "launch.json")
    if not isinstance(launch, dict):
        raise SystemExit(f"hopt web: {root} is not a run started with `hopt.web start` (no launch.json)")
    if launch.get("pid") and _alive(launch["pid"]):
        raise SystemExit(f"hopt web: {root} is still running (worker {launch['pid']}); use restart to stop and resume it")
    if (_json(root / "status.json", {}) or {}).get("phase") == "Finished":
        raise SystemExit(f"hopt web: {root} has finished; there is nothing to resume")
    from hopt import production
    for policy in _open_policies(root):
        production.mark_resumed(policy)
    _status(root, "Resuming where it stopped")
    worker = _spawn_worker(root)
    resumes = [*(launch.get("resumes") or []), time.time()]
    _write(root / "launch.json", {**_json(root / "launch.json"), "resumes": resumes})
    print(f"hopt web: resumed {root} (worker {worker.pid})\n  stop it with  python3 -m hopt.web stop {root}")
    return worker


def restart(root, wait=60):
    """Stop a run and resume it at once, e.g. to pick up new code."""
    root = Path(root)
    launch = _json(root / "launch.json", {}) or {}
    stop(root)
    deadline = time.time() + wait
    while launch.get("pid") and _alive(launch["pid"]) and time.time() < deadline:
        time.sleep(0.5)
    if launch.get("pid") and _alive(launch["pid"]):
        raise SystemExit(f"hopt web: the worker {launch['pid']} did not stop within {wait}s; not resuming")
    return resume(root)


def parse_agent(text):
    """`cli:model` as the study's agent config; Claude keeps its high effort."""
    cli, _, model = text.partition(":")
    if cli not in ("claude", "opencode") or not model:
        raise SystemExit(f"hopt web: --agent takes claude:<model> or opencode:<provider/model>, not {text!r}")
    return {"cli": cli, "model": model, **({"effort": "high"} if cli == "claude" else {})}


def start(target, rounds=8, api_usd=10.0, sub_usd=300.0, hours=24.0, key_file=None, port=8790, open_browser=True,
          yes=False, agent=None, language=None, runs=None, commit=None):
    try:
        owner, repo = parse_repo(target)
    except ValueError as error:
        raise SystemExit(f"hopt web: {error}") from None
    if rounds < 1 or api_usd <= 0 or sub_usd <= 0 or hours <= 0:
        raise SystemExit("hopt web: --rounds must be >= 1 and --api-usd, --sub-usd, --hours must be positive")
    key = Path(key_file).absolute() if key_file else DEFAULT_KEY
    try:
        read_key(key)
        head = _remote_head(owner, repo)
        commit = targets.commit_sha(commit) if commit is not None else head
    except ValueError as error:
        raise SystemExit(f"hopt web: {error}") from None
    root = Path(runs or ROOT / "work" / "live") / f"{owner}__{repo}-{time.strftime('%Y%m%d-%H%M%S')}"
    from hopt import study as study_mod
    ceiling = {"rounds": rounds, "api_usd": api_usd, "sub_usd": sub_usd, "seconds": int(hours * 3600)}
    if api_usd <= study_mod.CEILING["completion_reserve_api_usd"]:
        ceiling["completion_reserve_api_usd"] = round(api_usd * 0.2, 2)
    agent = agent or {"cli": "claude", "model": "claude-opus-5-5", "effort": "high"}
    print(f"\nHOpt will run its full loop on github.com/{owner}/{repo}\n"
          f"  commit       {commit}\n"
          f"  agents       {agent.get('model')} via {agent.get('cli')}, up to ${sub_usd:g} subscription-equivalent\n"
          f"  measurement  up to ${api_usd:g} on the Anthropic API ({key})\n"
          f"  limits       {rounds} rounds, {hours:g} hours\n  folder       {root}\n")
    busy = running_runs(owner, repo, runs)
    if busy:
        print(f"  note         a run on {owner}/{repo} is already going: {busy[0]}\n"
              f"               starting another doubles the spend; stop it first with python3 -m hopt.web stop <folder>\n")
    if not yes and input("Start? [y/N] ").strip().lower() not in ("y", "yes"):
        print("Not started.")
        return None
    server = bind(root / "study" / "C" / "inv", port)  # before anything starts, so a busy port cannot orphan a paid run
    _write(root / "launch.json", {"owner": owner, "repo": repo, "commit": commit, "ceiling": ceiling, "key_file": str(key), "agent": agent,
                                  "language": language, "started_at": time.time()})
    _status(root, f"Starting github.com/{owner}/{repo}")
    _spawn_worker(root)
    print(f"  stop it with  python3 -m hopt.web stop {root}\n  resume it with  python3 -m hopt.web resume {root}\n", flush=True)
    serve(root / "study" / "C" / "inv", open_browser=open_browser, server=server)
    return root


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python3 -m hopt.web")
    sub = parser.add_subparsers(dest="command", required=True)
    go = sub.add_parser("serve", help="serve one investigation folder and the built page")
    go.add_argument("inv", type=Path)
    go.add_argument("--port", type=int, default=8790)
    go.add_argument("--open", action="store_true", help="open the page in the browser")
    new = sub.add_parser("start", help="run HOpt on a GitHub repository and watch it live",
                         description="Run the investigation loop with paid Anthropic replay. Review the limits before starting.",
                         **({"prog": "hopt watch"} if os.environ.get("HOPT_CLI_HELP") else {}))
    new.add_argument("repo", help="GitHub repository root URL or owner/repo")
    new.add_argument("--commit", help="full commit SHA (defaults to the default branch HEAD)")
    new.add_argument("--rounds", type=int, default=8)
    new.add_argument("--api-usd", type=float, default=10.0, help="paid measurement cap (Anthropic API)")
    new.add_argument("--sub-usd", type=float, default=300.0, help="agent usage cap, subscription-equivalent")
    new.add_argument("--hours", type=float, default=24.0)
    new.add_argument("--key-file", type=Path, help=f"Anthropic API key file (default {DEFAULT_KEY})")
    new.add_argument("--language", help="override the detected language")
    new.add_argument("--port", type=int, default=8790)
    new.add_argument("--no-open", action="store_true")
    new.add_argument("--yes", action="store_true", help="start without asking")
    new.add_argument("--agent", metavar="CLI:MODEL", help="the agents' CLI and model, e.g. opencode:opencode-go/deepseek-v4.1-flash "
                                                         "(default claude:claude-opus-5-5 at high effort)")
    halt = sub.add_parser("stop", help="stop a run started with start (its worker and agents)")
    halt.add_argument("root", type=Path, help="the run folder, e.g. work/live/owner__repo-20261119-120000")
    again = sub.add_parser("resume", help="start a stopped run again where it stopped, on the current code")
    again.add_argument("root", type=Path, help="the run folder, e.g. work/live/owner__repo-20261119-120000")
    cycle = sub.add_parser("restart", help="stop a run and resume it at once (to pick up new code)")
    cycle.add_argument("root", type=Path, help="the run folder")
    board = sub.add_parser("dashboard", help="serve every run on one page, each opening its live view")
    board.add_argument("--runs", type=Path, action="append", help="a folder of run folders (repeatable; default work/live)")
    board.add_argument("--port", type=int, default=8790)
    board.add_argument("--open", action="store_true", help="open the page in the browser")
    worker = sub.add_parser("work", help=argparse.SUPPRESS)
    worker.add_argument("root", type=Path)
    args = parser.parse_args(argv)
    if args.command == "work":
        return work(args.root)
    if args.command == "stop":
        return stop(args.root)
    if args.command == "resume":
        return resume(args.root)
    if args.command == "restart":
        return restart(args.root)
    if args.command == "dashboard":
        return dashboard(args.runs or [ROOT / "work" / "live"], args.port, open_browser=args.open)
    if args.command == "start":
        return start(args.repo, args.rounds, args.api_usd, args.sub_usd, args.hours, args.key_file, args.port,
                     not args.no_open, args.yes, agent=parse_agent(args.agent) if args.agent else None, language=args.language, commit=args.commit)
    if not (args.inv / "records.jsonl").exists() and not (args.inv / "assignments").exists():
        parser.error(f"{args.inv} is not an investigation folder (no records.jsonl or assignments/)")
    serve(args.inv, args.port, open_browser=args.open)


if __name__ == "__main__":
    main()
