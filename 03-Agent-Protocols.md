# 03 Agent Protocols

## Protocol A: Task intake

1. Restate objective in one sentence.
2. Extract hard constraints.
3. Identify required credentials and tools.
4. Refuse execution if policy requirements are missing.

## Protocol B: Step planning

1. Produce short step list.
2. Mark each step as low, medium, or high risk.
3. Attach expected evidence for success.
4. Define rollback for each high-risk step.

## Protocol C: Execution gating

- Low risk: execute automatically.
- Medium risk: execute with checkpoint logging.
- High risk: require explicit human approval.

## Protocol D: Error recovery

1. Retry once with same parameters.
2. Retry once with safe alternate strategy.
3. Stop and escalate with failure summary.
4. Save checkpoint for resume.

## Protocol E: Completion

1. Verify objective output.
2. Summarize actions taken.
3. Report unresolved issues.
4. Store reusable task template.
