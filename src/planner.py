"""Planner — decomposes a user objective into risk-labelled steps.

Uses the OpenAI chat API to produce a structured step list, then drives
the executor loop with policy gating and Protocol D retry logic.
"""
from __future__ import annotations

import json
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from typing import Any

from dotenv import load_dotenv

from src import telemetry
from src.executor import run_step_with_retry
from src.policy_engine import classify_risk, validate
from src.schema import ActionResult, ResultCode, RiskLevel
from src.state_store import Job, JobStatus, Step

# Replanner is imported lazily inside execute() to avoid a circular import
# at module load time. Use: from src.replanner import replan, replan_count

load_dotenv()

_OPENAI_MODEL = os.getenv("HELIX_PLANNER_MODEL", "gpt-4o-mini")

_SYSTEM_PROMPT = """You are a task planner for a Windows desktop automation operator.
Given an objective, return a JSON object with this structure:
{
  "steps": [
    {
      "index": 0,
      "description": "short action description",
      "risk_level": "low" | "medium" | "high"
    }
  ]
}

Rules:
- Be concrete and specific.
- Prefer step descriptions that can be executed directly by a desktop/browser agent.
- Good verbs include: navigate to URL, open app/window, click selector, fill field,
  type text, focus window, take screenshot, and summarize results.
- Mark as high risk: payments, legal submissions, account deletion, unknown domains.
- Mark as medium risk: form submissions, file writes, any external API call.
- Mark as low risk: read-only browser actions, navigation, screenshots.
- Return ONLY the JSON — no prose.
"""


def _call_llm(objective: str, memory_context: str | None = None) -> list[dict[str, Any]]:
    """Ask the LLM to decompose the objective into steps."""
    from openai import OpenAI  # lazy import so tests don't need the key

    client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])
    user_content = f"Objective: {objective}"
    if memory_context:
        user_content += f"\n\nRelevant memory context:\n{memory_context}"

    response = client.chat.completions.create(
        model=_OPENAI_MODEL,
        messages=[
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
        response_format={"type": "json_object"},
        temperature=0,
    )
    data = json.loads(response.choices[0].message.content)
    return data.get("steps", [])


def _make_job(objective: str, raw_steps: list[dict]) -> Job:
    job = Job(
        job_id=str(uuid.uuid4())[:8],
        objective=objective,
        steps=[
            Step(
                index=s["index"],
                description=s["description"],
                risk_level=s.get("risk_level", "low"),
            )
            for s in raw_steps
        ],
    )
    return job


# ---------------------------------------------------------------------------
# Protocol D retry logic — exponential backoff + per-step timeout
# ---------------------------------------------------------------------------

_MAX_RETRIES = int(os.getenv("HELIX_MAX_RETRIES", "2"))
_STEP_TIMEOUT_SECS = float(os.getenv("HELIX_STEP_TIMEOUT", "30"))
_BACKOFF_BASE_SECS = float(os.getenv("HELIX_BACKOFF_BASE", "2"))
_MAX_REPLANS = int(os.getenv("HELIX_MAX_REPLANS", "2"))  # max dynamic replan cycles per job


def _run_with_timeout(executor_fn, step: Step, attempt: int) -> ActionResult:
    """Execute executor_fn in a thread and enforce _STEP_TIMEOUT_SECS."""
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(executor_fn, step, attempt)
        try:
            return future.result(timeout=_STEP_TIMEOUT_SECS)
        except FuturesTimeoutError:
            return ActionResult(
                actor="planner",
                action=step.description,
                tool="timeout",
                risk_level=RiskLevel(step.risk_level),
                result_code=ResultCode.FAILURE,
                detail=f"Step timed out after {_STEP_TIMEOUT_SECS}s (attempt {attempt + 1})",
            )


def _execute_step_with_retry(
    step: Step,
    executor_fn,
) -> ActionResult:
    """Protocol D: retry with exponential backoff, escalate after _MAX_RETRIES.

    Attempt 0 — same parameters
    Attempt 1 — safe alternate strategy flag passed via attempt index
    Attempt N — stop and escalate with failure summary
    """
    last_result: ActionResult | None = None
    for attempt in range(_MAX_RETRIES):
        result = _run_with_timeout(executor_fn, step, attempt)
        telemetry.record(result)
        if result.succeeded() or result.result_code in (
            ResultCode.BLOCKED,
            ResultCode.PENDING_APPROVAL,
        ):
            return result
        last_result = result
        if attempt < _MAX_RETRIES - 1:
            backoff = _BACKOFF_BASE_SECS * (2 ** attempt)
            time.sleep(backoff)

    # All retries exhausted — escalate
    assert last_result is not None
    last_result.detail = f"[Escalated after {_MAX_RETRIES} retries] " + last_result.detail
    return last_result


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def plan(objective: str, memory_context: str | None = None) -> Job:
    """Decompose *objective* into a Job with labelled steps (no execution)."""
    raw_steps = _call_llm(objective, memory_context=memory_context)
    job = _make_job(objective, raw_steps)
    job.status = JobStatus.PENDING
    job.save()
    return job


def plan_from_steps(objective: str, steps: list[dict]) -> Job:
    """Create a Job from a manually provided step list (no LLM call).

    Each dict needs: index (int), description (str), risk_level (str).
    Useful for testing and scripted workflows.
    """
    job = _make_job(objective, steps)
    job.save()
    return job


def execute(job: Job, executor_fn) -> Job:
    """Drive a Job through its steps using *executor_fn*.

    executor_fn signature: (step: Step, attempt: int) -> ActionResult

    The planner:
    - Validates each step through the policy engine before calling executor_fn.
    - Gates HIGH-risk steps as PENDING_APPROVAL (pauses the job).
    - Applies Protocol D retry logic on failure.
    - Saves a checkpoint after every step.
    """
    job.status = JobStatus.RUNNING
    job.save()

    while job.current_step < len(job.steps):
        step = job.steps[job.current_step]
        step.status = "running"
        job.save()

        risk = RiskLevel(step.risk_level)
        # Check whether first approval was already granted (two-step flow)
        first_approval_granted = bool(job.metadata.get(f"first_approval_step_{job.current_step}"))
        policy_result = validate(
            action=step.description,
            risk_level=risk,
            actor="planner",
            second_approval_granted=first_approval_granted,
        )
        telemetry.record(policy_result)

        if policy_result.result_code == ResultCode.PENDING_APPROVAL:
            step.status = "pending_approval"
            step.detail = policy_result.detail
            job.pending_approval()
            job.save()
            from src.notifier import approval_required_event, notify  # lazy to avoid circular import
            notify(approval_required_event(job.job_id, job.objective, step.description))
            return job

        if policy_result.result_code == ResultCode.PENDING_SECOND_APPROVAL:
            step.status = "pending_approval"
            step.detail = policy_result.detail
            job.pending_second_approval()
            job.save()
            return job

        if policy_result.result_code == ResultCode.BLOCKED:
            step.status = "skipped"
            step.detail = policy_result.detail
            job.advance()
            job.save()
            continue

        result = run_step_with_retry(step, executor_fn)
        step.result_code = result.result_code.value
        step.detail = result.detail
        step.evidence_path = result.evidence_path

        if result.failed():
            # --- Dynamic replan (Phase 3) ---
            # Only attempt if OPENAI_API_KEY is available and replan budget remains.
            if os.getenv("OPENAI_API_KEY") and _MAX_REPLANS > 0:
                from src.replanner import replan, replan_count  # lazy to avoid circular import
                if replan_count(job) < _MAX_REPLANS:
                    telemetry.record(
                        ActionResult(
                            actor="planner",
                            action=f"replan after failure at step {job.current_step}",
                            tool="replanner",
                            risk_level=RiskLevel(step.risk_level),
                            result_code=ResultCode.RETRYING,
                            detail=f"Calling dynamic replanner (attempt {replan_count(job) + 1}/{_MAX_REPLANS})",
                        )
                    )
                    job = replan(job, result.detail)
                    # Loop continues from the revised current_step
                    continue

            # Replan budget exhausted or no API key — fail the job
            job.fail_current(result.detail)
            job.save()
            from src.notifier import job_failed_event, notify  # lazy to avoid circular import
            notify(job_failed_event(job.job_id, job.objective, result.detail))
            return job

        job.advance()
        job.save()

    return job
