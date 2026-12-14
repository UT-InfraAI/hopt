# HOpt code map

Choose a starting point based on the question you want to answer. The offline checks work on ordinary Python dictionaries. The CLI runs the larger workflows from a source checkout.

| I want to… | Start here | Follow with |
| --- | --- | --- |
| Compare two turns | [Example harness](../examples/quickstart.py) | [Block order and first difference](../hopt/prefix.py) |
| Compare two versions | [Pair checks](../hopt/pairs.py) | [Request isolation](../hopt/repro.py) |
| Adapt a cache optimization | [Rulebook](../knowledge/rulebook.json) | [Case narratives](../knowledge/cases.md) and [source metadata](../knowledge/cases/) |
| Build a scan integration | [Go commands](../cli/cmd/hopt/main.go) | [Python process and events](../cli/internal/backend/backend.go) |
| Understand verification | [Host checks](../hopt/verification.py) | [Patch identity](../hopt/patch_identity.py) and [replay accounting](../hopt/measure.py) |
| Change the UI | [Snapshot server](../hopt/web.py) | [Session sources](../web/src/data/source.ts) and [UI guide](../web/README.md) |
| Compare investigation strategies | [Research tools](../hopt/research/README.md) | [Study protocol](experiment-hardening/preregistration.md) |

## One-pass scan

`hopt scan` starts [hopt.sweep](../hopt/sweep.py). The backend resolves the repository and commit, creates a run folder and streams progress events to the Go client. The [target resolver](../hopt/targets.py) distinguishes user-supplied repositories from named research pins.

1. [Detection](../hopt/detect.py) asks an agent for candidates. [Citation checks](../hopt/findings.py) compare quoted text to the pinned source.
2. [Triage](../hopt/triage.py) collects upstream context. [Review](../hopt/verify.py) checks reachability and the proposed mechanism.
3. [Reproduction](../hopt/repro.py) runs a test in a container, saves the patch and captures the provider requests.
4. An explicit `--measure` enables [replay](../hopt/measure.py). [Outcomes](../hopt/outcomes.py) combines the stages for the CLI. [Report generation](../hopt/report.py) reads the saved scan.

## Live loop

`hopt watch` starts [hopt.web](../hopt/web.py). The launcher pins the target, displays limits, and starts a background worker after confirmation. The worker uses [stage_c](../hopt/study.py) to run [the investigation loop](../hopt/loop.py). Closing the viewer does not terminate the worker.

Researchers look for hypotheses using the rulebook, source inspection and execution. The selector chooses which hypotheses to test. Executors package patches and paired captures. The [host verifier](../hopt/verification.py) checks a package against the pinned source, including reruns with swapped labels. An independent agent can test a different workload. The next round uses [records](../hopt/records.py) from earlier attempts.

[The meter](../hopt/meter.py) accounts for paid replay. Agent sessions have a separate usage limit. The web client reads snapshots and transcripts. The public demo uses a [fictional run](../web/src/model/dummy.ts) instead of live data.

## Use a rule

See [Writing rules](writing-rules.md) for a template. Start with [RULE-001](../knowledge/rulebook.json) and the [clock example](../examples/README.md). Trace where a changing value first reaches the final request. Check the rule's preconditions and counterexamples before moving it. If the timestamp describes the current time, freezing it would give the agent stale information. If it describes session creation, reading the clock on every turn changes its meaning.

To evaluate a change, compare equal tasks with one variable changed, inspect the first difference, and test a case that needs the original behavior. A clean structural check is useful before spending money on a provider replay.
