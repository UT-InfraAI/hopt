# Find the first change in a prompt

A harness adds the session start time to the system prompt. On the next turn it reads the clock again and labels the new time as the session start. That one field changes the prefix before the provider reaches the old conversation.

From the HOpt root, run the [example harness](quickstart.py) with Python 3.12+. It uses only the standard library and this checkout. The default run uses a temporary directory.

```sh
python3 -I -B examples/quickstart.py
```

## Inspect the requests

To keep the files, choose a directory that does not already exist.

```sh
python3 -I -B examples/quickstart.py --out runs/clock
diff -u runs/clock/bug-2.json runs/clock/fixed-2.json
```

The diff should show one change, so `diff` exits with status 1. Both versions have the same messages. In the corrected version, the session start stays at 09:00. If the task also needs the current time, keep that separate from the session start and preserve its required freshness and role.

| Question | Compare | Expected result |
| --- | --- | --- |
| Does the next turn preserve history? | `bug-1.json` and `bug-2.json` | The first difference is `system[0]` |
| Does the change fix that break? | `fixed-1.json` and `fixed-2.json` | The previous request is a prefix |
| What else did the change affect? | Each `bug-N.json` against `fixed-N.json` | Only the system block in request 2 differs |

## Use the checks in your project

For a sequence of request bodies, call [check_sequence](../hopt/prefix.py). Run this snippet from the HOpt root after exporting the example.

```python
import json
from pathlib import Path
from hopt.prefix import check_sequence

folder = Path("runs/clock")
bodies = [json.loads((folder / f"bug-{i}.json").read_text()) for i in (1, 2)]
for change in check_sequence(bodies, "anthropic-messages")["breaks"]:
    print(change["pair"], change["where"])
```

For a before-and-after comparison, [hopt.pairs](../hopt/pairs.py) reads numbered captures and writes `pairs-report.json` in the same folder.

```sh
python3 -m hopt.pairs runs/clock
```

To compare your own captures, use a new folder and the same numbering. Capture the final provider request bodies for the same scripted turns. Use synthetic inputs, remove credentials and personal data, and keep the files outside version control. The report can include excerpts of changed text. Leave out `--key-file` to keep this check offline.

A preserved prefix creates an opportunity for reuse. Cache eligibility, expiration and routing can still change the actual outcome. See the [results guide](../docs/results.md) for how to interpret measurements.

## Ask your agent to review a request builder

Once you have tried the example, you can apply the same reasoning to a project you trust. Replace the path with a source file or directory you are comfortable sharing with your coding agent.

```text
Review only the request-building code in <path> for prompt cache reuse.
Stay read-only. Do not open secrets, logs or real conversations. Do not start
services, install dependencies, or call model APIs. Trace two consecutive turns
using invented messages. Identify the earliest changing field in the final
provider request, cite its source location, and explain whether it needs to change.
Suggest one small regression test. Separate observed code behavior from assumptions
about provider caching. If the code does not establish a problem, say so.
```

For a larger example, the [Qwen reference driver](../hopt/kit/qwen/README.md) captures an agent session with a mock provider in a disposable checkout.
