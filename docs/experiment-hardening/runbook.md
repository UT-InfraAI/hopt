# Three-arm study runbook (Linux)

One harness = one config JSON = one controller (`hopt.study_run`) that runs stages **C**, **discovery**, **A**, **B**, **assess**, and **audit**, followed by the leak scan and results computation. Run commands from the HOpt repository root with `~/.local/bin` on `PATH`.

> **Platform requirement:** `hopt.study` arm isolation uses Linux `bubblewrap` mount/PID namespaces (`hopt/sandbox.py`). macOS and Windows are not supported for isolated three-arm studies (use `hopt watch` or `hopt scan` on macOS).

## Prerequisites

1. **Dedicated storage directory.** Place each study in a single directory on a filesystem with sufficient free space (preflight checks at least `max(60 GB, 8 × target checkout size)` per harness, plus root disk headroom) and keep the target checkout and `~/hopt-ga-work` on the same filesystem so copy-on-write clones avoid full copies:

   ```text
   <studies-dir>/<study>/
     hopt/           dedicated HOpt clone at the frozen commit
     target/         target checkout at the pinned commit, dependencies installed
     config.json
     study/          study root (cfg["root"]); created by the first stage
     <stage>.log, controller.jsonl, results/
   ```

   If using a dedicated data mount (e.g., `/mnt/data`), pass `--data-volume /mnt/data` to `hopt.preflight` and `hopt.study_run` to enforce mount-point and `/etc/fstab` checks.

2. **Docker:** Configure `DOCKER_HOST` if using rootless Docker (e.g., `export DOCKER_HOST=unix://$XDG_RUNTIME_DIR/hopt-rootless/docker.sock`) and remove stale `hopt-*` containers from earlier runs.
3. **API key file:** Store the Anthropic API key for the metering proxy in `~/.config/hopt/anthropic.key` (mode `0600`). Do **not** export `ANTHROPIC_API_KEY` or `ANTHROPIC_AUTH_TOKEN` when running subscription-backed agent sessions (`~/.claude/.credentials.json`), as exporting those variables switches the agent CLI to API billing.
4. **Session persistence:** For unattended runs on systemd hosts, enable user lingering: `sudo loginctl enable-linger $USER`.
5. **Disable CLI auto-updates:** `hopt.study_run` sets `DISABLE_AUTOUPDATER=1` for its stages. For interactive shells, add `"env": {"DISABLE_AUTOUPDATER": "1"}` to `~/.claude/settings.json` so CLI versions stay fixed during a study.
6. **Version freeze:** Commit all HOpt changes before starting. Set `hopt_base_commit` to `git rev-parse HEAD` across all harness configs with matching agent, ceiling, assessment budget, replay models, and `seeds: []`. Stage 1 writes `<root>/version.json`; later stages fail on drift unless `--accept-version-change` is passed.
7. **Arm isolation:** Install `bubblewrap` and configure AppArmor if needed (see below).
8. **GitHub and Codex CLIs:** Authenticate `gh auth status` (used by the host's upstream check for the loop Selector) and `codex login status` (used by the independent audit stage). Credentials are masked inside agent sandboxes.

## Arm isolation (`bubblewrap`)

Every agent CLI launched by `hopt.study` runs inside a `bubblewrap` mount/PID namespace exposing only its own arm (`hopt/sandbox.py`). Enable isolation in `config.json` and list any other local study directories or HOpt checkouts to mask:

```json
"isolation": {
  "mode": "bwrap",
  "hide": ["/path/to/other-studies", "/path/to/other-hopt-checkouts"]
}
```

Automatically masked without listing: the study directory outside the active arm, the HOpt checkout outside `hopt/`, `~/hopt-ga-work` outside the session's workspace and arm `package-check/<zone>` area, `~/.config/hopt`, `~/.config/gh`, other arms' Claude state directories, per-arm scratch dirs (`/tmp`, `/var/tmp`, `/dev/shm`), other host PIDs, and bind-mount aliases of hidden paths.

On Ubuntu 24.04+ (which restricts unprivileged user namespaces for unconfined binaries), install `bubblewrap` and add an AppArmor profile once per host:

```sh
sudo apt-get install -y bubblewrap
sudo tee /etc/apparmor.d/bwrap >/dev/null <<'PROFILE'
abi <abi/4.0>,
include <tunables/global>

profile bwrap /usr/bin/bwrap flags=(unconfined) {
  userns,

  include if exists <local/bwrap>
}
PROFILE
sudo apparmor_parser -r /etc/apparmor.d/bwrap
```

Verify isolation before starting (free, no agent calls):

```sh
bwrap --dev-bind / / --unshare-pid --proc /proc true
python3 -m unittest tests.test_sandbox
python3 -m hopt.preflight <config> --key-file <key>
```

Limitations: bubblewrap does not block general network access or Docker access for unrestricted-shell sessions; `hopt.study_leaks` logs `upstream-access` and `sandbox-escape` commands for manual audit. OpenCode is not currently supported under bubblewrap isolation.

## Preflight (read-only, zero cost)

```sh
python3 -m hopt.preflight config.json [more-configs...] --key-file ~/.config/hopt/anthropic.key [--data-volume PATH] [--json]
```

Exits `0` only when no check fails. Passing all harness configs together runs cross-config checks (identical `hopt_base_commit`, protocol settings, summed disk capacity). Use `--resume` when re-checking a study that already has closed stages. The API key is never printed or sent over the network during preflight.

## Running the controller

In `tmux`:

```sh
tmux new -s study-<harness> 'python3 -m hopt.study_run config.json --key-file ~/.config/hopt/anthropic.key'
```

Or as a `systemd` user service (survives logout and reboot with linger enabled):

```sh
python3 -m hopt.study_run config.json --key-file ~/.config/hopt/anthropic.key --print-systemd-unit \
  > ~/.config/systemd/user/hopt-study-<harness>.service
systemctl --user daemon-reload && systemctl --user enable --now hopt-study-<harness>
journalctl --user -u hopt-study-<harness> -f
```

Common options:
- `--through B|assess|audit` — stop after the specified stage
- `--sequential-ab` — run A then B sequentially instead of in parallel
- `--retries N` — retry stages that crash without a checkpoint (default `0`)
- `--min-free-gb N` (default `30`), `--disk-floor-gb N` (default `5`) — storage safety guards
- `--data-volume PATH` — optional dedicated data mount point to enforce in preflight and systemd `RequiresMountsFor=`
- `--dry-run` — show planned/skipped stages without executing
- `--proceed-with-stopped-arms` — continue past `needs-decision` after logging an operator decision
- `--kill-orphans` — terminate orphaned processes and containers belonging only to this study

After each stage group, the controller runs `hopt.study_leaks` (stopping on any `content` leak with exit `6`) and updates pre-gate results (`hopt.study_results --pre-gate`). Logs are written to `<run dir>/<stage>.log` and `<run dir>/controller.jsonl`.

## Exit codes and events

| Exit | Event | Meaning / action |
|---|---|---|
| 0 | `finished` | Completed through `--through`; proceed to human gates |
| 1 | `stopped` | Stage failed without checkpoint: inspect `<stage>.log`, fix, and re-run |
| 1 | `packet-invalid` | Frozen discovery packet no longer matches `discovery/stage.json` |
| 2 | `preflight` | Preflight check failed (`failed` lists check IDs) |
| 3 | — | Lock held by another controller, `DOCKER_HOST` unset, or unreadable config |
| 4 | `guard-stop` | Disk below floor or a recorded mount disappeared |
| 5 | `needs-reconcile` | Closed stage has unknown accounting (run `hopt.meter reconcile`) |
| 6 | `needs-decision` | Leak hit, interrupted discovery, non-ceiling stage stop, accounting refusal, or version drift (see [preregistration.md](preregistration.md#5-re-run-rules)) |
| 7 | `operator-stop` | Operator action required (invalid API key/quota, meter reconciliation, or `gh` auth failure); resumable |
| 8 | `orphans` | Orphaned processes from an earlier run are still alive (`--kill-orphans` cleans them up) |
| 9 | `host-not-ready` | Docker or mounts not ready after reboot within `--host-wait-seconds` |
| 70 | `controller-error` | Internal controller exception |
| 130 | `interrupted` | `SIGINT`/`SIGTERM` received; stages awaited and containers cleaned up |

## Resuming and manual reconciliation

Re-run the same `hopt.study_run` command to resume: completed stages (`stage.json`, assessment outputs, `human-adjudication-packet.json`) are skipped automatically. Unfinished C, A, B, and `assess` stages resume from saved checkpoints; an interrupted discovery session is never resumed (move `discovery/` aside and re-run).

- **Unknown accounting (`closed-accounting-unknown`):** Reconcile orphaned reservations with `python3 -m hopt.meter reconcile <ledger.jsonl>` (add `--unknown-at-bound` only if charging unknown rows at their reservation bound is intended), then run `python3 -m hopt.study <STAGE> <CONFIG> --finalize-only`.
- **Repeated assessment infrastructure stops:** After `assessment_not_judged_after` stops (default `2`) on one item, an operator may mark it not judged:
  `python3 -m hopt.study assess <CONFIG> --key-file <KEY> --not-judged F007 --reason "explanation"`.

## Human adjudication gates

After `audit` completes, review `anonymous-grouping/proposed-map.json` and `human-adjudication-packet.json`. Set `mechanism_map` (every `fid` once), `corrections` (for `required_audit_ids`), and `approved_by_user: true`, and prepare a `--novelty` JSON file. Then compute final unblinded results:

```sh
python3 -m hopt.study_results config.json --out results --adjudication adjudication.json --novelty novelty.json
```

## End-to-end rehearsal (zero API cost)

```sh
python3 -m tests.rehearsal.run [WORKDIR]
```

Runs a toy harness with fake agent CLIs, a mock API server, real Docker containers, and real bubblewrap isolation (`--no-isolation` disables bubblewrap for debugging).
