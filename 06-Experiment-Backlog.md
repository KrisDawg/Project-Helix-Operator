# 06 Experiment Backlog

## Experiment 1: Element targeting strategy

Question: Which approach is most stable across UI changes?

Variants:

- DOM selectors only
- Accessibility tree first
- Vision plus OCR fallback

Metric: task success rate across 20 UI variations.

## Experiment 2: Replan threshold

Question: When should the planner replan instead of retry?

Variants:

- replan after first failure
- replan after second failure
- confidence-based trigger

Metric: completion time and failure count.

## Experiment 3: Approval friction

Question: What checkpoint strategy balances speed and safety?

Variants:

- approve all medium and high risk
- approve only high risk
- adaptive approvals by domain

Metric: operator time cost and risk event rate.

## Experiment 4: Memory usefulness

Question: Does persistent task memory improve repeat performance?

Variants:

- no memory
- short memory window
- persistent structured memory

Metric: rerun success and mean time to completion.

## Decision rules for closure

- Minimum sample: 100 runs per variant unless safety concerns force early stop.
- Safety override: immediately reject any variant that increases high-risk false negatives above zero.
- Reliability gate: reject any variant that causes more than 5 percent week-over-week success-rate degradation.
- Tie-breaker: if success rate is tied within 1 percent, choose lower mean time to completion.

## Required evidence per experiment

- Variant-level summary table with run count, success rate, and mean completion time.
- One-week trend snapshot showing stability, not only point-in-time wins.
- Recommendation record with winner (or defer) and rollback condition.
