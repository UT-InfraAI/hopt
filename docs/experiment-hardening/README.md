# Three-arm study protocol and operations

Documentation for running controlled three-arm evaluations (`hopt.study`) comparing end-to-end HOpt (**C**), a single plain coding-agent session (**A**), and HOpt continuing from that session's frozen findings (**B**).

| Document | Contents |
|---|---|
| [preregistration.md](preregistration.md) | Study design, blinding rules, M1–M10 metric definitions, validity conditions, and re-run criteria |
| [runbook.md](runbook.md) | Linux host setup (including bubblewrap/AppArmor arm isolation), preflight checks, controller operation, and reconciliation |

## Study modules

- `python3 -m hopt.preflight` — read-only, zero-cost host and configuration readiness check
- `python3 -m hopt.study_run` — resumable controller executing C, discovery, A/B, assess, audit, leak scan, and results
- `python3 -m hopt.study_results` — blinded pre-gate and post-adjudication computation of metrics M1–M10
- `python3 -m hopt.study_leaks` — post-stage cross-arm access and isolation audit
- `python3 -m hopt.meter reconcile` — reconciliation of orphaned or unknown-cost API ledger reservations
- `hopt/sandbox.py` — bubblewrap mount/PID namespace isolation for each study arm (Linux)
- `hopt/study_version.py` — code version freezing and drift detection across stages
- `hopt/upstream.py` — host-side date-bounded upstream issue/PR check for the loop Selector
- `hopt/patch_identity.py` — normalized non-test source-change fingerprinting for duplicate detection and attribution
