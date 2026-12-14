# A case library for optimizing agent prompt and prefix caching

Research date: 2026-11-05. Scope: application-level request construction and workflow changes, with inference-engine techniques separated. This is a source and implementation audit; provider benchmarks quoted here were reported by their authors and were not rerun for this report.

## Deliverable map

This library contains **35 consolidated case sequences across 15 projects**, **14 detailed studies**, and **16 reusable rules**. The entries comprise 29 merged patch sequences (one initially merged into a feature branch), one subsequently reverted patch, three verified repository-commit sequences, one rejected unmerged proposal, and one production engineering report without a public diff. Open experiments and existing reviewer architecture are described separately, not added to the count.

Related Codex routing changes and Aider repository-map changes are grouped rather than counted separately. Each catalog row links to its primary evidence. Detailed studies include code links and applicable rules.

- A: Landscape and causal model.
- B: Compact case catalog.
- C: Fourteen detailed studies, with reconstructed snippets and validation ideas.
- D: Sixteen rules suitable for retrieval and patch planning.
- E-F: Transfer hypotheses and a five-rule first prototype.
- G-H: Engine support, papers, artifacts and research trail.

The strongest practical conclusion is to optimize **stable, correctly authorized request construction**, then verify whether the intended cache entry is written, available and economically useful. The catalog includes implementation failures and negative results because they define the applicability of a reusable transformation.

## How to read the evidence

The catalog distinguishes a merged patch, a proposed or rejected patch, an existing implementation, and an engineering report without a public diff. A merge establishes that a project accepted a change at that point in history. It does not establish deployment to every user, survival in the current release, or a measured performance improvement.

Each case separates three questions:

1. **Intent:** What did the developer say the change should accomplish?
2. **Mechanism:** Does the inspected request construction or workflow support that explanation?
3. **Outcome:** Were cache usage, dollars, latency, or task quality measured, and against what baseline?

Tests of schema equality or history immutability establish a structural invariant. They do not establish a provider hit. Likewise, a cache-hit observation does not establish lower end-to-end cost. “Not reported” is an evidence boundary, not a claim of no benefit. Reconstructed pseudocode in the deep studies expresses the causal change; it is not copied implementation.

The main catalog excludes ordinary response caches, embedding/semantic answer caches, and local caches that only accelerate loading files. A local repository-map cache is included only where keeping its rendered output stable is explicitly part of preserving the model prefix.

## A. Landscape and causal model

### A.1 Where reuse is lost

A request can change before its supposedly stable conversation begins: tool declarations, a timestamp in the system header, an asynchronously populated capability list, a fresh child identifier, or a rewritten memory block. Later, history processors can replace an old tool result, regenerate an earlier user message, reorder parallel results, or normalize a replay differently. A summarizer may reconstruct the same conversation under a new system prompt and a different tool list. These are distinct failure sites, even when all appear as “low cache hit rate.”

The transferable object is a **model-visible prefix plus its execution context**, not a Python string named `system_prompt`. Capture the request after framework and provider-adapter transformations. A stable application object is insufficient if an adapter changes ordering, drops cache controls, inserts content, or selects a different backend.

For ordinary prefix caching, reuse is bounded by the first incompatible position. New material appended after an unchanged history need not invalidate the earlier history. Editing a past tool result does. Sorting retrieved documents can stabilize their order, but cannot make a later document reusable independently of a changed earlier document under strict prefix matching.

A useful diagnostic separates four gates:

| Gate | Question | Typical failure |
|---|---|---|
| Identity | Are the effective tokens and relevant model/configuration fields compatible up to a boundary? | Dynamic tools, changed thinking settings, rewritten history |
| Materialization | Was a reusable entry actually written at a supported boundary? | Missing/stripped marker, prefix below minimum size |
| Availability | Is the entry still resident or retrievable in the selected backend and trust scope? | Expiry, eviction, provider switch, worker routing |
| Value | Does reusing it improve the whole task? | More input, extra discovery/warming calls, quality degradation, queue delay |

This decomposition is this report's synthesis. It gives the optimizer a reason to abstain: a source edit aimed at identity cannot repair an expired entry, and an available entry need not be economical.

### A.2 Within an agent and across stages

Within one agent, the most practical opportunities are deterministic tool serialization, stable environmental snapshots, exact replay of committed messages, carefully placed write boundaries, and less frequent mutations of old history. Across agents, common system/tools/history can be reused before appending the child task or reviewer role. Across workflow stages, the summarization request can sometimes consume the parent's already warm prefix.

Cross-stage sharing has a stronger contract. The child may know about tools it cannot execute; the executor must still enforce its narrower authority. A summarizer that sees tool schemas must never accidentally execute a tool. A role moved from system text into a user message loses system-level authority. These are behavior-preservation questions, not details that can be waived for a cache gain.

### A.3 Provider behavior must be versioned

The following is a compatibility map, not a timeless API contract. Check the actual endpoint, model version, framework version, and request path before applying a historical fix.

| Family | Relevant current contract | Consequence for an optimizer |
|---|---|---|
| Anthropic Messages | Cached hierarchy is tools, system, then messages. Explicit boundaries and automatic cache control coexist; marker budget, minimum size, and lookup rules matter. Changes to tool choice or thinking configuration can invalidate message reuse. | Compare the effective hierarchy and configuration. A stable tool prefix can survive a later tool change only up to the unchanged boundary; it cannot preserve all following history. |
| OpenAI | Current documentation distinguishes GPT-5.6+ explicit/implicit boundaries, write pricing, TTL options, and cache-key semantics from earlier models. On newer generations a key is not needed to optimize routing; older routing-key patches remain historical evidence. | Maintain a dated capability table. Do not automatically transplant an older `prompt_cache_key` or retention fix into every current model. |
| Gemini on Google Cloud | Implicit reuse and explicit named cached-content resources coexist. Explicit caching adds resource lifecycle and storage cost; supported models and size thresholds vary. | Treat cache creation, references, expiration, and fallback as one workflow. Include storage cost and the actual reuse interval. |
| Self-hosted engines | Cache identity, worker locality, memory pressure, block granularity, and trust-group settings can be configured or modified. | Application stabilization can help, but arbitrary chunk reuse or a new scheduler requires engine support. |

Primary contracts: [Anthropic prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching), [OpenAI prompt caching](https://developers.openai.com/api/docs/guides/prompt-caching), [Google Cloud context caching](https://cloud.google.com/vertex-ai/generative-ai/docs/context-cache/context-cache-overview). Retrieved 2026-11-05. Provider-specific facts elsewhere in this report are qualified by the case's historical date.

Native deferred tools are an important separate mechanism. Anthropic's tool search can submit deferred definitions outside the initial model-visible catalog, then resolve a returned tool reference at its discovery position in the conversation. Its earlier prefix can remain intact; the client must replay those references correctly. Therefore “tool search necessarily destroys caching” is false. It describes a particular implementation that mutates top-level declarations, not all tool search. [Primary tool-search contract](https://platform.claude.com/docs/en/agents-and-tools/tool-use/tool-search-tool).

### A.4 Optimize total work, not a percentage

Let `U` be newly processed ordinary input, `W` newly written cache input, and `R` cache-read input after normalizing the provider's usage fields into non-overlapping categories. An accounting model is:

```text
task_cost =
    ordinary_input_price * U
  + cache_write_price * W
  + cache_read_price * R
  + output_cost + cache_storage_cost + auxiliary_call_cost

task_latency =
    scheduling/queue time + critical-path model time
  + tool time + discovery/compaction/fallback overhead
```

Some APIs include cached input within total input; others report write/read categories separately. Normalize before summing. A change can increase total input while lowering newly processed input, or increase hit percentage while making a task slower. Measure both first-token latency and complete-task latency; parallel reviewers make the latter a critical-path quantity.

Longer common prefixes have a marginal cost. Keeping a large parent catalog is attractive when it is already warm and many related calls reuse it. Reducing the catalog is attractive when most tools are never used, prefixes are cold, or context pressure matters. A stable small discovery interface can combine both benefits, at the price of a discovery call and a more complex authorization path.

## B. Searchable case catalog

Date means merge date unless marked as a repository commit or report. A star marks a deep study in section C. Performance figures are source-reported. The primary sources and detailed studies provide the supporting evidence.

### Application integrations

| ID | Project / date / status | Before -> after | Evidence and outcome | Primary |
|---|---|---|---|---|
| CASE-001 * | PrivateGPT; 2026-06-16; Merged | Full timestamp before context -> calendar date at required precision. | Diff verified; performance not reported. | [PR #2271](https://github.com/zylon-ai/private-gpt/pull/2271) |
| CASE-002 * | Nanobot; 2026-07-11; Merged/branch | Transient runtime decoration -> durable inference history plus a separate public projection. | Round-trip design and tests inspected; live performance not reported. | [PR #4891](https://github.com/HKUDS/nanobot/pull/4891) |
| CASE-003 * | Nanobot; 2026-04-04; Merged | Registration order and tail-only marker -> sorted stable/MCP partitions and two boundaries. | Grok median cache ratio unchanged at 0.9999; other trials mixed. | [PR #2722](https://github.com/HKUDS/nanobot/pull/2722) |
| CASE-004 | Nanobot; 2026-05-15; Merged | Cache key hashes growing history -> hashes system plus initial user message. | Diff verified; live benefit not reported; historical key semantics. | [PR #3793](https://github.com/HKUDS/nanobot/pull/3793) |
| CASE-005 | ProjectDiscovery Neo; 2026-04-10; Report | Dynamic prefix and routing -> bundled template, memory, boundary, TTL and affinity changes. | Reported weekly cache rate 7.6% -> 73.7%; bundled rollout, not controlled A/B. | [Engineering post; PromptCachingProcessor.ts, toolSorter.ts, relocateWorkingMemory.ts](https://projectdiscovery.io/blog/how-we-cut-llm-cost-with-prompt-caching) |

### Agent harnesses

| ID | Project / date / status | Before -> after | Evidence and outcome | Primary |
|---|---|---|---|---|
| CASE-006 * | Hermes Agent; 2026-05-14 to 2026-05-21; Merged | New child prompt and narrow schemas -> exact parent prefix plus execution whitelist. | Predecessor single-run review cost $0.331 -> $0.035; merged parity follow-up. | [#25434](https://github.com/NousResearch/hermes-agent/pull/25434), [#29704](https://github.com/NousResearch/hermes-agent/pull/29704) |
| CASE-007 | Hermes Agent; 2026-03-14; Merged | Per-turn recall in system -> transient current-user annotation. | Merged; still changes when that annotation later disappears on replay. | [PR #1201](https://github.com/NousResearch/hermes-agent/pull/1201) |
| CASE-008 | Hermes Agent; 2026-03-09; Merged | Rebuild system at every gateway turn -> persist rendered session snapshot. | Merged diff/tests; controlled performance not reported. | [PR #754](https://github.com/NousResearch/hermes-agent/pull/754) |
| CASE-009 | Qwen Code; 2026-07-04; Merged | Same-model helper clears tools -> preserve parent declarations without execution. | Recorder verifies prefix parity; live-provider benefit not reported. | [PR #6225](https://github.com/QwenLM/qwen-code/pull/6225) |
| CASE-010 | Qwen Code; 2026-06-12; Merged | Dynamic skill list in schema -> constant schema plus later capability reminders. | Merged diff/tests; performance not reported. | [PR #4896](https://github.com/QwenLM/qwen-code/pull/4896) |
| CASE-011 * | Qwen Code; 2026-09-20; Merged | Reveal schemas in top-level tools -> stable search/call bridge through target scheduler. | Live MCP smoke test with cache reads; controlled gain not reported. | [PR #10410](https://github.com/QwenLM/qwen-code/pull/10410) |
| CASE-012 * | Qwen Code; 2026-08-04; Merged | Prune just below high limit -> prune toward half that limit. | 167-result synthetic trace: ~148 -> 14 rewrites; live savings not reported. | [PR #8464](https://github.com/QwenLM/qwen-code/pull/8464) |
| CASE-013 * | Qwen Code; 2026-08-02; Merged | Dedicated cold summarizer -> compatible parent prefix plus task and bounded fallback. | Live uncached input 13,684 -> 1,340; total input increases; Anthropic unresolved. | [PR #8339](https://github.com/QwenLM/qwen-code/pull/8339) |
| CASE-014 | OpenClaw; 2026-02-19; Merged | Per-message IDs in system -> current untrusted user context. | Local prefix-reuse observation; controlled performance not reported. | [PR #20597](https://github.com/openclaw/openclaw/pull/20597) |
| CASE-015 | OpenCode; 2025-12-16; Merged | Plugin-expanded system blocks -> conditional regrouping to fit marker coverage. | Merged diff; performance not reported; head permalink used. | [PR #5550](https://github.com/anomalyco/opencode/pull/5550) |
| CASE-016 | OpenCode; 2026-02-14; Merged | Today's date in websearch description -> current year. | Merged diff; performance not reported. | [PR #13559](https://github.com/anomalyco/opencode/pull/13559) |
| CASE-017 | OpenCode; 2026-03-28 to 2026-04-03; Merged | Working directory in bash schema -> generic wording; later regression repaired. | Two merged repairs grouped; full cross-project reuse not established. | [#19487](https://github.com/anomalyco/opencode/pull/19487), [#20771](https://github.com/anomalyco/opencode/pull/20771) |
| CASE-018 | OpenCode; 2026-04-16; Merged | Azure options omit affinity key -> use existing session ID. | Merged diff; performance not reported; endpoint/version dependent. | [PR #22957](https://github.com/anomalyco/opencode/pull/22957) |
| CASE-019 | Qwen Code; 2026-07-05; Unmerged | Proposed stable dispatcher directly executes target -> rejected for incomplete lifecycle. | Closed unmerged; deny checked, interactive ask could bypass target confirmation. | [PR #6268](https://github.com/QwenLM/qwen-code/pull/6268) |

### Coding agents

| ID | Project / date / status | Before -> after | Evidence and outcome | Primary |
|---|---|---|---|---|
| CASE-020 * | Cline; 2026-08-05; Merged | Anthropic-shaped hints disappear in Bedrock -> emit Converse cachePoint blocks. | Captured wire payload corrected; live savings not reported. | [PR #12928](https://github.com/cline/cline/pull/12928) |
| CASE-021 | OpenAI Codex; 2026-07-14 to 2026-10-20; Merged | Per-thread key -> shared session default -> explicit Session/Custom/Omit routing policy. | Two related merged changes grouped; measured reuse not reported. | [#33035](https://github.com/openai/codex/pull/33035), [#55587](https://github.com/openai/codex/pull/55587) |
| CASE-022 | Roo Code; 2026-02-12; Reverted | Scattered/ignored hints -> centralized system/tool/history boundaries; then SDK rollback. | Merged 2026-02-12; reverted 2026-02-13 with broader migration. | [PR #11426](https://github.com/RooCodeInc/Roo-Code/pull/11426) |
| CASE-023 * | Aider; 2024-09-30; Commit | Warmer aliases normal parameters -> copy before setting one-token cap. | Fixes reported one-token loop; no measured warming benefit. | [commit f2e1e177414b](https://github.com/Aider-AI/aider/commit/f2e1e177414bad2a50fb99b73b06d575f722a690) |
| CASE-024 * | Aider; 2024-08-17 to 2024-10-01; Commit | Query-sensitive maps/default overrides -> policy-aware snapshot reuse and stable keys. | Three related commits grouped; provider benefit is conditional inference. | [bcd6257c](https://github.com/Aider-AI/aider/commit/bcd6257c90cbcd41fa63d1131712f9009de44c1c), [34dc7cc3](https://github.com/Aider-AI/aider/commit/34dc7cc37de0a8de1a7af7b4dca2cb10d01a7903), [8b6b5584](https://github.com/Aider-AI/aider/commit/8b6b5584835edbddcedd7e43daa344a7fa549614) |
| CASE-025 * | SWE-agent; 2025-02-13; Commit | Moving last-N elision -> boundary advances at polling intervals. | Code verified; polling defaults to 1; performance not reported. | [commit b1840d80898d](https://github.com/SWE-agent/SWE-agent/commit/b1840d80898d12cb75cf860b75b29da45d8637bb) |

### Frameworks and adapters

| ID | Project / date / status | Before -> after | Evidence and outcome | Primary |
|---|---|---|---|---|
| CASE-026 * | Vercel AI SDK; 2026-07-02; Merged | Completion-order tool results -> stable assistant-call order in response messages. | Merged diff/test; provider benefit not measured. | [PR #16578](https://github.com/vercel/ai/pull/16578) |
| CASE-027 * | Pydantic AI; 2026-10-08; Merged | Generated explicit-only mode with no boundary -> implicit fallback after mapping. | Caller options preserved; no live measurement. | [PR #10007](https://github.com/pydantic/pydantic-ai/pull/10007) |
| CASE-028 | LangChain; 2026-07-05; Merged | Anthropic cache hints leak to fallback -> copy and sanitize only incompatible routes. | Compatibility repair, not measured reuse gain. | [PR #37867](https://github.com/langchain-ai/langchain/pull/37867) |
| CASE-029 | LangChain; 2026-03-17; Merged | Limited middleware coverage -> automatic caching plus static system/tool boundaries. | Opt-in middleware; content-list caveat; performance not reported. | [PR #35969](https://github.com/langchain-ai/langchain/pull/35969) |
| CASE-030 | LangChain; 2026-04-28; Merged | Naive final-block marker -> skip code-execution-related calls/results and find eligible block. | Boundary correctness repair; performance not reported. | [PR #37057](https://github.com/langchain-ai/langchain/pull/37057) |
| CASE-031 | Pydantic AI; 2026-10-16; Merged | Vertex treated like legacy Bedrock -> use supported automatic cache-control route. | Capability repair; live endpoint benefit not measured. | [PR #10513](https://github.com/pydantic/pydantic-ai/pull/10513) |
| CASE-032 | Pydantic AI; 2026-10-12; Merged | General OpenAI explicit settings leak to Codex -> endpoint-specific capability opt-out. | Avoids unsupported controls; implicit caching remains; no performance result. | [PR #10103](https://github.com/pydantic/pydantic-ai/pull/10103) |
| CASE-033 | Vercel AI SDK; 2025-10-17; Merged | Independent/raw cache hints -> request-wide budget and eligibility validation. | Warnings/drop behavior; no optimal-boundary or performance claim. | [PR #9330](https://github.com/vercel/ai/pull/9330) |
| CASE-034 * | Pydantic AI; 2026-10-08; Merged | Moving tail alone -> provider-aware planner with earlier-tail boundary and shared budget. | Recorded Bedrock fixture reads 7,746 tokens after 12 tool calls; model-specific. | [PR #7560](https://github.com/pydantic/pydantic-ai/pull/7560) |
| CASE-035 | Vercel AI SDK; 2026-10-21; Merged | SDK accepts only 30m TTL -> Responses 12h/prewarm and per-part TTL propagation. | Mock tests only; author explicitly did not verify live API. | [PR #23635](https://github.com/vercel/ai/pull/23635) |

### Historical and enabling cases

The Roo Code centralized-boundary change was merged on 2026-02-12 and removed by the broader SDK rollback on 2026-02-13. That does not demonstrate that its cache strategy failed a benchmark; the rollback affected the larger migration. [Original patch](https://github.com/RooCodeInc/Roo-Code/pull/11426), [merged rollback](https://github.com/RooCodeInc/Roo-Code/pull/11462), [selective follow-up](https://github.com/RooCodeInc/Roo-Code/pull/11463).

Provider-field validation and fallback sanitization are enabling integration repairs. They establish a usable request path or a valid cache-control expression, not a measured increase in reuse. The Neo report is one bundled rollout, so its several components are not counted as separate wins. Its reported 59% saving uses a same-token-volume full-input-price counterfactual rather than a controlled original-versus-patch task comparison. [Neo engineering report](https://projectdiscovery.io/blog/how-we-cut-llm-cost-with-prompt-caching).


## C. Detailed case studies

Each before/after block below is **reconstructed pseudocode**. The interpretation, proposed detector and experiment extend the inspected implementation; they are not claims that those experiments have already been run.

### CASE-001. PrivateGPT: remove unnecessary clock precision from an early prefix

**PrivateGPT | Python | 2026-06-16 | merged.** PR #2271. Code reference: a64f1c9cf088af5d5047126c9099ea4d674cc70c (merge commit).

[Primary](https://github.com/zylon-ai/private-gpt/pull/2271) | [Code 1](https://github.com/zylon-ai/private-gpt/blob/a64f1c9cf088af5d5047126c9099ea4d674cc70c/private_gpt/components/prompts/prompt_builder.py) | [Related 1](https://github.com/zylon-ai/private-gpt/commit/a64f1c9cf088af5d5047126c9099ea4d674cc70c)

**Implementation and causal mechanism.** The merged change replaces a full local ISO datetime in the chat header with its calendar date. That header precedes guidelines and retrieved context. Requests made seconds apart therefore differed early even when their substantive input was unchanged. The maintainer accepted date-level context as sufficient for this use. This is a precision change, not removal of temporal context.

**Reconstructed before:**

```text
header = render_header(local_clock().full_timestamp())
prompt = header + guidelines + retrieved_context + question
```

**Reconstructed after:**

```text
header = render_header(local_clock().calendar_date())
prompt = header + guidelines + retrieved_context + question
```

**When it helps.** The application must need the date but not the time of day. Repeated requests must otherwise share enough content, and must arrive while a compatible cache entry is available. Midnight remains an intentional invalidation boundary.

**Behavior and permissions to preserve.** Keep timezone, calendar rollover, and relative-date interpretation correct. If the task asks whether a deadline has passed within the day, coarsening destroys useful information. In that case keep the precise observation in an appropriate fresh context position and preserve its authority and provenance.

**Tradeoffs.** The patch cannot stabilize changing retrieved passages or a volatile tool catalog. A long common header can still be below a provider minimum. Do not report a gain merely because two rendered strings are now equal.

**Reported outcome and limits.** The PR and pinned code support the mechanism. Cache-hit rate, cost, latency, and task-quality measurements were not reported.

**Recognition signal.** Trace clock functions into prompt templates or tool descriptions, then locate the first differing serialized position across otherwise identical requests. Check the downstream uses of time before choosing precision.

**Smallest useful validation.** Render across two seconds, two hours, midnight, and a timezone boundary; verify the intended equality/inequality. Replay representative date-sensitive questions and compare provider usage on repeated identical substantive inputs.

**Transferable rules:** RULE-001.

### CASE-002. Nanobot: make durable model history reproduce what the model actually saw

**Nanobot | Python | 2026-07-11 | merged into codex/goal-runtime-main; runtime-context module also observed in default-branch history.** PR #4891. Code reference: a40866d34f50d4d325f6a809944e6a5d1296e323 (PR head).

[Primary](https://github.com/HKUDS/nanobot/pull/4891) | [Code 1](https://github.com/HKUDS/nanobot/blob/a40866d34f50d4d325f6a809944e6a5d1296e323/nanobot/runtime_context.py) | [Related 1](https://github.com/HKUDS/nanobot/commit/1a78bc6e5c6cf8784045e5e3087bf55abb927a8b)

**Implementation and causal mechanism.** The old path appended runtime annotations for inference but removed them before saving history. On a later turn, replaying the stored message changed an already processed prefix. The patch introduces optional runtime-context providers, resolves their blocks once per inbound turn, and persists the augmented message. A separate public-history projection removes only the trusted, exact recorded suffix or block sequence. The PR merged into a feature branch; the runtime-context module was also observed later in default-branch history.

**Reconstructed before:**

```text
outbound = add_runtime_context(raw_user_message, read_runtime())
model(history + [outbound])
persist(raw_user_message)  # next replay is different
```

**Reconstructed after:**

```text
blocks = resolve_context_once_for_this_turn()
committed_message, trusted_marker = append_context(raw_user_message, blocks)
persist(committed_message, trusted_marker)
model(history + [committed_message])
public_view = remove_only_matching_trusted_suffix(committed_message, trusted_marker)
```

**When it helps.** The system needs a durable inference transcript distinct from its presentation transcript. All retries and tool continuations of the same inbound turn must use the same snapshot. Import, export, resume, and fork paths must agree on which representation they consume.

**Behavior and permissions to preserve.** Preserve public redaction without rewriting internal history. Untrusted transcript imports must not manufacture trusted markers. Exact matching prevents a forged marker from deleting arbitrary visible text. Forks may intentionally remove context that belongs only to the source conversation; that is a valid new cache boundary.

**Tradeoffs.** Persisted annotations increase context size. Keeping unnecessary runtime data forever can cost more than it saves. Opt-in providers and minimal blocks are part of the design. This repair does not address top-level tool changes.

**Reported outcome and limits.** The author reported 196 focused tests passing. No live-provider performance or broad quality result was reported; those tests were inspected, not rerun here.

**Recognition signal.** Follow one user message from initial render through save/load and the next provider request. A mismatch between the previously emitted message and its replay is decisive evidence. Look for strip, sanitize, normalize, regenerate, or timestamp-injection operations on historical content.

**Smallest useful validation.** Record a complete multi-turn request sequence, restart between turns, and compare all committed model-visible message blocks. Separately test public exports, trusted restoration, untrusted imports, and forks; only then compare cache usage and task cost.

**Transferable rules:** RULE-003, RULE-004.

### CASE-003. Nanobot: deterministic tools plus a boundary that survives catalog churn

**Nanobot | Python | 2026-04-04 | merged.** PR #2722. Code reference: cf56d15bdfb981e52708ee595a11b7bc2a094f7e (merge commit).

[Primary](https://github.com/HKUDS/nanobot/pull/2722) | [Code 1](https://github.com/HKUDS/nanobot/blob/cf56d15bdfb981e52708ee595a11b7bc2a094f7e/nanobot/agent/tools/registry.py) | [Code 2](https://github.com/HKUDS/nanobot/blob/cf56d15bdfb981e52708ee595a11b7bc2a094f7e/nanobot/providers/base.py) | [Related 1](https://github.com/HKUDS/nanobot/commit/cf56d15bdfb981e52708ee595a11b7bc2a094f7e)

**Implementation and causal mechanism.** Tool schemas previously followed registration order, and only the final tool carried a cache marker. The patch orders built-ins first and MCP tools second, sorting each partition by name. Provider adapters mark both the built-in boundary and the tail, deduplicating a coincident final marker. This addresses two different causes: meaningless reordering, and the absence of an explicit reusable boundary before changing external tools.

**Reconstructed before:**

```text
tools = registry.registration_order()
mark(tools[-1])
```

**Reconstructed after:**

```text
tools = sort_by_name(builtins) + sort_by_name(external_tools)
mark(last_builtin_if_any)
mark(last_tool_if_distinct)
```

**When it helps.** Tool names must identify schemas unambiguously, declaration order must not encode an application dependency, and the endpoint must support the selected cache-control form. The stable partition must be large enough to qualify and fit the marker budget.

**Behavior and permissions to preserve.** Preserve schema content, required arguments, tool-name routing, and permission checks. A different order can influence model choices even when the API treats declarations as a set; evaluate tool selection rather than assuming perfect behavioral equivalence.

**Tradeoffs.** If MCP content actually changes, only the preceding stable built-in portion remains equal. The subsequent system and history are not rescued by a marker before the changed tool. If only registration order changes, canonicalization can preserve the complete following prefix.

**Reported outcome and limits.** The author's OpenRouter experiment reported a median cache ratio of 0.9999 both before and after for Grok 4 Fast, with 64 calls per arm. Devstral and Qwen trials were mixed/bimodal. Schema hashes and marker positions became stable, but a performance gain was not established.

**Recognition signal.** Look for asynchronous discovery or map/set iteration feeding the outbound tool array. Trace cache markers after all adapters; application-level sorting is insufficient if a later converter reorders or expands the list.

**Smallest useful validation.** Test identical catalogs registered in different orders, then a true external-schema change. Compare the first differing effective position, marker coverage, cold/warm cache counts, and tool-call correctness. Hold provider routing and interarrival timing constant.

**Transferable rules:** RULE-002, RULE-010.

### CASE-006. Hermes: retain exact parent schemas and restrict child execution separately

**Hermes Agent | Python | 2026-05-14 | merged historical implementation.** PR #25434 with grouped follow-up. Code reference: e02c5a62c580684ac3f5bc5d344b6c6741090cee (PR head, not merge SHA).

[Primary](https://github.com/NousResearch/hermes-agent/pull/25434) | [Code 1](https://github.com/NousResearch/hermes-agent/blob/e02c5a62c580684ac3f5bc5d344b6c6741090cee/run_agent.py) | [Code 2](https://github.com/NousResearch/hermes-agent/blob/e02c5a62c580684ac3f5bc5d344b6c6741090cee/hermes_cli/plugins.py) | [Code 3](https://github.com/NousResearch/hermes-agent/blob/cf2a64c853102de8b952f12f16b4cb6e1d72305b/agent/background_review.py) | [Related 1](https://github.com/NousResearch/hermes-agent/pull/29704) | [Related 2](https://github.com/NousResearch/hermes-agent/pull/17276)

**Implementation and causal mechanism.** A background memory/skill review copied parent history but built a new system prompt and narrowed the declared tools. Both changes preceded the shared history. PR #25434 inherits the rendered prompt, pins prompt-relevant session metadata, and keeps broad declarations while installing a thread-local dispatch whitelist. Follow-up #29704 passes the parent's actual enabled/disabled toolset configuration, repairing the case where a narrowed parent differed from the child's default catalog.

**Reconstructed before:**

```text
child = new_agent(new_system(), memory_skill_schemas)
child.run(parent_history + review_instruction)
```

**Reconstructed after:**

```text
child = new_agent(parent.rendered_system, parent.exact_schema_configuration)
with child_execution_scope(allowed = parent_permissions & review_permissions):
    child.run(parent_history + review_instruction)
# Restore execution scope even on cancellation or error.
```

**When it helps.** The parent and child need compatible model, provider route, configuration, and a warm prefix. Their information-access scopes must permit sharing the same history and schemas. Exact parent configuration matters more than maximizing catalog size.

**Behavior and permissions to preserve.** Every execution route must check the narrowed authority. The historical Codex app-server path bypassed the local dispatch gate, so the implementation retained a different runtime path for the review. In another harness, keep child audit identity distinct even if prompt metadata is inherited; do not blindly copy session identifiers that control storage or authorization.

**Tradeoffs.** Extra visible tools can invite invalid calls and spend additional tokens. A cheaper dedicated model may outperform same-model reuse. A thread-local guard is appropriate only if execution stays within that scope; asynchronous task migration requires a different propagation mechanism.

**Reported outcome and limits.** The predecessor author's single Sonnet 4.5 run reported review cost $0.331 to $0.035 and whole-run cost $0.848 to $0.629. The later merged patch verified parity and dispatch denial; the earlier benchmark was not rerun against its exact merged head. General quality, repeated-run variance, and latency were not reported.

**Recognition signal.** Find child constructors that inherit history but replace system text or tool definitions. Then identify the real execution boundary, including remote executors and indirect tool calls. If it cannot enforce narrower privileges independently of schema exposure, this rule is inapplicable.

**Smallest useful validation.** Compare parent/child serialized prefixes under both default and narrowed parent catalogs. Attempt allowed, denied, nested, cancellation, and cross-thread calls. Measure whole-run cost and review usefulness against both the original child and a smaller-model child.

**Transferable rules:** RULE-005.

### CASE-011. Qwen Code: deferred discovery with a stable bridge and target-aware scheduling

**Qwen Code | TypeScript | 2026-09-20 | merged historical implementation.** PR #10410. Code reference: 13dd4204c24bc0e5fbb8adaa044d08084aa2c8cf (PR head, not merge SHA).

[Primary](https://github.com/QwenLM/qwen-code/pull/10410) | [Code 1](https://github.com/QwenLM/qwen-code/blob/13dd4204c24bc0e5fbb8adaa044d08084aa2c8cf/packages/core/src/tools/tool-call.ts) | [Code 2](https://github.com/QwenLM/qwen-code/blob/13dd4204c24bc0e5fbb8adaa044d08084aa2c8cf/packages/core/src/core/coreToolScheduler.ts) | [Code 3](https://github.com/QwenLM/qwen-code/blob/13dd4204c24bc0e5fbb8adaa044d08084aa2c8cf/packages/core/src/tools/tool-search.ts) | [Code 4](https://github.com/QwenLM/qwen-code/blob/13dd4204c24bc0e5fbb8adaa044d08084aa2c8cf/packages/core/src/tools/tool-registry.ts) | [Code 5](https://github.com/QwenLM/qwen-code/blob/13dd4204c24bc0e5fbb8adaa044d08084aa2c8cf/docs/design/deferred-tool-call-bridge.md)

**Implementation and causal mechanism.** Discovery previously revealed concrete schemas in the next provider tool array. PR #10410 keeps a stable search/call interface and returns discovered schemas in tool-result context. Before scheduling, the bridge resolves the actual tool and arguments; policy, hooks, concurrency, and execution use that target identity. Responses retain the model-facing bridge name and original call ID. Dynamic capability listings are later reminders rather than schema text.

**Reconstructed before:**

```text
result = search_catalog(query)
provider_tools.add(result.schema)
model_calls(result.tool_name, arguments)
```

**Reconstructed after:**

```text
provider_tools = fixed_core_and_bridge
search_result = selected_schema_as_conversation_data
bridge_call = model_calls_bridge(target_name, arguments)
target_request = resolve_and_validate(bridge_call)
normal_scheduler.run(target_request)
reply_with_original_bridge_name_and_call_id()
```

**When it helps.** The model must reliably use the bridge, and runtime validation must replace any per-tool schema constraint lost at the provider boundary. All frontends must enter the same target policy lifecycle. A native provider deferred-tool feature may make a custom bridge unnecessary.

**Behavior and permissions to preserve.** Preserve deny/ask/allow decisions, target-specific confirmations, hooks, subagent exclusions, redaction, cancellation, and call/result pairing. Reject recursion and unavailable targets. The final patch does not implement a separate proof that the model previously saw each schema; do not infer such a ledger from earlier rejected designs.

**Tradeoffs.** First use adds discovery work; generic arguments can produce more invalid calls. Small frequently used catalogs may be better exposed eagerly. The implementation retains an eager fallback when the bridge is unavailable.

**Reported outcome and limits.** A developer live CLI test with a disposable MCP server observed search, one bridged execution, and cache-read continuations. No controlled cost/latency comparison or task-quality benchmark was reported. Rejected PR #6268 illustrates the hazard: its final policy check honored deny, but interactive ask could fall through without target confirmation before direct execution.

**Recognition signal.** Trace tool-search results into setTools, reveal, or registry-to-provider refresh calls. A proposed proxy that calls another tool's execute method directly should trigger a policy-preservation rejection, even if it stabilizes the prompt.

**Smallest useful validation.** Use the same catalog and task with eager, reveal-on-search, native deferred, and bridge variants. Record catalog hashes, discovery calls, invalid arguments, total latency/cost, and target-policy outcomes across interactive, headless, and remote execution paths.

**Transferable rules:** RULE-007.

### CASE-012. Qwen Code: pruning hysteresis creates stable intervals between destructive edits

**Qwen Code | TypeScript | 2026-08-04 | merged historical implementation.** PR #8464. Code reference: efb8e398c0ad2d93f230b1b37253235a3ecbe811 (PR head, not merge SHA).

[Primary](https://github.com/QwenLM/qwen-code/pull/8464) | [Code 1](https://github.com/QwenLM/qwen-code/blob/efb8e398c0ad2d93f230b1b37253235a3ecbe811/packages/core/src/services/microcompaction/microcompact.ts)

**Implementation and causal mechanism.** The old character-budget cleanup stopped as soon as compactable tool output fell below the trigger threshold. A subsequent result immediately pushed it over again, repeatedly replacing older content. The patch keeps the trigger but clears eligible content toward half the threshold. It also corrects which committed results count toward recent-result protection and makes file-residency accounting conservative.

**Reconstructed before:**

```text
if eligible_output_size > high_limit:
    remove_oldest_eligible_until(size <= high_limit)
```

**Reconstructed after:**

```text
if eligible_output_size > high_limit:
    remove_oldest_eligible_until(size <= low_limit)
# low_limit = high_limit / 2 in this implementation
# Otherwise, preserve the committed history exactly.
```

**When it helps.** The gap between high and low limits must exceed normal per-turn growth, and protected content must fit below the target often enough. This is a character budget for selected tool output, not a complete token or context-window bound.

**Behavior and permissions to preserve.** Preserve recent committed results, pending call/result structure, errors and media rules, and memory retention. A partial file read or edit must not be mistaken for proof that a file's full contents remain available after eviction.

**Tradeoffs.** More old output disappears at each event. This can reduce recall or cause rereads. If one turn exceeds the hysteresis gap, or protected content alone exceeds the trigger, consecutive cleanups remain possible. The best watermark is workload-dependent; 50% is a demonstrated implementation choice, not a universal optimum.

**Reported outcome and limits.** A deterministic 167-result workload of approximately 25.5K characters per result went from roughly 148 historical rewrites to 14. The PR's production cohorts motivated the diagnosis; they are not a controlled post-patch comparison. Its projected cache-rate recovery was explicitly unvalidated. A separate final-head CLI experiment used a local prefix-cache simulator: 60 read_file calls produced 44 to 5 rewrites and simulated cache share 30.04% to 88.36%; saturated protection produced 29.1% to 27.9%. These are structural simulation results, not measured provider savings.

**Recognition signal.** Look for prune-to-limit loops executed every turn, with the first request divergence repeatedly occurring in old tool output. A trace can distinguish this from harmless newly appended output. Count mutations independently of request count.

**Smallest useful validation.** Replay a long tool-heavy trace under rolling, periodic, and high/low policies at the same hard context limit. Compare rewrite events, uncached input, rereads, retained facts, task completion, and critical-path latency.

**Transferable rules:** RULE-008.

### CASE-013. Qwen Code: reuse the main prefix for same-model compression, with a cold fallback

**Qwen Code | TypeScript | 2026-08-02 | merged historical implementation.** PR #8339. Code reference: fbf2ee9981bc749f2f8ea3e0be59083ec61476a2 (PR head, not merge SHA).

[Primary](https://github.com/QwenLM/qwen-code/pull/8339) | [Code 1](https://github.com/QwenLM/qwen-code/blob/fbf2ee9981bc749f2f8ea3e0be59083ec61476a2/packages/core/src/services/chatCompressionService.ts) | [Code 2](https://github.com/QwenLM/qwen-code/blob/fbf2ee9981bc749f2f8ea3e0be59083ec61476a2/packages/core/src/core/anthropicContentGenerator/anthropicContentGenerator.ts)

**Implementation and causal mechanism.** The dedicated summarizer used a different system prompt and omitted tools. PR #8339 adds a gated request that retains the main system, tools, and curated history, then appends the summary directive. It has no tool executor, rejects tool calls or invalid snapshots, and falls back once. The final Anthropic branch still caps thinkingBudget at 19,999 under a 20,000 output cap, so exact configuration parity is not established there.

**Reconstructed before:**

```text
summary = dedicated_summary_model(summary_system, no_tools, reduced_history)
```

**Reconstructed after:**

```text
if same_model_and_compatible_history_and_provider:
    result = nonexecuting_request(main_prefix + summary_task)
    summary = valid_snapshot(result) or dedicated_fallback_once()
else:
    summary = dedicated_summary_path()
# Cancellation aborts; it does not start a fallback.
```

**When it helps.** The relevant parent prefix must still be warm. The model, route, media handling, tool declarations, and cache-sensitive settings must match. Compatibility flags are not evidence that a real endpoint reused the history.

**Behavior and permissions to preserve.** No tool call may execute from this path. Validate summary structure and preservation of task-critical facts. Do not replace the normal summarizer unconditionally or swallow cancellation as a retriable error.

**Tradeoffs.** The larger inherited request is costly when cold and may spend reasoning tokens before producing a summary. A failed warm attempt plus fallback can be worse than the original. Reducing thinking to save output may invalidate the very message cache being reused.

**Reported outcome and limits.** One live DashScope-compatible test reported total input 13,684 to 40,548 tokens, cached input 0 to 39,208, and uncached input 13,684 to 1,340. This is a 90.21% uncached-input reduction, not measured total-dollar savings. One source-path recall check passed. Anthropic evidence was simulated, not a live-provider comparison.

**Recognition signal.** Find summarizers that consume a large overlapping transcript under a replacement preamble. Check whether a prefix-preserving nonexecuting mode exists and whether the parent request was recent. Inspect settings at the provider boundary, not only the helper call signature.

**Smallest useful validation.** Compare immediate warm compression, expired/resumed compression, and a cheaper dedicated summarizer. Include the cost of malformed outputs and fallback. With these reported token counts, ignoring writes/output, the candidate input cost is lower only if the cached-token price is below about 31.48% of the ordinary input price; actual endpoint accounting must decide.

**Transferable rules:** RULE-006, RULE-012.

### CASE-020. Cline: cache metadata must become the provider's actual wire format

**Cline | TypeScript | 2026-08-05 | merged.** PR #12928. Code reference: 0a6c3b9abc77bdd0cba0ad16e35eda8f9bccf5ad (PR head).

[Primary](https://github.com/cline/cline/pull/12928) | [Code 1](https://github.com/cline/cline/blob/0a6c3b9abc77bdd0cba0ad16e35eda8f9bccf5ad/sdk/packages/llms/src/providers/ai-sdk.ts) | [Code 2](https://github.com/cline/cline/blob/0a6c3b9abc77bdd0cba0ad16e35eda8f9bccf5ad/sdk/packages/llms/src/providers/routing/bedrock-cache-point.ts) | [Related 1](https://github.com/cline/cline/commit/9b5dcc640528f78d9cac71b566eb52542a83ba45)

**Implementation and causal mechanism.** The Bedrock route carried Anthropic-style cache_control metadata, but its SDK converter emitted Converse requests. The marker was dropped and a stray top-level field could remain. PR #12928 introduces a Bedrock-specific cache dialect and sends all message construction through a route-aware builder. It marks the last user message using providerOptions.bedrock.cachePoint; the adapter emits a cachePoint content block after that message's content.

**Reconstructed before:**

```text
request.provider_options = anthropic_cache_control
wire = bedrock_converse_adapter(request)
# Intended cache boundary is absent from wire content.
```

**Reconstructed after:**

```text
messages = map_messages(request)
if bedrock_cache_supported:
    add_bedrock_cache_point(last_user_message(messages))
wire = bedrock_converse_adapter(messages)
# The boundary appears as a Converse content block.
```

**When it helps.** The selected Bedrock model and route must support caching, the prefix must meet its minimum size, and the content must repeat. Sharing a model family with another endpoint does not imply sharing that endpoint's request grammar.

**Behavior and permissions to preserve.** Keep the existing reasoning/media conversion and provider options intact. A conversation without a user message must remain valid. Guard on endpoint and model support; do not attach this dialect to every OpenAI- or Anthropic-compatible route.

**Tradeoffs.** The correct marker can enable writes that carry a premium, so success still needs reuse. Marking a growing tail does not fix changed system text or tools. A provider manifest advertising caching is insufficient if its converter drops the field.

**Reported outcome and limits.** The PR supplies before/after Converse payloads captured through the real gateway with a stub fetch, plus author-reported tests. It does not report a live-provider cache-hit improvement, cost saving or latency result. The original all-zero cache counters are the developer's diagnosis.

**Recognition signal.** Trace a public cache setting through the routing manifest, framework provider options and final HTTP body. The first divergence is at the adapter boundary: a configured cache marker has no emitted equivalent.

**Smallest useful validation.** Capture actual serialized bodies for supported and unsupported models, last-user and no-user histories, and streaming paths. Then send repeated sufficiently long inputs and verify read/write fields. Do not substitute a mock body assertion for the live test.

**Transferable rules:** RULE-010, RULE-011.

### CASE-023. Aider: cache warming must not mutate the next real request

**Aider | Python | 2024-09-30 | repository_commit_verified; current retention not checked.** commit f2e1e177414b. Code reference: f2e1e177414bad2a50fb99b73b06d575f722a690 (repository commit).

[Primary](https://github.com/Aider-AI/aider/commit/f2e1e177414bad2a50fb99b73b06d575f722a690) | [Code 1](https://github.com/Aider-AI/aider/blob/f2e1e177414bad2a50fb99b73b06d575f722a690/aider/coders/base_coder.py)

**Implementation and causal mechanism.** A warm-up worker set a one-token output cap to refresh the cache cheaply. It reused the main model's mutable parameter dictionary, so its temporary cap leaked into normal generations. The source commit describes repeated one-token outputs causing an infinite-output loop on prefill models. The fix copies the parameter mapping before assigning the warm-up-only cap.

**Reconstructed before:**

```text
warm_options = normal_generation_options
warm_options.output_limit = 1
send_warm_request(prefix, warm_options)
# normal_generation_options has also changed.
```

**Reconstructed after:**

```text
warm_options = copy_parameters(normal_generation_options)
warm_options.output_limit = 1
send_warm_request(prefix, warm_options)
assert normal_generation_options == original_options
```

**When it helps.** The warmer needs different generation controls from the next interactive call. A shallow copy suffices for this top-level mutation, but would not isolate later mutations to nested structures. The same reusable prefix and compatible model configuration must still be retained.

**Behavior and permissions to preserve.** Do not let cache maintenance consume a user's next input, alter persistent generation settings, execute tools, or survive cancellation indefinitely. A warm-up request is auxiliary work and must have separate state and accounting.

**Tradeoffs.** Even a correct warmer spends requests, tokens and rate-limit capacity. Its benefit depends on whether a useful request arrives before expiry. Modern provider-native prewarming is a separate capability with its own cost and support contract; the historical one-token workaround is not universal advice.

**Reported outcome and limits.** The commit verifies the alias-to-copy fix and records the failure mechanism. No quantitative caching, latency or cost benefit of warming was reported. This is an implemented regression repair, not a warming-success benchmark.

**Recognition signal.** Find periodic workers or helper requests that mutate shared options, message arrays or model state. Compare the next normal request to a control sequence with warming disabled.

**Smallest useful validation.** Warm once, then issue a normal generation and assert the original output cap and stop behavior. Force cancellation and repeated timer ticks. Only after state isolation passes should idle intervals and the number of paid but unused warm-ups be benchmarked.

**Transferable rules:** RULE-014.

### CASE-024. Aider: preserve useful repository-map snapshots without ignoring refresh intent

**Aider | Python | 2024-10-01 | repository_commit_verified; current retention not checked.** commits bcd6257c, 34dc7cc3, 8b6b5584. Code reference: 8b6b5584835edbddcedd7e43daa344a7fa549614 (repository commit).

[Primary](https://github.com/Aider-AI/aider/commit/8b6b5584835edbddcedd7e43daa344a7fa549614) | [Code 1](https://github.com/Aider-AI/aider/blob/8b6b5584835edbddcedd7e43daa344a7fa549614/aider/repomap.py) | [Code 2](https://github.com/Aider-AI/aider/blob/34dc7cc37de0a8de1a7af7b4dca2cb10d01a7903/aider/main.py) | [Code 3](https://github.com/Aider-AI/aider/blob/34dc7cc37de0a8de1a7af7b4dca2cb10d01a7903/aider/args.py) | [Related 1](https://github.com/Aider-AI/aider/commit/bcd6257c90cbcd41fa63d1131712f9009de44c1c) | [Related 2](https://github.com/Aider-AI/aider/commit/34dc7cc37de0a8de1a7af7b4dca2cb10d01a7903)

**Implementation and causal mechanism.** The grouped sequence adds repository-map refresh modes, makes caching's default refresh file-oriented while preserving explicit user choices, and later removes query mentions from map-cache keys outside auto mode. File/manual modes can therefore reuse the same rendered map when a new question mentions different symbols. Auto mode retains query-sensitive keys. These are local map-cache changes whose relevance to prompt caching depends on stable emitted map text.

**Reconstructed before:**

```text
map_key = (file_sets, token_budget, query_mentions)
if prompt_caching:
    refresh_policy = files  # overrides an explicit choice
```

**Reconstructed after:**

```text
if prompt_caching and refresh_policy_is_default_auto:
    refresh_policy = files
map_key = (canonical_file_sets, token_budget)
if refresh_policy == auto:
    map_key += query_mentions
map_text = reuse_or_refresh_under_policy(map_key)
```

**When it helps.** A map that does not re-rank for every query must remain useful. File sets, token budget and relevant source versions need correct invalidation. The configured refresh policy determines the permitted freshness/relevance tradeoff.

**Behavior and permissions to preserve.** Preserve explicit always/manual choices and a way to refresh deliberately. Relevant file edits, branch changes and access changes must not remain hidden behind a stable cache key. Do not apply the same key simplification to query-specific retrieval without evaluating relevance.

**Tradeoffs.** Stable maps may include less query-specific information or stale structure. A local memoization hit saves model prefill only when it preserves the serialized prefix, not merely because it avoids computation. The two cache layers must be measured separately.

**Reported outcome and limits.** The source commits establish refresh behavior and key construction; no measured provider hit-rate change, cost savings, map-build speedup or task benchmark was reported. The catalog groups the related August-October 2024 commits as one mechanism.

**Recognition signal.** Look for expensive rendered context placed early in a prompt, with cache keys including query-derived values even when the selected policy is explicitly file- or session-based.

**Smallest useful validation.** Use two questions over an unchanged checkout, then modify a relevant file and switch a revision. Compare rendered map hashes, refresh behavior, model input reuse and code-navigation success. Test explicit always/manual settings as separate contracts.

**Transferable rules:** RULE-009, RULE-004.

### CASE-025. SWE-agent: periodic observation elision instead of a moving last-N boundary

**SWE-agent | Python | 2025-02-13 | repository_commit_verified; implementation also present in inspected current default-branch source.** commit b1840d80898d. Code reference: b1840d80898d12cb75cf860b75b29da45d8637bb (repository commit).

[Primary](https://github.com/SWE-agent/SWE-agent/commit/b1840d80898d12cb75cf860b75b29da45d8637bb) | [Code 1](https://github.com/SWE-agent/SWE-agent/blob/b1840d80898d12cb75cf860b75b29da45d8637bb/sweagent/agent/history_processors.py)

**Implementation and causal mechanism.** LastNObservations originally replaced old observations on every new observation. The introduction commit adds a polling parameter and rounds the omission boundary to a multiple of that interval before subtracting the retained count. The first observation, which carries the task instance, remains intact. Between polling boundaries the omitted subset stays the same, so newly appended observations can extend the existing prefix.

**Reconstructed before:**

```text
cut = observation_count - keep_recent
replace_old_observation_content_before(cut, except_first=True)
```

**Reconstructed after:**

```text
epoch_end = floor(observation_count / polling) * polling
cut = max(0, epoch_end - keep_recent)
replace_old_observation_content_before(cut, except_first=True)
# Configure polling > 1 to obtain stable intervals.
```

**When it helps.** The context window must tolerate the extra observations between boundaries, and the interval must be positive. Default polling remains 1, so the existence of this implementation is not evidence that all SWE-agent runs benefit.

**Behavior and permissions to preserve.** Preserve the initial task observation, message roles, call/result structure, and forced keep/remove tag semantics. Other processors can still change older content and eliminate the expected stable interval.

**Tradeoffs.** Compared with rolling last-N elision, the average retained context increases. A longer polling interval can delay deletion of low-value output or push toward the context limit. The tool-result content still changes at an epoch boundary, so this amortizes cache invalidation rather than eliminating it.

**Reported outcome and limits.** Exact introduction commit b1840d8 and the later documented implementation were inspected. Cached-token, cost, latency and task-success improvements were not reported. The causal result is a boundary that changes less often when polling exceeds one.

**Recognition signal.** Find history processors whose omission index advances with every append. Look for step-dependent placeholders and compare the oldest changed position across a long request sequence.

**Smallest useful validation.** Replay the same observations with polling 1, 4 and 8 under a fixed context limit. Check below-threshold and boundary counts, tags and task preservation; then measure extra input versus fewer writes/prefills and task quality. These interval values are proposed experiments, not recommended defaults.

**Transferable rules:** RULE-008.

### CASE-026. Vercel AI SDK: preserve parallelism while serializing results deterministically

**Vercel AI SDK | TypeScript | 2026-07-02 | merged historical implementation.** PR #16578. Code reference: b3b0492d1b4218acbe66b871cd86af10b92e780d (PR head, not merge SHA).

[Primary](https://github.com/vercel/ai/pull/16578) | [Code 1](https://github.com/vercel/ai/blob/b3b0492d1b4218acbe66b871cd86af10b92e780d/packages/ai/src/generate-text/to-response-messages.ts) | [Code 2](https://github.com/vercel/ai/blob/b3b0492d1b4218acbe66b871cd86af10b92e780d/packages/ai/src/generate-text/to-response-messages.test.ts) | [Related 1](https://github.com/vercel/ai/commit/ecfeb6f7b49acc0a3ae73354f6c72ed077bea495)

**Implementation and causal mechanism.** The response-message converter previously emitted parallel tool results in completion order. The patch records the assistant's tool-call order and sorts result blocks by their matching call IDs. Unknown IDs remain after known IDs in their existing relative order, while non-result positions are preserved. This changes message serialization, not the order in which side-effecting tools execute.

**Reconstructed before:**

```text
for each completed_tool in completion_order:
    results.append(completed_tool.result)
response_history = serialize(results)
```

**Reconstructed after:**

```text
call_order = positions_of_assistant_calls()
results = execute_tools_in_parallel()
response_history = serialize_results_by_call_order(results, call_order)
# Keep non-result parts and stable unknown-ID behavior.
```

**When it helps.** Equivalent requests need the same earlier context, assistant call order, call IDs, and result content. Timing-dependent serialization matters when history is reconstructed, retried or shared. If one completion-order batch is persisted once and replayed unchanged, it already remains stable within that session.

**Behavior and permissions to preserve.** Keep result-to-call pairing exact, preserve errors and mixed content, and never serialize actual tool execution solely to obtain deterministic messages. Do not reorder operations whose order has user-visible meaning.

**Tradeoffs.** Stable ordering cannot overcome different generated call IDs or earlier model output. A snapshot test of the converter establishes deterministic structure, not a provider hit. If a consumer intentionally exposes completion order, its contract must be reviewed separately.

**Reported outcome and limits.** The merged PR includes a regression test forcing tool B's result before tool A's result and expecting assistant-call order in the resulting history. Cache-hit rate, latency, cost and task-quality measurements were not reported.

**Recognition signal.** Look for concurrently produced result arrays passed to a serializer without a stable ordering key. Follow the converted response into the next model request and persistence path; do not assume nondeterministic execution alone is a cache defect.

**Smallest useful validation.** Run the same assistant call sequence under opposite completion timings; compare final histories, mixed blocks, unknown IDs and result pairing. Replay compatible histories to a real provider only after structural equivalence is established.

**Transferable rules:** RULE-016, RULE-003.

### CASE-027. Pydantic AI: avoid explicit-only mode with no actual breakpoint

**Pydantic AI | Python | 2026-10-08 | merged historical implementation.** PR #10007. Code reference: 5118498ed634baa31c2132b8462acbb28e8612b2 (PR head, not merge SHA).

[Primary](https://github.com/pydantic/pydantic-ai/pull/10007) | [Code 1](https://github.com/pydantic/pydantic-ai/blob/5118498ed634baa31c2132b8462acbb28e8612b2/pydantic_ai_slim/pydantic_ai/models/openai.py) | [Code 2](https://github.com/pydantic/pydantic-ai/blob/5118498ed634baa31c2132b8462acbb28e8612b2/pydantic_ai_slim/pydantic_ai/settings.py) | [Related 1](https://github.com/pydantic/pydantic-ai/commit/db506e2ede9295885d8691c91d6c415fc717910b)

**Implementation and causal mechanism.** The unified prefix-only setting translated into explicit-only caching plus an instruction breakpoint. Other request-mapping gates could omit that breakpoint, including server-side continuation or merged system messages, leaving no cache boundary at all. The patch checks the mapped request. If no instruction or user-supplied CachePoint survived, it restores implicit mode only when the options object came from that particular framework translation.

**Reconstructed before:**

```text
settings = translate_prefix_only_setting()
request = map_request_and_apply_instruction_gates(settings)
send(explicit_only_mode, request)  # may contain zero breakpoints
```

**Reconstructed after:**

```text
settings = translate_prefix_only_setting()
request = map_request_and_apply_instruction_gates(settings)
if generated_prefix_only_policy(settings) and not contains_breakpoint(request):
    settings = enable_implicit_fallback(settings)
send(settings, request)
```

**When it helps.** This case concerns the provider/model generation supported by the historical patch. The fallback must be an intended framework policy, and must run after transformations that can suppress boundaries. Checking the final request avoids duplicating a list of gates that can drift.

**Behavior and permissions to preserve.** Explicit caller-provided provider options are preserved even when their values equal the generated defaults. Provenance matters: value equality alone cannot distinguish user intent. Request content and server-side continuation semantics remain intact.

**Tradeoffs.** Fallback can cache conversation content rather than only the static prefix, so it can change write economics. This is not permission to override an explicit caching or retention restriction. The patch's historical TTL assumptions must not be treated as the current universal OpenAI contract.

**Reported outcome and limits.** The merged diff and request-capture regression tests establish explicit-plus-breakpoint, no-boundary fallback, and preserved explicit CachePoint cases. Live-provider hit rates, billed savings, latency and task quality were not reported.

**Recognition signal.** Find combinations of global mode selection and conditional marker insertion. The failed invariant is: an explicit-only request intended to cache must contain at least one supported breakpoint. Trace option origin and all mapper branches.

**Smallest useful validation.** Exercise normal instructions, dynamic/merged instructions, server-side continuation, no instructions, an explicit CachePoint, and an identical-valued caller override. Assert outgoing mode and boundary presence, then measure the newly permitted writes and reads.

**Transferable rules:** RULE-010, RULE-011.

### CASE-034. Pydantic AI: retain an earlier boundary when a wide tool turn outruns lookup

**Pydantic AI | Python | 2026-10-08 | merged historical implementation.** PR #7560. Code reference: 8a4120002e4d571715286e49902f133ca5bfa7ce (PR head, not merge SHA).

[Primary](https://github.com/pydantic/pydantic-ai/pull/7560) | [Code 1](https://github.com/pydantic/pydantic-ai/blob/8a4120002e4d571715286e49902f133ca5bfa7ce/pydantic_ai_slim/pydantic_ai/models/_prompt_cache.py) | [Code 2](https://github.com/pydantic/pydantic-ai/blob/8a4120002e4d571715286e49902f133ca5bfa7ce/pydantic_ai_slim/pydantic_ai/models/__init__.py) | [Code 3](https://github.com/pydantic/pydantic-ai/blob/8a4120002e4d571715286e49902f133ca5bfa7ce/pydantic_ai_slim/pydantic_ai/models/bedrock.py) | [Code 4](https://github.com/pydantic/pydantic-ai/blob/8a4120002e4d571715286e49902f133ca5bfa7ce/pydantic_ai_slim/pydantic_ai/models/anthropic.py) | [Code 5](https://github.com/pydantic/pydantic-ai/blob/8a4120002e4d571715286e49902f133ca5bfa7ce/pydantic_ai_slim/pydantic_ai/settings.py) | [Code 6](https://github.com/pydantic/pydantic-ai/blob/8a4120002e4d571715286e49902f133ca5bfa7ce/pydantic_ai_slim/pydantic_ai/capabilities/caching.py) | [Code 7](https://github.com/pydantic/pydantic-ai/blob/8a4120002e4d571715286e49902f133ca5bfa7ce/tests/models/test_bedrock.py) | [Code 8](https://github.com/pydantic/pydantic-ai/blob/8a4120002e4d571715286e49902f133ca5bfa7ce/tests/models/test_openai_prompt_cache.py) | [Related 1](https://github.com/pydantic/pydantic-ai/commit/5274216031eeceef1523d78e835c34410e13b376)

**Implementation and causal mechanism.** The unified opt-in planner resolves cache settings per provider, respects provider-specific overrides, and coordinates a shared boundary budget. Its most distinctive change concerns a moving message-tail boundary: after a wide parallel-tool turn, an old write may be too far behind the newest boundary for a bounded lookup. Selected manual-boundary paths retain an explicit marker at the previous user-side tail when at least 18 new raw blocks follow it.

**Reconstructed before:**

```text
if message_caching:
    mark(latest_user_tail)
# Previous written tail is found only if backward lookup reaches it.
```

**Reconstructed after:**

```text
if message_caching:
    old_tail = prior_request_user_side_tail()
    if enough_raw_blocks_since(old_tail):
        mark(old_tail)
    mark(latest_user_tail)
allocate_shared_budget(reserve_system_and_tools, prefer_newer_message_points)
```

**When it helps.** The endpoint must use the relevant bounded-lookup behavior, the previous entry must remain live, and message caching must be enabled. Raw block counts and effective lookup positions are not universally interchangeable: the Claude API can group consecutive tool-use/result runs, and the reported failure differed by model.

**Behavior and permissions to preserve.** Keep request text, tool/result pairing and provider-specific overrides unchanged. Preserve the distinction between disabling library-managed caching and disabling all backend caching. Respect a shared marker budget; adding a useful old boundary must not silently crowd out a more valuable required one.

**Tradeoffs.** Another boundary consumes a limited slot and can cause additional writes. The bundled planner also snaps retention to supported tiers, so requested and effective TTL may differ. The historical constant 18 is a provider-specific conservative choice, not a universal rule for every current Anthropic-compatible endpoint.

**Reported outcome and limits.** The inspected Bedrock recorded-test fixture writes 7,746 tokens on the first request and reads 7,746 after 12 parallel calls, with 584 new write tokens. Separately, the author reports a no-extra-boundary probe reading 0 and writing 8,345 on Sonnet 4.5, but says the miss did not reproduce on Sonnet 5. These are repository fixtures and author probes, not runs performed here; no general latency or percentage saving follows.

**Recognition signal.** Trace how far the current boundary moves relative to the previously written tail, using the provider's actual counting rules. A stable prefix with zero reads after unusually wide tool turns is a more specific signal than a low average hit ratio.

**Smallest useful validation.** Hold text and call IDs fixed while varying tool fan-out below, near and above the endpoint's lookup limit. Compare no-extra-boundary and retained-boundary requests, all marker budgets, cache usage and task cost; repeat on each target model/endpoint rather than relying on a shared family name.

**Transferable rules:** RULE-010, RULE-011, RULE-012.

## D. Reusable optimization rulebook

These rules are proposed transfer procedures grounded in the catalog. “Automatic” assumes the stated preconditions are proven. Static recognition is a candidate generator; runtime evidence resolves whether the effective request and provider behavior satisfy the contract. RULE-015 is instrumentation, not a direct optimization.

| Rule | Name | Supporting cases | Automation boundary |
|---|---|---|---|
| RULE-001 | Remove unnecessary volatility from early prompt material | CASE-001, CASE-007, CASE-014, CASE-016, CASE-017, CASE-005 | Automatic detection; automatic patch only for an explicitly redundant value with a known contract; otherwise review. |
| RULE-002 | Canonicalize equivalent tool catalogs and stable partitions | CASE-003, CASE-010 | Often patchable automatically after structural checks; require a small tool-selection regression evaluation. |
| RULE-003 | Replay committed model-visible history exactly | CASE-002, CASE-007, CASE-026 | Detection can be automated; persistence/projection changes require lifecycle review. |
| RULE-004 | Use explicit session snapshots and append meaningful state updates | CASE-008, CASE-010, CASE-002, CASE-024 | Detect automatically; snapshot lifetime and invalidation rules require review. |
| RULE-005 | Separate declared tool schemas from enforced execution permissions | CASE-006 | Architectural change requiring review; not a blind tool-list rewrite. |
| RULE-006 | Share a compatible warm prefix with nonexecuting helpers | CASE-009, CASE-013 | Propose with review and provider-specific live verification. |
| RULE-007 | Keep discovery out of the initial catalog without bypassing target policy | CASE-011, CASE-019, CASE-010 | Detection automatic; implementation requires architectural review. Reject unsafe direct-dispatch shortcuts. |
| RULE-008 | Amortize destructive pruning with periodicity or hysteresis | CASE-012, CASE-025 | Candidate policy patch with bounded parameters; review retention semantics and validate tasks. |
| RULE-009 | Stabilize rendered repository and retrieved-context snapshots | CASE-024 | Deterministic rendering is often automatic; refresh policy requires review. |
| RULE-010 | Write discoverable cache boundaries at stable, eligible positions | CASE-003, CASE-015, CASE-020, CASE-022, CASE-027, CASE-029, CASE-030, CASE-033, CASE-034, CASE-005 | Automatic patch within a tested provider adapter; cross-role restructuring requires review. |
| RULE-011 | Preserve supported cache controls through every adapter layer | CASE-020, CASE-027, CASE-028, CASE-031, CASE-032, CASE-034, CASE-035, CASE-022, CASE-029 | Good automatic patch target when the capability contract and schemas are known. |
| RULE-012 | Match retention and cold-path behavior to measured reuse | CASE-013, CASE-005, CASE-034, CASE-035 | Configuration changes need workload evidence; lifecycle repairs may be automated within a known adapter. |
| RULE-013 | Stabilize cache identity and locality within the correct scope | CASE-004, CASE-018, CASE-005, CASE-021 | Automatic only with an explicit provider contract and known identity scope; otherwise review. |
| RULE-014 | Admit warming and fan-out coordination only when they repay their overhead | CASE-023, CASE-035 | Default abstain; enable only from measured workload economics. |
| RULE-015 | Make cache evidence auditable before selecting a transformation | CASE-003, CASE-012, CASE-013, CASE-005 | Usually automatic instrumentation; interpretation of outcomes still requires workload context. |
| RULE-016 | Serialize independent parallel tool results in a stable semantic order | CASE-026 | Good focused patch candidate at a known message-conversion boundary with pairing and semantics tests. |

### RULE-001. Remove unnecessary volatility from early prompt material

**Supporting cases:** CASE-001, CASE-007, CASE-014, CASE-016, CASE-017, CASE-005.
Evidence roles: CASE-005: Bundled production engineering report; per-component effect not isolated.

**Detection.** Static dataflow plus paired request traces

**Structural signals.** Clock, UUID, request ID, cwd, or external-state values flow into system text or tool descriptions before a large stable body.

**Required preconditions.** Establish which values are factual context, which are instructions, and what precision/freshness each task requires. Other cache compatibility gates must hold.

**Transformation.** Coarsen only unnecessary precision; replace environment-specific tool prose with stable wording; place fresh descriptive observations at an appropriate later position without changing the required authority.

**Why reuse changes.** Moves the first meaningful difference later or reduces how often it occurs.

**Expected effect on cost, latency and context.** Potentially less newly processed input and lower prefill time; context size usually similar. No benefit if a still-earlier field changes.

**Behavioral and permission constraints.** Preserve current facts, timezone, routing metadata and external authorization. A user-role XML label does not retain system authority.

**Minimal experiment.** Render equal substantive requests with changed clock/ID/workdir; locate the first difference; run freshness-sensitive tasks and a live warm/cold pair.

**Counterexamples and reasons to abstain.** Intraday deadlines, rapidly changing policies, tenant-specific system restrictions, or different input before the edited field.

**Automatic patching versus review.** Automatic detection; automatic patch only for an explicitly redundant value with a known contract; otherwise review.

### RULE-002. Canonicalize equivalent tool catalogs and stable partitions

**Supporting cases:** CASE-003, CASE-010.
Evidence roles: CASE-010: Static schema prose / capability updates facet; not catalog sorting.

**Detection.** Both

**Structural signals.** Async registration, set/map iteration, or transient discovery order flows into provider declarations; stable and frequently changing schemas are interleaved.

**Required preconditions.** Catalog identity is set-like, names are unique, order does not encode execution policy, and a canonical order can be applied consistently across requests.

**Transformation.** Sort by a stable identity, preserve schema content, and where useful put stable tools before volatile ones. Keep dynamic availability prose out of a static tool description.

**Why reuse changes.** Equivalent catalogs yield an identical early prefix; a boundary can preserve the stable partition during genuine catalog changes.

**Expected effect on cost, latency and context.** No schema-size reduction; lower repeated prefill only when previous ordering caused misses. Stable partitioning alone cannot preserve the history after a changed schema.

**Behavioral and permission constraints.** Preserve permissions, argument validation and dispatch mappings; model tool-choice behavior can be order-sensitive.

**Minimal experiment.** Permute registration order while keeping content identical, then separately change a schema. Verify final request equality, correct first divergence, tool selection and actual cached input.

**Counterexamples and reasons to abstain.** Provider internally canonicalizes already, schemas truly change each turn, insufficient prefix length, or order carries meaning.

**Automatic patching versus review.** Often patchable automatically after structural checks; require a small tool-selection regression evaluation.

### RULE-003. Replay committed model-visible history exactly

**Supporting cases:** CASE-002, CASE-007, CASE-026.
Evidence roles: CASE-007: Partial repair / replay counterexample; not an implementation of exact persistence; CASE-002: Implementation evidence; CASE-026: Deterministic response serialization facet; not durable history storage.

**Detection.** Both; runtime round-trip evidence is decisive

**Structural signals.** Content emitted on turn t is stripped, regenerated, normalized or augmented differently when replayed on turn t+1; serializers mutate shared historical objects.

**Required preconditions.** The application can distinguish durable inference content from display/export projections and can version their representations.

**Transformation.** Persist the exact augmented content once per inbound turn, reuse it for retries/continuations, and derive public views without rewriting the durable transcript.

**Why reuse changes.** Maintains the processed history as a prefix rather than changing it during save/load.

**Expected effect on cost, latency and context.** Potentially much longer reusable history; context can grow because annotations are retained. Storage and projection complexity increase.

**Behavioral and permission constraints.** Preserve trust labels, media, call/result pairing, privacy redaction, imports and forks. Trusted markers must not be forgeable by transcript text.

**Minimal experiment.** Capture consecutive provider requests before and after restart and compare committed blocks. Test untrusted imports and public exports separately; then measure cost.

**Counterexamples and reasons to abstain.** An earlier message was genuinely wrong and must be corrected; data retention requires deletion; intentional compaction creates a new prefix.

**Automatic patching versus review.** Detection can be automated; persistence/projection changes require lifecycle review.

### RULE-004. Use explicit session snapshots and append meaningful state updates

**Supporting cases:** CASE-008, CASE-010, CASE-002, CASE-024.

**Detection.** Both

**Structural signals.** A new agent object rereads memory, skills, directory listings or environment state and rebuilds an early prompt each user turn.

**Required preconditions.** A defined session or epoch has a stable instruction contract; required updates can be delivered as later state changes or explicit invalidations.

**Transformation.** Persist the rendered initial snapshot; refresh at deliberate boundaries; send meaningful new facts as append-only deltas instead of rewriting the original snapshot.

**Why reuse changes.** Prevents lifecycle reconstruction from silently changing the already processed prefix.

**Expected effect on cost, latency and context.** Improves turn-to-turn and sibling reuse; deltas may add tokens, while excessive freezing may reduce task quality.

**Behavioral and permission constraints.** Never freeze revocations or execution policy. Preserve source versions and freshness expectations; avoid treating missing snapshot data as proof of unchanged context.

**Minimal experiment.** Recreate the agent around stored history, change external memory, and verify which changes appear immediately, as deltas, or at reset. Check model behavior and cache metrics.

**Counterexamples and reasons to abstain.** Every request must reflect a changed higher-priority policy or the snapshot contains information unavailable to the child.

**Automatic patching versus review.** Detect automatically; snapshot lifetime and invalidation rules require review.

### RULE-005. Separate declared tool schemas from enforced execution permissions

**Supporting cases:** CASE-006.

**Detection.** Both plus execution-path audit

**Structural signals.** A child inherits parent history and model but narrows schemas before that history, while the executor already has an independent capability gate.

**Required preconditions.** Child may access the parent context and schema information; every actual execution path enforces the narrower permission intersection.

**Transformation.** Inherit the parent's exact schema configuration and rendered prompt; append the child task; install and reliably clear a child-specific execution restriction.

**Why reuse changes.** Preserves the parent prefix without granting the child broader execution authority.

**Expected effect on cost, latency and context.** Warm child calls can avoid large repeated prefill; larger catalogs and denied tool attempts may increase tokens or latency.

**Behavioral and permission constraints.** Preserve target permissions, remote executor behavior, nested tools, cancellation, concurrency and audit identity. Prompt instructions are not the enforcement boundary.

**Minimal experiment.** Check byte parity under default and narrowed parent configurations; force forbidden calls on all dispatch paths; measure entire parent/child workflow.

**Counterexamples and reasons to abstain.** Child has a smaller information-access scope, executor bypasses local policy, different model, cold prefix, or a cheaper independent child already wins.

**Automatic patching versus review.** Architectural change requiring review; not a blind tool-list rewrite.

### RULE-006. Share a compatible warm prefix with nonexecuting helpers

**Supporting cases:** CASE-009, CASE-013.

**Detection.** Both

**Structural signals.** Summarizers, suggestions or reviewers copy large parent history but replace tools/system at the beginning.

**Required preconditions.** Same compatible model/route/configuration; a likely live prefix; task can be expressed after the common context without losing necessary instruction authority.

**Transformation.** Add a gated helper path that retains common system/tools/history and appends its task. Keep an explicit nonexecuting result consumer and bounded fallback.

**Why reuse changes.** Reuses prefill across workflow stages instead of starting a different prefix for each helper.

**Expected effect on cost, latency and context.** May reduce uncached input despite increasing total input. Cold calls, extra reasoning and fallback can cost more; smaller-model alternatives must be compared.

**Behavioral and permission constraints.** Reject tool calls, validate structured results, preserve task facts, and propagate cancellation. Do not change cache-sensitive thinking settings while assuming message parity.

**Minimal experiment.** Test immediate warm, expired, resumed, different-model and invalid-result conditions. Measure full helper-plus-fallback cost and downstream quality.

**Counterexamples and reasons to abstain.** Distinct mandatory system policy, stripped media, cold parent, model mismatch, or latency dominated by output/reasoning.

**Automatic patching versus review.** Propose with review and provider-specific live verification.

### RULE-007. Keep discovery out of the initial catalog without bypassing target policy

**Supporting cases:** CASE-011, CASE-019, CASE-010.
Evidence roles: CASE-019: Rejected policy-preservation counterexample; CASE-010: Message-based capability updates facet; not a deferred invocation bridge.

**Detection.** Both plus scheduler audit

**Structural signals.** Tool search or skill activation mutates top-level schemas; a proposed generic wrapper directly calls target.execute.

**Required preconditions.** Native deferred tools or a stable bridge are supported; runtime schema validation and target-aware permission lifecycle remain authoritative.

**Transformation.** Prefer native deferred loading when suitable. Otherwise return schemas as later context and unwrap a stable generic invocation before normal scheduling, preserving model-facing response identity.

**Why reuse changes.** Discovery appends context instead of altering the prefix that precedes all history.

**Expected effect on cost, latency and context.** Smaller stable initial context and preserved reuse, offset by search calls, generic-argument errors and routing complexity.

**Behavioral and permission constraints.** Preserve ask/deny/allow, hooks, redaction, subagent exclusions, cancellation, concurrency and IDs; prevent recursive or unavailable targets.

**Minimal experiment.** Compare eager/reveal/native/bridge variants; record tool-array hashes, discovery overhead, invalid arguments and forced policy outcomes across execution surfaces.

**Counterexamples and reasons to abstain.** Small always-used catalogs, weak bridge-following model, omitted target confirmations, or already cache-stable native tool references.

**Automatic patching versus review.** Detection automatic; implementation requires architectural review. Reject unsafe direct-dispatch shortcuts.

### RULE-008. Amortize destructive pruning with periodicity or hysteresis

**Supporting cases:** CASE-012, CASE-025.

**Detection.** Both; long traces are necessary

**Structural signals.** Old observations are replaced every turn, or cleanup stops immediately below its own trigger threshold.

**Required preconditions.** Context headroom permits stable intervals; protected recent facts and call/result pairs can be retained; hard overflow limits remain separate.

**Transformation.** Prune at fixed epochs or cross a high threshold then clear to a lower target. Leave the committed prefix untouched between events.

**Why reuse changes.** Trades fewer cache invalidations against a larger average context or deeper individual evictions.

**Expected effect on cost, latency and context.** May reduce repeated writes/prefill. More retained tokens between events or rereads after eviction can offset gains.

**Behavioral and permission constraints.** Preserve eligibility, pending results, media, durable facts and correct file-residency accounting. Do not delay a mandatory privacy deletion or overflow response.

**Minimal experiment.** Replay rolling, periodic and high/low variants on identical tool traces; measure mutation count, reusable prefix, U/W/R, rereads, task quality and completion latency.

**Counterexamples and reasons to abstain.** One output exceeds the gap, protected content saturates the budget, strict small window, or discarded data is frequently needed.

**Automatic patching versus review.** Candidate policy patch with bounded parameters; review retention semantics and validate tasks.

### RULE-009. Stabilize rendered repository and retrieved-context snapshots

**Supporting cases:** CASE-024.

**Detection.** Both

**Structural signals.** Repository maps or document bundles are recomputed or reordered for unchanged underlying content; irrelevant task text influences a large early map.

**Required preconditions.** Source versions can be tracked and freshness invalidation is reliable; the useful context need not change on every question.

**Transformation.** Cache/version the rendered snapshot, use deterministic ordering, and refresh for relevant file or retrieval changes rather than incidental prompt changes. Place stable read-only material before volatile task context when permitted.

**Why reuse changes.** Keeps useful model context identical across requests; the local content cache matters only because its emitted prefix stabilizes.

**Expected effect on cost, latency and context.** Potential model-prefill savings plus local generation savings; stale maps can reduce success and extra retained context can raise cost.

**Behavioral and permission constraints.** Edits, branch changes, access changes and source deletions must invalidate appropriately. Do not sort ranked retrieval results blindly if ranking affects quality.

**Minimal experiment.** Repeat tasks against unchanged files, then modify a relevant file and switch revisions. Assert prompt stability and timely refresh; evaluate navigation and correctness.

**Counterexamples and reasons to abstain.** Highly task-specific retrieval, rapidly changing working trees, missing invalidation, or arbitrary nonprefix chunks under a strict-prefix engine.

**Automatic patching versus review.** Deterministic rendering is often automatic; refresh policy requires review.

### RULE-010. Write discoverable cache boundaries at stable, eligible positions

**Supporting cases:** CASE-003, CASE-015, CASE-020, CASE-022, CASE-027, CASE-029, CASE-030, CASE-033, CASE-034, CASE-005.
Evidence roles: CASE-022: Historical implementation reverted with broader SDK migration; CASE-005: Bundled production engineering report; per-component effect not isolated.

**Detection.** Both; inspect the final wire representation

**Structural signals.** Only a volatile final block is marked, plugin expansion exceeds marker coverage, markers land on ineligible blocks, or earlier writes fall outside lookup coverage.

**Required preconditions.** A versioned provider contract specifies eligible blocks, minimum length, marker budget, TTL ordering and lookup behavior.

**Transformation.** Allocate boundaries after stable tools/system/shared context and near the growing tail as needed; preserve an earlier useful boundary rather than blindly marking every block.

**Why reuse changes.** Makes unchanged prefixes actual written and discoverable entries instead of merely equal text.

**Expected effect on cost, latency and context.** Potentially more reads and fewer unnecessary writes; extra cache writes may carry a premium. No change to semantic context size is required.

**Behavioral and permission constraints.** Do not flatten roles, media, signed thinking or tool blocks merely to fit a marker heuristic. Respect current provider rules rather than historical magic constants.

**Minimal experiment.** Capture raw serialized blocks and boundary positions for long history, parallel tools and plugins; observe write/read counters on the next request.

**Counterexamples and reasons to abstain.** Implicit-only provider, prefix below minimum, invalid block kind, exhausted marker budget, or no repeated prefix.

**Automatic patching versus review.** Automatic patch within a tested provider adapter; cross-role restructuring requires review.

### RULE-011. Preserve supported cache controls through every adapter layer

**Supporting cases:** CASE-020, CASE-027, CASE-028, CASE-031, CASE-032, CASE-034, CASE-035, CASE-022, CASE-029.
Evidence roles: CASE-022: Historical provider-option placement repair, reverted with broader SDK migration.

**Detection.** Static option dataflow plus wire capture

**Structural signals.** Public settings expose cache TTL/key/control but allowlists, aliases, converters or streaming paths drop or rename it before the provider call.

**Required preconditions.** The endpoint and model version support the field, and the application's requested option is valid for that path.

**Transformation.** Add typed propagation and serialization in all applicable paths; gate on dated capability facts; retain explicit user settings and compatible defaults.

**Why reuse changes.** Repairs cache enrollment or policy that request structure alone cannot activate.

**Expected effect on cost, latency and context.** Can enable caching or retention with no prompt-content change; unsupported fields can instead cause failures or unexpected billing.

**Behavioral and permission constraints.** Streaming and nonstreaming paths, native and compatible APIs, sync/async paths and model aliases must agree. Do not force a field on unsupported models. Preserve explicit caller choices even if their values match generated defaults; track option provenance.

**Minimal experiment.** Assert final outgoing JSON for both modes, explicit overrides and unsupported models; then confirm actual provider cache accounting.

**Counterexamples and reasons to abstain.** The field is intentionally unsupported or obsolete, the provider already applies the desired default, or the miss is caused by content drift.

**Automatic patching versus review.** Good automatic patch target when the capability contract and schemas are known.

### RULE-012. Match retention and cold-path behavior to measured reuse

**Supporting cases:** CASE-013, CASE-005, CASE-034, CASE-035.
Evidence roles: CASE-013: Cold-prefix economic constraint; not a TTL lifecycle implementation; CASE-005: Bundled retention change; component effect not isolated; CASE-034: Provider-specific retention planning and recorded request evidence; CASE-035: Longer TTL/prewarm propagation; no live API verification.

**Detection.** Both plus request-timing data

**Structural signals.** Reuse intervals exceed TTL, fixed defaults ignore long sessions, or explicit cache references survive deletion/expiry or leak across incompatible model configuration.

**Required preconditions.** Supported retention settings, expected reuse timing, correct resource identity and an understood creation/read/storage price model.

**Transformation.** Choose supported retention for measured reuse, honor explicit overrides, and avoid repeatedly writing abandoned prefixes. Gate expensive inherited-prefix paths on credible recency; test expiry and safe fallback.

**Why reuse changes.** Raises availability of eligible prefixes while accounting for retention premiums and cold-path costs.

**Expected effect on cost, latency and context.** Longer retention can reduce rebuilds but increase write/storage charges; warm compaction can lose when the entry is cold.

**Behavioral and permission constraints.** Respect retention policy and user isolation, preserve inline content for fallback, bound retries, and do not reuse a cache with incompatible model/tools/system.

**Minimal experiment.** Test within-TTL, expired, deleted, model-changed and low-reuse cases; include creation, writes, reads, storage and fallback in total cost.

**Counterexamples and reasons to abstain.** One-shot prompts, rare reuse, explicit storage cost exceeds savings, or retention restrictions forbid the option.

**Automatic patching versus review.** Configuration changes need workload evidence; lifecycle repairs may be automated within a known adapter.

### RULE-013. Stabilize cache identity and locality within the correct scope

**Supporting cases:** CASE-004, CASE-018, CASE-005, CASE-021.

**Detection.** Both plus routing observations

**Structural signals.** Cache-routing keys hash the full growing transcript or are regenerated per request; a proxy switches provider/worker despite compatible prefixes.

**Required preconditions.** The endpoint version actually uses the key/route for locality, and the intended grouping respects user/session/trust boundaries.

**Transformation.** Use a stable documented session or content-group identity where appropriate; preserve provider affinity when economically useful; separate request IDs from cache identities.

**Why reuse changes.** Makes compatible requests more likely to reach the same live cache domain. It does not repair content mismatch.

**Expected effect on cost, latency and context.** Potentially more hits; excessive concentration can increase queues or reduce load balancing. Context size is unchanged.

**Behavioral and permission constraints.** Never remove cache salts or broaden confidential sharing just to raise hits. Current OpenAI key semantics differ from older routing fixes.

**Minimal experiment.** Compare same content with stable versus changing keys/routes under fixed load, then a concurrency sweep; inspect hit counts and tail latency.

**Counterexamples and reasons to abstain.** New provider generation ignores key for routing, cache is shared across workers, keys already stable, or locality hurts load balance.

**Automatic patching versus review.** Automatic only with an explicit provider contract and known identity scope; otherwise review.

### RULE-014. Admit warming and fan-out coordination only when they repay their overhead

**Supporting cases:** CASE-023, CASE-035.
Evidence roles: CASE-023: Implemented warming-regression repair; not a quantitative warming benefit; CASE-035: Native prewarm option propagation; profitability not measured.

**Detection.** Runtime timing and usage traces

**Structural signals.** Concurrent children race on a cold prefix or human pauses repeatedly expire it; a timer starts repeated low-output model calls.

**Required preconditions.** Expected future reuse and cache-write visibility are measured; a warm-up request can be constructed without tool execution or history mutation.

**Transformation.** Prefer one naturally required first request when scheduling permits; otherwise bound optional warming by expected reuse, cancellation, and a strict lifetime. Keep it off when baseline reuse is already high.

**Why reuse changes.** Can make an entry available before dependent calls, but adds requests and potentially serial delay.

**Expected effect on cost, latency and context.** Potentially fewer repeated cache writes; extra tokens, requests, rate-limit pressure and critical-path delay can overwhelm savings.

**Behavioral and permission constraints.** A warmer must not consume user input, leave agent state active, execute tools, or survive session cancellation.

**Minimal experiment.** Measure original parallel fan-out versus one-first and explicit-warm variants; vary pause and fan-out size; include p95 task latency and unused-warm cost.

**Counterexamples and reasons to abstain.** Already high reuse, small prefix, low reuse probability, tight latency requirements, rate limits or long generation that consumes TTL.

**Automatic patching versus review.** Default abstain; enable only from measured workload economics.

### RULE-015. Make cache evidence auditable before selecting a transformation

**Supporting cases:** CASE-003, CASE-012, CASE-013, CASE-005.

**Detection.** Instrumentation and source audit

**Structural signals.** A dashboard reports only hit percentage, usage fields are dropped, cache categories are double counted, or benchmark claims mix simulation with live-provider results.

**Required preconditions.** Provider-specific usage semantics and the complete task boundary are known.

**Transformation.** Normalize ordinary/write/read input, retain raw usage, record model/route/config/timestamps, and attribute helper, retry, search and fallback calls to the task.

**Why reuse changes.** This is an enabling diagnostic rule, not a direct cache optimization. It prevents selecting a structurally plausible but economically worse patch.

**Expected effect on cost, latency and context.** No intrinsic prefill reduction; better optimization decisions and reproducible evaluation, with small logging overhead.

**Behavioral and permission constraints.** Store hashes or redacted structural metadata where raw prompts contain private data. Missing counters mean unknown, not zero; streaming terminal usage must be captured.

**Minimal experiment.** Reconcile a small request sequence against provider response fields and billing assumptions; verify partial streams, retries and mixed cached/uncached input.

**Counterexamples and reasons to abstain.** Synthetic prefix similarity alone cannot establish actual residency, cost or latency; model task success cannot be inferred from a usage counter.

**Automatic patching versus review.** Usually automatic instrumentation; interpretation of outcomes still requires workload context.

### RULE-016. Serialize independent parallel tool results in a stable semantic order

**Supporting cases:** CASE-026.

**Detection.** Both

**Structural signals.** Parallel completions are pushed into a shared array and later serialized in completion order; equivalent tool-call histories produce reordered result blocks.

**Required preconditions.** Result order is semantically independent, assistant call order and call IDs are stable, and all other earlier prefix material is compatible.

**Transformation.** Retain parallel execution but order completed result blocks by the originating assistant tool-call sequence. Preserve non-result positions, duplicates and unknown-ID handling deterministically.

**Why reuse changes.** Removes timing-dependent differences when equivalent history is reconstructed, replayed or shared. Appending a batch once and replaying it unchanged was already stable within that session.

**Expected effect on cost, latency and context.** Potentially improves reuse across equivalent reconstructions without reducing context size or serializing tool execution. No gain if earlier call IDs/content differ or replay order was already fixed.

**Behavioral and permission constraints.** Preserve exact call/result association, error outputs, non-result content and any semantically meaningful ordering. Do not reorder side-effect execution.

**Minimal experiment.** Force reversed completion timings for the same call sequence and compare final messages, including unknown IDs and mixed content; then replay with compatible IDs and measure provider usage.

**Counterexamples and reasons to abstain.** Dependent operations, streaming semantics that intentionally expose completion order, randomized earlier call IDs, or immutable already-persisted batches.

**Automatic patching versus review.** Good focused patch candidate at a known message-conversion boundary with pairing and semantics tests.

## E. Transfer opportunities and hypotheses

These are proposed applications of the source patterns. They are not additional implemented successes and are excluded from the catalog count.

### E.1 Resolution of the four starting leads

| Starting lead | Finding | Evidence boundary |
|---|---|---|
| Hermes parent schemas with narrower child execution | Confirmed in CASE-006. Exact parent tool configuration and rendered prompt are inherited; the child dispatch whitelist remains narrower. | Reported cost measurements came from an earlier implementation later salvaged into the merged sequence. |
| Common reviewer context with role-specific suffixes | Confirmed as existing Qwen review architecture. General-purpose reviewers share the system/tool/prelude scaffold and append distinct tasks. | PR #8658 measured the existing behavior; its code change was deterministic Git remote matching, not a new cache implementation. |
| Periodic pruning/compaction | Confirmed by Qwen hysteresis (CASE-012) and SWE-agent's polling implementation described in the catalog. | Fewer history rewrites are demonstrated; broad task-quality and live-provider gains are not established for every policy. |
| Deferred tools and stability | Confirmed by Qwen's reveal-to-bridge change (CASE-011), its rejected predecessor (CASE-019), and native Anthropic deferred tools. | A smaller catalog helps only if discovery and execution preserve useful prefixes and the complete permission lifecycle. |

The Qwen reviewer baseline is a particularly valuable “do nothing” example. The design investigation reported **93.3% cached input across 12 agents and 184 calls**, and estimated that concurrent first-write misses accounted for about **2% of total run input**. It chose not to add warm-up. These are baseline observations, not a before/after speedup. [PR #8658](https://github.com/QwenLM/qwen-code/pull/8658), [pinned design document](https://github.com/QwenLM/qwen-code/blob/92ff0a1363456c55ddee755939da2a14bb7d2678/docs/design/review-cpu-for-tokens.md), [pinned agent runtime](https://github.com/QwenLM/qwen-code/blob/92ff0a1363456c55ddee755939da2a14bb7d2678/packages/core/src/agents/runtime/agent-core.ts).

### E.2 Concrete transfer experiments

| Opportunity | Verified source pattern and plausible target | Why it may transfer | Unverified condition and smallest test |
|---|---|---|---|
| Repair transient recall replay | Combine Hermes's recall relocation (CASE-007) with Nanobot's durable model-history projection (CASE-002). Target a memory-enabled harness that decorates only the current user message. | Moving recall out of system fixes the earliest difference, while persisting the exact decorated turn prevents that difference from returning when the turn becomes historical. | Unknown memory freshness, privacy and storage semantics. Capture three turns plus restart; compare old-message blocks and confirm public redaction. |
| Shared memory-review fork | Transfer Hermes CASE-006 to a same-model memory or maintenance child that receives parent history but narrows schemas. | The copied history becomes reusable if the preceding schema/system remain compatible. | Target code and remote executors must enforce narrower permissions independently. One forbidden-tool test on every real dispatch path is a prerequisite; then benchmark one natural parent/child task. |
| Stable dynamic skills | Transfer Qwen CASE-010 to a plugin system that embeds installed skill names in a tool's description. | Stable schema text can coexist with an up-to-date tail listing and runtime availability checks. | The model may miss newly activated skills or repeatedly receive duplicates. Trigger an activation after a completed turn and verify schema equality, one useful update, and successful invocation. |
| Tool-heavy context cleanup | Transfer Qwen CASE-012 and SWE-agent polling to any rolling last-N observation truncator. | Changes occur at epochs rather than every turn, giving the rewritten prefix time to amortize its cost. | More context or deeper eviction may harm task quality. Replay the same trace at a fixed hard limit and count edits, rereads and retained facts before a live run. |
| Warm compaction | Transfer Qwen CASE-013 to a framework summarizer that replaces the parent system/tools for the same model. | Much of the prefill is already paid if the parent prefix is still live. | Exact settings, output behavior and expiry. Compare immediate, expired and cheaper-model paths; include failed warm attempts and the subsequent task, not just summary usage. |
| Static context plus deliberate refresh | Transfer repository-map snapshotting and Hermes CASE-008 to a RAG assistant that reloads an unchanged document bundle each turn. | Stable rendering preserves a common prefix while source versions give a principled refresh boundary. | Retrieval relevance may be query-specific. Hold source versions fixed, vary questions, then change one relevant source and verify refresh and answer quality. |
| Stable discovery plus branch reuse | Combine CASE-011 with CASE-006 for a large-MCP multi-agent harness. | Children share a small stable interface, while each receives schemas only as needed. | A speculative combination, not demonstrated by the individual cases. Compare eager-parent sharing, native deferred tools and a bridge on the same fan-out workload. |

The target structures in this table are hypotheses, not claims that the current versions of those projects still contain a defect. A target inspection must establish the precondition before generating a patch.

### E.3 Promising unresolved memory-window experiment

Qwen [PR #15924](https://github.com/QwenLM/qwen-code/pull/15924), open at inspection, proposes pinning the start of a memory-extraction window within an epoch instead of repeatedly sliding a last-40-entry window. Its [pinned implementation](https://github.com/QwenLM/qwen-code/blob/e1bb1ac87c0a2cf571658b9cc3fe959a246fbfa0/packages/core/src/memory/extract-window.ts) resets the pinned start on epoch-invalidating events such as compaction, rewind, rewrite or prefix mismatch; the covered-progress cursor advances only after completed extraction.

The source reports eight deterministic extraction runs with **cold bytes 757,886 to 203,464**. This is byte-prefix simulation, not provider KV reuse, billing, or memory quality. The proposed window can grow larger than the old rolling cap. The minimal next experiment is a live extraction replay with facts-to-retain annotations, measuring total input, writes/reads, extracted-fact precision/recall, and the cost of stale context. Keep the extractor's existing permission scope; inheriting the parent's authority is not necessary for a stable extractor prefix.

### E.4 Combinations worth testing

1. **Stable snapshot + exact replay + batched pruning:** create a predictable sequence of context epochs, preserve every message inside an epoch, and make destructive boundaries explicit.
2. **Stable catalog + well-placed boundaries + retention:** first remove meaningless drift, then decide what should be written and kept long enough to pay back. Retention cannot rescue a different prefix.
3. **Shared helper prefix + cache-aware admission:** select inherited same-model context only when recent usage suggests a warm entry and its expected full-task cost beats the dedicated helper.
4. **Deferred tools + target-policy audit:** treat permission-preserving routing as a prerequisite to cache benefit, not a follow-up feature.

These are optimizer hypotheses. The evidence supports their components under stated conditions, not the combined performance.

### E.5 Two adapter proposals worth tracking

Both were open at the 2026-11-05 status check and are excluded from the 35-case catalog.

| Proposal | Inspected mechanism | Remaining question |
|---|---|---|
| [LiteLLM #50071](https://github.com/BerriAI/litellm/pull/50071) | Starts explicit cached content at the beginning of history, rather than a marked middle segment, so prepending cached content does not reorder earlier messages. The proposed end remains the first contiguous marked run, not the last marker anywhere. | Correct conversation ordering, model acceptance, extra write cost and rollout remain unverified. |
| [LiteLLM #42177](https://github.com/BerriAI/litellm/pull/42177) | Keeps cache-metadata-bearing system blocks structured instead of flattening them into a plain Responses instructions string. | Downstream marker acceptance and instruction precedence still require endpoint-specific validation. |

## F. A small first optimizer prototype

### F.1 Start with five constrained transformations

The initial system should produce a patch plus an evidence bundle: the source pattern it recognized, the expected first-divergence change, applicable provider contract, behavioral invariants, and a minimal replay. It should also return “no useful patch” when the preconditions fail. That ability is part of the product.

| Initial rule | Initial target material | Patch scope | Why start here |
|---|---|---|---|
| RULE-001: unnecessary volatility | Historical pre-fix PrivateGPT CASE-001 and OpenCode date/workdir cases | One prompt/tool template plus freshness checks | Clear dataflow and a precise semantic boundary |
| RULE-002: canonical catalogs | Nanobot before CASE-003, with held-out async-registry fixtures | One ordering function and final-request assertions | Easy to recognize; result is falsifiable even if provider gain is zero |
| RULE-003: exact replay | Nanobot before CASE-002, then an independently inspected transient-context target | One rendering/persistence path | Tests a more substantial application invariant without requiring an engine change |
| RULE-011: adapter propagation | Cline before CASE-020 or Vercel AI SDK before CASE-035, with relevant streaming/nonstreaming paths | Typed option propagation or provider-dialect correction | Small code changes can repair an otherwise invisible loss at the API boundary |
| RULE-008: amortized pruning | SWE-agent polling and Qwen before CASE-012 as references | One history-processing policy, preserving hard limits | Covers long-horizon behavior that simple static linting misses |

The first three can share a request-capture harness. The last two need provider-specific and longer-trace fixtures. Keep schema/permission separation, a generic deferred-tool bridge, and automatic warm compaction out of the first automatic patch set. They are valuable later candidates, but require architectural contracts beyond a local AST change.

Use public historical revisions for controlled reconstruction: **PrivateGPT, Nanobot, SWE-agent, and Cline or Vercel AI SDK**. Use the primary links in the catalog or pinned revisions in [the collected case metadata](cases/). Resolve the actual pre-change parent or merge-base; do not assume the displayed base branch tip is the original baseline. Modern project heads may already contain the fix, so assess them for new opportunities or correct abstention, not for reproducing a solved bug.

### F.2 Three-arm evaluation

| Arm | Information and behavior |
|---|---|
| Original | Pinned unmodified code at the pre-change revision |
| General coding agent + checklist | Same base model, task instructions, edit/test budget and tool access; a concise caching checklist and the same dated provider reference |
| Case-library optimizer | The same base coding agent and budget, plus retrieval of case mechanisms, negative examples, preconditions and validation rules |

This isolates the usefulness of the case library more cleanly than comparing different models or giving one arm extra testing budget. Run a second ablation with cases but without preconditions/negative examples if resources permit; that asks whether the safety and applicability knowledge adds value beyond a list of ideas.

Separate three evaluation tracks:

1. **Known-fix reconstruction:** Can the system locate and repair historical defects? This measures engineering competence, not novel transfer. Historical leakage may still exist in the model, so interpret it conservatively.
2. **Held-out transfer:** Exclude the target project and its exact patch sequence from retrieved cases. Keep related mechanisms from other projects. Use independently annotated target opportunities and opportunities that should be rejected.
3. **Current-code abstention:** Include already stable traces, native deferred tools, incompatible models, legitimate fresh policy changes, and workloads where retention or warming costs more. False-positive patches matter.

Do not expose the expected patch or case label in the task prompt. Keep train/reference and evaluation examples separate by project or patch lineage, and report that partition.

### F.3 Measure structure first, economics second, behavior throughout

**Structural evidence:** final request hashes by section, first differing token or block, longest eligible common prefix, historical mutation count, boundary eligibility, parameter preservation, model/route/config identity, and cache-resource lifecycle. Tokenization should use the actual model or provider when possible; byte-prefix simulation is only a proxy.

**Provider evidence:** ordinary input, cache-write input, cache-read input, total input, output/reasoning, auxiliary calls, storage and billed/estimated task cost. Record cache residency conditions, interarrival intervals, cold/warm state, and route. Randomize or isolate runs to prevent one arm from warming another's entries, while keeping the isolation mechanism the same across arms.

**Latency:** per-call TTFT, full-call latency, and complete-task wall time. For fan-out, record p50/p95 and the critical path. A faster prefill is not a faster review if discovery or queueing increases.

**Behavior:** task completion, important fact retention, correct tool selection, argument validity, rereads, fallback frequency, and permission outcomes. Compare request policies and actual executor effects, not only model statements.

Fixed trace replay isolates request construction from changes in model choices. Follow it with closed-loop tasks: real model decisions can change output length, tool calls, and context growth. Both are needed before claiming an end-to-end benefit.

A small initial batch could contain **12-20 independently selected tasks**, with cold/warm repetitions and several long tool traces. This is a proposed pilot size, not a power calculation. Report paired differences and uncertainty rather than a single average. Expand only when the pilot identifies a concrete effect worth estimating more precisely.

### F.4 What would demonstrate library value?

The library-informed arm should improve one or more of these relative to the same general coding agent:

- More valid opportunity detections and fewer harmful or irrelevant edits.
- Higher rate of behavior-preserving patches on held-out projects.
- Better whole-task cost or latency at comparable task quality.
- Faster identification of the true invalidation layer, with fewer speculative edits.
- More correct abstentions on cold prefixes, already working caches, authority conflicts and provider-version mismatches.

A higher hit ratio alone is insufficient. A correct patch that only stabilizes structure should be recorded as such until live economics are measured. None of these three-arm experiments was executed as part of this research deliverable.

## G. Engine-level techniques that support, but do not replace, harness transformations

| Technique | Primary evidence | Relationship to application patches | Boundary |
|---|---|---|---|
| vLLM automatic prefix caching | [Prefix-cache design](https://docs.vllm.ai/en/latest/design/prefix_caching/) | Blocks depend on preceding-prefix identity, token IDs and additional context hashes. Stabilizing earlier request content can expose more reusable blocks. | Does not imply arbitrary later chunks are reusable when their preceding context differs. Block granularity and engine version matter. |
| Cache-aware worker selection | [SGLang cache-aware policy source](https://github.com/sgl-project/sglang/blob/main/sgl-model-gateway/src/policies/cache_aware.rs), [Preble](https://arxiv.org/abs/2407.00023) | A stable application prefix has more value when requests reach a worker holding it. Prefix locality can be coordinated with load balancing. | More affinity can create queues. A harness-only patch cannot guarantee worker residency, eviction behavior or scheduler policy. |
| Nonprefix chunk reuse | [LMCache CacheBlend](https://docs.lmcache.ai/kv_cache_optimizations/cacheblend.html) | Selective recomputation can enable a different reuse model for reordered or combined chunks, potentially benefiting RAG. | Requires a supported engine integration and model/backend version; do not promise this from ordinary prompt rearrangement. Quality and end-to-end performance need separate evaluation. |
| Trust-scoped cache identity | [vLLM security guidance, v0.30.0](https://docs.vllm.ai/en/v0.30.0/usage/security/) | A stable cache salt can group authorized requests while preserving intended separation. | Removing isolation to manufacture hits is not a valid harness optimization. Preserve the user's trust boundaries. |

These supporting implementations are not added to the application-case count. They clarify the contract under which the application patterns can pay off.

## H. Papers, artifacts, and research trail

### H.1 CacheLint

Reference: **“Silent and Costly: Characterizing and Detecting Prompt-Caching Mis-Integration in LLM Agents,” [arXiv:2610.34817](https://arxiv.org/abs/2610.34817)**, October 2026.

The paper reports a **120-PR defect corpus across 10 agents** and a detector combining static extraction with capability knowledge and model-assisted checks. Its capability snapshot is dated **2026-05-10**; implicit-only caching and multi-snapshot defects limit its coverage. It reports **32 true findings in 571 repositories**, with **21 confirmed and 18 fixed** at publication. These are paper-reported results, not independently reproduced here.

The CacheLint corpus itself is not redistributed in this repository; `knowledge/rq2/build_cachelint.py` documents how to rebuild the RQ2 comparison metadata from the authors' `pr_defects.jsonl` artifact. PrivateGPT CASE-001, the motivating patch, was inspected directly.

**Interpretation for the optimizer:** capability-aware static checks are useful, but history mutation, cross-agent parity and retention economics require traces or multiple snapshots. Preserve a dated provider oracle and do not treat the paper's corpus as an already verified local benchmark.

### H.2 Don't Break the Cache

Verified reference: [arXiv:2601.06007v2](https://arxiv.org/html/2601.06007v2), submitted 2026-01-09 and revised 2026-01-31. The study uses DeepResearchBench agent sessions with long system prompts and compares caching strategies across providers. Its cache-disabled baseline inserts a random UUID before the system; other controls insert randomness after the system and tool results. Performance figures belong to that workload and those controls, not to every harness.

**Causal caveat:** under strict prefix matching, a fresh UUID immediately after the system already prevents reuse of everything later. Additional UUIDs after tool results do not cleanly isolate the marginal effect of caching those results. This is this report's interpretation of the experimental construction. Do not turn it into a rule to avoid caching tool results, or insert random UUIDs into production. New tool output appended to the conversation and mutation of an old tool output are different operations.

A linked, reusable experiment repository or raw run dataset was not located in the inspected article links. Framework references are useful leads but are not the authors' experiment artifact.

### H.3 Search scope and method

Research was conducted on **2026-11-05**. Broad web discovery was followed by primary GitHub PR/commit/file inspection, author engineering posts, official framework/provider documentation, and the two papers. Search phrases combined project names with `prompt cache`, `prefix cache`, `cache invalidation`, `stable prefix`, `tool schema`, `subagent`, `compaction`, `history pruning`, `cache_control`, `prompt_cache_key`, and cached-token fields. GitHub issue/PR search and linked follow-up fixes were used to distinguish implemented changes from proposals.

Projects searched included Hermes Agent, OpenClaw, OpenCode, Qwen Code, PrivateGPT, Nanobot, Cline, Roo Code, Aider, Goose, OpenHands, SWE-agent, AutoGPT, public Claude Code/Codex materials, LangChain/LangGraph, Pydantic AI, Strands, Vercel AI SDK, OpenAI Agents SDK, and LiteLLM. Inclusion in this search scope is not a claim that every project yielded an accepted case. The catalog is the authoritative set of included implementations.

For strong cases, the audit inspected the relevant diff and pinned source, plus tests and discussion where available. Separate PRs in one repair sequence are grouped when they fix the same mechanism; independent implementations remain separate. A report of several changes bundled into one rollout is one case, not several independent benchmark wins. Historical merge status is recorded without claiming installed behavior.

### H.4 Coverage gaps and unresolved leads

- Most public patches report no controlled task-level cost, latency, or quality experiment. Structural evidence is much more common.
- Open-source Python and TypeScript harnesses dominate the accessible cases. Closed products expose fewer diffs and often publish only aggregate engineering claims.
- Dynamic retrieved memories and multi-stage workflows have strong mechanisms but fewer public controlled evaluations than adapter and marker fixes.
- Provider routing, backend eviction and cache contents are usually opaque. Similar prefixes do not reveal actual residency.
- Multi-provider aliasing and current-model semantics change quickly; historical provider rules in a source must be revalidated before implementation.
- Qwen CASE-013 still needs real Anthropic validation under its changed thinking budget. The memory-window proposal remains an experiment.
- Hermes [issue #13631](https://github.com/NousResearch/hermes-agent/issues/13631) reports additional Honcho/memory prefix mutation. The earlier recall relocation does not prove every later memory path was fixed.
- Qwen [#6420](https://github.com/QwenLM/qwen-code/pull/6420) moves reminders but retains schema refresh. It is a partial repair, not proof that dynamic tool discovery became cache-neutral.
- Closed-unmerged proposals and open experiments were not reclassified as shipped features. The catalog explicitly includes one rejected dispatcher because it provides a concrete permission counterexample.
- The audit does not prove that no later revert exists for every historical commit. Follow-up regressions discovered during inspection are recorded; current installation behavior still requires checkout/version testing.

### H.5 Reusable artifacts delivered

- This document contains the original survey, case studies, rules and prototype proposal. Sections E and F describe research directions at the time of the survey. See the [root README](../README.md) for the current HOpt workflow.
- [Collected cases](cases/) contain metadata and, where available, upstream diffs.
- [Rulebook](rulebook.json) contains the structured rules used by HOpt.

Useful external artifacts include the pinned source/test links in the catalog, [SWE-agent history processors](https://github.com/SWE-agent/SWE-agent/blob/main/sweagent/agent/history_processors.py), the [Qwen cache simulator verification discussion](https://github.com/QwenLM/qwen-code/pull/8464#issuecomment-5179644100), and the papers and artifact page above. Simulator descriptions are reproducibility leads; their code and run archives were not assumed to be available merely because a comment reported results.
