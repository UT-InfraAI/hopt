"""Command line entry point: knowledge, harnesses, run, report."""

import argparse
from datetime import date
import fcntl
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

from hopt import ROOT
from hopt.detect import run_debate, run_deep, run_plain, run_scout, run_plain_review, run_single, run_single_repeat, run_wide
from hopt.key_file import read_key
from hopt.knowledge_view import blind_view, library_case
from hopt import probe as probe_stage
from hopt import trace_detect as trace_stage
from hopt import measure as measure_stage, recheck as recheck_stage, repro as repro_stage, triage as triage_stage
from hopt import verify as verify_stage
from hopt import events
from hopt.outcomes import harness_outcomes, step_detail

MODES = {"single": run_single, "single-repeat": run_single_repeat, "debate": run_debate, "scout": run_scout,
         "wide": run_wide}
BASELINES = {"plain": run_plain, "plain-review": run_plain_review}  # control conditions; never part of --mode all
ERRORS = (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired, subprocess.CalledProcessError)
VERIFY_STEPS = ("triage", "verify", "repro", "measure")


def _git(*args):
    return subprocess.run(["git", *map(str, args)], capture_output=True, text=True, check=True).stdout


def checkout(entry, work):
    """Clone/fetch and pin the commit; a per-repo file lock serializes concurrent sweeps."""
    path = Path(work) / "repos" / entry["name"]
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.parent / f"{entry['name']}.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _checkout_locked(entry, path)


def _checkout_locked(entry, path):
    """Fetch only the pinned commit (depth 1); harness histories can be many GB."""
    try:
        if not (path / ".git").exists():
            _git("init", "-q", path)
            _git("-C", path, "remote", "add", "origin", entry["url"])
        head = subprocess.run(["git", "-C", str(path), "rev-parse", "-q", "--verify", "HEAD"],
                              capture_output=True, text=True).stdout.strip()
        if head != entry["commit"]:
            _git("-C", path, "fetch", "-q", "--depth", "1", "origin", entry["commit"])
            _git("-C", path, "checkout", "-q", "--detach", entry["commit"])
        if _git("-C", path, "status", "--porcelain").strip():
            raise RuntimeError(f"Checkout is dirty: {path}")
    except subprocess.CalledProcessError as error:
        step = next((a for a in error.cmd[1:] if a in ("init", "remote", "fetch", "checkout", "status")), "git")
        raise RuntimeError(f"git {step} failed: {error.stderr.strip()}") from error
    return path


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def prepare_sweep(sweep_dir, harness_file, rulebook_file, modes):
    sweep_dir = Path(sweep_dir)
    meta_path = sweep_dir / "sweep.json"
    hashes = {"harnesses_sha256": _sha(harness_file), "rulebook_sha256": _sha(rulebook_file)}
    if meta_path.exists():
        meta = json.loads(meta_path.read_text())
        if any(meta[k] != v for k, v in hashes.items()):
            raise ValueError(f"{sweep_dir} was started with a different harness list or rulebook")
        meta["modes"] = sorted(set(meta["modes"]) | set(modes))
    else:
        sweep_dir.mkdir(parents=True, exist_ok=True)
        if Path(harness_file).resolve() != (sweep_dir / "harnesses.json").resolve():
            shutil.copyfile(harness_file, sweep_dir / "harnesses.json")
        shutil.copyfile(rulebook_file, sweep_dir / "rulebook.json")
        meta = {"started_at": time.time(), "modes": sorted(modes), **hashes}
    meta_path.write_text(json.dumps(meta, indent=2) + "\n")
    return meta


def _save(path, status):
    path.write_text(json.dumps(status, indent=2) + "\n")


def run_sweep(entries, sweep_dir, modes, work, rulebook, cases_dir, binaries=None, deep=False,
              verify=False, api_key=None, gh=None, keep_checkout=True):
    """Detection modes (+deep), then the verification steps on the first mode, one harness at a time."""
    results = {}
    for entry in entries:
        out = Path(sweep_dir) / entry["name"]
        out.mkdir(parents=True, exist_ok=True)
        status_path = out / "status.json"
        status = json.loads(status_path.read_text()) if status_path.exists() else {"modes": {}, "errors": {}}
        status["errors"].pop("checkout", None)
        steps = [step for m in modes for step in ([m, f"{m}+deep"] if deep else [m])]
        if verify:
            steps += [s for s in VERIFY_STEPS if s != "measure" or api_key]
            if not entry.get("eval"):  # evaluated cases are fixed upstream by construction
                steps.append("recheck")
        through = (entry.get("eval") or {}).get("through")
        if through in VERIFY_STEPS:  # recall runs stop early; only hits go on to reproduction
            steps = [s for s in steps if s not in VERIFY_STEPS[VERIFY_STEPS.index(through) + 1:]]
        pending = [m for m in steps if status["modes"].get(m) != "done"]
        events.emit("harness", harness=entry["name"], repo=entry.get("repo"), stars=entry.get("stars"),
                    language=entry.get("language"), commit=entry.get("commit"), steps=["fetch", *steps])
        for step in steps:
            if step not in pending:
                events.emit("stage", harness=entry["name"], stage=step, status="done", cached=True,
                            detail=step_detail(out, step))
        repo = None
        if pending:
            events.emit("stage", harness=entry["name"], stage="fetch", status="running")
            try:
                repo = checkout(entry, work)
            except ERRORS as error:
                status["errors"]["checkout"] = str(error)
                pending = []
                events.emit("stage", harness=entry["name"], stage="fetch", status="error", error=str(error))
            else:
                events.emit("stage", harness=entry["name"], stage="fetch", status="done",
                            detail={"commit": entry.get("commit")})
            if pending:
                case_id = (entry.get("eval") or {}).get("case_id")
                target = library_case(case_id, cases_dir) if case_id else None
                view, book, hidden = blind_view(Path(cases_dir).parent, rulebook, entry.get("repo"),
                                                out / "knowledge-view", evaluation=bool(entry.get("eval")),
                                                target=target)
                (out / "hidden-cases.json").write_text(json.dumps([h["case_id"] for h in hidden]) + "\n")
            for step in pending:
                needed = _prerequisite(step, modes[0], deep)
                if needed and status["modes"].get(needed) != "done":
                    events.emit("stage", harness=entry["name"], stage=step, status="skipped",
                                detail={"needs": needed})
                    continue
                print(f"[{entry['name']}] {step}", file=sys.stderr, flush=True)
                events.emit("stage", harness=entry["name"], stage=step, status="running")
                try:
                    _run_step(step, entry, repo, out, book, view / "cases", binaries, modes[0],
                              api_key, gh)
                except ERRORS as error:
                    status["modes"][step] = "error"
                    status["errors"][step] = f"{error.__class__.__name__}: {error}"
                    events.emit("stage", harness=entry["name"], stage=step, status="error",
                                error=status["errors"][step])
                else:
                    status["modes"][step] = "done"
                    status["errors"].pop(step, None)
                    events.emit("stage", harness=entry["name"], stage=step, status="done",
                                detail=step_detail(out, step))
                _save(status_path, status)
        _save(status_path, status)
        if not keep_checkout and repo is not None and all(status["modes"].get(s) == "done" for s in steps):
            shutil.rmtree(repo, ignore_errors=True)
        results[entry["name"]] = status
        events.emit("summary", harness=entry["name"], repo=entry.get("repo"), stars=entry.get("stars"),
                    out=str(out), errors=status["errors"], outcomes=harness_outcomes(out, modes[0]))
    return results


def _prerequisite(step, first_mode, deep):
    if step.endswith("+deep"):
        return step.removesuffix("+deep")
    if step == "recheck":
        return "repro"
    if step in VERIFY_STEPS:
        index = VERIFY_STEPS.index(step)
        return VERIFY_STEPS[index - 1] if index else (f"{first_mode}+deep" if deep else first_mode)
    return None


def _run_step(step, entry, repo, out, book, cases, binaries, first_mode, api_key, gh):
    if step == "triage":
        from hopt.knowledge import default_gh
        triage_stage.triage(out, repo, entry.get("repo"), gh or default_gh, first_mode, entry.get("eval"))
    elif step == "verify":
        verify_stage.verify(out, repo, binaries, first_mode)
    elif step == "repro":
        repro_stage.repro(out, repo, entry["name"], entry.get("language"), binaries, first_mode)
    elif step == "measure":
        measure_stage.measure(out, api_key)
    elif step == "recheck":
        recheck_stage.recheck(out, repo, entry["name"], entry.get("language"))
    elif step.endswith("+deep"):
        run_deep(repo, entry["name"], out, book, cases, step.removesuffix("+deep"), binaries)
    elif step == "probe":  # needs the harness language for its sandbox container
        probe_stage.run_probe_mode(repo, entry["name"], out, book, binaries, entry.get("language"))
    elif step == "trace":
        trace_stage.run_trace(repo, entry["name"], out, book, binaries, entry.get("language"))
    else:
        {**MODES, **BASELINES}[step](repo, entry["name"], out, book, cases, binaries)


def _execute(args, entries, run_id, harness_file):
    if args.events:
        events.enable(sys.stdout)
    modes = list(MODES) if args.mode == "all" else [args.mode]
    sweep_dir = ROOT / "runs" / run_id
    rulebook_file = ROOT / "knowledge" / "rulebook.json"
    prepare_sweep(sweep_dir, harness_file, rulebook_file, modes)
    rulebook = json.loads((sweep_dir / "rulebook.json").read_text())
    # A key file only, never ANTHROPIC_API_KEY: exporting that would also move the claude CLI sessions that
    # detection runs from the subscription onto API billing.
    key = args.replay_key
    events.emit("run", id=run_id, dir=str(sweep_dir), measure=bool(key and args.verify), verify=args.verify,
                deep=args.deep)
    status = run_sweep(entries, sweep_dir, modes, args.work, rulebook, ROOT / "knowledge" / "cases",
                       deep=args.deep, verify=args.verify, api_key=key,
                       keep_checkout=args.keep_checkout)
    failed = {name: s["errors"] for name, s in status.items() if s["errors"]}
    if args.events:
        events.emit("done", id=run_id, dir=str(sweep_dir), errors=failed)
    else:
        print(json.dumps({"harnesses": len(status), "with_errors": failed}, indent=2))
    return 1 if failed else 0


def _scan(args, parser):
    """Reuse work only when both the repository and immutable commit match."""
    from hopt.knowledge import default_gh
    from hopt.targets import resolve
    try:
        entry = resolve(args.target, default_gh, ROOT / "harnesses.json", args.commit)
    except (ValueError, subprocess.CalledProcessError, KeyError) as error:
        parser.error(f"cannot resolve {args.target!r}: {getattr(error, 'stderr', None) or error}")
    run_id = args.id or f"{entry['repo'].replace('/', '__').lower()}-{date.today():%Y%m%d}-{entry['commit'][:12]}"
    sweep_dir = ROOT / "runs" / run_id
    if (sweep_dir / "harnesses.json").exists():
        harness_file = sweep_dir / "harnesses.json"
        saved = json.loads(harness_file.read_text())[0]
        if saved.get("repo") != entry.get("repo") or saved.get("commit") != entry.get("commit"):
            parser.error(f"run {run_id!r} already targets {saved.get('repo')}@{(saved.get('commit') or '')[:7]}; "
                         "pass --id NAME for a separate run")
        entry = saved
    else:
        harness_file = ROOT / "runs" / ".inputs" / f"{run_id}.json"
        harness_file.parent.mkdir(parents=True, exist_ok=True)
        harness_file.write_text(json.dumps([entry], indent=2) + "\n")
    return _execute(args, [entry], run_id, harness_file)


def _runs():
    root = ROOT / "runs"
    try:
        entries = list(root.iterdir())
    except FileNotFoundError:
        return []

    def touched(d):
        files = [p for name in ("status", "verify", "repro", "measure") for p in d.glob(f"*/{name}.json")]
        return max([p.stat().st_mtime for p in files] or [(d / "sweep.json").stat().st_mtime])
    return sorted((d for d in entries if (d / "sweep.json").exists()), key=touched)


def _run_status(sweep_dir):
    entries = json.loads((sweep_dir / "harnesses.json").read_text())
    harnesses = []
    for entry in entries:
        path = sweep_dir / entry["name"] / "status.json"
        if not path.exists():
            continue
        status = json.loads(path.read_text())
        harnesses.append({"name": entry["name"], "repo": entry.get("repo"), "stars": entry.get("stars"),
                          "steps": status["modes"], "errors": status["errors"],
                          "updated": path.stat().st_mtime})
    return {"id": sweep_dir.name, "dir": str(sweep_dir), "harnesses": harnesses}


def _status(args, parser):
    runs = _runs()
    if args.id:
        runs = [d for d in runs if d.name == args.id]
        if not runs:
            parser.error(f"no run named {args.id!r}")
    if not runs:
        parser.error("no scans yet. Start with hopt scan owner/repo")
    data = _run_status(runs[-1])
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    print(data["id"])
    for h in data["harnesses"]:
        steps = "  ".join(f"{k}:{v}" for k, v in h["steps"].items())
        print(f"  {h['name']}  {steps}")
        for k, v in h["errors"].items():
            print(f"    ! {k}: {v}")
    return 0


def _touched(out, candidate=None):
    """When this lead's evidence last changed: the newest stage file that has a row for it. Re-measuring one lead
    rewrites measure.json for its whole harness, so file times alone would make every other lead look new."""
    times = []
    for name in ("verify", "repro", "measure"):
        path = out / f"{name}.json"
        if path.exists() and any(row.get("candidate") == candidate for row in json.loads(path.read_text())):
            times.append(path.stat().st_mtime)
    status = out / "status.json"
    return max(times or [status.stat().st_mtime if status.exists() else 0])


def _findings(args):
    # Results confirmed before the pipeline existed (standalone replays) live in a hand-kept ledger.
    ledger = ROOT / "evidence" / "ledger.json"
    items = json.loads(ledger.read_text()) if ledger.exists() else []
    found = []
    for sweep_dir in _runs():
        for entry in json.loads((sweep_dir / "harnesses.json").read_text()):
            if entry.get("eval"):  # recall runs scan old pre-fix commits; their leads are not findings
                continue
            out = sweep_dir / entry["name"]
            for item in harness_outcomes(out) if out.exists() else []:
                found.append((_touched(out, item.get("id")), {"run": sweep_dir.name, "harness": entry["name"], "repo": entry.get("repo"),
                                              "stars": entry.get("stars"), **item}))
    # Recency is per lead: re-measuring one lead must not make its run's other leads look newest.
    items += [item for _, item in sorted(found, key=lambda pair: pair[0])]
    from hopt.outcomes import RANK
    best = {}
    for item in items:  # in time order, so the latest reviewed evidence for a lead wins
        key = (item["harness"], item["title"])
        if key not in best or item["status"] != "unverified":
            best[key] = item
    # Filter only after the latest evidence has won, or an old pass would outlive a newer rejection.
    items = sorted((i for i in best.values() if args.all or i["status"] in ("confirmed", "reproduced", "kept")),
                   key=lambda i: (RANK[i["status"]], -(i.get("weighted_delta") or 0)))
    if args.json:
        print(json.dumps(items, ensure_ascii=False, indent=2))
        return 0
    for i in items:
        delta = f"  Δ {i['weighted_delta']:,.0f}" if i.get("weighted_delta") else ""
        print(f"{i['status']:<10} {i['repo'] or i['harness']:<28} {i['title'][:80]}{delta}")
    return 0


def build_parser():
    parser = argparse.ArgumentParser(prog="python3 -m hopt.sweep", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    knowledge = sub.add_parser("knowledge", help="Collect case diffs; --research adds new cases")
    knowledge.add_argument("--research", action="store_true")
    harnesses = sub.add_parser("harnesses", help="Research and select the harness list")
    harnesses.add_argument("--n", type=int, default=30)
    run = sub.add_parser("run", help="Run detection over a harness list")
    run.add_argument("harnesses", type=Path)
    run.add_argument("--id", required=True)
    run.add_argument("--only", help="Comma-separated harness names")
    scan = sub.add_parser("scan", help="Scan one harness: owner/repo, a GitHub URL, or a harnesses.json name")
    scan.add_argument("target")
    scan.add_argument("--commit", help="Full commit SHA (default branch HEAD for URLs and owner/repo, research pin for listed names)")
    scan.add_argument("--id", help="Run ID (default: <repo>-<YYYYMMDD>-<short SHA>)")
    for command in (run, scan):
        command.add_argument("--mode", choices=[*MODES, *BASELINES, "probe", "trace", "all"], default="single")
        command.add_argument("--deep", action=argparse.BooleanOptionalAction, default=True,
                             help="Trace the top candidate groups of each mode in depth (default on)")
        command.add_argument("--verify", action=argparse.BooleanOptionalAction, default=True,
                             help="Triage, verify, reproduce in a container, and measure (default on)")
        command.add_argument("--anthropic-key-file", type=Path,
                             help="Anthropic API key file; enables live measurement (without it, measure is "
                                  "skipped)")
        command.add_argument("--keep-checkout", action="store_true",
                             help="Keep the checkout after a finished harness")
        command.add_argument("--work", type=Path, default=ROOT / "work",
                             help="Where checkouts live; give concurrent runs over the same cases their own folder, "
                                  "since a run deletes a finished harness's checkout")
        command.add_argument("--events", action="store_true",
                             help="Write JSON-lines progress events to stdout (logs go to stderr)")
    status = sub.add_parser("status", help="Step status of a run (default: the most recent)")
    status.add_argument("id", nargs="?")
    status.add_argument("--json", action="store_true")
    findings = sub.add_parser("findings", help="Confirmed, reproduced and kept items across all runs")
    findings.add_argument("--json", action="store_true")
    findings.add_argument("--all", action="store_true", help="Include rejected and unverified candidates")
    report = sub.add_parser("report", help="Build the static HTML report")
    report.add_argument("id")
    report.add_argument("--runs", type=Path, default=ROOT / "runs")
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command in ("scan", "run", "report") and args.id is not None:
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", args.id):
            parser.error("use a run ID containing letters, digits, underscores, dots or hyphens")
    if args.command in ("scan", "run"):
        try:
            args.replay_key = read_key(args.anthropic_key_file) if args.anthropic_key_file else None
        except ValueError as error:
            parser.error(str(error))

    if args.command == "knowledge":
        from hopt.knowledge import collect_cases, default_gh, research_cases
        book = json.loads((ROOT / "knowledge" / "rulebook.json").read_text())
        metas = collect_cases(book, ROOT / "knowledge" / "cases", default_gh)
        print(f"{len(metas)} cases, {sum('error' in m for m in metas)} errors")
        if args.research:
            print(research_cases(ROOT / "knowledge", default_gh))
        return 0
    if args.command == "harnesses":
        from hopt.harnesses import build_harness_list
        from hopt.knowledge import default_gh
        print(build_harness_list(default_gh, date.today(), n=args.n))
        return 0
    if args.command == "run":
        entries = json.loads(args.harnesses.read_text())
        names = [e["name"] for e in entries]
        bad = sorted({n for n in names if not re.fullmatch(r"[A-Za-z0-9_.-]+", n) or n in (".", "..")})
        dupes = sorted({n for n in names if names.count(n) > 1})
        if bad or dupes:
            parser.error(f"harness names must be unique single path segments; bad={bad} duplicate={dupes}")
        if args.only:
            names = args.only.split(",")
            unknown = set(names) - {e["name"] for e in entries}
            if unknown:
                parser.error(f"unknown harness names: {', '.join(sorted(unknown))}")
            entries = [e for e in entries if e["name"] in names]
        return _execute(args, entries, args.id, args.harnesses)
    if args.command == "scan":
        return _scan(args, parser)
    if args.command == "status":
        return _status(args, parser)
    if args.command == "findings":
        return _findings(args)
    from hopt.report import build_report
    if not (args.runs / args.id / "sweep.json").is_file():
        parser.error(f"no scan named {args.id!r}. Run hopt status to find the latest scan ID.")
    print(build_report(args.runs / args.id))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("Cancelled. Finished sessions are kept; rerun to resume.", file=sys.stderr)
        sys.exit(130)
