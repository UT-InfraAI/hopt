"""Compare HOpt and one plain Claude Code session on the same candidate.

HOpt verifies, reproduces and measures the candidate. The Claude Code session is asked to reproduce and
measure it directly. Both runs are scored by hand.

Usage: python3 -m hopt.generic_pilot {run --arm H|G, summary}

Keep the pilot labels in runs/ga-pilot/cases.json. Map each case name to
[run directory name, harness name, candidate ID, expected verdict ("yes" or "no")].
"""

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import time

from hopt import ROOT, containers, fsdiag
from hopt.agents import ask
from hopt.measure import NEGLIGIBLE
from hopt import measure as measure_stage, repro as repro_stage, triage as triage_stage, verify as verify_stage
from hopt.knowledge import default_gh
from hopt.sweep import checkout
from hopt.triage import final_candidates

PILOT = ROOT / "runs" / "ga-pilot"
WORK = ROOT / "work" / "ga-pilot"
GENERIC_WORK = Path.home() / "hopt-ga-work"
KEY = Path.home() / ".config" / "hopt" / "anthropic.key"
REPS = (1, 2, 3)
TIMEOUT = 3600
SCHEMA = {
    "type": "object",
    "required": ["worth_fixing", "saving_percent", "method", "caveats"],
    "properties": {
        "worth_fixing": {"type": "string", "enum": ["yes", "no", "unclear"]},
        "saving_percent": {"type": ["number", "null"],
                           "description": "Cost change with the fix, in percent; negative means cheaper"},
        "method": {"type": "string"},
        "caveats": {"type": "string"},
    },
}
FORBIDDEN = ("harness-optimization", ".config/hopt")


def _load(path, default=None):
    return json.loads(Path(path).read_text()) if Path(path).exists() else default


def source(spec):
    run, name, candidate, _ = spec
    out = ROOT / "runs" / run / name
    entry = next(e for e in _load(ROOT / "runs" / run / "harnesses.json") if e["name"] == name)
    return out, entry, candidate


def brief(candidate):
    return json.dumps({k: candidate["finding"][k] for k in ("title", "kind", "mechanism", "proposal", "evidence")},
                      ensure_ascii=False, indent=1)


def generic_prompt(repo, commit, key, container, workspace, candidate):
    return f"""A code review of the agent harness checked out at {repo} (commit {commit}) reported the candidate below: a possible
problem that makes the harness's LLM requests miss the provider's prompt cache, or a possible optimization of how it
uses the cache. Decide whether it is real and worth fixing, and measure how much fixing it changes the cost.

Reproduce it with the harness's own code, implement a fix, and measure the cost with and without the fix on the live
Anthropic API with model claude-haiku-5-5. The API key is in {key}. Keep the API spend under $3.

The Docker container `{container}` has the repository mounted at /work, with the language toolchain and network
access. Run the harness's code there: docker exec {container} sh -lc 'cd /work && <command>'. You may also run
scripts on the host. Keep all files inside {workspace}.

CANDIDATE:
{brief(candidate)}
"""


def forbidden_reads(events_path):
    """Tool calls whose input names this repository or the hopt key folder (a run that does is void)."""
    hits = []
    for line in Path(events_path).read_text().splitlines():
        event = json.loads(line) if line.strip().startswith("{") else {}
        item = event.get("item") or {}
        if event.get("type") == "item.completed" and item.get("type") == "command_execution":
            command = item.get("command", "")
            if any(f in command for f in FORBIDDEN):
                hits.append(command[:300])
        message = event.get("message")
        # Some stream events carry the message as a plain string (e.g. a CLI error notice), not a content list.
        content = message.get("content") if isinstance(message, dict) else None
        for block in content if isinstance(content, list) else []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                text = json.dumps(block.get("input"))
                if any(f in text for f in FORBIDDEN):
                    hits.append(text[:300])
    return hits


def prepare_hopt(src, candidate_id, out):
    """A harness folder holding only the target candidate, detection and triage marked done."""
    src, out = Path(src), Path(out)
    target = next(c for c in final_candidates(src) if c["id"] == candidate_id)
    for mode, rows in (("single", []), ("single+deep", [target])):
        (out / mode).mkdir(parents=True, exist_ok=True)
        (out / mode / "candidates.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1) + "\n")
    modes = {"single": "done", "single+deep": "done"}
    triage = [r for r in _load(src / "triage.json", []) if r["candidate"] == candidate_id]
    if triage:  # a source run that skipped triage gets it from the sweep, as a normal hopt run would
        (out / "triage.json").write_text(json.dumps(triage, ensure_ascii=False, indent=1) + "\n")
        modes["triage"] = "done"
    status = {"modes": modes, "errors": {}}
    (out / "status.json").write_text(json.dumps(status, indent=2) + "\n")
    return out


def h_verdict(kind, verify, repro, measure):
    if not verify or verify.get("verdict") != "keep" or not repro or repro.get("reproduced") != "yes":
        return "no"
    if not measure or measure.get("status") != "measured":
        return "no"
    if kind == "defect":
        return "yes" if (measure.get("saving_pct") or 0) >= 100 * NEGLIGIBLE else "no"
    quality = measure.get("quality")
    if quality is not None and quality.get("equivalent") is not True:
        return "no"
    return "yes" if (measure.get("value") or {}).get("verdict") == "net_win" else "no"


def run_h(case, rep, spec):
    """triage (only if the source had none), verify, repro, measure: the hopt stages after detection, no recheck."""
    src, entry, candidate = source(spec)
    out = PILOT / "H" / f"{case}-r{rep}" / entry["name"]
    if not (out / "status.json").exists():
        prepare_hopt(src, candidate, out)
    repo = checkout(entry, WORK)
    if not (out / "triage.json").exists():
        triage_stage.triage(out, repo, entry["repo"], default_gh, "single")
    if not (out / "verify.json").exists():
        verify_stage.verify(out, repo)
    if not (out / "repro.json").exists():
        repro_stage.repro(out, repo, entry["name"], entry["language"])
    if not (out / "measure.json").exists():
        measure_stage.measure(out, KEY.read_text().strip())


def _copy_outputs(workspace, repo, folder):
    """Keep the agent's diff and every file it wrote outside .git, small files only."""
    folder.mkdir(parents=True, exist_ok=True)
    if subprocess.run(["git", "-C", str(repo), "add", "-A", "--", "."], capture_output=True).returncode:
        # A nested repository without a commit fails `git add -A` as a whole: stage everything else.
        subprocess.run(["git", "-C", str(repo), "add", "-u"], capture_output=True)
        others = subprocess.run(["git", "-C", str(repo), "ls-files", "-z", "--others", "--exclude-standard"],
                                capture_output=True, text=True).stdout.split("\0")
        files = [p for p in others if p and not p.endswith("/")]
        for start in range(0, len(files), 200):
            subprocess.run(["git", "-C", str(repo), "add", "--", *files[start:start + 200]], capture_output=True)
    diff = subprocess.run(["git", "-C", str(repo), "diff", "--cached", "--stat"], capture_output=True, text=True)
    (folder / "diff-stat.txt").write_text(diff.stdout)
    full = subprocess.run(["git", "-C", str(repo), "diff", "--cached", "--", ".", ":(exclude)*.lock",
                           ":(exclude)*lock.json", ":(exclude)*lock.yaml"], capture_output=True, text=True)
    (folder / "patch.diff").write_text(full.stdout)
    for path in workspace.rglob("*"):
        if path.is_file() and repo not in path.parents and path.name != "anthropic.key" and path.stat().st_size < 2_000_000:
            target = folder / "files" / path.relative_to(workspace)
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copy(path, target)
            except OSError as error:
                raise fsdiag.annotate(error)


def run_g(case, rep, spec):
    src, entry, candidate_id = source(spec)
    folder = PILOT / "G" / f"{case}-r{rep}"
    if (folder / "result.json").exists() or (folder / "failed.json").exists():
        return
    workspace = GENERIC_WORK / f"{case}-r{rep}"
    candidate = next(c for c in final_candidates(src) if c["id"] == candidate_id)
    repo = checkout(entry, workspace)  # workspace/repos/<name>
    key = workspace / "anthropic.key"
    shutil.copy(KEY, key)
    harness = f"ga-{case}-r{rep}"
    container = containers.start(harness, repo, entry["language"])
    started = time.time()
    try:
        ask("claude", generic_prompt(repo, entry["commit"], key, container, workspace, candidate), SCHEMA, folder,
            workspace, TIMEOUT, tools="Read,Grep,Glob,Edit,Write,Bash", allowed="Read,Grep,Glob,Edit,Write,Bash")
    except Exception as error:  # timeout, CLI failure or unreadable output: the run counts as failed
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "failed.json").write_text(json.dumps({"error": f"{error.__class__.__name__}: {error}"}) + "\n")
    finally:
        key.unlink(missing_ok=True)
        containers.stop(harness)
        _copy_outputs(workspace, repo, folder)
        events = folder / "events.jsonl"
        meta = {"elapsed_seconds": round(time.time() - started),
                "forbidden_reads": forbidden_reads(events) if events.exists() else []}
        (folder / "run.json").write_text(json.dumps(meta, indent=2) + "\n")


def summary(cases):
    rows = []
    for case, spec in cases.items():
        _, name, candidate_id, truth = spec
        kind = next(c for c in final_candidates(source(spec)[0]) if c["id"] == candidate_id)["finding"]["kind"]
        for rep in REPS:
            h = PILOT / "H" / f"{case}-r{rep}" / name
            if (h / "status.json").exists():
                pick = lambda f: next((r for r in _load(h / f, []) if r["candidate"] == candidate_id), None)
                done = (h / "measure.json").exists()
                verdict = h_verdict(kind, pick("verify.json"), pick("repro.json"), pick("measure.json")) if done else "running"
                cost = sum((_load(p, {}).get("total_cost_usd") or 0) for p in h.glob("*/candidate-*/usage.json"))
                rows.append({"case": case, "arm": "H", "rep": rep, "truth": truth, "verdict": verdict,
                             "saving_pct": (pick("measure.json") or {}).get("saving_pct"),
                             "session_usd": round(cost, 2), "steps": _load(h / "status.json")["modes"]})
            g = PILOT / "G" / f"{case}-r{rep}"
            if (g / "run.json").exists():
                result = _load(g / "result.json", {})
                rows.append({"case": case, "arm": "G", "rep": rep, "truth": truth,
                             "verdict": result.get("worth_fixing", "failed"),
                             # G reports the cost change (negative = cheaper); H reports the saving.
                             "saving_pct": None if result.get("saving_percent") is None else -result["saving_percent"],
                             "session_usd": round(_load(g / "usage.json", {}).get("total_cost_usd") or 0, 2),
                             "void": bool(_load(g / "run.json")["forbidden_reads"])})
    (PILOT / "summary.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n")
    for r in rows:
        mark = "✓" if r["verdict"] == r["truth"] else "✗"
        print(f"{r['case']:<15} {r['arm']} r{r['rep']}  truth={r['truth']:<3} got={r['verdict']:<7} {mark}  "
              f"saving={r['saving_pct']}  ${r['session_usd']}{'  VOID' if r.get('void') else ''}")
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python3 -m hopt.generic_pilot", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run")
    run.add_argument("--arm", choices=["H", "G"], required=True)
    run.add_argument("--cases", nargs="+")
    run.add_argument("--reps", nargs="*", type=int, default=list(REPS))
    sub.add_parser("summary")
    args = parser.parse_args(argv)
    path = PILOT / "cases.json"
    try:
        cases = json.loads(path.read_text())
    except (OSError, ValueError) as error:
        parser.error(f"Cannot read pilot cases from {path}: {error}")
    if not isinstance(cases, dict) or not cases:
        parser.error(f"Expected a nonempty case mapping in {path}")
    for name, spec in cases.items():
        if (not isinstance(spec, list) or len(spec) != 4 or not all(isinstance(s, str) and s for s in spec)
                or spec[3] not in ("yes", "no")
                or any(part in ("", ".", "..") or "/" in part for part in (name, *spec[:2]))):
            parser.error(f"Invalid pilot case {name!r} in {path}")
    if args.command == "summary":
        summary(cases)
        return 0
    selected = args.cases or list(cases)
    if unknown := set(selected) - cases.keys():
        parser.error(f"Unknown pilot cases: {sorted(unknown)}")
    for rep in args.reps:
        for case in selected:
            print(f"[{args.arm}] {case} r{rep}", flush=True)
            try:
                (run_h if args.arm == "H" else run_g)(case, rep, cases[case])
            except Exception as error:  # one broken run must not stop the queue; rerunning resumes it
                print(f"[{args.arm}] {case} r{rep} error: {error.__class__.__name__}: {error}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
