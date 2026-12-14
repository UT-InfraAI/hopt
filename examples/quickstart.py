"""Find a changing system prompt with HOpt. All four requests are synthetic."""

import argparse
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

# Import this checkout even when Python runs in isolated mode (-I).
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hopt import pairs, prefix

WIRE = "anthropic-messages"
START = "09:00"
HISTORY = [
    {"role": "user", "content": "Where is the test configuration?"},
    {"role": "assistant", "content": "In pyproject.toml."},
    {"role": "user", "content": "Which section?"},
]


def requests(fixed):
    """The second turn adds messages. The session start should stay the same."""
    for turn, now in enumerate([START, "09:01"]):
        session_start = START if fixed else now
        yield {
            "model": "example",
            "max_tokens": 64,
            "system": f"You are a coding assistant. Session started at {session_start} UTC.",
            "messages": HISTORY[:2 * turn + 1],
        }


def run(folder):
    for arm in ("bug", "fixed"):
        bodies = list(requests(fixed=arm == "fixed"))
        for i, body in enumerate(bodies, 1):
            (folder / f"{arm}-{i}.json").write_text(json.dumps(body, indent=2) + "\n")

        # Compare consecutive turns within this version of the harness.
        changes = prefix.check_sequence(bodies, WIRE)["breaks"]
        if changes:
            first = changes[0]
            print(f"{arm}: request {first['pair'][1]} diverges at {first['where']}")
            print(f"  - {first['before']}\n  + {first['after']}")
        else:
            print(f"{arm}: the previous request is still a prefix")

    # Compare the same turn across versions. No key means no provider replay.
    print("\nAcross versions")
    print(pairs.summary(pairs.check(folder, wire=WIRE)))
    print("\nOffline check only. Cache hits and cost savings were not measured.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, help="Keep captures and pairs-report.json in a new directory")
    args = parser.parse_args()
    if args.out:
        try:
            args.out.mkdir(parents=True)
        except OSError as error:
            parser.error(f"Choose a new output directory ({error})")
        run(args.out)
    else:
        with TemporaryDirectory() as tmp:
            run(Path(tmp))
