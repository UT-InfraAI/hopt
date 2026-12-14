# Research tools

These commands support controlled comparisons. To inspect a single repository, use [scan or watch](../../README.md#scan-a-repository). For an offline walkthrough, use the [clock example](../../examples/README.md).

## Study workflow

The [three-arm protocol](../../docs/experiment-hardening/preregistration.md) compares a plain agent session, HOpt continuing from a shared discovery session, and the complete HOpt loop. Start with the [Linux runbook](../../docs/experiment-hardening/runbook.md) for configuration, Docker, bubblewrap and budget requirements.

| Module | Purpose |
| --- | --- |
| [preflight](preflight.py) | Check host readiness before starting a study |
| [study_run](study_run.py) | Execute and resume a controlled comparison |
| [study_results](study_results.py) | Compute study metrics and report validity checks |
| [pilot](pilot.py) | Compare detection strategies on saved runs |
| [recall](recall.py) | Score rediscovery of historical changes |
| [shakedown](shakedown.py) | Exercise the loop with a prepared experiment package |

Run `python3 -m hopt.research.study_run --help` from the repository root. The earlier command paths, including `python3 -m hopt.study_run`, continue to work. Shared execution and verification modules stay in [hopt](../) because live investigations use them too.

## Reference inputs

[Harness selection](../../docs/harness-selection.md) describes the [pinned repository list](../../harnesses.json). The [rulebook](../../knowledge/rulebook.json) links rules to [case metadata](../../knowledge/cases/).

To fetch upstream diffs for recall scoring, authenticate GitHub CLI and run `python3 -m hopt.knowledge fetch-diffs`. Add `--cachelint` for the CacheLint comparison cases. Keep downloaded diffs and generated run data local.
