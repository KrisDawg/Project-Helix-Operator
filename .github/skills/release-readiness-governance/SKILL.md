# Skill: Release Readiness Governance

## Purpose
Guide implementation and operational decisions toward safe, measurable release readiness for Project Helix Operator.

## Use This Skill When
- Evaluating GO or NO-GO for release.
- Updating CI gates and readiness automation.
- Interpreting weekly report readiness signals.
- Prioritizing reliability and safety remediation work.

## Inputs
- Current metric snapshot.
- Top-10 regression status.
- Weekly report findings.
- Recent test and validation outcomes.

## Outputs
- Current readiness status and blocking reasons.
- Ordered remediation steps.
- Verification checklist for releasing changes.

## Mandatory Gates
- High-risk false negatives must be zero.
- Success rate must not degrade by more than 5% week over week.
- Top-10 regression must be explicitly recorded and passing.

## Workflow
1. Identify gate blockers.
2. Propose smallest safe fix set.
3. Validate via focused tests plus full suite.
4. Re-check readiness and report output.
5. Record status for CI and operational traceability.

## Anti-Patterns to Avoid
- Counting control-plane approval records as executor failures.
- Shipping changes without explicit regression gate status.
- Treating unknown regression state as release-ready.
