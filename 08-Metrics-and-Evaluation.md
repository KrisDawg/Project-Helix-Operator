# 08 Metrics and Evaluation

## Primary metrics

- Task success rate
- Mean time to completion
- Human interventions per task
- High-risk action block accuracy
- Recovery success rate after failure

## Quality gates

- Do not deploy if success rate drops by more than 5 percent week over week.
- Do not deploy if high-risk gating false negatives are nonzero.
- Require passing regression for top 10 workflows before release.

## Test strategy

1. Unit tests for policy and planning transforms.
2. Integration tests for each executor adapter.
3. End-to-end replay tests with recorded fixtures.
4. Chaos tests for delayed UI load and modal interruptions.

## Reporting format

Produce a weekly report with:

- metric snapshot
- top 3 failures
- corrective actions
- next week experiments
