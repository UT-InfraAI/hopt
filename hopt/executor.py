"""The Executor: the one agent role that runs experiments in the sandbox.

It first reproduces a claim on the unmodified code. Only when the claim holds and the action asks for a variant does
it make an experimental change and build the experiment package that host code checks and measures: the patch (saved
by repro.snapshot_and_revert), the baseline and variant request captures with their headers, the request labels and
the beta flags. A separate preparation agent no longer exists; both the loop's follow-up actions and the verification
of an outside session's finding (hopt.verification) use this role.

Callers build the task text (what to execute and why); this module adds the rules and runs the sandbox session."""

import json
from pathlib import Path

from hopt import containers, events, records, repro
from hopt.agents import agent_options, ask, check_resume
from hopt.prompts import BOOLEAN, NO_HOST_TRACES, PINNED_ONLY, STRING, array, obj

TIMEOUT = 2700
MIN_REQUESTS = 12
KIT = Path(__file__).resolve().parent / "kit"
WIRES = ["anthropic-messages", "openai-chat", "openai-responses", "none"]
REFS = array(STRING)
RECORD_REFS = array({"type": "string", "pattern": "^R[1-9][0-9]*$"})

SCHEMA = obj(
    outcome={"type": "string", "enum": ["observed", "failed"]},
    reproduced={"type": "string", "enum": ["yes", "no", "blocked", "not applicable"]},
    observations=array(obj(summary=STRING, files=REFS, consumed=RECORD_REFS)),
    variant=obj(made=BOOLEAN, summary=STRING, parent=STRING),
    captures=obj(wire_format={"type": "string", "enum": WIRES}, bug_requests=REFS, fixed_requests=REFS),
    package=obj(scenario=STRING, entry_point=STRING, unchecked=STRING),
    failure=obj(**{"class": {"type": "string", "enum": [*records.FAILURE_CLASSES, "none"]},
                   "summary": STRING, "about": STRING}),
    consumed=RECORD_REFS, decision_changed=STRING)

RULES = """Rules:
- Run commands ONLY as: docker exec {container} sh -lc 'cd /work && <command>'. Nothing else runs.
- Reproduce first. Before changing anything, check the claim on the unmodified code through the harness's real
  request-building code and the entry point where it occurs. Set reproduced to:
  - "yes": the claimed behavior shows in the captured requests;
  - "no": it does not hold here. Report what you saw and stop: make no change;
  - "blocked": the environment prevented the test. Set failure.class to infrastructure;
  - "not applicable": the action tests no specific claim (an open scenario).
- Only when reproduced is "yes" and the action asks for a variant: make the smallest change that tests the hypothesis,
  with its test, and leave it applied in the working tree. The host saves the diff and resets the checkout. Set
  variant.made, and variant.parent to the variant record id you built on (or leave it empty).
- If {work}/parent.diff exists, you build on a parent variant: apply it first and keep it applied in both builds. The
  baseline is the tree with the parent applied and your change reverted; the variant has both. Otherwise your change
  would be credited with the parent's saving. Say so in package.scenario.
- Capture the baseline (the change reverted) and the variant on the same workload: a scripted mock model server gives
  both builds identical replies and records every request with its headers. Write the bodies in order as
  {work}/bug-1.json, bug-2.json, ... and {work}/fixed-1.json, ..., with the same count; each request's headers as
  bug-N.headers.json and fixed-N.headers.json; {work}/labels.json as {{"bug": [...], "fixed": [...]}} naming each
  request's kind (main, fork, compaction, extractor, ...); and {work}/betas.json as
  {{"betas": [...], "source": "<file:line>"}}. Without a variant, write only the bug-N files.
- Leave {work}/run.sh such that `sh {work}/run.sh <label> <outdir>`, run in the container from /work, builds the
  current working tree, starts the scripted mock and runs your scenario, writing <outdir>/<label>-1.json,
  <label>-2.json, ... and their .headers.json files in order. The label only names the files: the tree alone decides
  what is sent. The host reruns it in a fresh clone given only the package's work/ folder as {work}/, on the baseline
  and with patch.diff applied (labels swapped, to check the label changes nothing), and rejects the package if those
  captures do not match yours. So run.sh (and regression.sh, when you write one) must work from that alone: top-level
  {work}/*.json files are treated as captures and metadata and exported to requests/, so keep every kit, config or
  fixture file a script needs in a subfolder such as {work}/kit/ and read it from where the script itself put it.
- Never write a request body by hand: the harness must produce every byte.
- At least {min_requests} requests per arm, a workload long enough for the mechanism to matter.
- Keep the scenario's project outside any git repository: a harness may embed git status in its prompt.
- A reference driver for Qwen Code (scripted mock, ACP driver, build and run scripts) is in {kit}. Adapt it; do not
  assume it fits this harness.
- Keep drivers and notes under {work}/; they are saved as evidence that later assignments can rerun.
- In package, give the scenario, the entry point it drives, and what you could not check.
- Classify any failure:
  - counterexample: the variant fails on a workload or breaks a behavior. Sibling variants must then answer it.
  - unreached-trigger: the scenario could not reach the condition.
  - infrastructure: the build, a tool or the environment broke.
  failure.about is the record id the failure concerns; leave it empty for the variant you made.
- You have no API endpoint or key, and must not try to call the model provider (directly, through a proxy, or by
  looking for credentials). The host runs the paid cache validation itself on the package you leave: it reruns
  run.sh and replays your captures.
- """ + NO_HOST_TRACES + "\n- " + PINNED_ONLY


def rules(container):
    return RULES.format(container=container, work=repro.WORK, min_requests=MIN_REQUESTS, kit="/kit")


def permissions(container, isolated=False):
    """The Executor's tool rules. isolated: file tools may read only the Executor's own checkout and the reference kit,
    so a replicator cannot find the original workload anywhere else on disk."""
    run = f"Edit(./**),Write(./**),Bash(docker exec {container} *)"
    if not isolated:
        return f"Read,Grep,Glob,{run}"
    reads = ",".join(f"{tool}({path}/**)" for tool in ("Read", "Grep", "Glob") for path in (".", KIT))
    return f"{reads},{run}"


def run(repo, harness, language, folder, task, binaries=None, model=None, add_dirs=(), stage=None, tag=None,
        item=None, isolated=False):
    """Run one Executor session in the sandbox and save its package (patch.diff, requests/, work/) in folder.
    task(container) returns the prompt without the rules; stage(work_dir) copies inputs (session.diff, parent.diff)
    into the sandbox. A saved result is returned without touching the sandbox."""
    folder = Path(folder)
    cli, options = agent_options(model)
    check_resume(folder, cli, **options)
    if (folder / "result.json").exists():
        return json.loads((folder / "result.json").read_text())
    tag = tag or harness
    mounts = [(KIT, "/kit:ro")]
    if not isolated:
        mounts += [(Path(path).resolve(), f"{Path(path).resolve()}:ro") for path in add_dirs if Path(path).is_dir()]
    container = containers.start(tag, repo, language, mounts=mounts)
    try:
        repro.archive_partial_snapshot(repo, folder)
        repro.prepare(repo)
        if stage:
            stage(Path(repo) / repro.WORK)
        events.emit("progress", stage="execute", item=item or folder.name)
        if cli == "codex":
            options.update(sandbox="workspace-write", writable_dirs=[Path.home() / ".docker/run"])
        return ask(cli, task(container) + "\n\n" + rules(container), SCHEMA, folder, repo, TIMEOUT,
                   binaries=binaries, tools="Read,Grep,Glob,Edit,Write,Bash",
                   add_dirs=[str(KIT)] if isolated else [*add_dirs, str(KIT)], **options,
                   allowed=permissions(container, isolated))
    finally:
        folder.mkdir(parents=True, exist_ok=True)
        repro.snapshot_and_revert(repo, folder)
        containers.stop(tag)
