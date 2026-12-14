"""Attention registry: parallel Researchers record where they are looking, so the others can look elsewhere.

It holds only attention (component, files, entry point or route), never conclusions, defects or evidence: a wrong
entry can move where someone looks, but cannot spread a false finding. One JSON line per claim, appended under a
file lock.

  python3 -m hopt.attention claim REGISTRY --who s1 --area "..." [--files "..."] [--route "..."]
  python3 -m hopt.attention show REGISTRY"""

import argparse
import fcntl
import json
from pathlib import Path
import time


def claim(path, who, area, files="", route=""):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    row = json.dumps({"time": time.time(), "who": who, "area": area, "files": files, "route": route})
    with path.open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        stream.write(row + "\n")


def show(path):
    path = Path(path)
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.exists() else []
    if not rows:
        return "Nobody has recorded an area yet."
    lines = []
    for row in rows:
        detail = "; ".join(f"{k}: {row[k]}" for k in ("files", "route") if row.get(k))
        lines.append(f"{row['who']}: {row['area']}" + (f" ({detail})" if detail else ""))
    return "\n".join(lines)


def instructions(path, who):
    """The Researcher prompt text for one session (who is its name in the registry)."""
    root = Path(__file__).resolve().parent.parent
    return (f"Other Researchers are investigating this harness at the same time. To spread your attention, use the "
            f"shared attention registry:\n"
            f"  show: cd {root} && python3 -m hopt.attention show {path}\n"
            f"  record: cd {root} && python3 -m hopt.attention claim {path} --who {who} --area \"<component>\" "
            f"--files \"<main files>\" --route \"<entry point or route>\"\n"
            f"Check it before you start and whenever you change direction. Prefer areas nobody has recorded; when "
            f"your lead enters an area someone else recorded, follow it only through a different route or file, "
            f"otherwise move on. Record where you are about to look before you dig in. Record only where you are "
            f"looking, never conclusions, defects or evidence.")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python3 -m hopt.attention")
    sub = parser.add_subparsers(dest="command", required=True)
    c = sub.add_parser("claim")
    c.add_argument("registry", type=Path)
    c.add_argument("--who", required=True)
    c.add_argument("--area", required=True)
    c.add_argument("--files", default="")
    c.add_argument("--route", default="")
    s = sub.add_parser("show")
    s.add_argument("registry", type=Path)
    args = parser.parse_args(argv)
    if args.command == "claim":
        claim(args.registry, args.who, args.area, args.files, args.route)
    print(show(args.registry))


if __name__ == "__main__":
    main()
