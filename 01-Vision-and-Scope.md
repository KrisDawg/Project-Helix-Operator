# 01 Vision and Scope

## Vision

Create a trustworthy desktop co-operator that can perform repetitive computer tasks with strong safety controls and measurable reliability.

## In scope

- Browser workflow automation.
- Desktop UI flow automation for predictable apps.
- Multi-step task planning and execution.
- Checkpointed state and resumable jobs.
- Human approval for risky actions.

## Out of scope

- Fully unsupervised control of financial or legal actions.
- Credential harvesting or stealth operation.
- Unauthorized access to accounts or systems.
- Claims of universal human-level general intelligence.

## User stories

1. As an operator, I can define a task once and replay it reliably.
2. As an operator, I can pause, approve, or reject risky steps.
3. As an operator, I can inspect action logs and failures quickly.
4. As an operator, I can improve success rates through experiments.

## Non-functional goals

- Safety: no high-risk action without policy check.
- Reliability: clear retries and fallback paths.
- Auditability: every action logged and attributable.
- Maintainability: modular tools with bounded responsibilities.
