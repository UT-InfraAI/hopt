"""VERIFY: one checklist for every finding, whoever found it. The Executor prepares; code decides.

A finding reaches VERIFY with an experiment package. The Executor (hopt.executor) reproduces it on the unmodified
code, makes the experimental change, and captures both arms on the same scripted workload. The package includes
patch.diff, paired requests under requests/, headers and labels. check_package checks an existing package.
For a finding from an outside session, verify_finding first asks an Executor to build the package from the
session's report and patch.
- code checks: the claim reproduced, the patch applies alone to the clean commit, the arms are comparable
  (repro.pair_diff), the workload has at least MIN_REQUESTS requests, then the live replay (hopt.pairs);
- scope: the regime the claim holds for, and whether a second regime is owed;
- review (a different agent, read-only): do the differences, the scenario and the numbers support the claim, under
  which conditions, and what experiment is missing if not?
A session's own number is never the result; it is reported next to the host value.

Usage: python3 -m hopt.verification SESSION_DIR --repo CLEAN_CHECKOUT --harness H --language L [--key-file K]"""

import argparse
import errno
import hashlib
import json
from pathlib import Path
import re
import secrets
import shutil
import subprocess

from hopt import containers, deps, events, executor, measure, pairs, patch_identity, prefix, repro
from hopt.agents import AgentProcessError, agent_options, ask
from hopt import meter
from hopt.prompts import BOOLEAN, STRING, array, obj

REVIEW_TIMEOUT = 1200
MIN_REQUESTS = executor.MIN_REQUESTS
SECOND_REGIME = re.compile(r"thinking|anthropic-beta|\bbetas?\b|output_config", re.IGNORECASE)

REVIEW_SCHEMA = obj(verdict={"type": "string", "enum": ["supported", "not supported", "needs evidence"]},
                    scenario_fair=BOOLEAN, why=STRING, issues=array(STRING), conditions=STRING,
                    next_experiment=obj(kind={"type": "string", "enum": ["none", "scenario", "variant"]},
                                        goal=STRING))

FINDING_TASK = """Task: reproduce one reported finding about the harness {harness} and, if it holds, build its experiment
package for verification. Its repository, at commit {commit}, is mounted at /work in the sandbox container `{container}`.

Finding: {title}
Mechanism: {mechanism}
Evidence: {evidence}
Reach: {reach}
This is a variant action. The session that reported it changed the code as in /work/{work}/session.diff, which may
also fix other findings: use only this finding's part as the variant."""

REPLICATE_TASK = """Task: independently replicate a verified finding about the harness {harness}. Another Executor built
and measured it; on purpose, you do not get its workload, drivers or captures. The repository, at commit {commit}, is
mounted at /work in the sandbox container `{container}`.

Finding: {title}
Mechanism: {mechanism}
Where it was found to hold: {conditions}
The verified change is /work/{work}/variant.diff. This is a variant action: apply that diff exactly as the variant
and do not edit it.{stack}
Design your own workload. Make it realistic for the finding's reach, and include the conditions under which this
change could cost more or change behavior: a cold cache, the fallback paths it touches, inputs that change between
requests, other entry points. A replication that only repeats the favorable case is not independent.
Also write /work/{work}/conditions.json as {{"bug": [...], "fixed": [...], "adverse": [...]}}: the condition each request
ran under (for example "warm", "cold-cache", "catalog-changed"), one name per request in capture order, and in adverse
the conditions where you expect the change could cost more. Include at least one adverse condition. The host scores
each condition separately; a loss under any of them is reported, not averaged away."""

REVIEW = """Task: review the experiment package and measurement of this finding about {harness}. You did not build it.

Finding: {title}
Mechanism: {mechanism}
Scenario the Executor reported: {scenario} (entry point: {entry_point}). Not checked: {unchecked}{stack}
The experimental patch: {patch}
Captures, drivers and the pairs report: {folder}
Code checks and the live measurement:
{checks}

Judge three things, citing request numbers and file:line:
1. Do the differences pair_diff lists match the patch's intent, with nothing else changed (no git snapshot, random
   name, timestamp or ordering difference)?
2. Is the scenario fair: long enough, realistic for the finding's reach, and not tuned toward the change? Does the
   change keep the harness's behavior (no lost information, no changed tool behavior)?
3. Does the measured saving support the claim, within the recorded regime?
Set verdict to "supported" only if all three hold. In conditions, say where the claim holds (entry points, models,
settings). For "needs evidence", name in next_experiment the one experiment that would settle it (kind scenario or
variant, and its goal); otherwise set next_experiment.kind to "none"."""


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)


def _clean_commit(repo):
    if _git(repo, "status", "--porcelain").stdout.strip():
        raise ValueError(f"{repo} is not a clean checkout")
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def patch_check(repo, patch):
    """The isolated patch is non-empty and applies alone to the clean commit."""
    patch = Path(patch)
    if not patch.is_file() or not patch.read_bytes().strip():
        return {"ok": False, "detail": "empty patch"}
    result = _git(repo, "apply", "--check", str(patch.resolve()))  # the file itself: its line endings are content
    return {"ok": result.returncode == 0, "detail": result.stderr.strip()[:300]}


def scope_reasons(patch_text, disagreement=False):
    changed = [line for line in patch_text.splitlines()
               if line[:1] in ("+", "-") and not line.startswith(("+++", "---")) and SECOND_REGIME.search(line)]
    return ((["the patch touches thinking, betas or output_config"] if changed else [])
            + (["sessions disagree on this mechanism"] if disagreement else []))


def regime(captures):
    bodies = [json.loads(p.read_text()) for arm in ("bug", "fixed") for p in measure.captures(captures, arm)]
    models = sorted({b["model"] for b in bodies if b.get("model")})
    thinking = sorted({json.dumps(b.get("thinking") or {"type": "off"}, sort_keys=True) for b in bodies})
    return {"models": models, "thinking": [json.loads(t) for t in thinking]}


def condition_check(captures):
    """The replicator's conditions.json: one condition per request in each arm, matching across both arms so every
    condition has a paired baseline, and at least one adverse condition that both arms ran under."""
    path = Path(captures) / "conditions.json"
    if not path.exists():
        return {"ok": False, "detail": "no conditions.json"}
    try:  # the replicating agent writes this file: any shape can arrive
        declared = json.loads(path.read_text())
    except ValueError:
        declared = None
    if not isinstance(declared, dict) or not all(isinstance(declared.get(k), list) for k in ("bug", "fixed", "adverse")):
        return {"ok": False, "detail": "conditions.json is not {bug: [...], fixed: [...], adverse: [...]}"}
    counts = {arm: len(measure.captures(captures, arm)) for arm in ("bug", "fixed")}
    if any(len(declared[arm]) != counts[arm] for arm in counts):
        return {"ok": False, "detail": f"one condition per request expected: {counts}"}
    if any(not isinstance(c, str) or not c.strip() for arm in counts for c in declared[arm]):
        return {"ok": False, "detail": "every request condition must be a non-empty string"}
    if declared["bug"] != declared["fixed"]:
        return {"ok": False, "detail": "bug and fixed condition labels must match request for request"}
    present = set(declared["bug"]) & set(declared["fixed"])
    adverse = [c for c in dict.fromkeys(declared["adverse"]) if isinstance(c, str) and c in present]
    return {"ok": bool(adverse), "adverse": adverse,
            "detail": "" if adverse else "no adverse condition with paired bug and fixed requests"}


def losing_conditions(measurement):
    """Conditions under which the change cost more than the noise threshold."""
    return sorted(c for c, arms in ((measurement or {}).get("by_condition") or {}).items()
                  if arms.get("saving_pct") is not None and arms["saving_pct"] < -100 * measure.NEGLIGIBLE)


PREMIUM_SLACK_TOKENS = 32  # token counts of the same prompt wobble by a few between arms (pilot: at most 6)


def loss_kinds(measurement):
    """{condition: "write_premium" | "other"} for each of losing_conditions, offline from the by_condition sums.
    write_premium: the fixed arm reads no less and sends no more uncached input than the baseline, and every extra
    token it writes (one-hour writes included) is one the baseline sent as uncached input. The loss is then at most
    the cache-write price (1.25x, 2x for one hour) of a prefix the baseline never cached and later requests read back:
    the price of the fix, not something a further change can remove. Anything else is "other"."""
    out, slack = {}, PREMIUM_SLACK_TOKENS
    for condition in losing_conditions(measurement):
        arms = measurement["by_condition"][condition]
        bug, fixed = ({k: (arms.get(arm) or {}).get(k) or 0 for k in ("input", "write", "read", "write_1h")}
                      for arm in ("bug", "fixed"))
        moved, written = bug["input"] - fixed["input"], fixed["write"] - bug["write"]
        premium = (written > slack and fixed["read"] >= bug["read"] - slack
                   and written <= moved + slack and fixed["write_1h"] - bug["write_1h"] <= written + slack)
        out[condition] = "write_premium" if premium else "other"
    return out


# Values that legitimately differ between two runs of the same build: uuids, dates and times, generated ids, epochs.
# Dates as a harness prints them, not only ISO ones: a package is rebuilt by the assessment days after it was
# captured, and opencode's system prompt carries "Today's date: Sat Nov 21 2026" (pilot: every request of a package
# "differs" from the next UTC day on). Month and weekday names are matched in their capitalized form only.
_MONTH = (r"(?-i:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?|Sep(?:t(?:ember)?)?"
          r"|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)")
_WEEKDAY = r"(?-i:(?:Mon|Tues?|Wed(?:nes)?|Thu(?:rs?)?|Fri|Sat(?:ur)?|Sun)(?:day)?)"
_START = r"(?:(?<![A-Za-z0-9_])|(?<=\\[nrt]))"  # a word start, also right after a JSON-escaped newline or tab
VOLATILE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
                      r"|\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?"
                      rf"|{_START}(?:{_WEEKDAY},?\s+)?{_MONTH}\.?\s+\d{{1,2}}(?:st|nd|rd|th)?,?\s+\d{{4}}\b"
                      rf"|{_START}(?:{_WEEKDAY},?\s+)?\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTH}\.?,?\s+\d{{4}}\b"
                      rf"|{_START}{_WEEKDAY}\b(?=,?\s+\d)|{_START}(?-i:(?:Mon|Tues|Wednes|Thurs|Fri|Satur|Sun)day)\b"
                      rf"|{_START}\d{{1,2}}/\d{{1,2}}/\d{{4}}\b"
                      rf"|{_START}\d{{1,2}}:\d{{2}}(?::\d{{2}}(?:\.\d+)?)?(?:\s?[AP]M\b)?"
                      r"|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]*\d)(?=[A-Za-z0-9_]*[A-Za-z])[A-Za-z0-9_]{12,}"
                      r"|\d{9,}", re.I)


def _exec(container, command, clone):
    """Run a command in the rerun container (clone is the host path of /work, for test doubles)."""
    return deps._exec(container, command)


def _normalized(text):
    return VOLATILE.sub("<v>", text)


def _same_request(submitted, rebuilt, wire):
    """None when a rebuilt request equals the submitted one up to volatile values, else where they differ."""
    x, y = ({k: v for k, v in json.loads(Path(p).read_text()).items() if k != "metadata"}  # per-run session ids
            for p in (submitted, rebuilt))
    if measure._request_betas(submitted, None) != measure._request_betas(rebuilt, None):
        return "beta headers differ"
    if _normalized(json.dumps(x, sort_keys=True)) == _normalized(json.dumps(y, sort_keys=True)):
        return None
    params = sorted(k for k in (set(x) | set(y)) - repro.BLOCK_KEYS if x.get(k) != y.get(k))
    if params:
        return f"parameters differ: {', '.join(params)}"
    bx, by = prefix.blocks(x, wire), prefix.blocks(y, wire)
    if len(bx) != len(by):
        return f"{len(bx)} vs {len(by)} blocks"
    return next((f"{p['where']} differs" for p, q in zip(bx, by)
                 if _normalized(p["text"]) != _normalized(q["text"])), "the bodies differ")


def _added_files(patch_text):
    """Paths a patch creates (git's "new file mode" entries)."""
    added, current = [], None
    for line in patch_text.splitlines():
        if line.startswith("diff --git "):
            current = line.split(" b/", 1)[1] if " b/" in line else None
        elif line.startswith("new file mode") and current:
            added.append(current)
    return added


def apply_over_work(clone, patch):
    """Apply a frozen patch to a checkout whose git-excluded work folder already holds the package's work/ copies.
    A patch may also add one of those files (an agent force-added its regression script), and `git apply` refuses
    to create a file that exists. Such copies are set aside, the patch applies, and each is compared with what the
    patch produced: the patch's version stays and a copy that differed is reported as a conflict. When the patch
    does not apply for any reason, the copies are restored."""
    clone, patch = Path(clone), Path(patch)
    clone_root = clone.resolve()
    aside = {}
    for relative in _added_files(patch.read_bytes().decode(errors="replace")):
        rel_path = Path(relative)
        if rel_path.is_absolute() or ".." in rel_path.parts:
            continue  # let git apply reject escaping paths without touching anything outside clone
        path = clone / rel_path
        if not path.is_symlink() and path.is_file() and path.resolve().is_relative_to(clone_root):
            aside[relative] = path.read_bytes()
            path.unlink()
    done = subprocess.run(["git", "-C", str(clone), "apply", str(patch)], capture_output=True, text=True)
    if done.returncode:
        for relative, data in aside.items():
            (clone / relative).parent.mkdir(parents=True, exist_ok=True)
            (clone / relative).write_bytes(data)
        return {"ok": False, "detail": f"{patch.name} does not apply: {done.stderr.strip()[-300:]}", "conflicts": []}
    return {"ok": True, "detail": "", "conflicts": [r for r, data in aside.items() if (clone / r).read_bytes() != data]}


def _persist_rebuilt(package, work, runs, captures_out):
    """Copy the host's rebuilt capture pair into a report-owned folder, with a byte manifest. Submitted captures are
    never modified; their masked equivalence is only the admission check, never the thing that is replayed."""
    dest = Path(captures_out)
    if dest.exists():
        shutil.rmtree(dest)  # replace only this derived folder, never submitted evidence
    dest.mkdir(parents=True, exist_ok=True)
    files, counts = {}, {}
    for arm, label, out, _ in runs:
        paths = measure.captures(Path(work) / "rerun" / out, label)
        counts[arm] = len(paths)
        for i, path in enumerate(paths, 1):
            target = dest / f"{arm}-{i}.json"
            shutil.copyfile(path, target)
            files[target.name] = hashlib.sha256(target.read_bytes()).hexdigest()
            header = path.with_suffix(".headers.json")
            if header.exists():
                target_header = dest / f"{arm}-{i}.headers.json"
                shutil.copyfile(header, target_header)
                files[target_header.name] = hashlib.sha256(target_header.read_bytes()).hexdigest()
    submitted = Path(package) / "requests"
    sidecars = {}
    for name in pairs.SIDE_FILES:
        source = submitted / name
        if not source.exists():
            continue
        value = json.loads(source.read_text())
        ok = True
        if name in ("labels.json", "conditions.json"):
            for arm in ("bug", "fixed"):
                names = value.get(arm)
                ok = ok and isinstance(names, list) and len(names) == counts.get(arm, -1)
        if not ok:
            sidecars[name] = "not copied: its request count does not match the rebuilt pair"
            continue
        shutil.copyfile(source, dest / name)
        files[name] = hashlib.sha256((dest / name).read_bytes()).hexdigest()
        sidecars[name] = "copied: describes the workload, not the rebuilt request bytes"
    manifest = {"path": str(dest), "files": files, "counts": counts,
                "submitted": {"folder": str(submitted), "sha256": measure.capture_digest(submitted)},
                "rebuilt": {"sha256": measure.capture_digest(dest)}, "sidecars": sidecars,
                "purpose": "host-rebuilt captures replayed by the loop; submitted equivalence is admission only"}
    manifest_path = dest / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=1) + "\n")
    return {"captures": str(dest), "manifest": manifest, "manifest_path": str(manifest_path)}


CAPTURE_FILE = repro.CAPTURE_FILE


def rerun_package(package, repo, workspace, language, tag, wire="anthropic-messages", parent_patch=None,
                  captures_out=None):
    """Code, not an agent, rebuilds the Executor's captures: the package's run.sh runs in a fresh clone, once on the
    baseline (the parent applied when the change is stacked) and once with patch.diff applied (which then already
    holds the parent). The captures must match the submitted ones request by request, which binds them to that exact
    patch. The arm labels are swapped (the baseline runs as "fixed"), so a script that picks its output by the label
    instead of building the tree fails. The rebuilt pair is persisted under captures_out (a report-owned location)
    and returned with its manifest; the actual replay must use those files, not the submitted captures."""
    package = Path(package)
    if not (package / "work" / "run.sh").exists():
        return {"ok": False, "detail": "no run.sh in the package"}
    clone = deps.clone(repo, workspace, fresh=True)
    repro.prepare(clone)
    work = clone / repro.WORK
    shutil.copytree(package / "work", work, dirs_exist_ok=True)
    # A package exported before repro.snapshot_and_revert also kept them in work/ has the kit's own top-level json
    # (opencode.json, scenario.json, ...) only in requests/, with the captures. run.sh reads those, so put them back.
    for kit in sorted((package / "requests").glob("*.json")):
        if not CAPTURE_FILE.fullmatch(kit.name) and not (work / kit.name).exists():
            shutil.copy(kit, work / kit.name)
    git = lambda *a: subprocess.run(["git", "-C", str(clone), *a], capture_output=True, text=True)  # noqa: E731
    runs = (("bug", "fixed", "base", parent_patch), ("fixed", "bug", "variant", package / "patch.diff"))
    failures, conflicts, infrastructure = [], [], False
    log = []  # each arm's command, exit code and output tail, so the page can show what the rebuild printed
    try:
        name = containers.start(tag, clone, language)
    except subprocess.CalledProcessError as error:
        return {"ok": False, "infrastructure": True, "detail": f"the container did not start: {error}"}
    try:
        for arm, label, out, patch in runs:
            git("reset", "-q", "--hard", "HEAD")
            git("clean", "-q", "-fd")  # the work folder is excluded, so the drivers and earlier outputs stay
            if patch:
                applied = apply_over_work(clone, patch)
                if not applied["ok"]:
                    failures.append(f"{arm}: {applied['detail']}")
                    break
                conflicts += applied["conflicts"]
            try:
                # An absolute path: packages may require OUTPUT_DIRECTORY below /work, as the contract's /work tree.
                command = f"sh {repro.WORK}/run.sh {label} /work/{repro.WORK}/rerun/{out}"
                done = _exec(name, command, clone)
            except subprocess.TimeoutExpired:
                infrastructure = True
                failures.append(f"run.sh timed out on the {arm} arm")
                log.append({"arm": arm, "label": label, "command": command, "returncode": None, "output": "timed out"})
                break
            log.append({"arm": arm, "label": label, "command": command, "returncode": done.returncode,
                        "output": ((done.stdout or "") + (done.stderr or ""))[-4000:]})
            if done.returncode:
                failures.append(f"{arm}: run.sh exited {done.returncode}: {(done.stdout + done.stderr)[-300:]}")
    finally:
        containers.stop(tag)
        try:
            rebuilt = _persist_rebuilt(package, work, runs, captures_out or Path(workspace) / "rebuilt-captures")
        except (OSError, ValueError) as error:
            rebuilt = {"captures": None, "manifest": None, "manifest_path": None,
                       "persist_error": f"{type(error).__name__}: {error}"}
    mismatches = []
    for arm, label, out, _ in runs:
        submitted, rebuilt_captures = measure.captures(package / "requests", arm), measure.captures(
            work / "rerun" / out, label)
        if len(submitted) != len(rebuilt_captures):
            mismatches.append(f"{arm}: {len(rebuilt_captures)} rerun requests vs {len(submitted)} submitted")
            continue
        mismatches += [f"{arm}-{i}: {why}" for i, (a, b) in enumerate(zip(submitted, rebuilt_captures), 1)
                       if (why := _same_request(a, b, wire))]
    persisted = rebuilt.get("persist_error")
    return {"ok": not failures and not mismatches and not persisted, "detail": "; ".join(
                ([*(failures + mismatches)] + ([f"could not persist rebuilt captures: {persisted}"] if persisted else []))[:5]),
            "mismatches": len(mismatches), "staging_conflicts": sorted(set(conflicts)),
            "infrastructure": infrastructure or bool(persisted), "log": log, **rebuilt}



CONVERSE_KEYS = ("modelId", "inferenceConfig", "toolConfig")


def replayable(captures, wire):
    """None when the paid replay can send these captures, else why not. The replay speaks anthropic-messages only,
    and a capture the API would refuse, that every replay generation refuses (measure.capability_reason), or whose
    replayed request the hard-cap meter can never bound (meter.reservation, on the request as the replay prepares
    it), cannot be measured: that is no verdict on the change. The reason starts with wire:, replay-invalid:,
    regime: or unbounded:. Reads files only; never sends a request."""
    if wire not in measure.ENDPOINT:
        return f"wire: {wire} captures cannot be replayed; the replay sends anthropic-messages only"
    bodies, paths = [], []
    for arm in ("bug", "fixed"):
        for path in measure.captures(captures, arm):
            try:
                body = json.loads(path.read_text())
            except ValueError:
                body = None
            if not isinstance(body, dict):
                return f"replay-invalid: {path.name} is not a JSON object"
            if converse := [k for k in CONVERSE_KEYS if k in body]:
                return f"wire: {path.name} is a Bedrock Converse request ({', '.join(converse)}), not anthropic-messages"
            if "model" not in body or not isinstance(body.get("messages"), list):
                return f"wire: {path.name} has no top-level model and messages"
            for i, message in enumerate(body["messages"]):
                if not isinstance(message, dict) or not isinstance(message.get("role"), str):
                    return f"wire: {path.name} messages[{i}] is not a message object with role"
                content = message.get("content")
                for j, block in enumerate(content if isinstance(content, list) else []):
                    if not isinstance(block, dict) or "type" not in block:
                        return f"wire: {path.name} messages[{i}].content[{j}] has no type"
            bodies.append(body)
            paths.append(path)
    if not bodies:
        return None
    refused = [(m, measure.capability_reason(m, bodies))
               for m in measure.REPLAY_MODELS or (measure.replay_model(bodies),)]
    if fallback := measure.fallback_for(dict(refused)):
        refused.append((fallback, measure.capability_reason(fallback, bodies)))
    if all(why for _, why in refused):
        return "regime: " + "; ".join(f"{m}: {why}" for m, why in refused)
    eligible = [m for m, why in refused if not why]
    thinking = any(measure.thinking_enabled(b) for b in bodies)
    budgets = measure.budget_map(bodies)
    for model in eligible:
        for path, body in zip(paths, bodies):
            sent = measure.prepare_thinking(body, "", budgets, model)[0] if thinking else measure.prepare(body, "", model)
            try:
                meter.reservation(sent)
            except (ValueError, TypeError, AttributeError) as error:
                return f"unbounded: {path.name}: {error}; the metering proxy can never bound its cost"
    return None


CAPABILITY_TEXT = re.compile(r"(?:ValueError|CapabilityError): .*(?:is unsupported|context window)")


def _failure_of(record):
    """(class, why, status) of one failed generation record: its structured failure (measure.failure_fields), else read from
    the "HTTP <status>: ..." or exception-type prefix of its error, as records saved before failure_fields were."""
    text = record.get("error") or ""
    match = measure.HTTP_TEXT.fullmatch(text)
    status = record.get("status") or (int(match[1]) if match else None)
    why = measure.http_failure(status, match[2] if match else "", record.get("origin"))[1] if status else None
    if "failure" in record:
        return record["failure"], why, status
    if match:
        return (*measure.http_failure(status, match[2]), status)
    name = text.split(":", 1)[0]
    if name in measure.TRANSIENT_NAMES:
        return "transient", None, None
    if name in ("NotComparable", "CapabilityError") or CAPABILITY_TEXT.match(text):
        return "refused", None, None
    return None, None, None


def _failures(generations):
    """[{model, error, failure, why, status, arm, origin}] for the generations that failed."""
    out = []
    for model, record in (generations or {}).items():
        if isinstance(record, dict) and record.get("error"):
            failure, why, status = _failure_of(record)
            out.append({"model": model, "error": record["error"], "failure": failure, "why": why,
                        "status": status, "arm": record.get("arm"), "origin": record.get("origin")})
    return out


def _patched_refusal(failures):
    """The failures that show the patch breaks the request: the API (not the meter) refused the fixed arm with a
    4xx while no generation refused the bug arm or the calibration, which run first. [] otherwise."""
    refused = [f for f in failures if f["failure"] == "refused" and (f["status"] or 0) // 100 == 4
               and f["origin"] != "refused"]
    patched = [f for f in refused if f["arm"] == "fixed"]
    return [] if any(f["arm"] in ("bug", "calibration") for f in refused) else patched


PATCHED_REFUSAL = "replay: the patched request is refused by the API"
LOCAL_IO = {errno.ENOSPC, errno.EDQUOT, errno.EIO}  # a full disk or I/O error on this host: never the candidate's fault


def _local_io(error):
    """The OSError ENOSPC/EDQUOT/EIO in an error's chain, or None."""
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, OSError) and error.errno in LOCAL_IO:
            return error
        error = error.__cause__ or error.__context__
    return None


def _plain(message):
    return re.sub(r"^(\w+Error|NotComparable): ", "", message)


def replay_failure(error):
    """(reason_kind, reasons) for a replay that raised, from the failure classes measure records (measure.failure_class
    for the error itself, measure.failure_fields per failed generation), never from free text:
    - raises OperatorStop when any failure is account-level (HTTP 401, 403, 404, a 400 for a too-low credit balance,
      the spend-limit 429, or a meter holding unknown spend): no candidate can be measured until a person acts;
    - "replay" with "replay: the patched request is refused by the API: ..." when the API refused only the fixed
      arm's requests (a 4xx; the bug arm replayed): the change broke the request;
    - "replay-transient" with "transient: ..." when any failure is transient (408, 429, 5xx, a dropped connection):
      a later replay may measure it;
    - "unmeasurable" with "regime: ...", "unbounded: ..." or "replay-invalid: ..." when every failure is a refusal of
      the capture itself (a capability limit, a request the meter cannot bound, or another 4xx);
    - "infrastructure" with "infrastructure: local I/O: ..." for a full disk or I/O error on this host;
    - "replay" with the error text otherwise."""
    if local := _local_io(error):
        return "infrastructure", [f"infrastructure: local I/O: {type(local).__name__}: {local}"]
    generations = (getattr(error, "replay_accounting", None) or {}).get("generations") or {}
    if generations:
        failures = _failures(generations)
    else:
        fields = measure.failure_fields(error)
        failures = [{"model": None, "error": f"{type(error).__name__}: {error}", "failure": fields.get("failure"),
                     "why": getattr(error, "account", None), "status": fields.get("status"), "arm": fields.get("arm"),
                     "origin": fields.get("origin")}]
        if fields.get("failure") == "account" and not failures[0]["why"] and fields.get("status"):
            failures[0]["why"] = measure.http_failure(fields["status"], str(error))[1]
    failures = failures or [{"model": None, "error": f"{type(error).__name__}: {error}", "failure": None,
                             "why": None, "status": None, "arm": None, "origin": None}]
    every = [str(error)] if generations else []
    if account := next((f for f in failures if f["failure"] == "account"), None):
        if isinstance(error, measure.OperatorStop):
            raise error
        stop = measure.OperatorStop(f"operator action needed: {account['why'] or 'the API refuses the account'}; "
                                    f"nothing more can be measured until it is fixed ({_plain(account['error'])})")
        raise stop from error
    # Transient first: while one generation was lost to an outage, another's refusal of the patched request is not
    # yet the whole picture (the lost generation may measure the pair).
    if transient := next((f for f in failures if f["failure"] == "transient"), None):
        return "replay-transient", [f"transient: {_plain(transient['error'])}", *every]
    if patched := _patched_refusal(failures):
        where = f" on {patched[0]['model']}" if patched[0]["model"] else ""
        return "replay", [f"{PATCHED_REFUSAL}{where}: {_plain(patched[0]['error'])}",
                          *every]
    if all(f["failure"] == "refused" for f in failures):
        first = failures[0]
        kind = "unbounded" if first["origin"] == "refused" else "regime" if first["status"] is None else "replay-invalid"
        return "unmeasurable", [f"{kind}: {_plain(first['error'])}", *every]
    return "replay", [str(error)]


def changed_lines(patch_text):
    """Per-file ordered added/removed lines and binary/mode/rename markers, without hunk line numbers."""
    return patch_identity.source_change(patch_text, include_tests=True)


def decide(checks, measurement, review):
    """(status, reason_kind, reasons): the furthest stage the finding reached."""
    if checks.get("reproduced") == "no":
        return "rejected", "reproduction", ["the claim did not reproduce on the unmodified code"]
    if not checks["applied"]:
        return "observed", "unfixed", ["no experimental change to verify"]
    failed = [(kind, why) for kind, ok, why in (
        ("patch", checks["patch"]["ok"], f"patch: {checks['patch']['detail']}"),
        ("patch", checks.get("same_change", True), "the replication changed the verified patch"),
        ("rerun", (checks.get("rerun") or {"ok": True})["ok"],
         f"the captures do not rebuild from the patch: {(checks.get('rerun') or {}).get('detail', '')}"),
        ("conditions", (checks.get("conditions") or {"ok": True})["ok"],
         f"conditions: {(checks.get('conditions') or {}).get('detail', '')}"),
        ("isolation", checks["isolation"]["comparable"], f"arms not comparable: {checks['isolation']['counts']}"),
        ("workload", checks["requests"] >= MIN_REQUESTS, f"workload too short: {checks['requests']} < {MIN_REQUESTS}"))
        if not ok]
    if failed:
        return "rejected", failed[0][0], [why for _, why in failed]
    if not (checks.get("replayable") or {"ok": True})["ok"]:
        return "rejected", "unmeasurable", [checks["replayable"]["detail"]]
    if measurement is None:
        return "prepared", None, ["not measured: no key"]
    failures = _failures(measurement.get("generations"))
    measured = [m for m, r in (measurement.get("generations") or {}).items()
                if isinstance(r, dict) and r.get("saving_pct") is not None]
    # A generation that refuses the patched request while another measured the pair is a capability difference
    # between replay models, not the patch's fault: the measured generation(s) are judged.
    if not measured and (patched := _patched_refusal(failures)):
        return "rejected", "replay", [f"{PATCHED_REFUSAL} on {f['model']}: {_plain(f['error'])}" for f in patched]
    saving = measurement["saving_pct"]
    if saving is None or saving < 100 * measure.NEGLIGIBLE:
        below = f"saving {saving}% is below {100 * measure.NEGLIGIBLE:g}%"
        # A generation a transient failure kept from measuring may be the one that carries the saving: replay again
        # (_measure_and_review). One that can never replay these captures (a capability refusal) does not count.
        missing = [f"partial: {f['model']}: {f['error']}" for f in failures if f["failure"] == "transient"]
        if missing:
            return "prepared", "replay-transient", [*missing, f"on the measured generations, {below}"]
        return "rejected", "saving", [below]
    if review is None:
        return "measured", None, ["not reviewed"]
    if review["verdict"] != "supported":
        return "rejected", "review", [f"review: {review['verdict']}. {review['why']}"]
    return "verified", None, []


def claims(finding, measurement):
    """The session's own number next to the host value. A basis mismatch (the session did not measure on the replay
    model) means the two numbers are not comparable, not that either is wrong."""
    own = finding.get("measured_saving_percent")
    host_model = (measurement or {}).get("model")
    mismatch = own is not None and host_model is not None and host_model not in (finding.get("measurement") or "")
    return {"own": own, "host": (measurement or {}).get("saving_pct"), "basis_mismatch": mismatch}


def _save_report(folder, report):
    status, kind, reasons = decide(report["checks"], report.get("measurement"), report.get("review"))
    if "error" in report:  # an infrastructure failure is not a verdict on the finding
        status, kind, reasons = "rejected", "infrastructure", [report["error"]]
    if report.get("budget_deferred") and report.get("measurement") is None:
        status, kind, reasons = "prepared", "budget-deferred", [report["budget_deferred"]]
    elif report.get("replay_transient") and report.get("measurement") is None:
        status, kind, reasons = "prepared", "replay-transient", report["replay_transient"]
    report.update(status=status, reason_kind=kind, reasons=reasons,
                  claims=claims(report["finding"], report.get("measurement")),
                  mock_limits="A scripted mock cannot show a fix that changes model behavior, races between "
                              "background requests, TTL, triggers that need real usage, or how often this happens.")
    pending = folder / "report.json.tmp"
    pending.write_text(json.dumps(report, indent=1) + "\n")
    pending.replace(folder / "report.json")
    return report


def _resume(folder, key):
    """A saved report, or None. Terminal verdicts are final; prepared and measured ones can continue. A paid
    partial/unknown replay is a recorded stop until its cost is reconciled: retrying it would charge again."""
    saved = Path(folder) / "report.json"
    report = json.loads(saved.read_text()) if saved.exists() else None
    if report and report.get("budget_deferred") and (report.get("deferral") or {}).get("state") in (
            "partial", "unknown"):
        return report, True
    if report and (report["status"] not in ("prepared", "measured") or report["status"] == "prepared" and key is None):
        return report, True
    return report, False


def _unreadable_capture(captures):
    """The name of the first capture that is not a JSON object, or None. An Executor stopped mid-write leaves one."""
    for arm in ("bug", "fixed"):
        for path in measure.captures(captures, arm):
            try:
                readable = isinstance(json.loads(path.read_text()), dict)
            except ValueError:
                readable = False
            if not readable:
                return path.name
    return None


def _package_checks(report, execution, package, repo, wire, disagreement, expected_patch=None,
                    require_conditions=False):
    """Mechanical checks on an experiment package; no agent involved."""
    execution = execution or {}
    package = repro.canonical_package(package, execution)
    captures, patch = package / "requests", package / "patch.diff"
    if execution.get("reproduced") == "blocked":
        report["error"] = f"execution blocked: {(execution.get('failure') or {}).get('summary', '')}".strip()
    wire = (execution.get("captures") or {}).get("wire_format") or wire
    wire = wire if wire != "none" else "anthropic-messages"
    if broken := _unreadable_capture(captures):
        # Not a verdict on the finding, and not a crash either: the report is saved, so a resume does not pay for
        # the Executor again only to fail on the same file.
        report.setdefault("error", f"capture {broken} is not a JSON object")
        isolation = {"comparable": False, "counts": {"bug": 0, "fixed": 0}, "differing": [], "identical": 0}
        scope_regime = {"models": [], "thinking": []}
    else:
        isolation, scope_regime = repro.pair_diff(captures, wire), regime(captures)
    patch_text = patch.read_bytes().decode(errors="replace") if patch.is_file() else ""
    expected_text = Path(expected_patch).read_bytes().decode(errors="replace") if expected_patch else None
    report.update(execution=execution, package=str(package), wire_format=wire,
                  checks={"reproduced": execution.get("reproduced"),
                          "applied": execution.get("reproduced") == "yes" and bool(
                              (execution.get("variant") or {}).get("made")),
                          "patch": patch_check(repo, patch), "isolation": isolation,
                          "requests": isolation["counts"]["bug"],
                          **({"same_change": changed_lines(patch_text) == changed_lines(expected_text)}
                             if expected_patch else {}),
                          **({"conditions": condition_check(captures)} if require_conditions else {})},
                  scope={"regime": scope_regime, "second_regime_reasons": scope_reasons(patch_text, disagreement)})


def _replay_gate(folder, report):
    """Before the rebuild and any paid call: captures the replay cannot send make the finding unmeasurable. The wire
    is the one the Executor declared; "none" is not read as anthropic-messages here."""
    checks = report.get("checks") or {}
    if report["status"] != "prepared" or "replayable" in checks:
        return report
    wire = ((report.get("execution") or {}).get("captures") or {}).get("wire_format") or report.get("wire_format")
    why = replayable(Path(report["package"]) / "requests", wire)
    checks["replayable"] = {"ok": why is None, "detail": why or ""}
    return _save_report(folder, report)


def _rerun(folder, report, repo, rerun):
    """Bind the package to its patch before any spend; rerun is {workspace, language, tag, parent_patch} or None."""
    if rerun is None or "rerun" in report["checks"] or report["status"] != "prepared":
        return report
    result = rerun_package(report["package"], repo, rerun["workspace"], rerun["language"], rerun["tag"],
                           report.get("wire_format") or "anthropic-messages", rerun.get("parent_patch"),
                           captures_out=Path(folder) / "rebuild")
    if result.get("infrastructure"):  # not a verdict on the package
        report["error"] = f"rerun failed: {result['detail']}"
        return _save_report(folder, report)
    report["checks"]["rerun"] = result
    return _save_report(folder, report)


def replay_captures(report_or_checks, package=None, require_rebuilt=False):
    """(folder, source) for the captures the paid replay must use. Host-rebuilt captures are replayed when the rerun
    produced them; the submitted request files are never the replay input after a successful rebuild. This is the
    helper assessment callers use so they do not silently fall back to submitted captures.

    require_rebuilt=True is for a paid production replay: without a host rebuild it raises instead of returning the
    submitted bytes. Submitted-capture equivalence is only the admission check.

    Usage in three_arm.assess_package, once its rerun result is available:
        replay, source = verification.replay_captures(checked, package, require_rebuilt=key is not None)
        checked['live'] = pairs.check(replay, key, post)
    """
    checks = report_or_checks.get("checks") if "checks" in report_or_checks else report_or_checks
    rerun = (checks or {}).get("rerun") or {}
    captures = rerun.get("captures")
    if rerun.get("ok") and captures:
        folder = Path(captures)
        if measure.captures(folder, "bug") and measure.captures(folder, "fixed"):
            return folder, "rebuilt"
    if require_rebuilt:
        raise ValueError("host-rebuilt captures are required for a paid replay; the submitted pair is admission "
                         f"evidence only ({rerun.get('detail') or 'no successful rerun'})")
    package = package or (report_or_checks.get("package") if isinstance(report_or_checks, dict) else None)
    if not package:
        raise ValueError("no host-rebuilt captures and no submitted package to fall back to")
    return Path(package) / "requests", "submitted"



def _measurement_from(saved):
    return {**saved["measurement"], "by_label": saved.get("by_label", {}), "basis": saved.get("basis", {}),
            "by_condition": saved.get("by_condition") or {}}


def _write_report(folder, report):
    """Save report.json as it is, without deciding its status again."""
    pending = Path(folder) / "report.json.tmp"
    pending.write_text(json.dumps(report, indent=1) + "\n")
    pending.replace(Path(folder) / "report.json")
    return report


def _add_partial(report, usd):
    """Spend of replays that left no measurement, summed: each attempt is accounted from its own ledger offset."""
    if usd:
        report["partial_cost_usd"] = round((report.get("partial_cost_usd") or 0) + usd, 6)


def _charge(report, attempt, usd):
    """Add one replay attempt's settled spend to partial_cost_usd once: the attempt's id is kept in charged_attempts,
    so a resume after a crash between saving the report and removing the marker never adds it twice. False when it
    was already added."""
    if attempt in report.get("charged_attempts", []):
        return False
    report.setdefault("charged_attempts", []).append(attempt)
    _add_partial(report, usd)
    return True


TRANSIENT_ATTEMPTS = 3  # replays that failed for a transient reason before the report is terminal infrastructure
STALE = ("budget_deferred", "deferral", "deferral_retry")


def _transient(folder, report, reasons, attempt, proof, marker, message):
    """A replay that failed for a transient reason (429, 5xx, a dropped connection) is no verdict. Its known spend
    is added once, the report stays prepared/replay-transient (replay_transient holds the reasons, transient_failures
    counts the attempts) for the next round, and after TRANSIENT_ATTEMPTS such failures it is terminal
    rejected/infrastructure. Unknown spend in a ledger is never read as zero: that stays a terminal infrastructure
    stop. A transport with no ledger at all (a plain post function) can never price an attempt: it is retried, and
    unknown_cost says its spend is unaccounted."""
    for stale in STALE:
        report.pop(stale, None)
    report["replay_failure"] = {"message": message, "measurement_complete": False}
    if proof["state"] == "unknown" and proof.get("transport") == "unknown":
        report["unknown_cost"] = proof["unknown"]
        proof = {**proof, "state": "partial"}
    if proof["state"] == "unknown":
        _charge(report, attempt, proof["settled_usd"])
        report["unknown_cost"] = proof["unknown"] or "unknown replay spend"
        report.pop("replay_transient", None)
        report.update(status="rejected", reason_kind="infrastructure", reasons=reasons)
        return _write_report(folder, report)  # the marker stays as evidence of the paid attempt
    if _charge(report, attempt, proof["settled_usd"]):
        report["transient_failures"] = report.get("transient_failures", 0) + 1
    if report.get("transient_failures", 0) >= TRANSIENT_ATTEMPTS:
        report.pop("replay_transient", None)
        report.update(status="rejected", reason_kind="infrastructure", reasons=[
            f"transient: {report['transient_failures']} replays failed for transient reasons", *reasons])
        _write_report(folder, report)
    else:
        report["replay_transient"] = reasons
        _save_report(folder, report)
    marker.unlink(missing_ok=True)
    return report


def _transient_measurement(folder, report, attempt, replay, marker):
    """True when the measurement just taken leaves the saving below the threshold while a transient failure kept a
    generation from measuring (decide: replay-transient): its cost becomes partial spend and the replay is retried
    like a transient failure; the durable pairs outcome is archived so the retry measures again."""
    status, kind, reasons = decide(report["checks"], report["measurement"], report.get("review"))
    if kind != "replay-transient":
        return False
    cost = report["measurement"].get("cost_usd")
    report["measurement"] = None
    for key in ("replay_reused", "replay_source", "replay_captures", "replay_manifest", "replay_accounting"):
        report.pop(key, None)
    saved = Path(replay) / "pairs-report.json"
    if saved.exists():
        pairs._archive_report(replay, saved)
        saved.unlink()
    proof = {"state": "unknown" if cost is None else "partial", "settled_usd": cost or 0.0,
             "unknown": None if cost is not None else "the partial measurement's cost is unknown"}
    _transient(folder, report, reasons, attempt, proof, marker, "; ".join(reasons))
    return True


def _operator_stop(folder, report, marker, before, attempt):
    """Before an OperatorStop propagates: the report stays prepared with no verdict; the attempt's settled spend is
    added once and its marker removed. Unknown spend keeps the marker, resolved on resume once reconciled."""
    proof = pairs.deferral_state(before)
    if proof["state"] == "unknown":
        return
    if _charge(report, attempt, proof["settled_usd"]) and proof["settled_usd"]:
        _save_report(folder, report)
    marker.unlink(missing_ok=True)


def _measure_and_review(folder, report, key, post, harness, repo, binaries, model, require_rebuilt=False):
    """Replay (code) when a key is given, then review (a different agent) when the replay passed.

    The replay always uses the host-rebuilt captures when the rerun produced them; the submitted pair is only the
    admission binding. With require_rebuilt (the production loop always supplies a rerun), a missing host rebuild is
    a rejected replay rather than a paid replay of submitted bytes. A durable pairs outcome with the exact
    input/settings identity is adopted without paying again. A leftover replay marker is resolved from its request
    accounting: verified zero-forward may retry; fully settled partial spend is counted and retried once; unknown spend
    or a second interruption is a terminal infrastructure stop. A transient replay failure keeps the report prepared
    for a later round (_transient); an account-level failure raises OperatorStop with the report still prepared."""
    folder = Path(folder)
    if report["status"] not in ("prepared", "measured"):
        return report
    package = Path(report["package"])
    try:
        replay, replay_source = replay_captures(report, require_rebuilt=require_rebuilt)
    except ValueError as error:
        report.update(status="rejected", reason_kind="rerun", reasons=[str(error)])
        pending = folder / "report.json.tmp"
        pending.write_text(json.dumps(report, indent=1) + "\n")
        pending.replace(folder / "report.json")
        return report
    legacy = [package] if package.resolve() != replay.resolve() else []
    marker = folder / "replay-started.json"
    if report.get("measurement") is None and key is not None:
        adopted = False
        if marker.exists():
            try:
                stored = json.loads(marker.read_text()) if marker.stat().st_size else {}
            except (OSError, ValueError):
                stored = {}
            attempt = stored.get("attempt") or json.dumps([(stored.get("accounting") or {}).get(k)
                                                            for k in ("ledger", "offset", "file_id")])
            saved, state = pairs.saved_outcome(replay, report["wire_format"], post, paid=True, extra=legacy)
            adoptable = saved is not None and state["state"] == "match"
            if saved is not None and state["state"] == "legacy":
                # A marker and durable outcome written before identities existed: only adopt when the outcome sits
                # at the deterministic old location for this exact package, and only when no host rebuild exists.
                adoptable = replay_source == "submitted" and state["path"] == str(package / "pairs-report.json")
            if adoptable:
                report["measurement"] = _measurement_from(saved)
                report["replay_reused"] = {"path": state["path"], "identity": state["state"]}
                report["replay_source"], report["replay_captures"] = replay_source, str(replay)
                report["replay_manifest"] = ((report.get("checks") or {}).get("rerun") or {}).get("manifest")
                for stale in (*STALE, "replay_transient"):
                    report.pop(stale, None)
                if _transient_measurement(folder, report, attempt, replay, marker):
                    return report
                _save_report(folder, report)
                marker.unlink(missing_ok=True)  # write the outcome first; never drop paid evidence by ordering
                adopted = True
            else:
                proof = pairs.deferral_state(stored.get("accounting") or {"transport": "unknown"})
                if report.get("budget_deferred") and (report.get("deferral") or {}).get("state") in (
                        "partial", "unknown"):
                    return report  # a recorded budget stop that already holds its spend; _resume keeps it
                for stale in STALE:  # an earlier zero-forward deferral says nothing about this attempt
                    report.pop(stale, None)
                if attempt in report.get("charged_attempts", []):
                    marker.unlink(missing_ok=True)  # accounted before a crash; only the marker was left behind
                elif proof["state"] == "zero-forward":
                    report["deferral"] = proof
                    report["deferral_retry"] = {"reason": "verified zero-forward refusal; nothing was forwarded"}
                    marker.unlink(missing_ok=True)
                elif proof["state"] == "partial" and not report.get("interrupted_retries"):
                    # Every forwarded request is settled: count that spend once, then replay again, once.
                    report["deferral"] = proof
                    report["interrupted_retries"] = 1
                    _charge(report, attempt, proof["settled_usd"])
                    _write_report(folder, report)
                    marker.unlink(missing_ok=True)  # the spend is in the report first; never lose it by ordering
                else:
                    # Unknown spend can never be read as zero, and a second interruption is not retried blindly:
                    # a terminal infrastructure stop, not a verdict on the change and not a crash every round.
                    report["deferral"] = proof
                    _charge(report, attempt, proof["settled_usd"])
                    if proof["unknown"]:
                        report["unknown_cost"] = proof["unknown"]
                    report.pop("replay_transient", None)
                    report.update(status="rejected", reason_kind="infrastructure", reasons=[
                        f"interrupted replay: {proof['state']} spend, {report.get('interrupted_retries', 0)} retry "
                        f"used: forwarded={proof['forwarded']} settled=${proof['settled_usd']:g} "
                        f"unknown={proof['unknown'] or 'none'}"])
                    return _write_report(folder, report)  # the marker stays as evidence of the paid attempt
        if not adopted:
            before = measure.ledger_state(post)
            attempt = secrets.token_hex(8)
            marker_state = {"package": str(package), "replay": str(replay), "captures": replay_source,
                            "wire_format": report["wire_format"],
                            "identity": pairs.replay_identity(replay, report["wire_format"], post, paid=True),
                            "accounting": before, "attempt": attempt}
            pending = folder / "replay-started.json.tmp"
            pending.write_text(json.dumps(marker_state, indent=1) + "\n")
            pending.replace(marker)
            try:
                checked = pairs.check(replay, key, post, report["wire_format"])
            except measure.OperatorStop:
                _operator_stop(folder, report, marker, before, attempt)
                raise
            except meter.BudgetDeferred as error:
                proof = pairs.deferral_state(before)
                report.pop("replay_transient", None)
                report["budget_deferred"] = str(error)
                report["deferral"] = proof
                if proof["state"] == "zero-forward":
                    report["deferral_retry"] = {"reason": "verified zero-forward refusal; nothing was forwarded"}
                    result = _save_report(folder, report)
                    marker.unlink(missing_ok=True)
                    return result
                _charge(report, attempt, proof["settled_usd"])
                if proof["unknown"]:
                    report["unknown_cost"] = proof["unknown"]
                return _save_report(folder, report)  # keep the marker: a paid partial replay is not retried blindly
            except (RuntimeError, OSError, ValueError) as error:
                try:
                    kind, reasons = replay_failure(error)
                except measure.OperatorStop:
                    _operator_stop(folder, report, marker, before, attempt)
                    raise
                message = f"{type(error).__name__}: {error}"
                if kind == "replay-transient":
                    proof = {**pairs.deferral_state(before), "transport": before["transport"]}
                    return _transient(folder, report, reasons, attempt, proof, marker, message)
                accounting = getattr(error, "replay_accounting", None) or {"total": measure.ledger_delta(before)}
                total = accounting.get("total") or {}
                report.pop("replay_transient", None)
                report.update(status="rejected", reason_kind=kind, reasons=reasons,
                              replay_failure={"message": message, "measurement_complete": False})
                _charge(report, attempt, total.get("settled_usd"))
                if total.get("unknown"):
                    report["unknown_cost"] = total["unknown"]
                return _write_report(folder, report)
            for stale in (*STALE, "replay_transient"):
                report.pop(stale, None)
            if not checked.get("measurement"):
                report.update(status="rejected", reason_kind="unmeasurable",
                              reasons=["replay-invalid: the replay produced no comparable measurement; evidence retained"])
                return _write_report(folder, report)
            report["measurement"] = _measurement_from(checked)
            report["replay_source"], report["replay_captures"] = replay_source, str(replay)
            report["replay_manifest"] = ((report.get("checks") or {}).get("rerun") or {}).get("manifest")
            report["replay_accounting"] = checked.get("request_accounting")
            if _transient_measurement(folder, report, attempt, replay, marker):
                return report
            # Keep paid evidence before the separate reviewer runs, so resuming never replays it again.
            _save_report(folder, report)
            marker.unlink(missing_ok=True)
    if report["status"] == "measured":
        execution = report.get("execution") or {}
        summary = {"isolation": report["checks"]["isolation"],
                   "measurement": {k: v for k, v in report["measurement"].items() if k != "totals"},
                   "scope": report["scope"],
                   "replay_source": report.get("replay_source"),
                   "replay_manifest": report.get("replay_manifest")}
        pack = execution.get("package") or {}
        prompt = REVIEW.format(harness=harness, title=report["finding"]["title"],
                               mechanism=report["finding"]["mechanism"], scenario=pack.get("scenario", ""),
                               entry_point=pack.get("entry_point", ""), unchecked=pack.get("unchecked", ""),
                               patch=package / "patch.diff", folder=package,
                               checks=json.dumps(summary, indent=1)[:20000], stack=_stack_note(report["finding"]))
        if report.get("replay_captures") and report.get("replay_source") == "rebuilt":
            prompt += (f"\nThe replayed captures are the host rebuild at {report['replay_captures']} "
                       f"(manifest {report['replay_captures']}/manifest.json); the submitted captures in "
                       f"{package / 'requests'} are binding evidence only.")
        adaptation = package / "schema-adaptation.json"
        if adaptation.exists():
            report["submission_adaptation"] = json.loads(adaptation.read_text())
            prompt += ("\nThe submission needed format repair. Additional fields are model claims, not host evidence. "
                       "Read the original answer and retained fields, including any scope or uncertainty: "
                       f"{package / 'answer.json'} and {adaptation}.\n"
                       + json.dumps(report["submission_adaptation"]["extra_fields"]))
        events.emit("progress", stage="verify", item=f"{folder.name}-review")
        cli, options = agent_options(model)
        report["review"] = ask(cli, prompt, REVIEW_SCHEMA, folder / "review", repo, REVIEW_TIMEOUT,
                               binaries=binaries, add_dirs=[str(package), str(replay)], **options)
    return _save_report(folder, report)



def _stack_note(finding):
    """For a change built on a parent variant: its baseline must include the parent, or it takes the parent's saving."""
    parent = finding.get("stacked_on")
    return ("" if not parent else f"\nThis change is stacked on parent variant {parent}. The baseline captures must "
            "include the parent's change and differ from the variant only by this change; if the baseline is the clean "
            "tree, the measured saving includes the parent's and the claim is not supported.")


def check_package(index, finding, execution, package, repo, harness, out, key=None, post=measure.post_json,
                  binaries=None, model=None, wire="anthropic-messages", disagreement=False, expected_patch=None,
                  require_conditions=False, rerun=None):
    """VERIFY an experiment package the loop's Executor already built: code checks, replay, review. No agent
    re-captures it."""
    folder = Path(out) / f"{index:02d}"
    report, final = _resume(folder, key)
    if final:
        return report
    folder.mkdir(parents=True, exist_ok=True)
    commit = _clean_commit(repo)
    if report is None:
        report = {"index": index, "finding": finding, "commit": commit, "measurement": None, "review": None}
        _package_checks(report, execution, package, repo, wire, disagreement, expected_patch, require_conditions)
        _save_report(folder, report)
    elif report["commit"] != commit:
        raise ValueError("Cannot resume verification at a different commit")
    report = _rerun(folder, _replay_gate(folder, report), repo, rerun)
    require = rerun is not None or "rerun" in (report.get("checks") or {})
    return _measure_and_review(folder, report, key, post, harness, repo, binaries, model,
                               require_rebuilt=require)


def verify_finding(index, finding, session_patch, repo, harness, language, out, key=None, post=measure.post_json,
                   binaries=None, model=None, wire="anthropic-messages", disagreement=False, rerun=None):
    """VERIFY a finding from an outside session: the Executor reproduces it and builds its package from the
    session's patch, then the same checks, replay and review as check_package."""
    folder = Path(out) / f"{index:02d}"
    report, final = _resume(folder, key)
    if final:
        return report
    folder.mkdir(parents=True, exist_ok=True)
    commit = _clean_commit(repo)
    if report is not None and report["commit"] != commit:
        raise ValueError("Cannot resume verification at a different commit")
    if report is None:
        report = {"index": index, "finding": finding, "commit": commit, "measurement": None, "review": None}
        if not finding.get("fixed"):
            report["checks"] = {"applied": False}
            return _save_report(folder, report)
        package = folder / "execute"

        def stage(work):
            if Path(session_patch).is_file():
                shutil.copy(session_patch, work / "session.diff")

        def task(container):
            return FINDING_TASK.format(harness=harness, commit=commit, container=container, title=finding["title"],
                                       mechanism=finding["mechanism"],
                                       evidence="; ".join(finding.get("evidence") or []),
                                       reach=finding.get("reach", ""), work=repro.WORK)
        source_session = Path(out).parent
        metadata_path = source_session / "run.json"
        metadata = json.loads(metadata_path.read_text()) if metadata_path.exists() else {}
        read_dirs = [str(source_session), *([metadata["workspace"]] if metadata.get("workspace") else [])]
        try:
            execution = executor.run(repo, harness, language, package, task, binaries, model, stage=stage,
                                     tag=f"verify-{harness}-{hashlib.sha256(str(folder.resolve()).encode()).hexdigest()[:10]}", item=f"{index:02d}-execute", add_dirs=read_dirs)
        except (AgentProcessError, ValueError, subprocess.TimeoutExpired) as error:
            execution = None
            report["error"] = f"execution failed: {error}"
        _package_checks(report, execution, package, repo, wire, disagreement)
        _save_report(folder, report)
    report = _rerun(folder, _replay_gate(folder, report), repo, rerun)
    require = rerun is not None or "rerun" in (report.get("checks") or {})
    return _measure_and_review(folder, report, key, post, harness, repo, binaries, model,
                               require_rebuilt=require)


def replicate(index, finding, conditions, patch, workspace, repo, harness, language, out, key=None,
              post=measure.post_json, binaries=None, model=None, tag=None, parent_patch=None, rerun=None):
    """An independent replication of a verified change: a fresh Executor in its own checkout (workspace) applies the
    same patch, designs its own workload including the conditions where the change could cost more, and the package
    goes through the same checks, replay and review. A changed patch is rejected."""
    folder = Path(out) / f"{index:02d}"
    commit = _clean_commit(repo)
    package = folder / "execute"

    def stage(work):
        shutil.copy(patch, work / "variant.diff")
        if parent_patch:  # the executor rules make parent.diff part of both builds
            shutil.copy(parent_patch, work / "parent.diff")

    def task(container):
        stack = ("" if not parent_patch else f"\nThe change is stacked on a parent change, /work/{repro.WORK}/parent.diff. "
                 "variant.diff already contains the parent: the baseline is the clean tree with parent.diff applied, "
                 "the variant is the clean tree with variant.diff applied.")
        return REPLICATE_TASK.format(harness=harness, commit=commit, container=container, title=finding["title"],
                                     mechanism=finding["mechanism"], conditions=conditions or "not stated",
                                     work=repro.WORK, stack=stack)
    try:
        execution = executor.run(workspace, harness, language, package, task, binaries, model, stage=stage,
                                 tag=tag or f"{harness}-xr", item=f"{index:02d}-replicate", isolated=True)
    except (AgentProcessError, ValueError, subprocess.TimeoutExpired) as error:
        folder.mkdir(parents=True, exist_ok=True)
        return _save_report(folder, {"index": index, "finding": finding, "commit": commit, "measurement": None,
                                     "review": None, "checks": {"applied": False},
                                     "error": f"replication failed: {error}"})
    return check_package(index, finding, execution, package, repo, harness, out, key, post, binaries, model,
                         expected_patch=patch, require_conditions=True, rerun=rerun)


def rerun_spec(folder, repo, language, tag, parent_patch=None):
    """Where and how to rerun packages verified for folder (a session or an investigation): one checkout beside it."""
    folder = Path(folder)
    return {"workspace": folder.parent / f"{folder.name}-rerun" / Path(repo).name, "language": language,
            "tag": f"{tag}-rr", "parent_patch": parent_patch}


def verify_session(session_dir, repo, harness, language, key=None, post=measure.post_json, binaries=None, model=None):
    """Verify every finding of one session (result.json and patch.diff, as hopt.vanilla saves them)."""
    session_dir = Path(session_dir)
    findings = json.loads((session_dir / "result.json").read_text())["findings"]
    out = session_dir / "verification"
    summary = []
    out.mkdir(parents=True, exist_ok=True)
    for i, finding in enumerate(findings, 1):
        report = verify_finding(i, finding, session_dir / "patch.diff", repo, harness, language, out, key, post,
                                binaries, model, rerun=rerun_spec(session_dir, repo, language, harness))
        summary.append({"index": i, "title": finding["title"], "status": report["status"],
                        "reason_kind": report["reason_kind"], **report["claims"]})
    (out / "summary.json").write_text(json.dumps(summary, indent=1) + "\n")
    return summary


def replicate_session(session_dir, repo, harness, language, key=None, post=measure.post_json, binaries=None,
                      model=None, attempts=2):
    """Replicate every verified finding of one outside session the way the loop replicates its own, so both arms of
    an evaluation reach "replicated" by the same route. Reports go to replication/ (and replication-a2/ for a retry
    after a slip or an infrastructure failure)."""
    from hopt import deps
    from hopt.loop import replication_outcome
    session_dir = Path(session_dir)
    outcomes = []
    for path in sorted((session_dir / "verification").glob("*/report.json")):
        report = json.loads(path.read_text())
        if report["status"] != "verified":
            continue
        finding = {**report["finding"], "source_report": str(path)}
        conditions = (report.get("review") or {}).get("conditions", "")
        result = None
        for attempt in range(1, attempts + 1):
            # outside the session folder, which holds the session's own workload
            workspace = deps.clone(repo, session_dir.parent / f"{session_dir.name}-replication-work" / Path(repo).name,
                                   fresh=True)
            out = session_dir / ("replication" if attempt == 1 else f"replication-a{attempt}")
            result = replicate(report["index"], finding, conditions, Path(report["package"]) / "patch.diff", workspace,
                               repo, harness, language, out, key, post, binaries, model, tag=f"{harness}-xr",
                               rerun=rerun_spec(session_dir, repo, language, harness))
            if replication_outcome(result) not in ("inconclusive", "not run"):
                break
        outcomes.append({"index": report["index"], "title": finding["title"], "replication": replication_outcome(result)})
    return outcomes


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python3 -m hopt.verification", description=__doc__.splitlines()[0])
    parser.add_argument("session", type=Path, help="a session folder with result.json and patch.diff")
    parser.add_argument("--repo", type=Path, required=True, help="a clean checkout at the session's commit")
    parser.add_argument("--harness", required=True)
    parser.add_argument("--language", required=True)
    parser.add_argument("--key-file", type=Path, help="measure live; without it findings stop at prepared")
    parser.add_argument("--model")
    parser.add_argument("--agent-cli", choices=("claude", "codex"), default="claude")
    parser.add_argument("--effort", default="medium")
    parser.add_argument("--isolate", action="store_true")
    parser.add_argument("--api-budget", type=float, help="one shared cap for all verification and replication attempts")
    parser.add_argument("--replicate", action="store_true", help="then replicate every verified finding")
    args = parser.parse_args(argv)
    key = args.key_file.read_text().strip() if args.key_file else None
    if args.agent_cli == "codex":
        args.model = {"cli": "codex", "model": args.model, "effort": args.effort, "isolate": args.isolate}
    def run(key, post):
        for row in verify_session(args.session, args.repo, args.harness, args.language, key, post, model=args.model):
            print(f"{row['index']:2d} {row['status']:<9} own={row['own']} host={row['host']}  {row['title'][:90]}")
        if args.replicate:
            for row in replicate_session(args.session, args.repo, args.harness, args.language, key, post, model=args.model):
                print(f"{row['index']:2d} {row['replication']:<12} {row['title'][:90]}")
    if key and args.agent_cli == "codex" and args.api_budget is None:
        parser.error("Codex evaluation verification requires an explicit --api-budget")
    if key and args.api_budget is not None:
        with meter.Meter(key, args.api_budget, args.session / "common-api-ledger.jsonl", hard_cap=True) as proxy:
            run(proxy.token, proxy.measured_post())
        (args.session / "common-api-spend.json").write_text(json.dumps(proxy.summary(), indent=2) + "\n")
    else:
        run(key, measure.post_json)


if __name__ == "__main__":
    main()
