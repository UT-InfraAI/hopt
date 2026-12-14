"""Reproduce kept candidates inside a sandbox container; snapshot the diff, then revert the checkout."""

import json
import hashlib
import re
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import zlib

from hopt import containers, events, fsdiag
from hopt.agents import ask
from hopt.measure import captures
from hopt.prefix import blocks, check_sequence, differences, subtract
from hopt.prompts import REPRO_SCHEMA, repro_prompt
from hopt.triage import final_candidates
from hopt.verify import goes_to_repro

TIMEOUT = 2700
WORK = ".hopt-repro"
# A request capture or its headers. Every other top-level json in WORK (a kit config, a scenario, labels) is also
# exported to work/, so run.sh finds it in a fresh clone; requests/ keeps every top-level json for its readers.
CAPTURE_FILE = re.compile(r"(bug|fixed)-\d+(\.headers)?\.json")


def canonical_package(folder, execution):
    """Copy an explicitly submitted nested package without changing its bytes or the raw snapshot."""
    folder = Path(folder)
    if captures(folder / "requests", "bug") or captures(folder / "requests", "fixed"):
        return folder
    refs = (execution or {}).get("captures") or {}
    paths = []
    for arm in ("bug", "fixed"):
        names = refs.get(f"{arm}_requests") or []
        if not names:
            return folder
        for i, name in enumerate(names, 1):
            path = Path(name)
            if ".." in path.parts or path.name != f"{arm}-{i}.json":
                return folder
            try:
                relative = path.relative_to("/work/" + WORK if path.is_absolute() else WORK)
            except ValueError:
                return folder
            paths.append(folder / "work" / relative)
    parents = {p.parent for p in paths}
    if len(parents) != 1 or len(refs["bug_requests"]) != len(refs["fixed_requests"]):
        return folder
    request_dir = paths[0].parent
    nested = request_dir.parent
    # Refuse symlinks, including parent directories, before reading submitted files.
    if any(p.is_symlink() for p in [nested, *nested.parents, *nested.rglob("*")]):
        return folder
    if not nested.resolve().is_relative_to((folder / "work").resolve()):
        return folder
    if request_dir.name != "requests" or not (nested / "work" / "run.sh").is_file():
        return folder
    if not (nested / "patch.diff").is_file() or not (folder / "patch.diff").is_file():
        return folder
    if (nested / "patch.diff").read_bytes() != (folder / "patch.diff").read_bytes():
        return folder
    for arm in ("bug", "fixed"):
        if list(map(Path, captures(request_dir, arm))) != [p for p in paths if p.name.startswith(arm + "-")]:
            return folder
    if any(not p.is_file() or not p.with_suffix(".headers.json").is_file() for p in paths):
        return folder
    sources = {str(p.relative_to(nested)): p for p in nested.rglob("*") if p.is_file()}
    for name in ("labels.json", "betas.json", "conditions.json", "claim.json"):
        outer, inner = nested / name, request_dir / name
        if outer.is_file():
            if inner.is_file() and outer.read_bytes() != inner.read_bytes():
                return folder
            sources[f"requests/{name}"] = outer
    for name in ("result.json", "answer.json", "schema-adaptation.json"):
        if (folder / name).is_file():
            sources[name] = folder / name
    digest = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
    manifest = {name: {"source": str(p.relative_to(folder)), "sha256": digest(p)}
                for name, p in sources.items()}
    target = folder / "canonical-package"
    if target.exists():
        if any(not (target / name).is_file() or digest(target / name) != entry["sha256"]
               for name, entry in manifest.items()):
            raise ValueError(f"Canonical package changed: {target}")
        return target
    with tempfile.TemporaryDirectory(dir=folder, prefix=".canonical-") as tmp:
        staged = Path(tmp) / "package"
        staged.mkdir()
        for name, source in sources.items():
            dest = staged / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, dest)
        (staged / "capture-layout.json").write_text(json.dumps(manifest, indent=2) + "\n")
        staged.rename(target)
    return target


BLOCK_KEYS = {"tools", "system", "messages", "input", "instructions"}


def pair_diff(folder, wire="anthropic-messages"):
    """Request-by-request comparison of a capture pair. A bug arm and a fixed arm run on the same workload should differ
    only where the patch changes the request; anything else (a git snapshot, a random file name) is contamination.
    Each differing request lists the top-level parameters and the content blocks, by path, that differ."""
    bug, fixed = captures(folder, "bug"), captures(folder, "fixed")
    report = {"comparable": bool(bug) and len(bug) == len(fixed), "counts": {"bug": len(bug), "fixed": len(fixed)},
              "differing": [], "identical": 0}
    for i, (b, f) in enumerate(zip(bug, fixed), 1):
        x, y = json.loads(Path(b).read_text()), json.loads(Path(f).read_text())
        params = sorted(k for k in (set(x) | set(y)) - BLOCK_KEYS if x.get(k) != y.get(k))
        bx, by = blocks(x, wire), blocks(y, wire)
        moved = [bx[j]["where"] for j in range(min(len(bx), len(by))) if bx[j]["marker"] != by[j]["marker"]]
        row = {"request": i, "params": params, "blocks": differences(bx, by),
               "block_counts": {"bug": len(bx), "fixed": len(by)}, "marker_moves": moved[:8]}
        if params or row["blocks"] or moved or len(bx) != len(by):
            report["differing"].append(row)
        else:
            report["identical"] += 1
    return report


def fixture_png(size=1000):
    """A valid grayscale gradient PNG: compresses small but costs ~size*size/750 image tokens."""
    raw = b"".join(b"\x00" + bytes(((x * 7 + y * 13) // 5) % 256 for x in range(size)) for y in range(size))
    chunk = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def _git(repo, *args):
    try:
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout
    except subprocess.CalledProcessError as error:
        raise fsdiag.annotate_git(error, repo)


def staged_diff(repo):
    """The staged change as the exact bytes git printed. Decoding it as text would turn every CRLF into LF (the
    saved patch then no longer applies to a CRLF file) and fail on a source file that is not UTF-8."""
    return subprocess.run(["git", "-C", str(repo), "diff", "--cached"], capture_output=True, check=True).stdout


def prepare(repo):
    raw = _git(repo, "rev-parse", "--git-path", "info/exclude").strip()
    exclude = Path(raw) if Path(raw).is_absolute() else Path(repo) / raw
    exclude.parent.mkdir(parents=True, exist_ok=True)
    text = exclude.read_text() if exclude.exists() else ""
    if WORK not in text:
        exclude.write_text(text + f"\n{WORK}/\n")
    (Path(repo) / WORK).mkdir(exist_ok=True)
    (Path(repo) / WORK / "fixture.png").write_bytes(fixture_png())


def archive_partial_snapshot(repo, folder):
    """Preserve a prior attempt's snapshot when retrying an incomplete session (no result.json).
    Prevents a resumed retry from failing on the old snapshot manifest or pairing new result.json with old evidence."""
    repo, folder = Path(repo), Path(folder)
    marker = folder / "snapshot-manifest.json"
    if not marker.exists() or (folder / "result.json").exists():
        return None
    saved = json.loads(marker.read_text())
    binding = {"repo": str(repo.resolve()), "commit": _git(repo, "rev-parse", "HEAD").strip()}
    if saved.get("source") == binding:
        # Finish any crash-interrupted cleanup if repo still holds the snapshotted state.
        snapshot_and_revert(repo, folder)
    archive_root = folder / "partial-snapshots"
    archive_root.mkdir(parents=True, exist_ok=True)
    existing = [int(p.name) for p in archive_root.iterdir() if p.is_dir() and p.name.isdigit()]
    dest = archive_root / f"{max(existing, default=0) + 1:03d}"
    dest.mkdir()
    for name in ("snapshot-manifest.json", "patch.diff", "requests", "work"):
        src = folder / name
        if src.exists():
            shutil.move(str(src), str(dest / name))
    return dest


def snapshot_and_revert(repo, folder):
    """Publish a bound snapshot before destructive reset; resuming never overwrites it with the clean tree."""
    from hopt import three_arm
    repo, folder = Path(repo), Path(folder)
    marker = folder / 'snapshot-manifest.json'
    binding = {'repo': str(repo.resolve()), 'commit': _git(repo, 'rev-parse', 'HEAD').strip()}
    def artifacts():
        return {name: value for name, value in three_arm.hashes(folder).items()
                if Path(name).parts[0] in ('patch.diff', 'requests', 'work')}
    _git(repo, "add", "-A", "--", ".")
    current = staged_diff(repo)
    _git(repo, "reset", "-q")
    work = repo / WORK
    if marker.exists():
        saved = json.loads(marker.read_text())
        if saved['source'] != binding or saved['artifacts'] != artifacts():
            raise ValueError('saved workspace snapshot changed; preserve and reconcile')
        if current and current != (folder / 'patch.diff').read_bytes():
            raise ValueError('workspace changed after snapshot; preserve the new attempt separately')
        for path in sorted(p for p in work.rglob('*') if p.is_file()):
            relative = path.relative_to(work)
            if relative == Path('fixture.png'):
                continue
            top = len(relative.parts) == 1 and path.suffix == '.json'
            targets = [folder / ('requests' if top else 'work') / relative]
            if top and not CAPTURE_FILE.fullmatch(path.name) and (folder / 'work' / relative).exists():
                targets.append(folder / 'work' / relative)  # absent in a snapshot taken before kit json was kept
            if any(not t.is_file() or path.read_bytes() != t.read_bytes() for t in targets):
                raise ValueError('workspace evidence changed after snapshot; preserve and reconcile')
    else:
        (folder / 'patch.diff').write_bytes(current)
        requests = folder / 'requests'
        requests.mkdir(exist_ok=True)
        for body in sorted(work.glob('*.json')):
            shutil.copy(body, requests / body.name)
        for path in sorted(p for p in work.rglob('*') if p.is_file()):
            relative = path.relative_to(work)
            if relative == Path('fixture.png') or (len(relative.parts) == 1 and CAPTURE_FILE.fullmatch(path.name)):
                continue
            (folder / 'work' / relative).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(path, folder / 'work' / relative)
        three_arm.save(marker, {'source': binding, 'artifacts': artifacts()})
    _git(repo, "reset", "-q", "--hard", "HEAD")
    _git(repo, "clean", "-q", "-fd")
    shutil.rmtree(work, ignore_errors=True)


WIRES = ("anthropic-messages", "openai-chat", "openai-responses")


def _arm(requests, name):
    return [json.loads(p.read_text()) for p in captures(requests, name)]


def _signals(report):
    return len(report["breaks"]) + len(report["lookback_misses"]) + len(report["unread_writes"])


def _region(where):
    """tools, system or messages, whatever the wire format: an OpenAI-format capture carries the system prompt as a
    system or developer message, so the same defect must map to the same region."""
    if where.startswith("tools"):
        return "tools"
    if where.startswith("system") or re.search(r"\((system|developer)\)", where):
        return "system"
    return "messages"


def _signal_counts(report):
    """How often each signal type occurs in each request region."""
    counts = {}
    for key in ([("break", _region((brk.get("differences") or [brk])[0]["where"])) for brk in report["breaks"]]
                + [("lookback", _region(m["written_at"])) for m in report["lookback_misses"]]
                + [("unread", _region(u["marker_at"])) for u in report["unread_writes"]]):
        counts[key] = counts.get(key, 0) + 1
    return counts


def default_check(requests, wire):
    """Whether the defect itself, not just any prefix signal, also appears when the scenario runs on the harness
    defaults. The defect's signals are those the fix makes rarer (a fix may remove five of seven breaks); the default
    arm must show one of the same type in the same request region."""
    try:
        bug, fixed, default = _arm(requests, "bug"), _arm(requests, "fixed"), _arm(requests, "default")
    except ValueError:
        return None
    if wire not in WIRES or not bug or not fixed or not default:
        return None
    on_bug, on_fixed = _signal_counts(check_sequence(bug, wire)), _signal_counts(check_sequence(fixed, wire))
    defect = sorted(k for k, n in on_bug.items() if n > on_fixed.get(k, 0))
    # A break also leaves the previous write unread; that unread write is a consequence, not a second defect, and
    # matching on it would let any other break pass as the same defect. Use it only when nothing more direct changed.
    direct = [k for k in defect if k[0] != "unread"]
    defect = direct or defect
    if not defect:
        return {"verdict": "no defect signal", "defect_signals": [], "matched": []}
    on_default = _signal_counts(check_sequence(default, wire))
    matched = [k for k in defect if on_default.get(k)]
    return {"verdict": "present under defaults" if matched else "absent under defaults",
            "defect_signals": defect, "matched": matched}


def prefix_check(requests, wire):
    """Model-free evidence from the captured arms: the prefix signals the fix removes and the ones it adds.
    A missing cache marker shows no signal, so "no difference" is not a refutation."""
    try:
        bug, fixed = _arm(requests, "bug"), _arm(requests, "fixed")
    except ValueError:  # an agent-written capture that is not JSON
        return None
    if wire not in WIRES or not bug or not fixed:
        return None
    bug_report, fixed_report = check_sequence(bug, wire), check_sequence(fixed, wire)
    removed, added = subtract(bug_report, fixed_report), subtract(fixed_report, bug_report)
    count = _signals
    verdict = ("no difference" if not count(removed) and not count(added)
               else "fix removes signals" if not count(added) else "fix adds signals" if not count(removed)
               else "mixed")
    keep = lambda r: {k: r[k] for k in ("breaks", "lookback_misses", "unread_writes")}
    return {"verdict": verdict, "removed": keep(removed), "added": keep(added)}


def repro(out, repo, harness, language, binaries=None, mode="single", model=None):
    out = Path(out)
    verdicts = {v["candidate"]: v for v in json.loads((out / "verify.json").read_text())}
    kept = [c for c in final_candidates(out, mode) if goes_to_repro(verdicts.get(c["id"], {}))]
    results = []
    container = None
    try:
        for index, candidate in enumerate(kept, 1):
            folder = out / "repro" / f"candidate-{index}"
            events.emit("progress", stage="repro", done=index - 1, total=len(kept), item=candidate["finding"]["title"])
            if not (folder / "result.json").exists():
                archive_partial_snapshot(repo, folder)
                container = container or containers.start(harness, repo, language)
                prepare(repo)
                try:
                    ask("claude", repro_prompt(candidate, verdicts[candidate["id"]], repo, container),
                        REPRO_SCHEMA, folder, repo, TIMEOUT, binaries=binaries,
                        tools="Read,Grep,Glob,Edit,Write,Bash",
                        allowed=f"Read,Grep,Glob,Edit(./**),Bash(docker exec {container} *)", model=model)
                finally:
                    folder.mkdir(parents=True, exist_ok=True)
                    snapshot_and_revert(repo, folder)
            result = json.loads((folder / "result.json").read_text())
            results.append({"candidate": candidate["id"], "kind": candidate["finding"].get("kind"),
                            "folder": str(folder.relative_to(out)), **result,
                            "via": "keep" if verdicts[candidate["id"]].get("verdict") == "keep" else "unconfirmed premise",
                            "prefix_check": prefix_check(folder / "requests", result.get("wire_format")),
                            "default_check": default_check(folder / "requests", result.get("wire_format"))})
    finally:
        if container:
            containers.stop(harness)
    (out / "repro.json").write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n")
    return results
