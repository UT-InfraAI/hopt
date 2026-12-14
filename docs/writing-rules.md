# Write a cache optimization rule

A rule gives an investigator a pattern to look for, the conditions under which a change is useful, and a way to challenge it. [The rulebook](../knowledge/rulebook.json) feeds [the detection prompt](../hopt/prompts.py). A matching pattern still needs source evidence and a test.

## Start with a counterexample

Suppose the system prompt changes because the request builder reads the clock on each turn. The [example harness](../examples/quickstart.py) labels that value as the session start. Keeping it constant corrects the timestamp. A scheduling assistant that uses the current time to interpret “in ten minutes” needs fresh information. The same transformation could break that assistant.

Before proposing a new rule, check whether an existing rule covers the mechanism. This example belongs under RULE-001.

## Draft an entry

Copy the shape of a nearby rule in a local branch. Write the trigger in terms of the final request that reaches the provider.

| Fields | What to specify |
| --- | --- |
| `id`, `name`, `detection_mode` | A unique RULE number, an action and the observations needed to detect it |
| `signals`, `preconditions` | Where a repeated prefix changes and when the change matters |
| `transformation`, `mechanism` | What the harness should do differently and why that affects reuse |
| `constraints`, `counterexamples` | Behavior, instruction authority and freshness requirements that must survive |
| `expected_effect`, `minimal_validation` | A falsifiable prediction, a paired workload and a case where the benefit could disappear |
| `automation` | Which steps can run automatically and which require human review |
| `supporting_case_ids`, `supporting_sources` | Links to the public cases that informed the rule |

Keep the source lists in sync with [case metadata](../knowledge/cases/). Use `evidence_roles` when a case supports only part of the rule, documents a negative result or has a known limitation. Update `rule_count` and `case_count` when adding entries.

## Check the change

1. Add a small synthetic test for the trigger and a second test for the counterexample. [Prefix tests](../tests/test_prefix.py) show how to construct request bodies.
2. Run `python3 -m pytest tests/test_prefix.py tests/test_knowledge.py tests/test_blind.py`. Check that the target repository's sources are withheld from its evaluation view.
3. Describe what the offline check establishes. If provider behavior is untested, leave the expected effect as a prediction.

Keep private traces, credentials and downloaded upstream diffs out of the repository. See [Contributing](../CONTRIBUTING.md) for the full test commands.
