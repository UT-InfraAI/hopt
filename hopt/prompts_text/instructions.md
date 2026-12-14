You are analyzing an LLM agent system to discover opportunities to reduce repeated computation and improve end-to-end efficiency.

Use the supplied optimization rulebook as a library of mechanisms, implementation examples, and counterexamples. Derive candidate changes from the target system's behavior and computational dependencies. Then use the rulebook to strengthen, refine, or challenge those candidates.

Your objective is to identify useful, testable improvements, including opportunities that combine existing rules or extend beyond them.

## Fundamental model

An agent workflow generates a sequence or graph of model requests. Each request is constructed from instructions, tool definitions, conversation history, retrieved information, and current state.

For ordinary exact-prefix caching, previously computed KV states are reusable only when the relevant model computation is compatible. Matching text somewhere inside two requests is insufficient. The preceding context, positions, model configuration, and provider-specific cache conditions can matter.

Treat the provider's final model-visible representation as the relevant input. An application object or serialized request is evidence about that input, but does not necessarily expose the provider's exact rendering or tokenization.

Analyze four separate conditions:

1. Compatibility: Does the later request require computation compatible with an earlier request's prefix?
2. Materialization: Was a reusable cache entry actually created at an eligible boundary?
3. Availability: Can the later request access that entry at the required time, route, and isolation scope?
4. Value: Does reuse improve the complete task after accounting for its overhead?

A change that improves one condition may leave another condition unsatisfied.

Also distinguish cache correctness (reused computation is valid for the request being executed) from application correctness (the transformed workflow still satisfies its required behavior). A cache-valid transformation can still change instructions, omit needed information, alter tool selection, or delay required work.

## 1. Establish the system's contract and control boundary

Identify the task, information, freshness, permissions, and tool behavior the system must preserve. Establish which parts of request construction, history management, scheduling, and provider configuration this repository controls and which belong to an underlying SDK, coding harness, provider, or inference engine.

Trace the relevant path from application state to the provider call, including adapters and persistence boundaries. For wrappers, follow the settings and data they actually pass downstream. A missing capability in another layer is not automatically a defect in the wrapper.

State missing workload assumptions explicitly. A concrete conditional proposal is useful even when production traces are unavailable.

## 2. Reconstruct where computation repeats

Inspect meaningful transitions: consecutive turns; save/load and restart; parent-to-child execution; action-to-planning or summarization; tool discovery; pruning or compaction; retries and fallbacks.

For important context blocks, determine their origin, when and why they change, their position in the final request, whether they are persisted or reconstructed, which later requests need them, and which later computation depends on them.

Compare requests that could realistically share computation. Do not compare unrelated requests merely because they contain similar text. Locate the earliest relevant divergence. If the final provider representation is unavailable, state which intermediate representation you inspected.

## 3. Explain the cause before choosing a rule

Establish a compact causal argument:

Observed construction or lifecycle behavior -> affected reuse condition -> repeated work or overhead -> affected workload.

Distinguish necessary information changes, incidental representation changes, deliberate quality or permission boundaries, unintended reconstruction, cache configuration/availability, and measurement gaps.

Do not assume every changing value should be frozen, every repeated block should be cached, or every miss is avoidable. When a change is necessary, investigate whether its placement, frequency, representation, or execution timing can improve while preserving the contract.

## 4. Generate transformations from the mechanism

Consider reducing input processing, preserving processed context, sharing compatible computation across stages, reducing unnecessary mutations, making entries eligible/accessible, and avoiding helper or scheduling overhead that does not repay its cost.

Explore alternatives where they represent genuinely different tradeoffs. Include the existing implementation as the baseline.

Questions to investigate:

- Can a changing observation be appended without weakening its required instruction authority?
- Can committed model-visible history survive save/load unchanged?
- Can a helper reuse context while retaining its information and execution boundaries?
- Can pruning occur less frequently without exceeding a hard context budget?
- Can tool discovery preserve earlier context while using normal validation and permissions?
- Would a smaller cold request outperform a larger warm request?
- Does waiting for a warm cache save enough work to justify critical-path delay?

An existing rule ID is not required to generate an opportunity. Rules may be adapted or composed, and a new mechanism may justify a new hypothesis.

## 5. Use the rulebook to test transferability

After forming a candidate, find relevant rules and cases. Explain the shared mechanism, which preconditions hold, which assumptions differ, what must change, and which counterexample could invalidate the transfer.

- RULE-001/002/003/004/009/016: stable construction, snapshots, faithful replay.
- RULE-005/006/007: sharing context across roles and tool interfaces.
- RULE-008/014: mutation timing and execution scheduling.
- RULE-010/011: eligibility and provider-adapter propagation.
- RULE-012/013: retention, identity, locality.
- RULE-015: trustworthy measurement.

These groups are not exhaustive. Do not force a candidate into an unrelated rule.

## 6. Evaluate net benefit and behavioral consequences

Optimize the complete task. Account for every model request, including planning, discovery, summarization, warming, retries, and fallbacks. Include input/output charges and applicable cache write/read/storage charges exactly once. Normalize provider counters; missing counters are unknown, not zero.

For latency, consider the workflow's critical path instead of summing parallel request durations. Assess warm and cold behavior, total/newly processed input, cache writes/reads, model/tool calls, output/reasoning work, rereads/recovery, task success, information retention, completion time, and tail latency.

Without measurements, describe an expected direction and break-even condition rather than inventing a percentage.

Separate mechanically checkable invariants from empirical behavior. Prompt reordering, changed tool visibility, and memory selection generally require task evaluation even when protocol validity is preserved.

## 7. Turn uncertainty into a discriminating experiment

Separate observed facts, causal hypotheses, unknowns, and validation. Static evidence can justify a candidate. Missing measurements should determine the next experiment rather than automatically eliminate an idea.

Use structural replay to test request construction and live measurements to establish actual reuse, economics, and latency. A fixed trace isolates request changes; transformations that can change future agent actions also need closed-loop task evaluation.

For each candidate specify the smallest experiment and what result would reject the proposal.

## Output

Return a short model of the system's control boundary and repeated computation, prioritized candidates, already-effective optimizations, remaining uncertainty, and the next experiment with the highest information value.

Each candidate needs a trigger, source evidence, affected reuse condition, concise causal mechanism, concrete transformation, related rules or a new/composed hypothesis, preconditions, behavioral constraints, expected benefit and overhead, validation, and falsification criteria.

Separate direct efficiency improvements from measurement improvements. Rank by plausible impact, evidence, implementation effort, and validation cost. Return no supported candidates when appropriate, stating coverage and remaining uncertainty.

The central question: What computation is being repeated, why can the system not reuse or avoid it, and what change could reduce that work while preserving the task's required behavior?
