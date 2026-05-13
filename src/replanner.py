"""Dynamic replanner — replan remaining steps after a failure.

When all Protocol D retries are exhausted the replanner asks the LLM to
produce a revised step list for the remaining objective, taking the failure
context into account.  The revised steps replace the remaining portion of the
job's step list in-place so execution can resume without starting over.

This is the Phase 3 implementation of "dynamic replanning after failed steps"
from 05-Execution-Roadmap.md.
"""
from __future__ import annotations

import json
import os
from typing import Any

from dotenv import load_dotenv

from src.state_store import Job, Step

load_dotenv()

_OPENAI_MODEL = os.getenv("HELIX_PLANNER_MODEL", "gpt-4o-mini")

_REPLAN_SYSTEM_PROMPT = """You are a recovery planner for a Windows desktop automation operator.
A multi-step job has partially failed. Given the original objective, the completed steps,
and the failure reason, produce a revised JSON plan for the REMAINING steps only.

Return a JSON object with this structure:
{
  "steps": [
    {
      "index": <integer starting from the provided start_index>,
      "description": "short action description",
      "risk_level": "low" | "medium" | "high"
    }
  ],
  "rationale": "one sentence explaining the revised strategy"
}

Rules:
- Use a different approach than the failed step — avoid repeating what broke.
- Keep it concrete and deterministic.
- Mark high risk conservatively.
- Return ONLY the JSON — no prose outside the JSON object.
"""


def _call_replan_llm(
    objective: str,
    completed_steps: list[Step],
    failed_step: Step,
    failure_detail: str,
    start_index: int,
    memory_hints: list[dict] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Ask the LLM to produce revised remaining steps. Returns (steps, rationale)."""
    from openai import OpenAI  # lazy import

    completed_summary = "\n".join(
        f"  [{s.index}] {s.description} — {s.status}" for s in completed_steps
    )
    hint_block = _format_memory_hints(memory_hints or [])
    user_msg = (
        f"Objective: {objective}\n\n"
        f"Completed steps:\n{completed_summary or '  (none)'}\n\n"
        f"Failed step [{failed_step.index}]: {failed_step.description}\n"
        f"Failure reason: {failure_detail}\n"
        f"{hint_block}\n"
        f"Produce revised remaining steps starting at index {start_index}."
    )

    client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])
    response = client.chat.completions.create(
        model=_OPENAI_MODEL,
        messages=[
            {"role": "system", "content": _REPLAN_SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ],
        response_format={"type": "json_object"},
        temperature=0.2,
    )
    data = json.loads(response.choices[0].message.content)
    return data.get("steps", []), data.get("rationale", "")


def _format_memory_hints(hints: list[dict]) -> str:
    """Render memory hints as a concise text block for the LLM prompt."""
    if not hints:
        return ""
    lines = ["\nPast runs that may inform your plan (use successful paths where applicable):"]
    for h in hints[:3]:  # cap at 3 to stay within context limits
        source = h.get("source", "unknown")
        obj = h.get("objective", "")
        status = h.get("status", "")
        successes = h.get("successful_steps", [])
        failures = h.get("failed_steps", [])
        lines.append(f"\n  [{source}] \"{obj}\" — {status}")
        if successes:
            lines.append(f"    Successful steps: {'; '.join(successes[:5])}")
        if failures:
            lines.append(f"    Failed steps: {'; '.join(failures[:3])}")
    return "\n".join(lines)


def replan(job: Job, failure_detail: str) -> Job:
    """Replan the remaining steps of *job* after a failure.

    - Calls the LLM with failure context.
    - Replaces job.steps[current_step:] with the revised steps.
    - Resets the current step's status to 'pending' so execution retries it.
    - Records the replan rationale in job.metadata.
    - Saves a checkpoint.

    Returns the mutated Job (same object).
    """
    failed_idx = job.current_step
    failed_step = job.steps[failed_idx]
    completed = job.steps[:failed_idx]

    memory_hints = job.metadata.get("memory_hints", [])

    raw_steps, rationale = _call_replan_llm(
        objective=job.objective,
        completed_steps=completed,
        failed_step=failed_step,
        failure_detail=failure_detail,
        start_index=failed_idx,
        memory_hints=memory_hints,
    )

    if not raw_steps:
        # LLM returned nothing — leave job as-is so it fails gracefully
        return job

    revised_steps = [
        Step(
            index=s["index"],
            description=s["description"],
            risk_level=s.get("risk_level", "low"),
            status="pending",
        )
        for s in raw_steps
    ]

    # Splice in the revised steps, preserving completed history
    job.steps = list(completed) + revised_steps
    job.current_step = failed_idx

    replans: list[dict] = job.metadata.get("replans", [])
    replans.append({
        "at_step": failed_idx,
        "failed_description": failed_step.description,
        "failure_detail": failure_detail,
        "rationale": rationale,
        "revised_step_count": len(revised_steps),
    })
    job.metadata["replans"] = replans
    job.save()
    return job


def replan_count(job: Job) -> int:
    """Return how many times this job has been replanned."""
    return len(job.metadata.get("replans", []))
