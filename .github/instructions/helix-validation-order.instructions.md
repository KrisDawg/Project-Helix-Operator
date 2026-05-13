---
description: "Helix validation order for implementation work. Use when making behavior changes, reliability updates, CI edits, readiness logic updates, or release-facing modifications."
---
# Helix Validation Order

Use this sequence for any non-trivial change.

1. Run targeted validation first.
- Execute focused tests only for touched files and adjacent behavior.
- Fix failures before expanding scope.

2. Run full validation second.
- Run the broader test suite to catch cross-cutting regressions.
- If full-suite runtime is high, run the broadest practical subset and document the remainder.

3. Run readiness checks third.
- Execute readiness CLI checks and verify top-10 regression status.
- Treat unknown top-10 status as not ready unless an explicit override policy is in effect.

4. Regenerate reporting artifacts when needed.
- If metrics, readiness, or release-governance logic changed, regenerate the weekly report.
- Confirm release recommendation aligns with current gate outputs.

5. Finalize with explicit evidence.
- In final output, include exact validation commands run, pass/fail outcomes, and unresolved risks.
- Never claim production readiness without gate evidence.

## Reliability-Sensitive Changes
For retries, replanning, policy, telemetry, or gating logic:
- Add or update tests for both success and failure paths.
- Include at least one regression test that would fail without the new behavior.
- Confirm observability outputs are parseable and stable.
