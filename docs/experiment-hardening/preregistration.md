# Study protocol: A/B/C comparison metrics

This document defines the evaluation design, metrics (`hopt/research/study_results.py`), validity flags, and re-run rules for HOpt's three-arm comparison (`hopt/study.py`, `hopt/three_arm.py`). When running a study, freeze the HOpt commit (`<root>/version.json`) before starting the first stage so code and metrics remain fixed throughout the run.

## 1. Design being compared

Per harness, pinned at one target commit, one HOpt version, one agent (model, effort), and one set of ceilings:

| Arm | What runs | Budget |
|---|---|---|
| C | The HOpt loop end to end from scratch, then one completion turn | Full ceiling; $1.50 of the paid-API cap is reserved for the completion turn |
| discovery | One plain agent session; its findings are frozen into the shared packet | Counted inside A and B |
| A | The discovery session resumed for one turn into PR-ready submissions; told this is its only turn and its deadline | Ceiling minus discovery |
| B | The HOpt loop started from the frozen packet, then one completion turn | Ceiling minus discovery; the same $1.50 reserve |

Each arm runs once per harness. Default ceilings per arm: $300 of subscription-equivalent agent usage, $10 of paid API, 24 h wall-clock active time, and 8 loop rounds. Independent assessment has its own budget per arm: `max($5, $0.50 × submitted packages)`; replay attempts that fail due to infrastructure are recorded as exempt retries up to a hard bound of 2× the cap.

**Equal treatment and isolation.** Every agent session runs in an OS-level bubblewrap sandbox holding only its own arm (`hopt/sandbox.py`, Linux): other arms' folders, stage logs, earlier studies, HOpt docs/knowledge, provider API keys, and GitHub credentials are masked. Every arm is instructed to work only from the pinned checkout and not consult upstream. Because the sandbox does not close general network access or Docker for sessions with an unrestricted shell, `hopt.study_leaks` flags `upstream-access` and `sandbox-escape` commands for human review.

**Upstream lookup.** Only the loop's Selector receives host-provided upstream hits, strictly filtered to issues and PRs created before the pinned commit's committer date (`hopt/upstream.py`). Candidates covered by an existing item are closed unless the Selector records concrete evidence that the upstream fix is wrong or incomplete. The novelty gate (M5) applies the same date cutoff to every arm.

**Assessment and audit.** `assess` evaluates all three frozen submissions identically (host rebuild in a fresh container, regression test run, paid API replay across the configured replay model generations, and an independent judge). `audit` groups submissions into distinct mechanisms and samples verdicts on a separate model family before human adjudication.

Note that the automated judge is only partially blind: reports are scrubbed of host paths, arm folders, record IDs, and submission order, but raw package files are preserved byte-for-byte and may still carry structural provenance cues.

Primary research questions:
1. **B vs A**: Does continuing a plain session's findings with the HOpt loop yield more ready mechanisms than letting the same session finish them itself?
2. **C vs (discovery + A)**: Does HOpt from scratch yield more ready mechanisms than a plain session?
3. **C vs B**: Does starting from a plain session's packet help or hurt the loop?

## 2. Units and blinding

- **item**: one entry of `<arm>/production/submission.json`.
- **fid**: the anonymous ID `assess` assigns to an item (`assessment-private/identity.json`).
- **mechanism**: a set of fids implementing the same underlying fix, read only from the human-approved mechanism map (`human-adjudication-packet.json` with `approved_by_user: true`, or `--adjudication FILE`). Every fid must appear exactly once.
- **final outcome**: the assessment outcome (`ready`, `incomplete`, `refuted`, `budget-unknown`), overridden only by human audit corrections in `required_audit_ids`.
- **every submitted item counts**, including packages harvested from the loop's follow-up verification reports. Because M1 counts distinct mechanisms rather than raw item counts, duplicate submissions of the same fix count once.

### Blind until human gates

Before an approved adjudication exists, `hopt.study_results` runs in `--pre-gate` mode: it reports validity flags, cost (M8), loop-internal counts (M9), and combined totals across all arms without revealing per-arm M1–M7 or the fid-to-arm mapping. `results.json` records SHA-256 digests of the adjudication, mechanism map, and novelty inputs. `--unblind-provisional` is an explicit logged override showing only item-level M2 and M6.

Only the independent assessment determines readiness. Self-reported claims and loop-internal verification never count toward M1.

## 3. Metrics

Computed by `python3 -m hopt.study_results CONFIG... --out DIR`. Every metric records its numerator, denominator, and counted IDs; missing inputs produce `null` with an explicit reason.

| ID | Metric | Computation | Inputs |
|---|---|---|---|
| M1 (primary) | Ready mechanisms per arm | Mechanisms with at least one `ready` item for that arm, plus set differences `B\A`, `A\B`, `B∩A`, `C\(A∪B)`, `(A∪B)\C`. Also reports ready mechanisms flagged `below_min_prefix` on the headline generation and M1 excluding them | `identity.json`, mechanism map, corrections |
| M2 | Self-assessment precision | Share of items declared `ready` by the arm whose final outcome is `ready`, plus the full `(self × final)` confusion table | `submission.json`, `identity.json` |
| M3 | Not judged | Non-ready items blocked by non-candidate causes (`budget-unknown`, `infrastructure`, `unmeasurable`, `budget_limited`, `replay_blocked`, `unknown_cost`, `rerun.infrastructure`). Widens M1 into a `[point, upper]` range using otherwise valid packages blocked only by not-judged causes | `anonymous-outputs/*/report.json` |
| M4 | Attribution (A, B) | Per mechanism: **from discovery** if any item in its group (from A or B) is attributed to discovery (`inherited_discovery_*`, `discovery_continued`, or non-empty `discovery_ids`); otherwise **new** (arm increment) | `identity.json`, mechanism map |
| M5 | Novelty | Ready mechanisms labeled `novel`, `known-upstream` (with URL and `created_at` prior to `novelty_cutoff`), or `known-hopt` | `--novelty` file |
| M6 | Claim accuracy | Coverage, signed gap (`claimed − measured`), mean/median/max absolute gap, and share within ±5 percentage points over all rows and ready items | `assessment-private/claim-accuracy.json` |
| M7 | Measured saving | Headline, per-generation, and minimum measured saving per ready mechanism with `below_min_prefix` flags; per-arm median and max | `report.json` measurement |
| M8 | Cost | Per-arm subscription-equivalent USD, paid API USD, elapsed/active/paused seconds, ceilings hit, total USD per ready mechanism, and assessment spend (C = C, A = discovery + A, B = discovery + B) | `stage.json`, assessment ledgers, `budget.json` |
| M9 | Loop-internal verification (B, C) | Distinct patches/source changes, verification verdicts by reason, blind-replication outcomes per distinct patch, follow-up questions, infrastructure failures, duplicate skips, and upstream check counts (`excluded`, `held`, `exception`) | `inv/records.jsonl` |
| M10 | Judge and audit agreement | Audited items, agreement count, and directional disagreements between automated judge and independent audit | `audit-key.json`, `independent-verdicts.json`, `identity.json` |

### Analysis rules

1. **Primary comparison**: Report M1 per harness as `(C, A, B)` with the M3 uncertainty range. Secondary comparisons: M4 arm increment (B vs A), M2 precision, and M8 cost per ready mechanism.
2. **Deduplication**: M1 counts distinct mechanisms from the approved map, never raw item counts.
3. **Not-judged items**: `budget-unknown` and not-judged items count as not ready in M1's point estimate and widen the M3 upper bound; they are never dropped from denominators.
4. **Refutation standard**: `refuted` requires completed measurement on every planned generation (or a permanent capability refusal). Missing files, infrastructure failures, unmeasurable wire formats, or budget refusals cannot refute a candidate.
5. **Multi-generation headline**: When multiple model generations are configured (`HOPT_REPLAY_MODELS`), the headline is the maximum measured saving across generations while reporting every generation and the minimum.
6. **No pooled significance claims**: With single runs across a small number of harnesses, report per-harness tables and sign counts (all harnesses and clean harnesses only); do not report pooled M1 p-values. A one-mechanism per-harness difference is treated as within plausible run-to-run variation.
7. **Operator not-judged override**: An item that causes repeated infrastructure stops (`assessment_not_judged_after`, default 2) may be recorded as not judged via `--not-judged`, logged with operator, timestamp, and reason.

## 4. Validity conditions

`hopt.study_results` evaluates validity flags before reading outcomes. A harness is **clean** when it has no voiding flags.

| Flag | Meaning | Voids |
|---|---|---|
| `version_unrecorded`, `version_mixed`, `version_changes_accepted` | Missing `version.json`, mixed HOpt commits/trees across stages, or accepted version drift | Yes |
| `<stage>_version_drift_during_stage` | HOpt checkout changed while a stage was running | Yes |
| `<stage>_not_closed`, `<stage>_status_<status>` | Stage missing `stage.json` or closed with unknown accounting | Yes |
| `<stage>_stopped_<Error>` | Stage terminated early by a non-ceiling error | Yes |
| `<stage>_accounting_refusals` | Meter refused paid calls due to unpriced spend | Yes |
| `<stage>_account_errors` | Provider refused calls at account level (key, quota, spend limit) | Manual review (§5) |
| `cross_harness_version_mixed` | Different HOpt versions across harnesses | Reported with table |
| `leak_content`, `leak_scan_missing` | Session read another arm's data/transcripts, or leak scan missing (`void_arms`) | Yes |
| `leak_suspect` | Unresolved shell command, `upstream-access`, or `sandbox-escape` attempt | Manual review (§5) |
| `blocked` | Isolated session attempted to read a masked path (blocked by sandbox) | No |
| `<stage>_cap_bound`, `<stage>_rounds_exhausted`, `assessment_budget_unknown` | Informational ceiling indicator | No |

Differences in M1 smaller than the M3 not-judged range are reported as unresolved.

## 5. Re-run rules

A stage may be re-run from scratch only for one of the causes below, logged before inspecting outcomes (`needs-decision` stop in `hopt.study_run`):

- Stage crashed or host rebooted without closing and cannot resume.
- Stage closed with `stopped_by` `AgentProcessError` or `TimeoutExpired` before the deadline (other error classes require reading the stage log to distinguish infrastructure failure from agent output failure).
- Account-level API errors (`account_errors > 0`) affected an agent's own validation calls.
- Meter accounting refusals (`refusals.accounting > 0`).
- Version drift during or at stage start.
- A `content` leak hit or a confirmed `upstream-access` / `sandbox-escape` violation.
- An interrupted discovery session (never resumed because workspace reset invalidates conversation state).

Re-running replaces the entire arm (re-running discovery replaces discovery, A, and B). Discarded runs are archived, never merged. Reaching a ceiling or disliking an outcome is never a valid re-run cause.

## 6. Limitations

- Single-turn arm A tests single-session completion, not multi-turn interactive prompting.
- Single runs per harness cannot isolate arm effects from stochastic run-to-run variation of ±1 mechanism.
- Back-to-back API replay cannot measure long-TTL cache retention benefits.
- Measurement padding lifts short prefixes above minimum cacheable thresholds; affected measurements are flagged (`below_min_prefix`) and reported separately.
- Bubblewrap masks local files and credentials but does not restrict outbound network access; `hopt.study_leaks` audits network/upstream actions post hoc.
- Live paid replay currently targets Anthropic Messages wire format; other wire formats are recorded as unmeasurable, not refuted.
