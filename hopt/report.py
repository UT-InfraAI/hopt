"""Aggregate a sweep folder into sweep-report.json and a self-contained report.html."""

import json
from pathlib import Path

TEMPLATE = Path(__file__).resolve().parent / "report_template.html"
MODE_ORDER = ("single", "single-repeat", "debate")


def _usage(mode_dir):
    cost, tokens, sessions = 0.0, 0, 0
    for path in sorted(mode_dir.glob("**/usage.json")):
        usage = json.loads(path.read_text())
        sessions += 1
        cost += usage.get("total_cost_usd") or 0.0
        if "total_cost_usd" not in usage:
            counts = usage.get("usage") or {}
            tokens += counts.get("input_tokens", 0) + counts.get("output_tokens", 0)
    return cost, tokens, sessions


def _ordered(names):
    order = [m for base in MODE_ORDER for m in (base, f"{base}+deep")]
    return [m for m in order if m in names] + sorted(set(names) - set(order))


def _mode_names(folder):
    return _ordered({p.parent.name for p in folder.glob("*/candidates.json")} if folder.exists() else set())


STAGES = ("triage", "verify", "repro", "measure")


def _stages(folder):
    """candidate id -> {stage: row} from triage/verify/repro/measure.json."""
    found = {}
    for stage in STAGES:
        path = folder / f"{stage}.json"
        for row in json.loads(path.read_text()) if path.exists() else []:
            found.setdefault(row["candidate"], {})[stage] = row
    return found


def collect_sweep(sweep_dir):
    sweep_dir = Path(sweep_dir)
    harnesses = []
    for entry in json.loads((sweep_dir / "harnesses.json").read_text()):
        folder = sweep_dir / entry["name"]
        status_path = folder / "status.json"
        status = json.loads(status_path.read_text()) if status_path.exists() else {"modes": {}, "errors": {}}
        modes = {}
        for mode in _mode_names(folder):
            candidates_path = folder / mode / "candidates.json"
            cost, tokens, sessions = _usage(folder / mode)
            modes[mode] = {"candidates": json.loads(candidates_path.read_text()), "cost_usd": cost,
                           "codex_tokens": tokens, "sessions": sessions}
        harnesses.append({"name": entry["name"], "repo": entry.get("repo"), "stars": entry.get("stars"),
                          "language": entry.get("language"), "case_source": entry.get("case_source", False),
                          "status": status, "modes": modes, "stages": _stages(folder)})
    modes = _ordered({m for h in harnesses for m in h["modes"]})
    return {"sweep": json.loads((sweep_dir / "sweep.json").read_text()), "modes": modes, "harnesses": harnesses}


def build_report(sweep_dir):
    sweep_dir = Path(sweep_dir)
    data = collect_sweep(sweep_dir)
    (sweep_dir / "sweep-report.json").write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    payload = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")
    html = TEMPLATE.read_text().replace("__DATA__", payload).replace("__TITLE__", sweep_dir.name)
    out = sweep_dir / "report.html"
    out.write_text(html)
    return out
