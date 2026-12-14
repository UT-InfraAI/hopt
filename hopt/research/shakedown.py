"""A bounded vertical wiring check from one existing Executor package, never another discovery round.

python3 -m hopt.shakedown MANIFEST --key-file PATH
"""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil

from hopt import agents, containers, deps, executor, loop, measure, meter, pairs, records, verification


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + "\n")


def run(manifest, key):
    manifest = Path(manifest).resolve()
    conf = json.loads(manifest.read_text())
    out, repo, package = manifest.parent, Path(conf["repo"]), Path(conf["package"])
    model = conf["agent"]
    state_path = out / "status.json"
    state = json.loads(state_path.read_text()) if state_path.exists() else {"completed": []}

    def stage(name, **fields):
        state.update(stage=name, at=datetime.now(timezone.utc).isoformat(), **fields)
        save(state_path, state)
        print(name, flush=True)

    def headroom():
        free = shutil.disk_usage(out).free
        if free < conf["minimum_free_bytes"]:
            raise RuntimeError(f"resource-deferred: {free} bytes free before isolated clone; no paid call started")

    stage("input-access")
    if not (out / "input-access.json").exists():
        evidence = Path(conf["diagnostic_evidence"])
        assert evidence.is_file()
        tag = conf["tag"] + "-access"
        name = containers.start(tag, repo, conf["language"], read_only=True,
                                mounts=[(executor.KIT, "/kit:ro"), (evidence.parent, f"{evidence.parent}:ro")])
        try:
            result = containers._docker(["exec", name, "python3", "-c",
                "from pathlib import Path; import sys; p=Path(sys.argv[1]); "
                "assert p.is_file() and p.read_bytes(); assert list(Path('/kit').iterdir()); print('input-access-ok')",
                str(evidence)])
            save(out / "input-access.json", {"ok": True, "evidence": str(evidence), "output": result.stdout})
        finally:
            containers.stop(tag)

    execution = json.loads((package / "result.json").read_text())
    agents.check_shape(execution, executor.SCHEMA)
    finding = conf["finding"]
    with meter.Meter(key, conf["api_total_usd"], out / "api-ledger.jsonl", hard_cap=True) as proxy:
        post = proxy.measured_post()
        stage("host-rerun-isolation-measure-review")
        saved = out / "verification/01/report.json"
        if not saved.exists() or json.loads(saved.read_text())["status"] == "prepared":
            headroom()
        report = verification.check_package(1, finding, execution, package, repo, conf["harness"],
            out / "verification", proxy.token, post, model=model,
            rerun=verification.rerun_spec(out, repo, conf["language"], conf["tag"]))
        if report.get("error") or report.get("budget_deferred"):
            raise RuntimeError("shakedown blocked: " + str(report.get("error") or report.get("budget_deferred")))

        # A candidate's legitimate rejection must not prevent checking the empirical meter and Reviewer wiring.
        measured = report.get("measurement")
        if measured is None:
            control = out / "self-control"
            control.mkdir(exist_ok=True)
            if not (control / "pairs-report.json").exists():
                for index, source in enumerate(measure.captures(package / "requests", "bug"), 1):
                    for arm in ("bug", "fixed"):
                        shutil.copy(source, control / f"{arm}-{index}.json")
                        headers = source.with_name(source.stem + ".headers.json")
                        if headers.exists():
                            shutil.copy(headers, control / f"{arm}-{index}.headers.json")
                for name in ("betas.json", "labels.json"):
                    if (package / "requests" / name).exists():
                        shutil.copy(package / "requests" / name, control / name)
                # Same real baseline captures on both sides: an A/A plumbing control, never a patch saving.
                pairs.check(control, proxy.token, post, report["wire_format"])
            measured = json.loads((control / "pairs-report.json").read_text())["measurement"]
            state["measurement_kind"] = "baseline A/A control after legitimate candidate rejection; not a discovery"

        review = report.get("review")
        if review is None:
            cli, options = agents.agent_options(model)
            review = agents.ask(cli, "You are the separate Reviewer in an unscored stage-wiring check. Read "
                f"{saved} and the package at {package}. The host measurement is {json.dumps(measured)}. "
                "If the candidate was rejected or this was an A/A control, preserve that rejection; do not infer "
                "a saving for the patch. Judge evidence fairly and name one follow-up if needed. No new "
                "investigation, execution or paid API calls.", verification.REVIEW_SCHEMA, out / "review", repo,
                verification.REVIEW_TIMEOUT, add_dirs=[str(out), str(package)], **options)
        save(out / "review-result.json", review)

        if report["status"] == "verified":
            stage("independent-replication")
            replication = None
            for attempt in (1, 2):
                destination = out / f"replication-a{attempt}"
                checkpoint = destination / "01/report.json"
                if checkpoint.exists() and json.loads(checkpoint.read_text())["status"] not in ("prepared", "measured"):
                    replication = json.loads(checkpoint.read_text())
                else:
                    headroom()
                    workspace = deps.clone(repo, out.parent / f"{out.name}-replication-a{attempt}" / repo.name,
                                           fresh=not checkpoint.exists())
                    replication = verification.replicate(1, finding, review.get("conditions", ""),
                        package / "patch.diff", workspace, repo, conf["harness"], conf["language"], destination,
                        proxy.token, post, model=model, tag=conf["tag"] + f"-xr{attempt}",
                        rerun=verification.rerun_spec(destination, repo, conf["language"], conf["tag"] + "-rr"))
                if loop.replication_outcome(replication) not in ("inconclusive", "not run"):
                    break
            save(out / "replication-result.json", replication)
            if replication.get("error") or replication.get("budget_deferred"):
                raise RuntimeError("shakedown replication infrastructure/budget blocker; evidence preserved")
        else:
            save(out / "replication-result.json", {"not_applicable": True, "because": "candidate not verified"})

    stage("synthesis")
    record_path = out / "records.jsonl"
    existing = records.load(record_path)
    observation = existing[0] if existing else records.append(record_path, "observation", {
        "summary": f"One-package vertical check: {report['status']}; review {review['verdict']}",
        "report": str(saved), "measurement": measured, "review": review}, assignment="host-vertical")
    cli, options = agents.agent_options(model)
    synthesis = agents.ask(cli, "You are Synthesis for a bounded unscored wiring check. Read "
        f"{saved} and {out}/review-result.json. Evidence record {observation['id']}: {json.dumps(observation['body'])}. "
        "Connect that evidence to exactly one unresolved prediction and one follow-up action. Cite this record "
        "in consumed. Do not investigate other candidates, run tools beyond reading these files, or call any API. "
        "The next Selector will rank this one follow-up; nobody will execute it in the shakedown.",
        loop.SYNTHESIZE_SCHEMA, out / "synthesis", out, loop.READ_TIMEOUT, **options)
    if len(synthesis["actions"]) != 1 or observation["id"] not in synthesis["consumed"]:
        raise ValueError("Synthesis must consume the host observation and return exactly one follow-up")
    question = next((r for r in records.load(record_path) if r["type"] == "question"), None)
    if question is None:
        action = synthesis["actions"][0]
        question = records.append(record_path, "question", {"summary": action["goal"], "action": action["kind"],
            "rationale": action["rationale"]}, assignment="synthesis", links={"consumed": [observation["id"]]})
    stage("selector-consumes-followup")
    try:
        selection = agents.ask(cli, "You are Selector for a bounded wiring check, not another discovery round. "
        f"Rank only follow-up {question['id']}: {json.dumps(question['body'])}. It follows evidence "
        f"{observation['id']} above: {json.dumps(observation['body'])}. Cite the question in consumed and ranking. "
        "Choose it as the next test or state why it should stop. No execution, upstream search or API call.",
            loop.SELECT_SCHEMA, out / "selector", out, loop.READ_TIMEOUT, **options)
    except ValueError:
        if not (out / "selector/result.json").exists():
            raise
        selection = json.loads((out / "selector/result.json").read_text())
    if question["id"] not in selection["consumed"]:
        original = selection
        selection = agents.ask(cli, "Format repair only, with no investigation or changed judgment. Preserve every "
            "field below byte-for-byte as JSON values except consumed. Replace its narrative strings with the "
            f"bare record ids {question['id']} and {observation['id']}. Do not execute or propose anything new.\n"
            + json.dumps(original), loop.SELECT_SCHEMA, out / "selector-format-repair", out, loop.READ_TIMEOUT, **options)
        if {k: v for k, v in selection.items() if k != "consumed"} != {k: v for k, v in original.items() if k != "consumed"}:
            raise ValueError("Format repair changed the Selector judgment")
    if question["id"] not in selection["consumed"] or question["id"] not in {r["id"] for r in selection["ranking"]}:
        raise ValueError("Selector did not consume the Synthesis follow-up")
    stage("passed", passed=True, api_spent_usd=meter.spent(out / "api-ledger.jsonl"),
          continuation_cli_token_proxy_usd=agents.tree_cost(out),
          candidate_status=report["status"], candidate_winning_claim=False,
          note="Stage wiring passed; selected follow-up deliberately not executed. Oversized run remains truncated.")
    return state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--key-file", type=Path, required=True)
    args = parser.parse_args()
    try:
        run(args.manifest, args.key_file.read_text().strip())
    except Exception as error:
        save(args.manifest.parent / "blocked.json", {"error": f"{type(error).__name__}: {error}",
             "at": datetime.now(timezone.utc).isoformat(), "passed": False})
        raise


if __name__ == "__main__":
    main()
