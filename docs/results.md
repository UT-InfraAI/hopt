# Read a HOpt result

Start by checking the repository, commit and workload. A patch can help a long conversation with repeated reads and cost more on a short conversation or after an edit.

## One-pass scans

Run these commands from any directory after [installing the CLI](../README.md#install). Replace `RUN_ID` with the ID printed by the scan.

```sh
hopt status
hopt status RUN_ID
hopt findings
hopt findings --all
hopt report RUN_ID --open
```

`status` and `report` refer to one scan. `findings` combines leads across local scans. A scan with no surviving leads can still have completed successfully. Check the stage errors in `status` before drawing a conclusion.

| CLI label | What HOpt observed | What to check next |
| --- | --- | --- |
| UNCHECKED | A detector proposed a lead | Inspect its source citations |
| PLAUSIBLE | The lead survived code review | Reproduce the trigger |
| REPRODUCED | A test reproduced the behavior | Check whether replay ran and whether answer quality was conclusive |
| PROVEN | HOpt reproduced and measured the candidate on the tested scenario | Inspect the direction of the change, workload and quality checks |
| RULED OUT | A later check rejected the lead | Read the rejection reason before retrying |

These labels describe a one-pass scan. An independent re-test is part of the [live loop](../web/README.md).

### Find the patch

Scan files live under `runs/RUN_ID/` in the HOpt checkout. `harnesses.json` records the commit and harness name. `hopt report` creates `report.html` and `sweep-report.json`.

Inside the harness directory, read `repro.json` and follow the candidate's `folder` field. A successful reproduction can include the following files.

```text
repro/candidate-1/
  patch.diff
  result.json
  requests/
    bug-1.json
    fixed-1.json
```

Inspect the diff before applying anything. In a disposable copy of the target at the recorded commit, run `git apply --check /absolute/path/to/patch.diff`. This checks whether the patch applies. Review its behavior, run the project's tests and try the workload that matters to you. Treat run folders, logs and generated HTML as private because they can contain request text and source code.

### Repeat a scan

- The same repository, date and commit reuse completed stages. Plain output marks reused rows as `cached`.
- Use `hopt scan owner/repo --id fresh-check` with an unused ID for an independent scan.
- To resume a named run after the default branch moves, add `--commit FULL_SHA` using the original commit. A conflicting ID stops before agents start.
- To enable paid replay, set a private key file and add `--measure`. This can reuse the scan's earlier stages. A previous measurement may still appear in a report when you resume without paying for new calls.

## Read the numbers

In a one-pass scan, `measure.json` records replay results for eligible candidates. Compare the same workload across the two versions.

- **Weighted input** expresses normal input, cache writes and cache reads in equivalent input tokens. The default weights are 1, 1.25 and 0.1. An hour-long write weighs 2. See [the calculation](../hopt/measure.py).
- **Saving** is `100 × (before − after) / before` for weighted input. Negative values indicate an increase. The calculation removes HOpt's measurement padding. Check `below_min_prefix` and `prefix_check` when a short prompt may be ineligible without that padding.
- **Cost** estimates the provider spend for replayed requests, including measurement padding and output tokens. Agent usage is separate. A replay percentage does not predict the change to your total bill.

## Live investigations

`hopt watch` prints a folder under `work/live/`. The live page shows host checks and independent re-tests. Select a result, inspect its workload and open the session to trace how the agent reached it. A conditional result calls for checking the cases where the change loses.

For file-level inspection, open `study/C/inv/records.jsonl` inside the run and follow the patch path on the relevant variant. Host and replication reports live under `study/C/inv/verification/`. Use the [live UI commands](../web/README.md#watch-a-run) to stop, resume or reopen a run.
