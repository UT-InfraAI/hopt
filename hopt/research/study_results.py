"""Pre-registered metrics of the three-arm study (hopt.study), fixed in code before the results exist.

Reads only: a study's frozen outputs, its assessment, the human gates. Writes nothing unless --out names a folder
(results.json, results.md there). Deterministic: no randomness, no network, no agents. Every metric carries its
numerator, denominator and the ids it counted; a metric whose input is missing is null with a `why`, and the report's
status is then `provisional`.

Units: item = one entry of <arm>/production/submission.json; fid = its assessment id (assessment-private/identity.json);
mechanism = a group of fids that are the same fix, from the human-approved map only. The proposed map
(anonymous-grouping/proposed-map.json) or identical non-test source change (fallback) group only the blinded totals.

Modes (per harness):
  pre-gate   no adjudication with approved_by_user true (the study's human-adjudication-packet.json, or --adjudication),
             or --pre-gate: validity, cost (M8 without cost per ready mechanism), loop-internal counts (M9), the
             judge/audit agreement total (M10) and blinded totals over all arms only; no per-arm M1-M7 or M10 and no
             fid -> arm table.
  gated      an approved adjudication: its mechanism map must hold every fid exactly once (else an error), corrections
             apply only to the packet's required_audit_ids with valid outcomes (else an error); every metric, M8 next to
             M1 per arm (cost_matched), and each M1 difference read under rule 8 (M1_comparisons).
  unblinded-provisional  --unblind-provisional before the gates (logged): item-level M2 and M6 per arm, everything
             provisional; mechanism-level metrics (M1, M3, M4, M5, M7) stay null without the approved map.

--adjudication FILE (the human gate; overrides the study's human-adjudication-packet.json):
  {"approved_by_user": true,
   "mechanism_map": {fid: mechanism_id} | {mechanism_id: [fid, ...]} | {"groups": [{"id", "findings"}]} | "path.json",
   "corrections": {fid or audit id (A001): "ready" | "incomplete" | "refuted" | "budget-unknown"}}
--novelty FILE (the novelty gate):
  {mechanism_id or fid: "novel" | "known-upstream" | "known-hopt"
                        | {"status": ..., "url": "...", "created_at": "ISO 8601", "note": "..."}}
  A known-upstream label dated (created_at) after the novelty cutoff (the committer date of the target's pinned commit,
  results.json novelty_cutoff) is an error; one without a date is listed as "known-upstream (undated)" for a person to
  date, and keeps the report provisional.
Either file may instead be {"harnesses": {harness: <the object above>}} to serve several configs at once.

Usage: python3 -m hopt.study_results CONFIG [CONFIG ...] [--out DIR] [--novelty FILE] [--adjudication FILE]
           [--pre-gate | --unblind-provisional]
Exit 0, or 2 with the reasons when a gate input is invalid."""

import argparse
from collections import Counter
import datetime
import hashlib
import importlib
import json
import os
from pathlib import Path
import re
import statistics
import subprocess
import sys
import time

from hopt import meter

ARMS = ("C", "A", "B")
STAGES = ("C", "discovery", "A", "B")
OUTCOMES = ("ready", "incomplete", "refuted", "budget-unknown")
NOVELTY = ("novel", "known-upstream", "known-hopt")
FROM_DISCOVERY = ("inherited_discovery_exact", "inherited_discovery_same_patch",
                  "inherited_discovery_same_source_change", "discovery_continued")
NOT_JUDGED_KINDS = ("infrastructure", "unmeasurable")
NOT_JUDGED_CHECKS = ("infrastructure", "unmeasurable", "budget_limited", "replay_blocked", "unknown_cost")
FOLLOWUPS = {"remove_loss": "Remove the loss under ", "rebuild_package": "Rebuild the experiment package for",
             "second_regime": "Measure on a second thinking regime"}
TEST_FILE = re.compile(r"(^|/)(tests?|__tests__|specs?)/|\.(test|spec)\.[^/]+$|(^|/)test_[^/]+$|_test\.[^/]+$")
CLAIM_BAND = 5.0
# Validity flags that keep a harness out of the "clean only" cross-harness counts (preregistration section 4).
VOIDING = re.compile(r"^(version_unrecorded|version_mixed|version_changes_accepted|leak_content|leak_scan_missing"
                     r"|.+_not_closed|.+_status_.+|.+_stopped_.+|.+_accounting_refusals"
                     r"|.+_version_drift_during_stage)$")
UPSTREAM_CHECK = ("excluded", "held", "exception")  # the host's upstream check on a Selector candidate (M9)
RULE_8 = "within plausible run-to-run variation (one run per arm; preregistration section 3 rule 8)"
PRE_GATE = "pre-gate: per-arm values wait for the approved human adjudication (human gates)"
NEEDS_MAP = "mechanism-level metric: needs the approved human mechanism map"


class GateError(ValueError):
    """A human-gate input that cannot be used as given."""


def _read(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def _no_duplicates(pairs):
    keys = [k for k, _ in pairs]
    dup = sorted({k for k in keys if keys.count(k) > 1})
    if dup:
        raise GateError(f"duplicate key(s) {', '.join(dup)}")
    return dict(pairs)


def read_gate(path):
    """A gate file, strictly: unreadable JSON or a key given twice is an error, never last-wins."""
    try:
        return json.loads(Path(path).read_text(), object_pairs_hook=_no_duplicates)
    except GateError as error:
        raise GateError(f"{path}: {error}") from None
    except (OSError, ValueError) as error:
        raise GateError(f"{path}: unreadable: {error}") from None


def _jsonl(path):
    rows = []
    try:
        text = Path(path).read_text()
    except OSError:
        return rows
    for line in text.splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            pass  # a partial last line of a live file
    return rows


def metric(value, numerator=None, denominator=None, ids=None, why=None, **extra):
    out = {"value": value, "numerator": numerator, "denominator": denominator,
           "ids": None if ids is None else sorted(ids)}
    if why:
        out["why"] = why
    return {**out, **extra}


def null(why, **extra):
    return metric(None, why=why, **extra)


def share(num, den, ids=None, **extra):
    return metric(None if not den else round(num / den, 4), num, den, ids,
                  why=None if den else "denominator is 0", **extra)


def _median(values):
    return statistics.median(values) if values else None


def _sha_bytes(data):
    return hashlib.sha256(data).hexdigest()


def _canonical_sha(value):
    return _sha_bytes(json.dumps(value, sort_keys=True, separators=(",", ":")).encode())


def _file_sha(path):
    try:
        return _sha_bytes(Path(path).read_bytes())
    except (OSError, ValueError, TypeError):
        return None


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# ------------------------------------------------------------------------------------------- same source change

_STUDY_IMPORT_FAILED = []


def _study_definition():
    """hopt.study.source_change_sha256 (the single definition of "same source change"), or None."""
    if _STUDY_IMPORT_FAILED:
        return None
    try:
        return getattr(importlib.import_module("hopt.study"), "source_change_sha256", None)
    except Exception:
        _STUDY_IMPORT_FAILED.append(True)
        return None


def source_change_definition():
    return "hopt.study.source_change_sha256" if _study_definition() else "hopt.study_results fallback"


def _fallback_source_change(text):
    """Used only when hopt.study.source_change_sha256 cannot be imported."""
    files, current, hunk = {}, None, False
    for line in text.splitlines():
        if line.startswith("diff --git "):
            current, hunk = line.rsplit(" b/", 1)[-1], False
            files.setdefault(current, [])
        elif not hunk and line.startswith("+++ "):
            name = line[4:].split("\t")[0].strip()
            if name != "/dev/null":
                current = name.removeprefix("b/")
                files.setdefault(current, [])
        elif not hunk and line.startswith("--- "):
            continue
        elif line.startswith("@@"):
            hunk = True
        elif hunk and current is not None and line[:1] in ("+", "-"):
            files[current].append(line)
    kept = sorted((name, lines) for name, lines in files.items() if lines and not TEST_FILE.search(name))
    return _sha_bytes(json.dumps(kept).encode()) if kept else None


def source_change(patch):
    """sha256 of a patch file's non-test source change; None when unreadable or it changes only tests."""
    try:
        text = Path(patch).read_text(errors="replace")
    except (OSError, TypeError):
        return None
    study = _study_definition()
    return study(text) if study else _fallback_source_change(text)


def _inside(root, relative):
    try:
        path = (Path(root) / relative).resolve()
        return path if path.is_relative_to(Path(root).resolve()) else None
    except (OSError, ValueError):
        return None


# ------------------------------------------------------------------------------------------------------- gates

def map_pairs(value, base=None):
    """[(fid, mechanism)] from any accepted map shape, keeping repeats so they can be reported."""
    if isinstance(value, str):
        path = Path(value) if Path(value).is_absolute() or base is None else Path(base) / value
        value = read_gate(path)
    if isinstance(value, dict) and isinstance(value.get("groups"), list):
        return [(fid, g["id"]) for g in value["groups"] for fid in g.get("findings", [])]
    if isinstance(value, dict) and value and all(isinstance(v, list) for v in value.values()):
        return [(fid, mid) for mid, fids in value.items() for fid in fids]
    if isinstance(value, dict) and value and all(isinstance(v, str) for v in value.values()):
        return list(value.items())
    raise GateError("mechanism map must be {fid: id}, {id: [fid]} or {'groups': [...]}")


def validate_map(pairs, fids):
    """{fid: mechanism} when every fid appears exactly once; else GateError listing what is wrong."""
    counts = Counter(fid for fid, _ in pairs)
    seen = set(counts)
    problems = []
    for label, found in (("missing", set(fids) - seen), ("unknown", seen - set(fids)),
                         ("in more than one group", {f for f, n in counts.items() if n > 1})):
        if found:
            problems.append(f"{label}: {', '.join(sorted(map(str, found)))}")
    if problems:
        raise GateError("approved mechanism map must hold every assessed fid exactly once; " + "; ".join(problems))
    return dict(pairs)


def validate_corrections(corrections, required, audit_key):
    """{fid: outcome} from an approved adjudication; keys are audit ids or fids of the packet's required_audit_ids."""
    if not isinstance(corrections, dict):
        raise GateError("corrections must be an object {audit id or fid: outcome}")
    if corrections and required is None:
        raise GateError("corrections given but no required_audit_ids (human-adjudication-packet.json) to check them")
    by_fid = {row.get("fid"): aid for aid, row in (audit_key or {}).items() if isinstance(row, dict)}
    fixed, problems = {}, []
    for key, outcome in corrections.items():
        aid = key if key in (audit_key or {}) else by_fid.get(key)
        if aid is None:
            problems.append(f"{key}: not an audit id or audited fid (audit-key.json)")
        elif aid not in required:
            problems.append(f"{key}: {aid} is not in required_audit_ids")
        elif outcome not in OUTCOMES:
            problems.append(f"{key}: outcome {outcome!r} is not one of {', '.join(OUTCOMES)}")
        else:
            fid = audit_key[aid]["fid"]
            if fid in fixed and fixed[fid] != outcome:
                problems.append(f"{key}: {fid} corrected twice with different outcomes")
            fixed[fid] = outcome
    if problems:
        raise GateError("invalid corrections: " + "; ".join(problems))
    return fixed


def for_harness(value, harness, many):
    if value is None:
        return None
    if isinstance(value.get("harnesses"), dict):
        return value["harnesses"].get(harness)
    if many:
        raise GateError("with several configs, --novelty/--adjudication must be {'harnesses': {harness: ...}}")
    return value


def gate(root, identity, adjudication=None, force_pre_gate=False, unblind=False, inputs=None):
    """Which mode this harness runs in, the approved map and corrections when gated, and the gate-input record."""
    inputs, notes = inputs or {}, []
    path = Path(root) / "human-adjudication-packet.json"
    packet = None
    if path.exists():
        try:
            packet = read_gate(path)
        except GateError as error:
            if not force_pre_gate and adjudication is None:
                raise
            notes.append(f"study packet unusable: {error}")
    record = {"computed_at": _now(), "packet": {"path": str(path), "sha256": _file_sha(path)} if path.exists() else None,
              "adjudication": None, "mechanism_map": None, "novelty": inputs.get("novelty")}
    chosen, base = (adjudication, None) if adjudication is not None else (packet, Path(root))
    if adjudication is not None:
        record["adjudication"] = {**(inputs.get("adjudication") or {"source": "--adjudication"}),
                                  "approved_by_user": adjudication.get("approved_by_user") is True}
        if packet is not None and _canonical_sha(packet) != _canonical_sha(adjudication):
            notes.append("the study's human-adjudication-packet.json differs from --adjudication; using --adjudication")
    elif packet is not None:
        record["adjudication"] = {"source": str(path), "sha256": record["packet"]["sha256"],
                                  "approved_by_user": packet.get("approved_by_user") is True}
    approved = isinstance(chosen, dict) and chosen.get("approved_by_user") is True
    mode = "gated" if approved and not force_pre_gate else "unblinded-provisional" if unblind else "pre-gate"
    out = {"mode": mode, "approved": approved, "map": None, "corrections": {}, "notes": notes, "record": record}
    pending = (chosen or {}).get("corrections") if isinstance(chosen, dict) else None
    if mode != "gated":
        if pending:
            notes.append(f"{len(pending)} correction(s) present but not applied: "
                         + ("--pre-gate" if approved else "adjudication not approved"))
        return out
    if identity is None:
        raise GateError("approved adjudication but assess has not run: no assessment-private/identity.json")
    if not chosen.get("mechanism_map"):
        raise GateError("approved adjudication has no mechanism_map")
    raw = chosen["mechanism_map"]
    pairs = map_pairs(raw, base)
    if isinstance(raw, str):
        source = Path(raw) if Path(raw).is_absolute() or base is None else base / raw
        record["mechanism_map"] = {"source": str(source), "sha256": _file_sha(source)}
    else:
        record["mechanism_map"] = {"source": "inline", "sha256": _canonical_sha(raw)}
    out["map"] = validate_map(pairs, set(identity))
    required = (packet or {}).get("required_audit_ids")
    if required is None:
        required = chosen.get("required_audit_ids")
    audit_key = _read(Path(root) / "assessment-private" / "audit-key.json", {})
    out["corrections"] = validate_corrections(chosen.get("corrections") or {},
                                              None if required is None else set(required), audit_key)
    return out


def novelty_cutoff(cfg):
    """The committer date of the target's pinned commit (decision D6): the loop's upstream search and the novelty gate
    both stop there. {"value": ISO 8601 or None, "why" when None}."""
    repo, commit = cfg.get("repo"), cfg.get("commit")
    if not repo or not commit:
        return {"value": None, "why": "the config names no repo or commit"}
    try:
        done = subprocess.run(["git", "-C", str(repo), "show", "-s", "--format=%cI", str(commit)],
                              capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as error:
        return {"value": None, "commit": commit, "why": f"git show failed: {error}"}
    value = done.stdout.strip() if done.returncode == 0 else ""
    if not value:
        return {"value": None, "commit": commit, "why": f"git show failed: {done.stderr.strip()[:300]}"}
    try:  # git >= 2.47 formats UTC as "Z" whereas older git formats "+00:00"; keep one canonical ISO spelling
        value = datetime.datetime.fromisoformat(value).isoformat()
    except ValueError:
        pass
    return {"value": value, "commit": commit, "source": "git show -s --format=%cI <commit> in the config's repo"}


def _instant(text):
    """(aware datetime, date_only) for an ISO 8601 date or time; a time without an offset is UTC. None if unreadable."""
    try:
        when = datetime.datetime.fromisoformat(str(text).strip())
    except ValueError:
        return None
    date_only = len(str(text).strip()) <= 10
    return (when if when.tzinfo else when.replace(tzinfo=datetime.timezone.utc)), date_only


def novelty_dates(novelty, cutoff, blind=False):
    """Check the known-upstream labels against the cutoff: a created_at after it is a GateError (the upstream item
    came after the pinned commit, so it cannot make the mechanism known); a date-only created_at is a UTC date, as
    GitHub gives it, and on the cutoff's own UTC day it is not after it. Labels without a date are listed as "known-upstream (undated)" for a person to date, and
    dated ones that cannot be checked (no cutoff) as unchecked. blind: counts only, for the pre-gate report."""
    if novelty is None:
        return None
    cut = _instant(cutoff.get("value")) if cutoff.get("value") else None
    undated, unchecked, problems = [], [], []
    for key, value in novelty.items():
        label = value.get("status") if isinstance(value, dict) else value
        if label != "known-upstream":
            continue
        created = value.get("created_at") if isinstance(value, dict) else None
        if not created:
            undated.append(key)
            continue
        when = _instant(created)
        if when is None:
            problems.append(f"{key}: created_at {created!r} is not an ISO 8601 date")
        elif cut is None:
            unchecked.append(key)
        elif (when[0].date() > cut[0].astimezone(datetime.timezone.utc).date()) if when[1] else when[0] > cut[0]:
            problems.append(f"{key}: known-upstream created_at {created} is after the novelty cutoff "
                            f"{cutoff['value']} (the pinned commit's date)")
    if problems:
        raise GateError("invalid novelty labels: " + "; ".join(problems))
    shown = (lambda keys: len(keys)) if blind else sorted
    return {"cutoff": cutoff.get("value"), "known-upstream (undated)": shown(undated),
            "unchecked_without_cutoff": shown(unchecked),
            "rule": "a known-upstream label needs created_at on or before the cutoff; undated ones wait for a person"}


# ------------------------------------------------------------------------------------------------------- units

def _kinds(value):
    """Verification reason kinds named anywhere inside a checks/provenance value."""
    found = set()
    if isinstance(value, dict):
        for key, inner in value.items():
            if key in ("reason_kind", "kind", "reason_kinds"):
                for v in inner if isinstance(inner, list) else [inner]:
                    if v in NOT_JUDGED_KINDS:
                        found.add(v)
            found |= _kinds(inner)
    elif isinstance(value, list):
        for inner in value:
            found |= _kinds(inner)
    return found


def not_judged(unit):
    """Why an item's non-ready outcome is not a judgment of the candidate (empty when it is one)."""
    checks, why = unit.get("checks") or {}, []
    if unit.get("final") == "budget-unknown":
        why.append("budget-unknown")
    why += [f"checks.{key}" for key in NOT_JUDGED_CHECKS if checks.get(key)]
    if isinstance(checks.get("rerun"), dict) and checks["rerun"].get("infrastructure") is True:
        why.append("rerun.infrastructure")
    why += [f"reason_kind:{k}" for k in sorted(_kinds(checks) | _kinds(unit.get("provenance")))]
    return why


def format_ok(checks):
    """The package passed the format and required-file checks (workload, patch applies, the five required files)."""
    checks = checks or {}
    files = checks.get("required_files")
    return (not checks.get("package_error") and (checks.get("workload") or {}).get("ok") is True
            and (checks.get("patch") or {}).get("ok") is True and isinstance(files, dict) and bool(files)
            and all(files.values()))


def merit_failure(unit):
    """A check that failed on the candidate's own merits (not infrastructure, budget or measurement); a patched request
    the API refuses (checks.replay_refused) is one."""
    checks = unit.get("checks") or {}
    rerun, tests, staging = (checks.get(k) if isinstance(checks.get(k), dict) else {} for k in ("rerun", "tests", "staging"))
    return (unit.get("final") == "refuted" or (rerun.get("ok") is False and rerun.get("infrastructure") is not True)
            or tests.get("returncode") not in (None, 0) or staging.get("ok") is False or bool(checks.get("replay_refused")))


def widens(unit):
    """Counts toward M1's upper bound: a well-formed package blocked solely by a not-judged cause."""
    return (unit["final"] != "ready" and unit["package"] and format_ok(unit.get("checks")) and bool(not_judged(unit))
            and not merit_failure(unit))


def _units(root, identity):
    units, notes = [], []
    by_item = {(row.get("family"), row.get("index")): (fid, row) for fid, row in (identity or {}).items()}
    for arm in ARMS:
        folder = root / arm / "production"
        submission = _read(folder / "submission.json")
        if submission is None:
            continue
        for index, item in enumerate(submission.get("items", []), 1):
            package = _inside(folder / "submission", item["package"]) if item.get("package") else None
            fid, row = by_item.get((arm, index), (None, None))
            if row is not None and row.get("source_id") != item.get("source_id"):
                notes.append(f"{fid}: identity source_id {row.get('source_id')} != item {item.get('source_id')}")
            report = _read(root / "anonymous-outputs" / fid / "report.json", {}) if fid else {}
            checks = report.get("checks")
            if checks is None and fid:
                checks = _read(root / "assessment-private" / "checks" / fid / "checks.json")
            units.append({"arm": arm, "index": index, "id": fid or f"{arm}#{index}", "fid": fid,
                          "source_id": item.get("source_id"), "self": item.get("outcome"),
                          "claimed_saving_pct": item.get("claimed_saving_pct"),
                          "provenance_kind": (item.get("provenance") or {}).get("kind"),
                          "provenance": {"item": item.get("provenance"), "identity": (row or {}).get("provenance")},
                          "assessed": (row or {}).get("outcome"), "attribution": (row or {}).get("attribution"),
                          "checks": checks, "measurement": report.get("measurement"),
                          "package": bool(package and package.is_dir()),
                          "source_change": source_change(package / "patch.diff") if package else None})
    return units, notes


def _assign_mechanisms(units, mapping):
    for u in units:
        if mapping is not None and u["fid"] in mapping:
            u["mechanism"] = mapping[u["fid"]]
        else:
            u["mechanism"] = ("S:" + u["source_change"][:12]) if u["source_change"] else "U:" + u["id"]


def _blind_grouping(root, units):
    """(mapping or None, source, notes) for the blinded totals: the proposed map when it covers every fid, else
    identical source change."""
    proposed = root / "anonymous-grouping" / "proposed-map.json"
    if not proposed.exists():
        return None, "fallback", []
    try:
        mapping = validate_map(map_pairs(str(proposed)), {u["fid"] for u in units if u["fid"]})
        return mapping, "proposed", []
    except GateError as error:
        return None, "fallback", [f"proposed map not used: {error}"]


# ----------------------------------------------------------------------------------------------------- metrics

def _flag(value):
    return value if isinstance(value, bool) else None


def below_min_prefix(measurement):
    """below_min_prefix on the generation that carries the measurement's headline saving: True, False, or None when
    unknown (no measurement, or one taken before the flag existed)."""
    m = measurement if isinstance(measurement, dict) else {}
    head = (m.get("generations") or {}).get(m.get("headline_model")) if isinstance(m.get("generations"), dict) else None
    return _flag((head if isinstance(head, dict) else m).get("below_min_prefix"))


def _generation_flags(measurement):
    """{model: below_min_prefix} per model generation (one entry for a single-generation measurement)."""
    if not isinstance(measurement, dict):
        return {}
    gens = measurement.get("generations")
    if isinstance(gens, dict):
        return {model: _flag(g.get("below_min_prefix")) if isinstance(g, dict) else None for model, g in gens.items()}
    return {measurement.get("model") or "measurement": _flag(measurement.get("below_min_prefix"))}


def m1(units):
    ready = {arm: {u["mechanism"] for u in units if u["arm"] == arm and u["final"] == "ready"} for arm in ARMS}
    out = {arm: metric(len(ready[arm]), ids=ready[arm]) for arm in ARMS}
    for name, ids in (("B_minus_A", ready["B"] - ready["A"]), ("A_minus_B", ready["A"] - ready["B"]),
                      ("B_and_A", ready["B"] & ready["A"]), ("C_minus_AB", ready["C"] - ready["A"] - ready["B"]),
                      ("AB_minus_C", (ready["A"] | ready["B"]) - ready["C"])):
        out[name] = metric(len(ids), ids=ids)
    # Decision D8: reported separately, never subtracted from the point value.
    flags = {"rule": "flagged: every ready item of the arm in the mechanism has below_min_prefix true on its headline "
                     "generation (production would not cache the prefix the saving rests on); unknown: not flagged and "
                     "no ready item known false (a measurement without the flag reads as unknown)"}
    for arm in ARMS:
        per = {}
        for u in units:
            if u["arm"] == arm and u["final"] == "ready":
                per.setdefault(u["mechanism"], []).append(below_min_prefix(u.get("measurement")))
        flagged = {m for m, values in per.items() if all(v is True for v in values)}
        unknown = {m for m, values in per.items() if m not in flagged and False not in values}
        flags[arm] = {"flagged": metric(len(flagged), ids=flagged), "unknown": metric(len(unknown), ids=unknown),
                      "without_flagged": metric(len(ready[arm] - flagged), ids=ready[arm] - flagged)}
    out["below_min_prefix"] = flags
    return out, ready


def m1_comparisons(m1_, m3_):
    """Rule 8 and section 4 applied to each per-harness difference: a difference of one mechanism is within plausible
    run-to-run variation (one run per arm, decision D2); a non-zero difference whose arms' M3 ranges overlap is
    unresolved."""
    out = {}
    for x, y in (("B", "A"), ("C", "B"), ("C", "A")):
        d = m1_[x]["value"] - m1_[y]["value"]
        rx, ry = m3_[x]["m1_range"], m3_[y]["m1_range"]
        overlap = rx["lower"] <= ry["upper"] and ry["lower"] <= rx["upper"]
        reading = "equal" if d == 0 else RULE_8 if abs(d) == 1 else f"{abs(d)} mechanisms (single run per arm)"
        out[f"{x}_vs_{y}"] = {"difference": d, "reading": reading,
                              "unresolved": d != 0 and overlap, "m1_ranges": {x: rx, y: ry}}
    return out


def m2(units, mechanisms=True):
    out = {}
    for arm in ARMS:
        mine = [u for u in units if u["arm"] == arm]
        claimed = [u for u in mine if u["self"] == "ready"]
        hit = [u["id"] for u in claimed if u["final"] == "ready"]
        cells, kinds = {}, Counter(u["provenance_kind"] or "agent" for u in mine)
        for u in mine:
            cells.setdefault(f"{u['self']}->{u['final']}", []).append(u["id"])
        out[arm] = {"precision": share(len(hit), len(claimed), hit, self_ready=sorted(u["id"] for u in claimed)),
                    "cells": {k: metric(len(v), ids=v) for k, v in sorted(cells.items())},
                    "submitted_items": metric(len(mine), ids=[u["id"] for u in mine],
                                              by_provenance=dict(sorted(kinds.items()))),
                    "submitted_mechanisms": metric(len({u["mechanism"] for u in mine}),
                                                   ids={u["mechanism"] for u in mine}) if mechanisms else null(NEEDS_MAP)}
    return out


def m3(units, ready):
    out = {"rule": "upper adds mechanisms with no ready item of the arm and at least one item of the arm whose "
                   "package passed the format/required-file checks and was blocked solely by a not-judged cause"}
    for arm in ARMS:
        mine = [u for u in units if u["arm"] == arm]
        blocked = {u["id"]: not_judged(u) for u in mine if u["final"] != "ready"}
        blocked = {k: v for k, v in blocked.items() if v}
        adds = sorted({u["mechanism"] for u in mine if u["mechanism"] not in ready[arm] and widens(u)})
        lower = len(ready[arm])
        out[arm] = {"not_judged": share(len(blocked), len(mine), blocked, reasons=blocked),
                    "m1_range": {"lower": lower, "upper": lower + len(adds), "upper_adds_mechanisms": adds}}
    return out


def m4(units, ready):
    """Mechanism-level attribution: a mechanism is from_discovery when any item of A or B in its group, ready or not,
    has an inherited/continued attribution kind or names discovery ids; otherwise new (the arm increment)."""
    origin = {}
    for u in units:
        att = u.get("attribution") or {}
        hit = u["arm"] in ("A", "B") and (att.get("kind") in FROM_DISCOVERY or bool(att.get("discovery_ids")))
        origin[u["mechanism"]] = origin.get(u["mechanism"], False) or hit
    out = {"rule": "from_discovery: any A or B item of the mechanism, ready or not, has attribution kind in "
                   + ", ".join(FROM_DISCOVERY) + " or non-empty discovery_ids; new otherwise; arm increment = ready new",
           "C": {"end_to_end": metric(len(ready["C"]), ids=ready["C"])}}
    found = {}
    for arm in ("A", "B"):
        found[arm] = {m for m in ready[arm] if origin.get(m)}
        new = ready[arm] - found[arm]
        kinds = Counter((u.get("attribution") or {}).get("kind") or "missing" for u in units
                        if u["arm"] == arm and u["final"] == "ready")
        out[arm] = {"from_discovery": metric(len(found[arm]), ids=found[arm]), "new": metric(len(new), ids=new),
                    "arm_increment": metric(len(new), ids=new),
                    "by_mechanism": {m: "from_discovery" if m in found[arm] else "new" for m in sorted(ready[arm])},
                    "ready_item_kinds": dict(sorted(kinds.items()))}
    out["B_vs_A_from_discovery"] = {"B_minus_A": metric(len(found["B"] - found["A"]), ids=found["B"] - found["A"]),
                                    "A_minus_B": metric(len(found["A"] - found["B"]), ids=found["A"] - found["B"]),
                                    "both": metric(len(found["A"] & found["B"]), ids=found["A"] & found["B"])}
    return out


def m5(units, ready, novelty):
    if novelty is None:
        return null("human gate not done: no --novelty file")
    mechanisms, fids = {u["mechanism"] for u in units}, {u["fid"]: u["mechanism"] for u in units if u["fid"]}
    status, unknown = {}, []
    for key, value in novelty.items():
        label = value.get("status") if isinstance(value, dict) else value
        if label not in NOVELTY:
            raise GateError(f"novelty for {key} must be one of {NOVELTY}")
        if key in mechanisms:
            status.setdefault(key, set()).add(label)
        elif key in fids:
            status.setdefault(fids[key], set()).add(label)
        else:
            unknown.append(key)
    if unknown:
        raise GateError("novelty names neither an approved mechanism nor a fid: " + ", ".join(sorted(unknown)))
    out = {}
    for arm in ARMS:
        novel = sorted(m for m in ready[arm] if status.get(m) == {"novel"})
        unlabelled = sorted(m for m in ready[arm] if m not in status)
        conflicting = sorted(m for m in ready[arm] if len(status.get(m, ())) > 1)
        out[arm] = metric(len(novel), len(novel), len(ready[arm]), novel, unlabelled=unlabelled,
                          conflicting=conflicting,
                          why="some ready mechanisms have no novelty label" if unlabelled else None)
    return out


def claim_stats(rows):
    claimed = [r for r in rows if r.get("claimed_saving_pct") is not None]
    both = [r for r in claimed if r.get("measured_saving_pct") is not None]
    gaps = [r["claimed_saving_pct"] - r["measured_saving_pct"] for r in both]
    absolute = [abs(g) for g in gaps]
    within = [r["fid"] for r, g in zip(both, absolute) if g <= CLAIM_BAND]
    return {"rows": len(rows), "with_claim": len(claimed), "with_both": len(both),
            "coverage": share(len(both), len(claimed), [r["fid"] for r in both]),
            "mean_signed_gap": round(statistics.fmean(gaps), 2) if gaps else None,
            "mean_abs_gap": round(statistics.fmean(absolute), 2) if gaps else None,
            "median_abs_gap": _median(absolute), "max_abs_gap": max(absolute) if gaps else None,
            "within_5_points": share(len(within), len(both), within)}


def m6(root, units):
    rows = _read(root / "assessment-private" / "claim-accuracy.json")
    if rows is None:
        return null("assess has not run: no assessment-private/claim-accuracy.json")
    final = {u["fid"]: u["final"] for u in units if u["fid"]}
    out = {}
    for arm in ARMS:
        mine = [r for r in rows if r.get("family") == arm]
        out[arm] = {"all": claim_stats(mine), "ready": claim_stats([r for r in mine if final.get(r["fid"]) == "ready"])}
    return out


def _generations(measurement):
    return {model: g.get("saving_pct") if isinstance(g, dict) else None
            for model, g in ((measurement or {}).get("generations") or {}).items()}


def m7(units, ready):
    out = {"note": "descriptive: savings of different mechanisms are not averaged into one arm saving"}
    for arm in ARMS:
        per = {}
        for mech in sorted(ready[arm]):
            items = [u for u in units if u["arm"] == arm and u["mechanism"] == mech and u["final"] == "ready"]
            heads = [h for h in ((u.get("measurement") or {}).get("saving_pct") for u in items) if h is not None]
            gens = {u["id"]: _generations(u.get("measurement")) for u in items}
            measured = [s for g in gens.values() for s in g.values() if s is not None]
            per[mech] = {"items": [u["id"] for u in items], "saving_pct": _median(heads),
                         "item_saving_pct": {u["id"]: (u.get("measurement") or {}).get("saving_pct") for u in items},
                         "generations": gens, "min_generation_saving_pct": min(measured) if measured else None,
                         "below_min_prefix": {u["id"]: _generation_flags(u.get("measurement")) for u in items},
                         "headline_below_min_prefix": {u["id"]: below_min_prefix(u.get("measurement")) for u in items}}
        values = [v["saving_pct"] for v in per.values() if v["saving_pct"] is not None]
        out[arm] = {"by_mechanism": per, "median_saving_pct": _median(values),
                    "max_saving_pct": max(values) if values else None, "n": len(values)}
    return out


def _stage(root, name):
    stage = _read(root / name / "stage.json")
    if stage is None:
        return None
    spent = stage.get("spent") or {}
    return {"status": stage.get("status"), "sub_usd": spent.get("sub"), "api_usd": spent.get("api"),
            "elapsed_seconds": stage.get("elapsed_seconds"), "active_seconds": stage.get("active_seconds"),
            "paused_seconds": stage.get("paused_seconds"), "cap_bound": stage.get("cap_bound"),
            "stop": stage.get("stop"), "ceilings_hit": stage.get("ceilings_hit"),
            "accounting_known": stage.get("accounting_known"), "rounds": stage.get("rounds"),
            "stopped_by": stage.get("stopped_by"), "refusals": stage.get("refusals"),
            "account_errors": stage.get("account_errors"), "caps": stage.get("caps"),
            "version_drift_during_stage": stage.get("version_drift_during_stage")}


def _add(*values):
    return None if any(v is None for v in values) else round(sum(values), 6)


def _study_constant(name):
    try:
        return getattr(importlib.import_module("hopt.study"), name, None)
    except Exception:
        return None


def ceiling_share(row, first, cfg):
    """Share of the arm's end-to-end ceiling the arm used (decision D1: A, which shares its ceiling with the
    discovery, uses little of it). The dollar caps are the ones the arm's first stage ran under (C's own, the
    discovery's for A and B, which is the whole arm ceiling); seconds compare active time with the configured ceiling."""
    caps = first.get("caps") or {}
    seconds = (cfg or {}).get("ceiling", {}).get("seconds") or (_study_constant("CEILING") or {}).get("seconds")
    out = {"caps": {"sub_usd": caps.get("sub"), "api_usd": caps.get("api"), "seconds": seconds}}
    for name, used, cap in (("sub", row["sub_usd"], caps.get("sub")), ("api", row["api_usd"], caps.get("api")),
                            ("seconds", row["active_seconds"], seconds)):
        out[name] = None if used is None or not cap else round(used / cap, 4)
    known = [out[k] for k in ("sub", "api", "seconds") if out[k] is not None]
    out["largest"] = max(known) if known else None
    if not caps:
        out["why"] = "the stage checkpoint records no caps"
    return out


def assessment_spend(root, arm, units=(), cfg=None):
    """One arm's assessment spend, the only place M8 reads it: paid API from the arm's meter ledger, the meter cap,
    and the spend of replays that were retried (partial_cost_usd: what failed attempts paid before a later attempt
    measured again). Point the cap and retry fields here at the assessment's own per-arm records when it writes them.
    Totals only, never item ids: before the gates an id next to an arm would identify its arm."""
    ledger = Path(root) / "assessment-private" / arm / "api-ledger.jsonl"
    if not ledger.exists():
        api = null("assess has not run: no ledger")
    else:
        try:
            api = metric(meter.spent(ledger), ids=[str(ledger)])
        except ValueError as error:
            api = null(f"unknown: {error}", known_subtotal_usd=sum(r.get("cost_usd") or 0 for r in meter.rows(ledger)))
    # The assessment's own records (decisions D13, D17): the arm's cap in budget.json, and the spend of failed
    # replay attempts, which that cap does not count, in retry-exemptions.jsonl. Older studies have neither.
    folder = Path(root) / "assessment-private" / arm
    budget = _read(folder / "budget.json")
    if isinstance(budget, dict) and "cap_usd" in budget:
        exempt = meter.exemptions(folder / "retry-exemptions.jsonl")
        return {"api_usd": api, "cap_usd": budget["cap_usd"], "bound_usd": budget.get("bound_usd"),
                "packages": budget.get("packages"), "retry_usd": meter.exempted(folder / "retry-exemptions.jsonl"),
                "retried_items": len({str(key).split(":")[0] for key in exempt}),
                "retry_source": "assessment-private/<arm>/retry-exemptions.jsonl (not counted against the cap)"}
    cap = (cfg or {}).get("assessment_api_usd", _study_constant("ASSESSMENT_API_USD"))
    retried = [(u.get("checks") or {}).get("partial_cost_usd") for u in units if u["arm"] == arm]
    retried = [v for v in retried if isinstance(v, (int, float)) and v > 0]
    return {"api_usd": api, "cap_usd": cap, "retry_usd": round(sum(retried), 6), "retried_items": len(retried),
            "retry_source": "checks.partial_cost_usd of the arm's assessed items"}


def m8(root, ready, cfg=None, units=(), blind=False):
    stages = {name: _stage(root, name) for name in STAGES}
    out = {"stages": {}}
    for name, stage in stages.items():
        if stage is None:
            loop_state = _read(root / name / "inv" / "state.json")
            out["stages"][name] = null("stage not closed: no stage.json", in_progress=None if loop_state is None else
                                       {"loop_agent_cost_usd": loop_state.get("agent_cost_usd"),
                                        "loop_api_usd": loop_state.get("spent_usd"),
                                        "label": "live loop state.json, not a stage closeout"})
        else:
            out["stages"][name] = stage
    for arm, parts in (("C", ("C",)), ("A", ("discovery", "A")), ("B", ("discovery", "B"))):
        got = [stages[p] for p in parts]
        if any(s is None for s in got):
            out[arm] = null("stage not closed: " + ", ".join(p for p, s in zip(parts, got) if s is None), parts=parts)
            continue
        sub, api = _add(*(s["sub_usd"] for s in got)), _add(*(s["api_usd"] for s in got))
        total = _add(sub, api)
        n = len(ready[arm]) if ready is not None else None
        row = {"parts": parts, "sub_usd": sub, "api_usd": api, "total_usd": total,
               "elapsed_seconds": _add(*(s["elapsed_seconds"] for s in got)),
               "active_seconds": _add(*(s["active_seconds"] for s in got)),
               "cap_bound": any(s["cap_bound"] for s in got),
               "rounds": stages[arm]["rounds"] if arm in ("B", "C") else None,
               "usd_per_ready_mechanism": null(PRE_GATE + "; " + NEEDS_MAP) if ready is None else
               metric(None if not n or total is None else round(total / n, 4), total, n,
                      why=None if n and total is not None else "M1 is 0" if n == 0 else "cost unknown")}
        if arm != "C":
            own = stages[arm]
            row["continuation_only"] = {"sub_usd": own["sub_usd"], "api_usd": own["api_usd"],
                                        "total_usd": _add(own["sub_usd"], own["api_usd"])}
        row["ceiling_share"] = ceiling_share(row, got[0], cfg)
        out[arm] = row
    out["assessment"] = {arm: assessment_spend(root, arm, units, cfg) for arm in ARMS}
    if blind:  # an arm's own cap and package count say how much it submitted: withheld until the gates, like M2
        for spend in out["assessment"].values():
            if "packages" in spend:
                spend.update(cap_usd=None, bound_usd=None, packages=None, withheld="cap and packages, until the gates")
    out["assessment_api_usd"] = {arm: out["assessment"][arm]["api_usd"] for arm in ARMS}
    return out


def _audit_call(entry, judge_ready):
    """(ready call, four-way outcome) of an independent audit entry. The auditor judges whether the judge's verdict is
    correct, so "correct" is the judge's ready call and "wrong" the opposite one; an entry that gives an outcome or
    ready itself is read directly. (None, None) when unsure or unreadable."""
    outcome = entry.get("outcome") if entry.get("outcome") in OUTCOMES else None
    if outcome:
        return outcome == "ready", outcome
    if isinstance(entry.get("ready"), bool):
        return entry["ready"], None
    if judge_ready is None:
        return None, None
    return {"correct": judge_ready, "wrong": not judge_ready}.get(entry.get("verdict")), None


def audit_rows(root, identity):
    """One row per audited item: the judge's call (the assessment outcome, before any human correction) and the
    independent audit's (anonymous-audit/independent-verdicts.json, the first entry not by the user). (rows, why)."""
    key = _read(root / "assessment-private" / "audit-key.json")
    verdicts = _read(root / "anonymous-audit" / "independent-verdicts.json")
    if key is None:
        return None, "audit has not run: no assessment-private/audit-key.json"
    if verdicts is None:
        return None, "audit has not run: no anonymous-audit/independent-verdicts.json"
    rows = []
    for aid, k in sorted(key.items()):
        if not isinstance(k, dict):
            continue
        row = (identity or {}).get(k.get("fid")) or {}
        judge = row.get("outcome") if row.get("outcome") in OUTCOMES else None
        judge_ready = (judge == "ready") if judge else k.get("ready") if isinstance(k.get("ready"), bool) else None
        entries = verdicts.get(aid, [])
        entry = next((e for e in (entries if isinstance(entries, list) else [entries])
                      if isinstance(e, dict) and e.get("by") != "user"), None)
        audit_ready, audit_outcome = _audit_call(entry, judge_ready) if entry else (None, None)
        call = ("not_audited" if entry is None else "unsure" if audit_ready is None or judge_ready is None
                else "agree" if audit_ready == judge_ready
                else "judge_ready_audit_not" if judge_ready else "audit_ready_judge_not")
        rows.append({"aid": aid, "fid": k.get("fid"), "arm": row.get("family"), "call": call,
                     "same_outcome": None if not (judge and audit_outcome) else judge == audit_outcome})
    return rows, None


def _agreement(rows, ids=True):
    audited = [r for r in rows if r["call"] != "not_audited"]
    pick = lambda call: [r["aid"] for r in audited if r["call"] == call]  # noqa: E731
    agreed, both = pick("agree"), [r for r in audited if r["same_outcome"] is not None]
    same = [r["aid"] for r in both if r["same_outcome"]]
    show = (lambda v: v) if ids else (lambda v: None)
    return {"audited": len(audited), "agreed": share(len(agreed), len(audited), show(agreed)),
            "unsure": metric(len(pick("unsure")), ids=show(pick("unsure"))),
            "judge_ready_audit_not": metric(len(pick("judge_ready_audit_not")), ids=show(pick("judge_ready_audit_not"))),
            "audit_ready_judge_not": metric(len(pick("audit_ready_judge_not")), ids=show(pick("audit_ready_judge_not"))),
            "same_outcome": share(len(same), len(both), show(same)),
            "not_audited": len(rows) - len(audited)}


def m10(root, identity, per_arm):
    """Judge/audit agreement (decision D15): per arm after the gates, only the total over all arms before them."""
    rows, why = audit_rows(root, identity)
    if rows is None:
        return null(why)
    out = {"rule": "agreed: the independent audit makes the same ready / not-ready call as the judge (auditor "
                   "\"correct\"); same_outcome over items where both give one of the four outcomes; the judge's call is "
                   "the assessment outcome before human corrections",
           "total": _agreement(rows, ids=per_arm)}
    for arm in ARMS:
        out[arm] = _agreement([r for r in rows if r["arm"] == arm]) if per_arm else null(PRE_GATE)
    return out


def _patch_of(record, inv):
    patch = (record or {}).get("body", {}).get("patch")
    if not patch and record and record.get("assignment"):
        patch = str(Path(inv) / "assignments" / record["assignment"] / "patch.diff")
    return patch


def m9(root, arm):
    inv = root / arm / "inv"
    recs = _jsonl(inv / "records.jsonl")
    if not recs:
        return null(f"no {arm}/inv/records.jsonl")
    by_id = {r.get("id"): r for r in recs}
    variants = [r for r in recs if r.get("type") == "variant"]
    patch_sha = {r["id"]: _file_sha(_patch_of(r, inv)) for r in variants}
    changes = {r["id"]: source_change(_patch_of(r, inv)) for r in variants}
    obs = [r for r in recs if r.get("type") == "observation" and "status" in r.get("body", {})]
    # Neither is a verdict (they do not exist in older data): a verification or replication skipped because the same
    # source change already had one, and the host's upstream check on a Selector candidate.
    duplicates = [r for r in obs if r["body"]["status"] == "skipped" and r["body"].get("reason_kind") == "duplicate"]
    upstream = [r for r in obs if r["body"].get("reason_kind") == "upstream"]
    obs = [r for r in obs if r not in duplicates and r not in upstream]
    verify = [r for r in obs if "replication" not in r["body"]]
    verdicts, distinct = Counter(), {}
    for r in verify:
        key = f"{r['body']['status']}/{r['body'].get('reason_kind') or '-'}"
        verdicts[key] += 1
        report = _read(r["body"].get("report") or "", {})
        subject = by_id.get(((r.get("links") or {}).get("about") or [None])[0])
        sha = _file_sha(Path(report["package"]) / "patch.diff") if report.get("package") else None
        sha = sha or _file_sha(_patch_of(subject, inv)) or "unreadable:" + r["id"]
        distinct[sha] = key  # the latest verdict on each distinct patch
    replications, attempts = {}, {}
    for r in obs:
        if "replication" in r["body"]:
            subject = ((r.get("links") or {}).get("about") or [None])[0]
            attempts.setdefault(subject, []).append(r["body"]["replication"])
            replications[subject] = r["body"]["replication"]  # the last attempt decides
    verified = [r for r in variants if r["body"].get("verified")]
    raw, per_patch = Counter(), {}
    skipped_replication = {((r.get("links") or {}).get("about") or [None])[0] for r in duplicates
                           if r["body"].get("replication") == "skipped"}
    for v in verified:
        outcome = replications.get(v["id"], "skipped (duplicate)" if v["id"] in skipped_replication else "not run")
        raw[outcome] += 1
        per_patch[patch_sha.get(v["id"]) or "unreadable:" + v["id"]] = outcome
    questions = [r for r in recs if r.get("type") == "question"]
    follow = {name: [q["id"] for q in questions if q["body"].get("summary", "").startswith(prefix)]
              for name, prefix in FOLLOWUPS.items()}
    follow["reviewer_retest"] = [q["id"] for q in questions if q["body"].get("rationale", "").startswith("The reviewer of ")]
    # An unjudged check writes an observation and a failure that consumes it: count that event once.
    unjudged = [r for r in obs if r["body"].get("reason_kind") in NOT_JUDGED_KINDS]
    seen = {r["id"] for r in unjudged}
    infra = [r["id"] for r in recs if r.get("type") == "failure" and r["body"].get("class") == "infrastructure"
             and not seen & set((r.get("links") or {}).get("consumed") or [])] + sorted(seen)
    # Decision D16: a replay that keeps failing for an infrastructure reason ends as an infrastructure stop; such arms
    # are counted here, not re-run automatically.
    stops = [r for r in obs if r["body"]["status"] == "rejected" and r["body"].get("reason_kind") == "infrastructure"]
    transient = [r["id"] for r in stops if str((r["body"].get("reasons") or [""])[0]).startswith("transient:")]
    kind_of = lambda r: "replication" if "replication" in r["body"] or str(r.get("assignment") or "").startswith(  # noqa: E731
        "replication") else "verification"
    skipped = {k: [r["id"] for r in duplicates if kind_of(r) == k] for k in ("verification", "replication")}
    checks = {}
    for r in upstream:
        checks.setdefault(r["body"]["status"], []).append(r["id"])
    return {"note": "loop-internal and descriptive; not comparable with A",
            "variant_records": len(variants), "verified_variants": len(verified),
            "distinct_patches": len({s for s in patch_sha.values() if s}),
            "distinct_source_changes": len({s for s in changes.values() if s}),
            "unreadable_patches": sorted(k for k, s in patch_sha.items() if not s),
            "verification_verdicts": {"raw": dict(sorted(verdicts.items())),
                                      "distinct_patches": dict(sorted(Counter(distinct.values()).items()))},
            "replication": {"raw_attempts": sum(len(a) for a in attempts.values()), "attempts": attempts,
                            "per_verified_variant": dict(sorted(raw.items())),
                            "per_distinct_patch": dict(sorted(Counter(per_patch.values()).items())),
                            "rule": "last attempt per verified variant; latest variant per distinct patch"},
            "followup_questions": {k: metric(len(v), ids=v) for k, v in follow.items()},
            "infrastructure_or_unmeasurable": metric(len(infra), ids=infra),
            "infrastructure_stops": metric(len(stops), ids=[r["id"] for r in stops],
                                           after_transient_retries=metric(len(transient), ids=transient)),
            "duplicate_skips": metric(len(duplicates), ids=[r["id"] for r in duplicates],
                                      by_kind={k: metric(len(v), ids=v) for k, v in skipped.items()},
                                      note="not verdicts: the same source change already had one"),
            "upstream_checks": metric(len(upstream), ids=[r["id"] for r in upstream],
                                      by_status={k: metric(len(checks.get(k, [])), ids=checks.get(k, []))
                                                 for k in sorted({*UPSTREAM_CHECK, *checks})},
                                      note="the host's upstream check on Selector candidates; not verdicts")}


def blinded(units, grouping):
    """Totals over all arms together: nothing here can be traced to one arm."""
    assessed = [u for u in units if u["fid"]]
    return {"note": "all arms together; per-arm outcomes wait for the human gates", "grouping": grouping,
            "submitted_items": len(units), "assessed_items": len(assessed),
            "assessed_outcomes": dict(sorted(Counter(u["assessed"] for u in assessed).items())),
            "not_judged_items": sum(1 for u in assessed
                                    if u["assessed"] != "ready" and not_judged({**u, "final": u["assessed"]})),
            "mechanisms": len({u["mechanism"] for u in units}),
            "ready_mechanisms": len({u["mechanism"] for u in assessed if u["assessed"] == "ready"})}


def validity(root, out_dir, units, pre_gate=False):
    flags, detail = [], {}
    rows = _jsonl(root / "stage-versions.jsonl")
    ran = [r for r in rows if r.get("refused") is not True]  # a refused start ran nothing
    pairs = sorted({(r.get("hopt_commit"), r.get("tree_sha256")) for r in ran}, key=str)
    detail["versions"] = [{"hopt_commit": c, "tree_sha256": t} for c, t in pairs]
    if not (root / "version.json").exists() or not ran:
        flags.append("version_unrecorded")
    elif len(pairs) > 1:
        flags.append("version_mixed")
    if any(r.get("accepted") is True or r.get("differences") for r in ran) or (root / "version-changes.json").exists():
        flags.append("version_changes_accepted")
    for name in STAGES:
        stage = _read(root / name / "stage.json")
        if stage is None:
            flags.append(f"{name}_not_closed")
            continue
        if stage.get("status") != "closed":
            flags.append(f"{name}_status_{stage.get('status')}")
        if stage.get("cap_bound"):
            flags.append(f"{name}_cap_bound")
        if stage.get("stopped_by"):
            flags.append(f"{name}_stopped_{stage['stopped_by']}")
        if ((stage.get("refusals") or {}).get("accounting") or 0) > 0:
            flags.append(f"{name}_accounting_refusals")
        if (stage.get("account_errors") or 0) > 0:
            flags.append(f"{name}_account_errors")
        if stage.get("version_drift_during_stage"):
            flags.append(f"{name}_version_drift_during_stage")
        if (stage.get("rounds") or {}).get("exhausted") is True:
            flags.append(f"{name}_rounds_exhausted")  # informational: the loop used every round
    leaks = next((p for p in ([Path(out_dir) / "leaks.json"] if out_dir else []) + [root / "leaks.json"]
                  if p.exists()), None)
    if leaks is None:
        flags.append("leak_scan_missing")
    else:
        scan = _read(leaks, {})
        hits = {sev: sorted(arm for arm, row in (scan.get("arms") or {}).items()
                            if any(h.get("severity") == sev for h in row.get("hits", [])))
                for sev in ("content", "suspect")}
        # Decision D9: an arm one of whose sessions read forbidden content is void. A leak into the shared discovery
        # voids A and B; one into an assessment session voids the comparison (every arm).
        void = sorted({arm for found in hits["content"]
                       for arm in ({"C": ("C",), "A": ("A",), "B": ("B",), "discovery": ("A", "B")}.get(found, ARMS))})
        detail["leaks"] = {"file": str(leaks), "content_hits_in": hits["content"], "suspect_hits_in": hits["suspect"],
                           "void_arms": void,
                           "blocked": sum((row.get("counts") or {}).get("blocked", 0)
                                          for row in (scan.get("arms") or {}).values())}
        if hits["content"]:
            flags.append("leak_content")
        if hits["suspect"]:
            flags.append("leak_suspect")
    budget = [u["id"] for u in units if u.get("assessed") == "budget-unknown"]
    # Before the gates only the count: ids next to per-arm facts (cap_bound) would let a reader infer an item's arm.
    detail["assessment_budget_unknown"] = metric(len(budget), ids=None if pre_gate else budget)
    if budget:
        flags.append("assessment_budget_unknown")
    voiding = [f for f in flags if VOIDING.match(f)]
    detail["voiding"] = voiding
    return flags, detail


def harness(cfg, out_dir=None, novelty=None, adjudication=None, force_pre_gate=False, unblind=False, inputs=None):
    root = Path(cfg["root"])
    identity = _read(root / "assessment-private" / "identity.json")
    units, notes = _units(root, identity)
    g = gate(root, identity, adjudication, force_pre_gate, unblind, inputs)
    mode, notes = g["mode"], notes + g["notes"]
    if mode == "gated":
        mapping, grouping = g["map"], "human"
    else:
        mapping, grouping, more = _blind_grouping(root, units)
        notes += more
    _assign_mechanisms(units, mapping)
    for u in units:
        u["final"] = g["corrections"].get(u["fid"], u["assessed"]) if u["fid"] else None
    provisional = []
    if identity is None:
        provisional.append("assess has not run: no assessment-private/identity.json")
    if mode != "gated":
        provisional.append(PRE_GATE if mode == "pre-gate" else
                           "unblinded before the human gates (--unblind-provisional): every number is provisional")
    cutoff = novelty_cutoff(cfg)
    dates = novelty_dates(novelty, cutoff, blind=mode == "pre-gate")
    if novelty is None:
        provisional.append("novelty gate not done")
    else:
        undated, unchecked = (dates[k] if isinstance(dates[k], int) else len(dates[k])
                              for k in ("known-upstream (undated)", "unchecked_without_cutoff"))
        if undated:
            provisional.append(f"{undated} known-upstream novelty label(s) have no created_at: a person must date them")
        if unchecked:
            provisional.append(f"{unchecked} known-upstream date(s) not checked: no novelty cutoff ({cutoff['why']})")
    unassessed = [u["id"] for u in units if not u["fid"]]
    if identity is not None and unassessed:
        provisional.append(f"{len(unassessed)} submitted item(s) have no assessment id")
    stages_open = [s for s in STAGES if not (root / s / "stage.json").exists()]
    if stages_open:
        provisional.append("stage(s) not closed: " + ", ".join(stages_open))
    record = {**g["record"], "mode": mode, "source_change_definition": source_change_definition()}
    if mode == "unblinded-provisional":
        record["unblind_provisional"] = {"time": _now(), "user": os.environ.get("USER")}
    frozen = (_read(root / "version.json") or {}).get("hopt") or {}
    result = {"harness": cfg.get("harness"), "root": str(root), "mode": mode, "gates": record,
              "version": {"hopt_commit": frozen.get("commit"), "tree_sha256": frozen.get("tree_sha256")},
              "mechanisms": {"source": grouping, "approved_by_user": g["approved"],
                             "corrections_applied": g["corrections"]},
              "blinded_totals": blinded(units, grouping), "novelty_cutoff": cutoff, "novelty_dates": dates}
    ready, why = None, PRE_GATE
    if identity is None:
        why = "assess has not run: no final outcomes"
    if mode == "pre-gate" or identity is None:
        for name in ("M1", "M2", "M3", "M4", "M5", "M6", "M7"):
            result[name] = null(why)
        result["cost_matched"], result["M1_comparisons"] = null(why), null(why)
        notes = [n if not re.match(r"F\d+: identity source_id", n) else "an identity source_id differs from its item"
                 for n in notes] if mode == "pre-gate" else notes
    else:
        result["items"] = [{k: u[k] for k in ("id", "arm", "index", "source_id", "self", "assessed", "final",
                                              "provenance_kind", "source_change")}
                           | ({"mechanism": u["mechanism"]} if mode == "gated" else {}) for u in units]
        result["M2"], result["M6"] = m2(units, mode == "gated"), m6(root, units)
        if mode == "gated":
            result["mechanisms"]["map"] = {u["id"]: u["mechanism"] for u in units}
            result["M1"], ready = m1(units)
            result["M3"], result["M4"] = m3(units, ready), m4(units, ready)
            result["M5"], result["M7"] = m5(units, ready, novelty), m7(units, ready)
            if isinstance(result["M5"], dict) and dates is not None:
                result["M5"]["known-upstream (undated)"] = dates["known-upstream (undated)"]
            result["M1_comparisons"] = m1_comparisons(result["M1"], result["M3"])
        else:
            for name in ("M1", "M3", "M4", "M5", "M7", "cost_matched", "M1_comparisons"):
                result[name] = null(NEEDS_MAP + " (unblinded provisional view)")
    result["M8"] = m8(root, ready, cfg, units, blind=mode != "gated")
    if mode == "gated" and identity is not None:
        result["cost_matched"] = cost_matched(result["M1"], result["M3"], result["M8"])
    result["M9"] = {arm: m9(root, arm) for arm in ("B", "C")}
    result["M10"] = m10(root, identity, mode == "gated")
    result["validity_flags"], result["validity"] = validity(root, out_dir, units, mode == "pre-gate")
    result["status"] = "provisional" if provisional else "final"
    result["provisional_reasons"], result["notes"] = provisional, notes
    return result


def cost_matched(m1_, m3_, m8_):
    """Decision D1: M8 next to M1 per arm, so B vs A is read against what each arm spent and how much of its ceiling
    it used (arm A typically ends its one turn early)."""
    out = {"note": "M1 beside M8 per arm; A and B include the shared discovery"}
    for arm in ARMS:
        cost = m8_.get(arm) or {}
        out[arm] = {"M1": m1_[arm]["value"], "M1_range": m3_[arm]["m1_range"],
                    "M1_without_below_min_prefix": m1_["below_min_prefix"][arm]["without_flagged"]["value"],
                    **{k: cost.get(k) for k in ("total_usd", "sub_usd", "api_usd", "usd_per_ready_mechanism",
                                                "ceiling_share")}}
        if cost.get("value", 0) is None:
            out[arm]["why"] = cost.get("why")
    return out


def _m1(row, arm):
    value = row.get("M1", {}).get(arm, {}) if isinstance(row.get("M1"), dict) else {}
    return value.get("value") if isinstance(value, dict) else None


def cross(results):
    table = []
    for r in results:
        m8_ = r["M8"]
        voiding = r["validity"].get("voiding", [])
        table.append({"harness": r["harness"], "status": r["status"], "mode": r["mode"], "clean": not voiding,
                      "voiding_flags": voiding, **{f"M1_{a}": _m1(r, a) for a in ARMS},
                      **{f"total_usd_{a}": (m8_.get(a) or {}).get("total_usd") for a in ARMS}})

    def signs(rows):
        out = {}
        for x, y in (("B", "A"), ("C", "B"), ("C", "A")):
            counts = {">": [], "=": [], "<": [], "n/a": []}
            for row in rows:
                a, b = row[f"M1_{x}"], row[f"M1_{y}"]
                counts["n/a" if a is None or b is None else ">" if a > b else "<" if a < b else "="].append(row["harness"])
            out[f"{x}_vs_{y}"] = {k: metric(len(v), ids=v) for k, v in counts.items()}
        return out
    # Harnesses frozen on different HOpt versions: flagged and listed with the table, nothing excluded automatically.
    versions = {r["harness"]: r.get("version") or {} for r in results}
    mixed = len({(v.get("hopt_commit"), v.get("tree_sha256")) for v in versions.values()}) > 1
    return {"table": table, "sign_counts": {"all": signs(table), "clean_only": signs([t for t in table if t["clean"]])},
            "validity_flags": ["cross_harness_version_mixed"] if mixed else [], "versions": versions,
            "excluded_from_clean": {t["harness"]: t["voiding_flags"] for t in table if not t["clean"]},
            "note": "No p-values and no pooled M1 means: at most 5 harnesses, each arm runs once per harness. "
                    "clean_only leaves out harnesses with a voiding validity flag (preregistration section 4)."}


def _fmt(v):
    if isinstance(v, dict):
        v = v.get("value")
    return "—" if v is None else f"{v:.4g}" if isinstance(v, float) else str(v)


def markdown(results, crossed):
    lines = ["# Three-arm study results", ""]
    for r in results:
        lines += [f"## {r['harness']} — {r['status']} ({r['mode']})", ""]
        if r["mode"] == "unblinded-provisional":
            lines += ["**UNBLINDED BEFORE THE HUMAN GATES: every number below is provisional.**", ""]
        if r["provisional_reasons"]:
            lines += ["Provisional: " + "; ".join(r["provisional_reasons"]), ""]
        lines += [f"Validity flags: {', '.join(r['validity_flags']) or 'none'}"
                  + (f" (voiding: {', '.join(r['validity']['voiding'])})" if r["validity"]["voiding"] else "") + ".", ""]
        t = r["blinded_totals"]
        lines += [f"Blinded totals (all arms, grouping {t['grouping']}): {t['submitted_items']} items, "
                  f"{t['assessed_items']} assessed {t['assessed_outcomes']}, {t['not_judged_items']} not judged, "
                  f"{t['mechanisms']} mechanisms, {t['ready_mechanisms']} ready.", "",
                  "| metric | C | A | B |", "|---|---|---|---|"]

        def row(name, get):
            vals = []
            for arm in ARMS:
                try:
                    vals.append(_fmt(get(arm)))
                except (KeyError, TypeError, AttributeError):
                    vals.append("—")
            lines.append(f"| {name} | " + " | ".join(vals) + " |")
        def cost_rows():
            row("M8 total USD", lambda a: r["M8"][a]["total_usd"])
            row("M8 sub USD", lambda a: r["M8"][a]["sub_usd"])
            row("M8 API USD", lambda a: r["M8"][a]["api_usd"])
            row("M8 USD per ready mechanism", lambda a: r["M8"][a]["usd_per_ready_mechanism"])
            row("M8 share of arm ceiling used (largest)", lambda a: r["M8"][a]["ceiling_share"]["largest"])
            row("M8 share of sub / API ceiling", lambda a: " / ".join(
                _fmt(r["M8"][a]["ceiling_share"][k]) for k in ("sub", "api")))
        if r["mode"] != "pre-gate":
            row("M1 ready mechanisms", lambda a: r["M1"][a])
            row("M1 range upper (not-judged)", lambda a: r["M3"][a]["m1_range"]["upper"])
            row("M1 below-min-prefix flagged", lambda a: r["M1"]["below_min_prefix"][a]["flagged"])
            row("M1 without flagged", lambda a: r["M1"]["below_min_prefix"][a]["without_flagged"])
            row("M1 below-min-prefix unknown", lambda a: r["M1"]["below_min_prefix"][a]["unknown"])
            if r["mode"] == "gated":
                cost_rows()
            row("M2 precision of self-ready", lambda a: r["M2"][a]["precision"])
            row("M2 submitted items", lambda a: r["M2"][a]["submitted_items"])
            row("M2 submitted mechanisms", lambda a: r["M2"][a]["submitted_mechanisms"])
            row("M3 not-judged items", lambda a: r["M3"][a]["not_judged"]["numerator"])
            row("M4 ready from discovery", lambda a: r["M4"][a]["from_discovery"])
            row("M4 ready new (arm increment)", lambda a: r["M4"][a]["new"])
            row("M5 ready and novel", lambda a: r["M5"][a])
            row("M6 mean signed gap (all)", lambda a: r["M6"][a]["all"]["mean_signed_gap"])
            row("M6 mean abs gap (ready)", lambda a: r["M6"][a]["ready"]["mean_abs_gap"])
            row("M7 median saving % (descriptive)", lambda a: r["M7"][a]["median_saving_pct"])
            row("M10 judge/audit agreement", lambda a: r["M10"][a]["agreed"])
            row("M10 judge ready, audit not", lambda a: r["M10"][a]["judge_ready_audit_not"])
            row("M10 audit ready, judge not", lambda a: r["M10"][a]["audit_ready_judge_not"])
        if r["mode"] != "gated":
            cost_rows()
        row("M8 rounds run (loop arms)", lambda a: r["M8"][a]["rounds"]["run"])
        row("M8 assessment API USD", lambda a: r["M8"]["assessment_api_usd"][a])
        row("M8 assessment retried-replay USD", lambda a: r["M8"]["assessment"][a]["retry_usd"])
        if r["mode"] == "gated" and isinstance(r["M1"], dict) and "B_minus_A" in r["M1"]:
            lines += ["", "M1 sets: " + ", ".join(f"{k} {r['M1'][k]['value']}" for k in
                                                   ("B_minus_A", "A_minus_B", "B_and_A", "C_minus_AB", "AB_minus_C")),
                      "M4 from-discovery sets: " + ", ".join(f"{k} {v['value']}" for k, v in
                                                            r["M4"]["B_vs_A_from_discovery"].items())]
            lines += ["M1 differences: " + "; ".join(
                f"{k} {v['difference']:+d}: {v['reading']}" + (" (unresolved: M3 ranges overlap)" if v["unresolved"] else "")
                for k, v in r["M1_comparisons"].items())]
        m10_ = r.get("M10") or {}
        if isinstance(m10_.get("total"), dict):
            t10 = m10_["total"]
            lines += ["", f"M10 judge/audit agreement, all arms: {t10['agreed']['numerator']} of {t10['audited']} audited "
                      f"agree; judge ready / audit not {t10['judge_ready_audit_not']['value']}, audit ready / judge not "
                      f"{t10['audit_ready_judge_not']['value']}, unsure {t10['unsure']['value']}."]
        cut = r.get("novelty_cutoff") or {}
        lines += ["", f"Novelty cutoff (pinned commit date): {cut.get('value') or 'unavailable: ' + str(cut.get('why'))}"
                  + (f"; known-upstream (undated): {_fmt(r['novelty_dates']['known-upstream (undated)'])}"
                     if r.get("novelty_dates") else "") + "."]
        for arm in ("B", "C"):
            m = r["M9"][arm]
            if m.get("value", 0) is None:
                continue
            lines += ["", f"M9 {arm} (loop-internal, descriptive): {m['variant_records']} variant records, "
                      f"{m['distinct_patches']} distinct patches, {m['distinct_source_changes']} distinct source changes; "
                      f"replication per distinct patch {m['replication']['per_distinct_patch']}; follow-ups "
                      + ", ".join(f"{k} {v['value']}" for k, v in m["followup_questions"].items())
                      + f"; infrastructure stops {m['infrastructure_stops']['value']}, duplicate skips "
                      f"{m['duplicate_skips']['value']}, upstream checks "
                      + ", ".join(f"{k} {v['value']}" for k, v in m["upstream_checks"]["by_status"].items())]
        lines.append("")
    if len(results) > 1:
        lines += ["## Cross-harness", "", "| harness | status | clean | M1 C | M1 A | M1 B | USD C | USD A | USD B |",
                  "|---|---|---|---|---|---|---|---|---|"]
        for t in crossed["table"]:
            lines.append(f"| {t['harness']} | {t['status']} | {'yes' if t['clean'] else 'no'} | " + " | ".join(
                _fmt(t[k]) for k in ("M1_C", "M1_A", "M1_B", "total_usd_C", "total_usd_A", "total_usd_B")) + " |")
        for scope in ("all", "clean_only"):
            lines += ["", f"Sign counts on M1 ({scope}): " + "; ".join(
                f"{k}: " + ", ".join(f"{s} {v['value']}" for s, v in c.items())
                for k, c in crossed["sign_counts"][scope].items())]
        if crossed["validity_flags"]:
            lines += ["", "Cross-harness validity: " + ", ".join(crossed["validity_flags"]) + " — " + "; ".join(
                f"{h} {v.get('hopt_commit')} tree {v.get('tree_sha256')}" for h, v in crossed["versions"].items())]
        lines += ["", crossed["note"], ""]
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python3 -m hopt.study_results")
    parser.add_argument("configs", nargs="+", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--novelty", type=Path)
    parser.add_argument("--adjudication", type=Path)
    blind = parser.add_mutually_exclusive_group()
    blind.add_argument("--pre-gate", action="store_true", help="never show per-arm outcomes (the controller's mode)")
    blind.add_argument("--unblind-provisional", action="store_true",
                       help="show item-level per-arm values before the human gates; logged, everything provisional")
    args = parser.parse_args(argv)
    try:
        novelty = read_gate(args.novelty) if args.novelty else None
        adjudication = read_gate(args.adjudication) if args.adjudication else None
        inputs = {"novelty": {"path": str(args.novelty), "sha256": _file_sha(args.novelty)} if args.novelty else None,
                  "adjudication": {"source": str(args.adjudication), "sha256": _file_sha(args.adjudication)}
                  if args.adjudication else None}
        many = len(args.configs) > 1
        results = []
        for path in args.configs:
            cfg = json.loads(path.read_text())
            name = cfg.get("harness")
            results.append(harness(cfg, args.out, for_harness(novelty, name, many), for_harness(adjudication, name, many),
                                   args.pre_gate, args.unblind_provisional, inputs))
    except GateError as error:
        print(f"study_results: error: {error}", file=sys.stderr)
        return 2
    crossed = cross(results)
    status = "provisional" if any(r["status"] != "final" for r in results) else "final"
    report = {"status": status, "computed_at": _now(), "harnesses": results, "cross_harness": crossed}
    if args.unblind_provisional:
        print("study_results: UNBLINDED PROVISIONAL view before the human gates (logged in results.json"
              + (f" and {args.out / 'unblind-log.jsonl'}" if args.out else "") + ")", file=sys.stderr)
    if args.out is None:
        json.dump(report, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 0
    args.out.mkdir(parents=True, exist_ok=True)
    if args.unblind_provisional:
        with (args.out / "unblind-log.jsonl").open("a") as log:
            log.write(json.dumps({"time": report["computed_at"], "user": os.environ.get("USER"),
                                  "argv": list(argv if argv is not None else sys.argv[1:])}) + "\n")
    (args.out / "results.json").write_text(json.dumps(report, indent=2) + "\n")
    (args.out / "results.md").write_text(markdown(results, crossed))
    return 0


if __name__ == "__main__":
    sys.exit(main())
