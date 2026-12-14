# HOpt live session page

The page shows the investigation graph, session transcripts and evidence checks. The Results panel leads with changes that passed host verification and an independent re-test, alongside the measured saving for each scenario.

[Try the Paperkite demo](https://ut-infraai.github.io/hopt/demo/). Paperkite is a fictional agent harness. All seven rounds, including the transcripts, costs, and results, are simulated in the browser. The demo opens on a blind re-test in the final round. Press **Play** to start from the beginning or use **Show the whole run** to see all seven rounds.

## Build the page

From the repository root, install the locked dependencies and build the page. Use the latest Node.js 22.x (at least 22.22.2) and npm.

```sh
(cd web && npm ci && npm run build)
```

For the public demo, run `npm run build:demo` from `web/`. The Pages workflow publishes only `web/dist-demo/` on pushes to `main`. Its root redirects to `demo/`. The local Python server uses the regular build in `web/dist/`.

## Watch a run

```sh
hopt watch owner/repo
```

The command resolves the default branch, shows the commit and limits, then asks for confirmation. To pin a revision, pass a repository root URL and `--commit` followed by the full SHA. It starts the worker in the background and opens the page. Closing the page or stopping the server leaves the worker running. The CLI reads the key file from its config. The key file must be private (`chmod 600`). To launch directly from the repository root, run `python3 -m hopt.web start owner/repo --key-file /path/to/anthropic.key`.

Substitute your run directory under `work/live/` to reopen, stop, or resume a run.

```sh
python3 -m hopt.web serve work/live/RUN_ID/study/C/inv --open
python3 -m hopt.web stop work/live/RUN_ID
python3 -m hopt.web resume work/live/RUN_ID     # where it stopped, on the code as it is now
python3 -m hopt.web restart work/live/RUN_ID    # stop and resume at once, e.g. after pulling new code
```

A resumed run keeps its finished sessions and rounds, and an interrupted Claude session continues its conversation (`claude --resume`) instead of starting over; the agent is told that its container or working tree may have been reset. The time a run stood stopped is given back to its deadline.

When a Claude session hits the subscription's usage limit (the 5-hour window), it waits until the limit resets and then resumes the same conversation. The wait does not count against the run's time cap: the stage's `policy.json` moves its deadline and records each pause, and `stage.json` reports `paused_seconds` and `active_seconds`. Sessions that wait out the same limit in parallel move the deadline once. The pages show the run as paused until it resumes. OpenCode sessions still stop at a usage limit.

`serve` takes an investigation folder and listens on loopback, starting at port 8790. The page refreshes a running investigation every four seconds. A finished run opens at the end and can be replayed using the play button.

## Watch every run

```sh
python3 -m hopt.web dashboard --open
```

The dashboard lists every investigation loop on the machine without being told about it: each loop registers its folder in `~/.local/share/hopt/loops/` (or `$HOPT_LOOPS_REGISTRY`) when it starts, and the dashboard also scans `work/live/` for runs still setting up. Add `--runs DIR` (repeatable) to scan other folders of run folders, such as studies started by older code that does not register; every `study/ARM/inv` loop in them is listed, and arms other than C as `RUN.ARM`. A study's one-session stages, the discovery session and arm A (plain Claude Code, the loop's comparison), are listed as `RUN.discovery` and `RUN.A` once they start: their card counts the findings they handed in, and their page shows the one session and its transcript. Each card shows where the run is, its rounds, time and paid spend against their caps, its best measured saving, and what its sessions are doing. Changes that passed host verification and a blind re-test across all runs lead the page. A card opens that run's live page at `/runs/RUN_ID`, and the page's back button returns to the list. The list refreshes every four seconds while a run is going. Open `/runs?demo` for made-up runs in every state.

## Develop and test

Run the Python server and Vite in separate terminals from the repository root.

```sh
python3 -m hopt.web serve work/live/RUN_ID/study/C/inv
(cd web && npm run dev)
```

Vite proxies `/api` to `http://127.0.0.1:8790` by default. If the server prints another port, set `HOPT_WEB_API` to the printed URL when you start Vite. Open `?demo` for a synthetic run with no Python server. In development, `?data=worst|empty|one|huge` selects a stress dataset.

Run `(cd web && npm test)` for the frontend model and UI tests. Run `python3 -m pytest tests/test_web.py` for the server, folder mapping and launcher tests.
