"""Run single-session baselines on the investigation loop's target, model and goal.

G: one plain Claude Code session, with no transferred evidence, no rulebook and no loop structure.
G+: one session with everything the loop started with (the rulebook, the transferred evidence and the loop's live
measurement command) but without the loop structure.
Gm: G plus the live measurement command only. Tests whether the paired-capture requirement alone narrows the surface
a session drives (G+ only ever drove headless runs against a mock).
G+s: G+ plus one line naming the interactive and ACP entry points. Tests whether G+ missed the suggestion fork for
lack of surface rather than because of the transferred evidence.

Usage: python3 -m hopt.vanilla run LOOP_DIR --arm G|G+|Gm|G+s --rep N"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
import subprocess
import time

from hopt import ROOT, containers, deps, meter, records
from hopt.agents import agent_options, ask, check_resume
from hopt.generic_pilot import GENERIC_WORK, KEY, _copy_outputs, forbidden_reads
from hopt.prompts import STRING, array, obj
from hopt.sweep import checkout

TIMEOUT = 7200
OUT = ROOT / "runs" / "compare-qwen-2026-11-13"
ARMS = {"G": "vd", "G+": "vp", "Gm": "vm", "G+s": "vs"}  # container and workspace tags
FOLDERS = {"G": "G", "G+": "Gplus", "Gm": "Gmeasure", "G+s": "Gplus-surface"}
NEUTRAL = ("List the entry points through which users run this harness, with file:line for each. Then drive each one "
           "you can reach, not only the easiest.")  # v1's harness-neutral exploration instruction
SURFACE = ("Drive the harness the way its users run it: through its interactive UI and its ACP mode (`--acp`), not only "
           "headless `-p` runs.")
MEASURE_TOOL = Path(__file__).resolve().parent / "measure.py"
TEXT_SUFFIXES = {".json", ".jsonl", ".md", ".txt", ".diff", ".log", ".ts", ".mjs", ".js", ".py"}
SCHEMA = obj(findings=array(obj(
    title=STRING, mechanism=STRING, evidence=array(STRING),
    reproduced={"type": "string", "enum": ["yes", "partial", "no"]},
    fixed={"type": "boolean"},
    measured_saving_percent={"type": ["number", "null"]},
    measurement=STRING, reach=STRING, confidence={"type": "string", "enum": ["high", "medium", "low"]})),
    notes=STRING)
RESEARCH_SCHEMA = obj(findings=array(obj(**{
    **{name: field for name, field in SCHEMA["properties"]["findings"]["items"]["properties"].items()
       if name not in ("fixed", "measured_saving_percent")},
    "diagnostics": STRING,  # diagnostic changes tried on a copy under research/, and what each revealed
})), notes=STRING)


RULEBOOK_CLAUSE = (", and check every candidate variant against the rulebook's counterexamples and minimal_validation "
                   "before accepting it")


def vanilla_goal(goal):
    """The loop's goal without the clause that points at a rulebook this arm does not get."""
    return goal.replace(RULEBOOK_CLAUSE, "")


def assets_prompt(assets, key, transferred=True, kind="both", research_only=False, origins=None):
    measurement = "" if research_only else measure_prompt(assets, key)
    if not transferred:
        return "\nYou start with:\n" + measurement if measurement else ""
    rulebook = f"""- {assets}/rulebook.json: general prompt-cache mechanisms. Their preconditions, counterexamples and minimal_validation
  say what must be checked before a change is accepted.
"""
    sources = f" ({', '.join(origins)})" if origins else ""
    evidence = f"""- {assets}/evidence.md: evidence records from other harnesses{sources}, with their files under
  {assets}/evidence/. A record marked "from <harness>" comes from another harness: check that its preconditions hold
  here before you rely on it.
"""
    return ("\nYou start with what an earlier investigation of other harnesses produced:\n"
            + (rulebook if kind in ("rulebook", "both") else "") + (evidence if kind in ("evidence", "both") else "")
            + measurement)


def measure_prompt(assets, key):
    return f"""- A live measurement command. Write the captured provider request bodies of a workload as DIR/bug-1.json, bug-2.json,
  ... (current code) and DIR/fixed-1.json, ... (your fix), with the same count and the same workload, plus
  DIR/betas.json as {{"betas": [...]}} with the anthropic-beta flags the harness sends. Then run on the host:
  cd {assets}/tools && python3 -m hopt.measure DIR --key-file {key}
  It replays both arms on the captured model with the captured thinking settings and those beta flags, and prints the
  weighted input saving and the request from which the fix is cheaper.
"""


def api_note(meter, key):
    """How a Researcher reaches the provider: through its session's metering proxy, or not at all."""
    if meter is None:
        return "The live Anthropic API is not available in this session."
    spent = getattr(meter, "spent_usd", 0) or 0
    # A loop arm's completion turn shares the arm's meter: say what is left, not the cap the loop already drew on.
    limit = (f"It forwards calls until this session has spent ${meter.cap_usd:g}, then refuses them." if not spent else
             f"It forwards calls until ${max(0.0, meter.cap_usd - spent):.2f} more is spent, then refuses them (its "
             f"${meter.cap_usd:g} cap already counts ${spent:.2f} spent before this session).")
    return ("Use paid Anthropic API calls only for targeted empirical cache validation: actual cache hit/write/read "
            "behavior and the cost effect. Investigation, reasoning, code inspection, probe/patch construction and "
            "review use this subscription-connected CLI session, never another paid model call. Keep probes, local "
            "tests and scripted request captures offline or mocked where adequate. The cap is a ceiling, not a spend target. "
            f"For that validation only, use the metering proxy, not the provider directly: base URL {meter.host_url} on "
            f"the host and {meter.container_url} inside the container (for example as ANTHROPIC_BASE_URL), with the key "
            f"in {key}. {limit}")


def prompt(goal, repo, commit, key, container, workspace, assets=None, transferred=True, surface=False,
           kind="both", instruction=None, research_only=False, origins=None, api=None):
    goal = goal if assets and transferred and kind in ("rulebook", "both") else vanilla_goal(goal)
    role = f"""Role: Researcher. Investigate and reproduce the original harness. Do not edit the target checkout (source,
tests, manifests or lockfiles), and do not submit a fix or claim a saving: proposing, building and measuring a fix
belong to the later Executor and VERIFY stages.
You may change a copy of the repository under {workspace}/research to test a hypothesis or to reveal a defect that
another one hides (for example: after removing defect A, does B still break the cache?). Report what each such
diagnostic change revealed in diagnostics, as evidence, never as a proposed fix.
You may set up dependencies without changing tracked files, run the original harness, and create probes,
fixtures, captures and notes under {workspace}/research, which is mounted at /research inside the container: put
drivers, captures and any diagnostic copy there, not in the target checkout. Use frozen dependency installs when
available.
If setup requires source changes, report the blocker instead of repairing the target.
Record baseline observations in measurement; do not claim a measured saving without a tested variant.
The host rejects this session's findings if tracked files change or new non-ignored target files appear.
""" if research_only else ""
    report = ("Report every finding you consider real: its mechanism with file:line evidence, whether you reproduced "
              "it through the original harness's own code, baseline measurements or blockers in measurement, "
              "diagnostic changes and what they revealed in diagnostics (empty if none), and which users and settings "
              "it reaches. Do not submit a patch or a saving percentage."
              if research_only else
              "Report every finding you consider real: its mechanism with file:line evidence, whether you reproduced it through the\n"
              "harness's own code, whether you fixed it, the saving you measured (null if not measured, with the reason in\n"
              "measurement), and which users and settings it reaches.")
    return f"""Investigate the LLM agent harness checked out at {repo} (commit {commit}).

Goal: {goal}

The Docker container `{container}` has the repository mounted at /work, with the Node toolchain and network access.
Run the harness's code there: docker exec {container} sh -lc 'cd /work && <command>'. You may also run scripts on the
host. Keep all files inside {workspace}.

{api or f"You may call the live Anthropic API to measure cache usage and cost. The API key is in {key}. Keep the API spend under{chr(10)}$3."}
{assets_prompt(assets, key, transferred, kind, research_only, origins) if assets else ""}{SURFACE + chr(10) if surface else ""}{instruction + chr(10) if instruction else ""}
{role}{report}"""


def _origins(recs):
    """Path prefixes of the loop's seeds, mapped to their copies in the workspace."""
    roots = {r["scope"]["run"] for r in recs if r["scope"].get("run")}
    mapping = {root: f"evidence/{Path(root).name}" for root in roots}
    mapping.update({str(ROOT / "docs" / "findings.md"): "evidence/findings.md",
                    str(ROOT / "evidence" / "ledger.json"): "evidence/ledger.json"})
    return mapping


def prepare_measure_tool(workspace):
    assets = workspace / "assets"
    (assets / "tools" / "hopt").mkdir(parents=True, exist_ok=True)
    (assets / "tools" / "hopt" / "__init__.py").write_text("")
    for name in ("measure.py", "meter.py"):
        shutil.copy(MEASURE_TOOL.with_name(name), assets / "tools" / "hopt" / name)
    return assets


def _keys(harness):
    """Lowercase names a harness goes by in records and ledgers: owner__name, owner/name and name."""
    owner, _, name = harness.lower().partition("__")
    return {harness.lower(), name or owner, f"{owner}/{name}" if name else owner}


def _mentions(text, keys):
    return any(key in text.lower() for key in keys)


def transfer_seeds(loop_dir, exclude=None):
    """The loop's seed records; with exclude (the target harness), only records transferred from other harnesses
    and naming none of the target's names, so a knowledge-guided session never starts from the known answer."""
    seeds = [r for r in records.load(Path(loop_dir) / "records.jsonl") if r["round"] == 0 and r["assignment"] is None]
    if exclude:
        keys = _keys(exclude)
        seeds = [r for r in seeds if r.get("origin") and not _mentions(json.dumps(r), keys)]
    return seeds


def _scrub_markdown(text, keys):
    """Drop table rows and ## sections that name the target harness."""
    out, skipping = [], False
    for line in text.splitlines():
        if line.startswith("## "):
            skipping = _mentions(line, keys)
        if skipping or (line.startswith("|") and _mentions(line, keys)):
            continue
        out.append(line)
    return "\n".join(out) + "\n"


def prepare_assets(workspace, loop_dir, conf, kind="both", exclude=None):
    """Copy what the loop started with: the rulebook, its seed records as a digest with their files, and the live
    measurement command (kind picks the rulebook, the evidence or both). Paths are rewritten so nothing points back
    into this repository."""
    assets = prepare_measure_tool(workspace)
    if kind in ("rulebook", "both"):
        (assets / "rulebook.json").write_text(json.dumps(rulebook_for(conf["rulebook"], exclude), indent=2) + "\n")
    if kind not in ("evidence", "both"):
        return assets
    seeds = transfer_seeds(loop_dir, exclude)
    mapping = _origins(seeds)
    for source, target in mapping.items():
        if Path(source).is_dir():
            shutil.copytree(source, assets / target, dirs_exist_ok=True)
        elif Path(source).is_file():
            (assets / target).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(source, assets / target)
    def rewrite(text):
        for source, target in sorted(mapping.items(), key=lambda kv: -len(kv[0])):
            text = text.replace(source, str(assets / target))
        return text.replace(str(ROOT) + "/", "(not included) ").replace(str(ROOT), "(not included)")

    (assets / "evidence.md").write_text(rewrite(records.digest(seeds, limit=len(seeds))) + "\n")
    if exclude:  # the shared ledgers list every harness's findings, the target's included
        keys = _keys(exclude)
        findings = assets / "evidence" / "findings.md"
        if findings.exists():
            findings.write_text(_scrub_markdown(findings.read_text(), keys))
        ledger = assets / "evidence" / "ledger.json"
        if ledger.exists():
            entries = json.loads(ledger.read_text())
            ledger.write_text(json.dumps([e for e in entries if not _mentions(json.dumps(e), keys)], indent=1) + "\n")
    # Earlier sessions' prompts and logs name this repository's paths; following one would void the run.
    for path in (assets / "evidence").rglob("*"):
        if not path.is_file():
            continue
        if exclude and path.suffix not in TEXT_SUFFIXES:
            path.unlink()  # opaque historical blobs cannot be checked for target-answer contamination
            continue
        if path.suffix in TEXT_SUFFIXES:
            text = path.read_text(errors="replace")
            if exclude and _mentions(text + str(path.relative_to(assets)), _keys(exclude)):
                path.unlink()
            elif str(ROOT) in text:
                path.write_text(rewrite(text))
    return assets


def rulebook_for(path, exclude=None):
    """Keep generic rules, removing the target's supporting examples and case identifiers."""
    data = json.loads(Path(path).read_text())
    if not exclude:
        return data
    keys = _keys(exclude)
    return {"rules": [{k: v for k, v in rule.items()
                       if k not in ("supporting_sources", "supporting_case_ids", "evidence_roles")
                       and not _mentions(json.dumps(v), keys)}
                      for rule in data["rules"]]}


def entry_for(repo):
    """The checkout entry (name, url, commit) for a local repository: its origin when it has one."""
    git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True)  # noqa: E731
    url = git("remote", "get-url", "origin").stdout.strip() or str(Path(repo).resolve())
    return {"name": Path(repo).name, "url": url, "commit": git("rev-parse", "HEAD").stdout.strip()}


def run_session(conf, entry, folder, workspace, tag, loop_dir=None, assets="none", measure_tool=False,
                instruction=None, surface=False, binaries=None, model=None, label=None, research_only=False,
                clone_from=None, exclude_harness=None, meter=None, session_id=None, on_repo=None, schema=None,
                timeout=TIMEOUT):
    """One executing session with its own checkout/container. research_only restricts reports and target edits.
    meter (a hopt.meter.Meter): the session reaches the API only through it, with a session token. Without one, a
    Researcher gets no API and a vanilla baseline gets the key, as the archived baseline runs did. A finished or
    failed session is not repeated. session_id persists a Claude session so it can be resumed later; on_repo(repo)
    prepares the fresh checkout before the agent starts. timeout: the study's discovery passes its remaining deadline
    (a production session's admission bounds it again on every attempt); other callers keep TIMEOUT."""
    folder = Path(folder)
    cli, options = agent_options(model or conf.get("agent"))
    check_resume(folder, cli, **options)
    if (folder / "result.json").exists() or (folder / "failed.json").exists():
        return folder
    workspace.mkdir(parents=True, exist_ok=True)
    # clone_from: a prepared main checkout whose dependencies the clone shares, instead of a fresh clone and install
    repo = deps.clone(clone_from, workspace / "repos" / Path(clone_from).name) if clone_from else checkout(entry, workspace)
    if on_repo:
        on_repo(repo)
    tree = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD^{tree}"], text=True).strip()
    scratch = workspace / "research"
    if research_only:
        scratch.mkdir(exist_ok=True)
    key = workspace / "anthropic.key"
    if meter is not None:  # a session token the proxy accepts, never the real key
        key.write_text(meter.token + "\n")
    elif not research_only:
        shutil.copy(KEY, key)
    transferred = assets != "none"
    assets_dir = (prepare_assets(workspace, loop_dir, conf, assets, exclude_harness) if transferred
                  else prepare_measure_tool(workspace) if measure_tool else None)
    origins = (sorted({r["origin"] for r in transfer_seeds(loop_dir, exclude_harness)})
               if transferred and exclude_harness else None)
    codex = cli == "codex"
    container = containers.start(tag, repo, conf["language"],
                                 mounts=[(scratch, "/research")] if research_only else (),
                                 **({"read_only": True} if codex and research_only else {}))
    started = time.time()
    source_check = None
    try:
        if codex:
            # The target is outside the writable cwd, and its container mount is read-only for Researchers.
            options.update(sandbox="workspace-write", writable_dirs=[Path.home() / ".docker/run"])
        ask(cli, prompt(conf["goal"], repo, entry["commit"], key, container, workspace, assets_dir, transferred,
                             surface=surface, kind=assets, instruction=instruction, research_only=research_only,
                             origins=origins, api=api_note(meter, key) if research_only or meter else None),
            schema or (RESEARCH_SCHEMA if research_only else SCHEMA), folder, scratch if codex and research_only else workspace,
            timeout, binaries=binaries, tools="Read,Grep,Glob,Edit,Write,Bash",
            allowed=(f"Read,Grep,Glob,Edit({scratch}/**),Write({scratch}/**),Bash" if research_only
                     else "Read,Grep,Glob,Edit,Write,Bash"),
            add_dirs=[repo, *([assets_dir] if assets_dir else []), key] if codex else (),
            **({"session_id": session_id} if session_id else {}), **options)
        if codex and options.get("isolate") and forbidden_reads(folder / "events.jsonl"):
            raise ValueError("Experiment role attempted forbidden historical evidence or credential reads")
        if research_only:
            # shortcut: audit final changes while Bash supports setup; use OS isolation if transient writes must be blocked.
            changed = subprocess.check_output(
                ["git", "-C", str(repo), "diff", "--name-only", "-z", tree, "--"], text=True).split("\0")
            added = subprocess.check_output(
                ["git", "-C", str(repo), "ls-files", "--others", "--exclude-standard", "-z"], text=True).split("\0")
            # Changed tracked files are a fix attempt on the target; new untracked files are usually build or probe
            # output, recorded as a warning rather than discarding the whole session.
            source_check = {"base_tree": tree, "changed": sorted(set(filter(None, changed))),
                            "untracked": sorted(set(filter(None, added)))}
            if source_check["changed"]:
                raise ValueError("Researcher modified the target; findings rejected: "
                                 + ", ".join(source_check["changed"][:10]))
    except Exception as error:  # timeout, CLI failure or unreadable output: the run counts as failed
        folder.mkdir(parents=True, exist_ok=True)
        if (folder / "result.json").exists():
            (folder / "result.json").replace(folder / "rejected-result.json")
        (folder / "failed.json").write_text(json.dumps({"error": f"{error.__class__.__name__}: {error}"}) + "\n")
    finally:
        key.unlink(missing_ok=True)
        containers.stop(tag)
        _copy_outputs(workspace, repo, folder)
        events = folder / "events.jsonl"
        (folder / "run.json").write_text(json.dumps({
            "arm": label, "commit": entry["commit"], "elapsed_seconds": round(time.time() - started),
            "workspace": str(workspace.resolve()), "repo": str(Path(repo).resolve()),
            "research_only": research_only, "source_check": source_check,
            "forbidden_reads": forbidden_reads(events) if events.exists() else []}, indent=2) + "\n")
    return folder


def run(loop_dir, rep, binaries=None, arm="G"):
    loop_dir = Path(loop_dir)
    conf = json.loads((loop_dir / "investigation.json").read_text())
    commit = subprocess.run(["git", "-C", conf["repo"], "rev-parse", "HEAD"], capture_output=True, text=True,
                            check=True).stdout.strip()
    entry = {"name": "qwenlm__qwen-code", "url": "https://github.com/QwenLM/qwen-code.git", "commit": commit}
    return run_session(conf, entry, OUT / FOLDERS[arm] / f"r{rep}", GENERIC_WORK / f"discover-qwen-{ARMS[arm]}-r{rep}",
                       f"{ARMS[arm]}-qwen-r{rep}", loop_dir, assets="both" if arm in ("G+", "G+s") else "none",
                       measure_tool=arm == "Gm", surface=arm == "G+s", binaries=binaries, label=arm)


def run_metered(manifest, rep, key, binaries=None):
    """One vanilla session of a registered batch (protocol v3): the manifest's goal, model and checkout, with the API
    reached through a capped meter so its spend counts toward the cost match. Folders are OUT/sNN."""
    m = json.loads(Path(manifest).read_text())
    name = f"s{rep:02d}"
    folder = Path(m["out"]) / name
    with meter.Meter(key, m["api_usd_per_session"], folder / "meter.jsonl", hard_cap=m.get("hard_budget", False)) as proxy:
        return run_session(m["conf"], m["entry"], folder, Path(m["workspace_root"]) / name, f"{m['tag']}-{name}",
                           assets="none", binaries=binaries, model=m.get("agent") or m["agent_model"], label="vanilla",
                           meter=proxy, clone_from=m.get("clone_from"))


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python3 -m hopt.vanilla")
    sub = parser.add_subparsers(dest="command", required=True)
    go = sub.add_parser("run")
    go.add_argument("loop_dir", type=Path)
    go.add_argument("--rep", type=int, required=True)
    go.add_argument("--arm", choices=sorted(ARMS), default="G")
    batch = sub.add_parser("batch", help="metered vanilla sessions of a registered manifest")
    batch.add_argument("manifest", type=Path)
    batch.add_argument("--reps", required=True, help="e.g. 1-6")
    batch.add_argument("--parallel", type=int, default=3)
    batch.add_argument("--key-file", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "run":
        print(run(args.loop_dir, args.rep, arm=args.arm))
        return
    first, _, last = args.reps.partition("-")
    key = args.key_file.read_text().strip()
    with ThreadPoolExecutor(max_workers=args.parallel) as pool:
        for folder in pool.map(lambda r: run_metered(args.manifest, r, key), range(int(first), int(last or first) + 1)):
            print(folder, "completed" if (Path(folder) / "result.json").exists() else "failed")


if __name__ == "__main__":
    main()
