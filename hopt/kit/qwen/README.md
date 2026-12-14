# Qwen Code reference driver

The driver captures baseline and patched builds of Qwen Code on the same scripted conversation. HOpt checks capture isolation and can replay the pairs against the provider.

It is **Qwen-specific**. The request-kind detection in `mock.mjs` matches Qwen's suggestion prompt, compaction directive and memory-extraction system text.

## Use

Mount a disposable Qwen checkout with its dependencies installed at `/work` in a Node.js container. Copy this folder to `/work/.hopt-kit` and run the kit commands from that folder. Set `KIT` if you copy it elsewhere.

1. `python3 make_proj.py proj` writes the deterministic project into `proj/`. The driver copies it to `/tmp/proj` before each run so Qwen's git-status snapshot stays independent of the patched checkout.
2. `sh build.sh PATCH...` resets `packages/core/src`, applies the patches and rebuilds core (5 GB Node heap). Note that Qwen's build script deletes `dist` before it builds.
3. For each build, capture into a separate output folder. For example, run `MODEL=claude-haiku-4-5 sh run.sh OUT scenarios/compact.script.json scenarios/compact.prompts.json 60000`. This runs one ACP session against the mock and writes `req-NNN.json`, `req-NNN.headers.json` and `kinds.tsv`.
4. From the HOpt repository root, pack and check the two capture directories with `python3 -m hopt.pairs FOLDER --from OUT_BUG OUT_FIXED`. Add `--key-file ~/.config/hopt/anthropic.key` to run a paid replay.

## What the mock does

- It answers main-loop requests from the scenario script. The turn tag (`[T3]`) comes from the latest user text, and the step is the number of assistant messages after it.
- It returns a thinking block with a fake signature when thinking is on. The replay swaps in real thinking blocks and drops the ones it cannot match, which marks the result as a lower or upper bound.
- It reports `usage.input_tokens` as the serialized request size divided by 3.6, because Qwen's compaction decision needs a provider-reported count.

## What it cannot show

- A fix that changes model behavior.
- Races between concurrent background requests, and cache TTL.
- Triggers that depend on real usage. A 60k context window was forced to reach compaction.
- How often the defect happens in real use.
- Answer quality: the mock's replies are trivial.

Confirm PR candidates with one real session.
