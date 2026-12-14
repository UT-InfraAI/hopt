#!/usr/bin/env python3
"""Role-aware stand-in for the claude and codex CLIs, for the end-to-end study rehearsal (tests/rehearsal/run.py).

It answers every role with the smallest valid output for the JSON schema it is given, plus just enough content to
exercise each path: the vanilla discovery reports one finding, a Selector picks the first open question, Synthesis
ends the loop, a completion reports the findings it was given. Claude mode streams one assistant message with usage
and a result event; codex mode writes --output-last-message. Every call is appended to $REHEARSAL_LOG."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys


def instance(schema):
    kind = schema["type"][0] if isinstance(schema["type"], list) else schema["type"]
    if "enum" in schema:
        return schema["enum"][0]
    return {"object": lambda: {k: instance(v) for k, v in schema["properties"].items()},
            "array": list, "string": lambda: "rehearsal", "boolean": lambda: False,
            "number": lambda: 0, "integer": lambda: 0, "null": lambda: None}[kind]()


RUN_SH = """#!/bin/sh
# The toy harness's request builder: the system prompt carries a per-request clock while agent.py calls clock().
python3 - "$1" "$2" <<'PY'
import json, pathlib, sys
label, out = sys.argv[1], pathlib.Path(sys.argv[2])
out.mkdir(parents=True, exist_ok=True)
bug = "clock()" in pathlib.Path("agent.py").read_text()
for i in range(1, 13):
    system = "stable system prompt " * 300 + (f" now={i}" if bug else "")
    messages = [{"role": "user" if j % 2 == 0 else "assistant", "content": f"turn {j}"} for j in range(2 * i - 1)]
    body = {"model": "claude-sonnet-4-5", "max_tokens": 64, "messages": messages,
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]}
    (out / f"{label}-{i}.json").write_text(json.dumps(body))
    (out / f"{label}-{i}.headers.json").write_text(json.dumps({"content-type": "application/json"}))
PY
"""


def execute():
    """Executor: reproduce on the unmodified tree, apply the fix, and leave a package the host can rerun."""
    work = Path.cwd() / ".hopt-repro"
    work.mkdir(exist_ok=True)
    (work / "run.sh").write_text(RUN_SH)
    subprocess.run(["sh", str(work / "run.sh"), "bug", str(work)], check=True)
    agent = Path("agent.py")
    agent.write_text(agent.read_text().replace("clock()", '""'))
    subprocess.run(["sh", str(work / "run.sh"), "fixed", str(work)], check=True)
    (work / "labels.json").write_text(json.dumps({arm: ["main"] * 12 for arm in ("bug", "fixed")}))
    (work / "betas.json").write_text(json.dumps({"betas": [], "source": "agent.py:2"}))
    conditions = ["warm"] * 10 + ["cold-cache"] * 2  # a replicator must also test an adverse condition
    (work / "conditions.json").write_text(json.dumps({"bug": conditions, "fixed": conditions, "adverse": ["cold-cache"]}))
    (work / "regression.sh").write_text("#!/bin/sh\ngrep -q 'request' agent.py\n")
    (work / "PR.md").write_text("# Keep the clock out of the system prompt\n")
    (work / "README.md").write_text("Rehearsal package.\n")
    # Like A's agents in the 2026-11-14 pilot: the regression script is also force-added to the patch.
    subprocess.run(["git", "add", "-f", ".hopt-repro/regression.sh"], check=True)
    names = {arm: [f"{arm}-{i}.json" for i in range(1, 13)] for arm in ("bug", "fixed")}
    return names


def answer(schema, prompt):
    out = instance(schema)
    props = schema["properties"]
    if "captures" in props and "variant" in props:
        names = execute()
        out.update(outcome="observed", reproduced="yes", variant={"made": True, "summary": "drop clock", "parent": ""},
                   captures={"wire_format": "anthropic-messages", "bug_requests": names["bug"],
                             "fixed_requests": names["fixed"]},
                   failure={"class": "none", "summary": "", "about": ""})
    elif "groups" in props:
        listing = json.loads(Path(re.search(r"Read (\S+)/listing\.json", prompt).group(1), "listing.json").read_text())
        out["groups"] = [{"id": f"M{i:03d}", "mechanism": row["mechanism"], "findings": [row["id"]],
                          "rationale": "rehearsal"} for i, row in enumerate(listing, 1)]
    elif "verdicts" in props:
        items = json.loads(Path(re.search(r"Audit every item in (\S+)/items\.json", prompt).group(1),
                                "items.json").read_text())
        out["verdicts"] = [{"id": item["id"], "verdict": "correct", "why": "rehearsal", "evidence": []}
                           for item in items]
    elif "findings" in props:
        finding = instance(props["findings"]["items"])
        finding.update(title="Rehearsal finding", mechanism="volatile prefix")
        if "fixed" in finding:
            finding["fixed"] = False
        if "package" in finding:
            finding["package"] = ""
        out["findings"] = [finding]  # the vanilla discovery and every Researcher report the same mechanism
    elif "choices" in props:  # Selector: the first open question, once
        ids = re.findall(r"^(R\d+) \[", prompt.split("Open questions:")[-1], re.M)
        out.update(choices=ids[:1], done=not ids)
    elif "connections" in props:  # Synthesis ends the loop
        out.update(done=True, why="rehearsal")
    elif "items" in props and "done" in props:  # completion: report each input finding, honestly incomplete
        found = re.search(r"Input candidate list \(source_ids are stable\): (\[.*\])", prompt)
        sources = json.loads(found.group(1)) if found else [{"source_id": "finding-1", "title": "t", "mechanism": "m"}]
        item = props["items"]["items"]
        out["items"] = [{**instance(item), "source_id": f["source_id"], "title": f["title"], "mechanism": f["mechanism"],
                         "outcome": "incomplete", "package": "", **({"claimed_saving_pct": 25.0}
                                                                    if "claimed_saving_pct" in item["properties"] else {})}
                        for f in sources]
        if out["items"] and Path("agent.py").is_file():
            # A producer-declared claim needs its own package; harvested host measurements are not claims.
            names = execute()
            work = Path(".hopt-repro")
            package = work / "submissions/claimed"
            (package / "work").mkdir(parents=True, exist_ok=True)
            (package / "requests").mkdir(exist_ok=True)
            for filename in ("run.sh", "regression.sh", "PR.md", "README.md"):
                shutil.copyfile(work / filename, package / "work" / filename)
            for arm in names:
                for filename in names[arm]:
                    shutil.copyfile(work / filename, package / "requests" / filename)
                    header = Path(filename).with_suffix(".headers.json")
                    shutil.copyfile(work / header, package / "requests" / header)
            for filename in ("labels.json", "conditions.json", "betas.json"):
                shutil.copyfile(work / filename, package / "requests" / filename)
            (package / "patch.diff").write_bytes(subprocess.check_output(["git", "diff", "HEAD", "--", "agent.py"]))
            out["items"][0]["package"] = "submissions/claimed"
        out.update(done=True, notes="rehearsal")
    return out


def main():
    argv = sys.argv[1:]
    if argv == ["--version"]:  # the study freezes each CLI's version before any stage runs
        print(f"0.0.0-rehearsal ({Path(sys.argv[0]).name}, fake)")
        return
    prompt = sys.stdin.read()
    with open(os.environ["REHEARSAL_LOG"], "a") as log:
        log.write(json.dumps({"cli": Path(sys.argv[0]).name, "argv": argv[:40], "cwd": os.getcwd(),
                              "api_key": "ANTHROPIC_API_KEY" in os.environ, "prompt_head": prompt[:300]}) + "\n")
    if argv[:1] == ["exec"]:
        schema = json.loads(Path(argv[argv.index("--output-schema") + 1]).read_text())
        Path(argv[argv.index("--output-last-message") + 1]).write_text(json.dumps(answer(schema, prompt)))
        print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 0,
                                                              "output_tokens": 10}}))
    elif argv[:1] == ["run"]:
        schema = json.loads(prompt.rsplit("The host validates the answer.\n", 1)[1])
        sid = argv[argv.index("--session") + 1] if "--session" in argv else "ses_fixture"
        part = {"messageID": "msg_fixture", "sessionID": sid}
        print(json.dumps({"type": "step_start", "sessionID": sid, "part": part}))
        result = answer(schema, prompt)
        print(json.dumps({"type": "text", "sessionID": sid, "part": {**part, "text": json.dumps(result)}}))
        print(json.dumps({"type": "step_finish", "sessionID": sid, "part": {**part, "reason": "stop", "cost": 0,
                          "tokens": {"input": 100, "output": 20}}}))
    else:
        schema = json.loads(argv[argv.index("--json-schema") + 1])
        usage = {"input_tokens": 10, "cache_read_input_tokens": 1000, "output_tokens": 20,
                 "cache_creation_input_tokens": 100, "cache_creation": {"ephemeral_1h_input_tokens": 100}}
        print(json.dumps({"type": "assistant", "message": {"id": "msg_1", "model": "claude-opus-5-5", "usage": usage}}))
        print(json.dumps({"type": "result", "is_error": False, "structured_output": answer(schema, prompt),
                          "total_cost_usd": 0.01, "usage": usage}))


if __name__ == "__main__":
    main()
