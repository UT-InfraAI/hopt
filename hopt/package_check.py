"""The independent assessment's free checks, as a command producing agents run on their own packages before
submitting. Same code as the assessment (hopt.three_arm.assess_package without a key), plus the format rules the
assessment relies on, so an agent learns a format problem while it can still fix it.

Nothing here spends API money or changes the package.

  python3 -m hopt.package_check PACKAGE --base PINNED_CHECKOUT --language LANGUAGE [--out DIR]

Prints a JSON report and exits 1 when it lists any problem."""

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile

from hopt import evidence_package, measure, meter, repro, three_arm, verification

MIN_REQUESTS = 12
# Under a folder Docker can mount. An isolated study session (hopt.sandbox) gets its arm's own area here.
WORK_ROOT = Path(os.environ.get("HOPT_PACKAGE_CHECK_ROOT") or Path.home() / "hopt-ga-work" / "package-check")


def _format_problems(package):
    """Every format problem at once. A package tree with a symlink, hard link or special file is refused before
    anything inside it is read, as the assessment refuses it."""
    package = Path(package)
    found = evidence_package.check_package(package)
    if found["tree_errors"]:
        return ["package tree refused (symlinks, hard links and special files are not allowed): " + e
                for e in found["tree_errors"]]
    problems = list(found["errors"])
    requests = package / "requests"
    arms = {arm: measure.captures(requests, arm) for arm in ("bug", "fixed")}
    if len(arms["bug"]) != len(arms["fixed"]):
        problems.append(f"{len(arms['bug'])} bug and {len(arms['fixed'])} fixed requests; the arms must pair up")
    elif len(arms["bug"]) < MIN_REQUESTS:
        problems.append(f"{len(arms['bug'])} paired requests; at least {MIN_REQUESTS} are required")
    for path in arms["bug"] + arms["fixed"]:
        try:
            body = json.loads(path.read_text())
        except json.JSONDecodeError:
            problems.append(f"{path.name} is not JSON")
            continue
        if not isinstance(body, dict) or not isinstance(body.get("messages"), list) or "model" not in body:
            problems.append(f"{path.name} is not a raw Messages request body (no top-level model and messages); "
                            "write exactly what the harness sent, headers in the .headers.json file beside it")
        elif meter._remote_media(body["messages"]):  # the meter's own rule, so this never disagrees with it
            problems.append(f"{path.name} has URL media: the metering proxy refuses it, so it can never be measured; "
                            "embed images and documents as base64")
    if (package / "patch.diff").is_file():
        problems += [f"patch.diff adds {path}: keep drivers and tests under work/, never in the patch"
                     for path in verification._added_files((package / "patch.diff").read_bytes().decode(errors="replace"))
                     if path.startswith(repro.WORK + "/")]
    return problems


def check(package, base, language, out=None):
    """The report: ok, every problem found, and the assessment's own check results."""
    package = Path(package).absolute()
    if out is None:
        WORK_ROOT.mkdir(parents=True, exist_ok=True)
        out = tempfile.mkdtemp(prefix="check-", dir=WORK_ROOT)
    problems = _format_problems(package)
    try:
        checks = three_arm.assess_package(package, base, Path(out), None, None, language)
    finally:
        three_arm.prune_clones(out, base)  # two full target clones per run; the report and logs stay in out
    if not checks.get("patch", {}).get("ok"):
        problems.append(f"patch.diff does not apply alone to the pinned commit: {checks['patch'].get('detail', '')}")
    rerun = checks.get("rerun")
    if rerun is not None and not rerun.get("ok"):
        stacked = (checks.get("lineage") or {}).get("note", "")
        problems.append("the host rerun of run.sh (baseline and patched, labels swapped) does not reproduce the "
                        f"submitted captures: {rerun.get('detail', '')}" + (f" ({stacked})" if stacked else ""))
    tests = checks.get("tests")
    if tests is not None and tests.get("returncode") != 0:
        problems.append(f"sh .hopt-repro/regression.sh failed with the patch applied: "
                        f"{(tests.get('stdout', '') + tests.get('stderr', ''))[-400:]}")
    if checks.get("replay_blocked"):
        problems.append(f"the replay input could not be built from the host rerun: {checks['replay_blocked']}")
    if rerun is None and not problems:
        problems.append("the rerun and regression checks did not run; fix the problems above first")
    return {"ok": not problems, "problems": problems, "checks": checks, "out": str(out)}


def instructions(base, language):
    """The contract text that hands this command to a producing agent."""
    root = Path(__file__).resolve().parent.parent
    return (f"Before you report, check every package with the assessment's own free checks and fix each problem it "
            f"lists (it spends no API money and never edits the package):\n"
            f"  cd {root} && python3 -m hopt.package_check PACKAGE_DIR --base {base} --language {language}\n"
            f"PACKAGE_DIR is the package folder, e.g. /work/.hopt-repro/submissions/ID seen from the host. A package "
            f"it rejects will fail the assessment the same way.\n")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python3 -m hopt.package_check")
    parser.add_argument("package", type=Path)
    parser.add_argument("--base", type=Path, required=True)
    parser.add_argument("--language", required=True)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    report = check(args.package, args.base, args.language, args.out)
    print(json.dumps({k: report[k] for k in ("ok", "problems", "out")}, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
