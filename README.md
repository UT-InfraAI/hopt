[![HOpt demo - an orange block above a gap in a stack of cache layers](docs/images/hopt-stack.png)](https://ut-infraai.github.io/hopt/demo/)

# HOpt

HOpt finds where an LLM agent loses prompt cache reuse. It traces how a harness builds requests, tests a patch, and can replay both versions to measure the change in input cost.

[**Interactive demo**](https://ut-infraai.github.io/hopt/demo/) · [Try it locally](#try-it-locally) · [Scan a repository](#scan-a-repository) · [Read the code](docs/architecture.md) · [Rulebook](knowledge/rulebook.json)

## Try it with your coding agent

Copy this prompt into a coding agent with terminal access. The example needs Git and Python 3.12+. HOpt runs the example offline after cloning. Only your coding agent uses a model.

```text
Try HOpt in a fresh temporary directory. Clone https://github.com/UT-InfraAI/hopt.git
there and run python3 -I -B examples/quickstart.py from the clone.
Use only the bundled synthetic requests. Leave my project and credentials alone.
Do not install anything, start a live scan, or call a model API.
Show me the first field that changes, explain the fix using the code, and tell me
what the offline check can and cannot prove. If blocked, report the error.
```

Want to inspect a project you already have open? [Use the read-only review prompt](examples/README.md#ask-your-agent-to-review-a-request-builder).

## Try it locally

```sh
git clone https://github.com/UT-InfraAI/hopt.git
cd hopt
python3 -I -B examples/quickstart.py
```

The example harness accidentally resets the session start time on every turn. HOpt points to the first changed block.

```text
bug: request 2 diverges at system[0]
  - You are a coding assistant. Session started at 09:00 UTC.
  + You are a coding assistant. Session started at 09:01 UTC.
fixed: the previous request is still a prefix
```

The fix keeps the session start time stable. A provider replay can then measure the cost difference. [Inspect the four requests or compare your own](examples/README.md).

## Explore a full investigation

<a href="https://ut-infraai.github.io/hopt/demo/">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/live-run-dark.png">
    <img src="docs/images/live-run-light.png" alt="Paperkite's investigation graph and a blind re-test of a tool catalog change.">
  </picture>
</a>

[Open the demo](https://ut-infraai.github.io/hopt/demo/) and press **Play**. In round 4, a file preview patch saves input cost on repeated reads but costs more after an edit. Select the re-test to see why, then follow the fix in round 5.

<sub>Paperkite is a fictional agent harness. All sessions, transcripts, costs, and results in the demo are simulated.</sub>

<details>
<summary>Run the demo locally or see more screenshots</summary>

From the clone, use Node.js 22.22.2+ on the 22.x line and npm.

```sh
(cd web && npm ci && npm run dev)
```

Open the [investigation](http://localhost:5173/?demo) or the [dashboard](http://localhost:5173/runs?demo).

[Runs dashboard](docs/images/runs-dashboard.png) · [Session transcript](docs/images/session-transcript.png) · [Full graph](docs/images/investigation-overview.png) · [Mobile view](docs/images/mobile.png)

</details>

## Scan a repository

| Command | What it does | Usage |
| --- | --- | --- |
| `hopt scan` | Investigate once and try to reproduce each lead | Agent sessions |
| `hopt scan --measure` | Add a paid replay of the captured requests | Agent sessions and Anthropic API |
| `hopt watch` | Run multiple rounds with independent re-tests and a live UI | Agent sessions and Anthropic API |

> [!WARNING]
> Live runs give coding agents access to host files and Docker. Use trusted repositories or a disposable VM. Agent sessions count toward your usage even if you skip replay. See the [security policy](SECURITY.md).

### Requirements

Use macOS or Linux with Git, [Go 1.26.5+](cli/go.mod), Python 3.12+, and a running Docker daemon. Sign in to GitHub CLI (`gh auth login`) and Claude Code (`claude`). Docker images cover Python, JavaScript, TypeScript, Rust, and Go. Individual projects may need extra setup.

### Install

From the repository root, build the CLI and link it into `~/.local/bin`. Keep the checkout in place.

```sh
./cli/install.sh
export PATH="$HOME/.local/bin:$PATH"
hopt doctor
```

### One-pass scan

Replace `owner/repo` with a GitHub repository name or root URL.

```sh
hopt scan owner/repo
```

**Paid replay is off by default**, even with a configured key. `--no-measure` makes that explicit. To skip reproduction and run detection only, add `--no-verify`.

A repository URL or `owner/repo` selects the current default branch. Use `--commit` with a full SHA for a branch or PR. A listed name such as `anomalyco__opencode` selects the [research pin](harnesses.json).

The default scan ID includes the repository, date and commit. Running again on the same day at the same commit reuses completed stages. Use a new `--id` for a fresh scan.

### Live investigation

For the live UI, build the web app using the latest Node.js 22.x and npm. Store your Anthropic API key in a private file outside the checkout with mode `0600`.

```sh
(cd web && npm ci && npm run build)
hopt config set anthropic-key /path/to/anthropic.key
hopt watch owner/repo
```

Review the pinned commit and limits before confirming. The defaults are 8 rounds, 24 hours, $300 of subscription-equivalent agent usage and $10 of paid API replay. Change them with `--rounds`, `--hours`, `--sub-usd` and `--api-usd`. Running `hopt` by itself opens the interactive prompt in a terminal.

**Closing the page leaves the worker running.** Use the stop command printed at launch. The [live UI guide](web/README.md) explains how to reopen, stop and resume a run.

<details>
<summary>Key discovery and alternate agents</summary>

- The CLI also checks for `anthropic.key` next to its config file, normally in `~/.config/hopt/`. Run `hopt config show` to see the configured path.
- For a paid one-pass scan, run `hopt scan owner/repo --measure`. This starts replay without a further prompt when there are eligible captures.
- To use OpenCode for the live loop, pass `--agent opencode:PROVIDER/MODEL` to `hopt watch`. Check the [model settings](hopt/opencode.py) and provider billing first.
- See `hopt scan --help` and `hopt watch --help` for the full options.

</details>

## Understand the results

For a one-pass scan, run `hopt status` to find the scan ID. `hopt findings` lists surviving leads across local scans. Use `hopt findings --all` to include unchecked and rejected leads.

```sh
hopt report RUN_ID --open
```

The [results guide](docs/results.md) shows where to find a candidate's patch and request captures, how to read the cost comparison, and what to check before applying a change.

## How it works

During `watch`, researchers inspect the harness from three angles. A selector chooses leads, executors build patches and capture requests, and HOpt rebuilds the captures to check that the change follows the patch. An independent agent tests a fresh workload, including conditions that might erase the savings.

- [Architecture and code map](docs/architecture.md) · [Writing rules](docs/writing-rules.md) · [Case library](knowledge/cases.md)
- [Research tools and study protocol](hopt/research/README.md) · [Contributing](CONTRIBUTING.md)

[Apache License 2.0](LICENSE) · [Notices](NOTICE) · [Report a vulnerability](SECURITY.md#reporting-a-vulnerability)
