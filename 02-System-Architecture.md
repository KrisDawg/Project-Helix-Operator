# 02 System Architecture

## Architecture overview

Use a layered architecture:

1. Planner Layer: LLM decomposes user intent into executable steps.
2. Policy Layer: validates each step against safety and permission rules.
3. Executor Layer: runs deterministic actions through tools.
	- Agent Executor Bridge: maps planner step text to desktop/browser actions.
4. Observer Layer: captures state, screenshots, logs, and outcomes.
5. Memory Layer: stores task context, checkpoints, and recovery hints.

## Core modules

- `planner`: task decomposition and replanning.
- `policy-engine`: allowlist, denylist, and approval rules.
- `executor`: single-step execution wrapper with timeout/retry/backoff and telemetry.
- `agent-executor`: heuristic bridge for keyboard shortcuts, screenshots, window focus, browser navigation, and typed input.
- `browser-driver`: web actions through CDP or Playwright.
- `desktop-driver`: window focus, keyboard, mouse, OCR hooks.
- `state-store`: job state, retries, history.
- `telemetry`: metrics and error traces.

## Data flow

1. Input task arrives.
2. Planner outputs step list with confidence scores.
3. Policy engine validates each step.
4. Executor layer (`src/executor.py` plus `src/agent_executor.py`) runs allowed step through the selected adapter.
5. Observer records result and evidence.
6. Planner updates next step based on observed state.

## Integration constraints

- Separate secrets from configs.
- Keep tool adapters stateless where possible.
- Normalize all tool outputs into a shared action result schema.
- Use strict timeout and retry policies per tool.
