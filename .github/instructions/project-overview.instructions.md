# Project Helix Operator Overview

## Mission
Project Helix Operator builds a trustworthy, semi-autonomous Windows desktop co-operator that combines LLM planning with deterministic tool execution.

## Core Objective
Automate repetitive browser and desktop workflows with strong safety controls, explicit risk gates, and auditable outcomes.

## What Success Looks Like
- Reliable replay of multi-step tasks.
- Human approvals for high-risk actions.
- Resume and recovery from checkpoints.
- Clear weekly readiness decisions (GO or NO-GO).
- Full audit trail for operational and incident review.

## In Scope
- Browser automation.
- Desktop UI automation for predictable apps.
- LLM planning and constrained replanning.
- Policy gating, approval workflow, and governance controls.
- Metrics, reporting, dashboard visibility, and experiment-driven tuning.

## Out of Scope
- Credential harvesting or stealth automation.
- Bypassing platform terms, training, or attestation systems.
- Unsupervised payments, legal submissions, or account deletion.
- Unrestricted shell execution outside allowlisted commands.

## Guardrails
- Safety before autonomy.
- Deterministic execution before broad intelligence.
- Local-first, auditable logging for all actions.
- Human-on-the-loop for high-risk operations.

## Architecture Contract
The project is organized into layered modules. New code should align to the existing architecture in .github/AGENTS.md and avoid cross-layer coupling where possible.

## Quality Gates
- No high-risk gating false negatives.
- No success-rate degradation greater than 5% week-over-week.
- Top-10 workflow regression must pass before release.

## Preferred Development Rhythm
1. Implement small, testable changes.
2. Run focused tests, then full suite.
3. Validate readiness and weekly reporting outputs.
4. Record results for auditability.
