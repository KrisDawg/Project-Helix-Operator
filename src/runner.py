"""Runner — top-level orchestrator for Helix jobs.

Provides three entry points:
- run(objective, executor_fn)             create + execute a new job
- resume(job_id, executor_fn)             continue a FAILED or PAUSED job
- approve_and_resume(job_id, executor_fn) grant human approval for a
                                          PENDING_APPROVAL step, then resume

All entry points checkpoint after every step and return the final Job.
"""
from __future__ import annotations

import os
import sys

from src import telemetry
from src.callable_memory import list_pinned as list_pinned_callable_memory
from src.callable_memory import recall as recall_callable_memory
from src.experiment_tracker import record_result as record_experiment_result
from src.experiment_tracker import tag_job as tag_experiment_job
from src.memory_store import lookup as lookup_objective_memory
from src.memory_store import similar_objectives
from src.notifier import (
    approval_granted_event,
    approval_required_event,
    job_completed_event,
    job_failed_event,
    notify,
)
from src.planner import execute, plan
from src.schema import ActionResult, ResultCode, RiskLevel
from src.state_store import Job, JobStatus, Step
from src.deduplicator import DuplicateRequest, check_and_cache


def _collect_memory_hints(objective: str) -> dict[str, object]:
    selected: list[dict[str, object]] = []
    allowlist = _callable_tag_allowlist()

    def _add_hint(
        *,
        source: str,
        ref: str,
        text: str,
        score: float,
        reason: str,
        tags: list[str] | None = None,
    ) -> None:
        selected.append(
            {
                "source": source,
                "ref": ref,
                "text": text,
                "score": round(score, 3),
                "reason": reason,
                "tags": list(tags or []),
            }
        )

    exact = lookup_objective_memory(objective)
    if exact is not None:
        ref = f"memory_store:exact:{exact.objective_hash}"
        _add_hint(
            source="memory_store_exact",
            ref=ref,
            text=f"Prior run status: {exact.status}",
            score=1.0,
            reason="Exact objective memory record",
        )
        if exact.successful_steps:
            _add_hint(
                source="memory_store_exact",
                ref=ref,
                text=f"Previously successful steps: {', '.join(exact.successful_steps[:3])}",
                score=0.95,
                reason="Successful prior steps for exact objective",
            )
        if exact.failed_steps:
            _add_hint(
                source="memory_store_exact",
                ref=ref,
                text=f"Previously failed steps: {', '.join(exact.failed_steps[:2])}",
                score=0.9,
                reason="Known failure history for exact objective",
            )

    related = similar_objectives(objective, top_n=3)
    for idx, rec in enumerate(related):
        _add_hint(
            source="memory_store_similar",
            ref=f"memory_store:similar:{rec.objective_hash}",
            text=f"Related objective ({rec.status}): {rec.objective}",
            score=max(0.6, 0.88 - (0.08 * idx)),
            reason="Similar historical objective",
        )

    callable_hits = recall_callable_memory(objective, top_n=3)
    for idx, item in enumerate(callable_hits):
        if not _callable_tags_allowed(item.tags, allowlist):
            continue
        tags_text = f" [tags: {', '.join(item.tags)}]" if item.tags else ""
        _add_hint(
            source="callable_recall",
            ref=f"callable:{item.memory_id}",
            text=f"Callable memory: {item.text}{tags_text}",
            score=max(0.55, 0.82 - (0.07 * idx)),
            reason="Keyword/tag recall match",
            tags=item.tags,
        )

    pinned = list_pinned_callable_memory(limit=2)
    for item in pinned:
        if not _callable_tags_allowed(item.tags, allowlist):
            continue
        tags_text = f" [tags: {', '.join(item.tags)}]" if item.tags else ""
        _add_hint(
            source="callable_pinned",
            ref=f"callable:pinned:{item.memory_id}",
            text=f"Pinned memory: {item.text}{tags_text}",
            score=0.98,
            reason="User pinned this memory",
            tags=item.tags,
        )

    unique_selected: list[dict[str, object]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for item in sorted(selected, key=lambda x: float(x["score"]), reverse=True):
        key = (str(item["ref"]), str(item["text"]))
        if key in seen_pairs:
            continue
        seen_pairs.add(key)
        unique_selected.append(item)

    capped_selected = unique_selected[:_max_memory_hints()]
    capped_lines = [f"- {str(item['text'])}" for item in capped_selected]
    capped_refs = [str(item["ref"]) for item in capped_selected]

    return {
        "context": "\n".join(capped_lines),
        "trace_refs": capped_refs,
        "hints_used": len(capped_lines),
        "selected": capped_selected,
    }


def _memory_hints_enabled() -> bool:
    return os.getenv("HELIX_MEMORY_HINTS_ENABLED", "true").strip().lower() not in {"0", "false", "off", "no"}


def _memory_usefulness_variant(hints_enabled: bool) -> str:
    mode = os.getenv("HELIX_MEMORY_HINT_MODE", "persistent").strip().lower()
    if not hints_enabled:
        return "no-memory"
    if mode in {"short", "short-window", "short-memory-window"}:
        return "short-memory-window"
    return "persistent-structured-memory"


def _max_memory_hints() -> int:
    try:
        return max(1, int(os.getenv("HELIX_MEMORY_HINTS_MAX", "8")))
    except Exception:
        return 8


def _callable_tag_allowlist() -> set[str]:
    raw = os.getenv("HELIX_MEMORY_HINT_TAG_ALLOWLIST", "").strip()
    if not raw:
        return set()
    return {item.strip().lower() for item in raw.split(",") if item.strip()}


def _callable_tags_allowed(tags: list[str], allowlist: set[str]) -> bool:
    if not allowlist:
        return True
    return bool(set(tags) & allowlist)


def run(objective: str, executor_fn, priority: str = "medium") -> Job:
    """Plan and execute a new job end-to-end.

    First checks if an identical recent objective is in the dedup cache.
    If found and not expired, returns the cached job result instead of
    re-planning and executing.
    """
    try:
        # Check dedup cache; raises DuplicateRequest if found and not expired
        check_and_cache(objective, priority)
    except DuplicateRequest as exc:
        # Return cached job result
        cached = exc.cached_result
        if isinstance(cached, Job):
            return cached
        # If not a full Job object, return as-is
        return cached

    # Not a duplicate; collect memory hints, then plan and execute.
    hints_enabled = _memory_hints_enabled()
    hint_bundle = _collect_memory_hints(objective) if hints_enabled else {
        "context": "",
        "trace_refs": [],
        "hints_used": 0,
    }
    memory_context = hint_bundle["context"] if hint_bundle["hints_used"] else None
    job = plan(objective, memory_context=memory_context)
    job.metadata["memory_hints"] = {
        "enabled": hints_enabled,
        "hints_used": hint_bundle["hints_used"],
        "trace_refs": hint_bundle["trace_refs"],
        "selected": hint_bundle.get("selected", []),
    }
    memory_variant = _memory_usefulness_variant(hints_enabled)
    try:
        tag_experiment_job(job, "memory-usefulness", memory_variant)
    except Exception:
        # Experiment tagging is best-effort and must not block execution.
        pass
    job.save()

    telemetry.record(
        ActionResult(
            actor="runner",
            action=f"memory-context selected job {job.job_id}",
            tool="memory-context",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail=(
                f"enabled={str(hints_enabled).lower()};"
                f"hints_used={hint_bundle['hints_used']};"
                f"refs={len(hint_bundle['trace_refs'])}"
            ),
        )
    )
    try:
        result = execute(job, executor_fn)
        if isinstance(result, Job):
            if result.status in {JobStatus.COMPLETED, JobStatus.FAILED}:
                outcome_code = ResultCode.SUCCESS if result.status == JobStatus.COMPLETED else ResultCode.FAILURE
                telemetry.record(
                    ActionResult(
                        actor="runner",
                        action=f"memory-context outcome job {result.job_id}",
                        tool="memory-context",
                        risk_level=RiskLevel.LOW,
                        result_code=outcome_code,
                        detail=(
                            f"enabled={str(hints_enabled).lower()};"
                            f"hints_used={hint_bundle['hints_used']};"
                            f"status={result.status.value}"
                        ),
                    )
                )
            else:
                telemetry.record(
                    ActionResult(
                        actor="runner",
                        action=f"memory-context interim job {result.job_id}",
                        tool="memory-context",
                        risk_level=RiskLevel.LOW,
                        result_code=ResultCode.RETRYING,
                        detail=(
                            f"enabled={str(hints_enabled).lower()};"
                            f"hints_used={hint_bundle['hints_used']};"
                            f"status={result.status.value}"
                        ),
                    )
                )
            if result.status in {JobStatus.COMPLETED, JobStatus.FAILED}:
                try:
                    variant = result.metadata.get("experiment_memory-usefulness", memory_variant)
                    record_experiment_result(result, "memory-usefulness", str(variant))
                except Exception:
                    # Experiment result persistence is best-effort and non-blocking.
                    pass
        # Cache the result for future duplicates
        check_and_cache(objective, priority, result)
        if isinstance(result, Job) and result.status == JobStatus.COMPLETED:
            notify(job_completed_event(result.job_id, result.objective))
        return result
    except Exception:
        raise


def resume(job_id: str, executor_fn) -> Job:
    """Load a checkpointed job and continue from its current step.

    Works for FAILED, PAUSED, and AWAITING_APPROVAL jobs (approval
    must be granted first via approve_and_resume for HIGH-risk gates).
    """
    job = Job.load(job_id)
    if job.status == JobStatus.COMPLETED:
        print(f"Job {job_id} is already completed — nothing to resume.")
        return job
    if job.status in (JobStatus.AWAITING_APPROVAL, JobStatus.AWAITING_SECOND_APPROVAL):
        gate = "approve" if job.status == JobStatus.AWAITING_APPROVAL else "confirm"
        print(
            f"Job {job_id} is awaiting approval (status: {job.status.value}).\n"
            f"Use `python -m src.runner {gate} {job_id}` to proceed."
        )
        return job

    # Reset failed/paused step back to pending so execute() picks it up
    if job.current_step < len(job.steps):
        step = job.steps[job.current_step]
        if step.status in ("failed", "paused"):
            step.status = "pending"
    job.status = JobStatus.PENDING
    job.save()

    result = execute(job, executor_fn)
    if result.status == JobStatus.COMPLETED:
        notify(job_completed_event(result.job_id, result.objective))
    return result


def approve_and_resume(job_id: str, executor_fn) -> Job:
    """Grant the FIRST human approval for a pending HIGH-risk step, then resume.

    For two-step flows (payment / legal / account deletion) this advances the
    job to AWAITING_SECOND_APPROVAL.  A second operator must then call
    confirm_and_resume() before the step actually executes.
    """
    job = Job.load(job_id)
    if job.status != JobStatus.AWAITING_APPROVAL:
        print(f"Job {job_id} is not awaiting first approval (status: {job.status.value}).")
        return job

    step = job.steps[job.current_step]
    approval_record = ActionResult(
        actor="human-operator",
        action=f"first-approval step {job.current_step}: {step.description}",
        tool="runner",
        risk_level=RiskLevel(step.risk_level),
        result_code=ResultCode.SUCCESS,
        detail="Human operator granted first approval.",
    )
    telemetry.record(approval_record)

    # Record that first approval was granted so execute() can detect two-step flow
    job.metadata[f"first_approval_step_{job.current_step}"] = True
    step.status = "pending"
    job.status = JobStatus.PENDING
    job.save()

    notify(approval_granted_event(job_id, gate="first"))
    result = execute(job, executor_fn)
    if result.status == JobStatus.COMPLETED:
        notify(job_completed_event(result.job_id, result.objective))
    return result


def confirm_and_resume(job_id: str, executor_fn) -> Job:
    """Grant the SECOND approval for a two-step HIGH-risk step, then resume.

    Only applicable after approve_and_resume() has already been called and
    the job is in AWAITING_SECOND_APPROVAL state.
    """
    job = Job.load(job_id)
    if job.status != JobStatus.AWAITING_SECOND_APPROVAL:
        print(f"Job {job_id} is not awaiting second approval (status: {job.status.value}).")
        return job

    step = job.steps[job.current_step]
    confirm_record = ActionResult(
        actor="human-operator-2",
        action=f"second-approval step {job.current_step}: {step.description}",
        tool="runner",
        risk_level=RiskLevel(step.risk_level),
        result_code=ResultCode.SUCCESS,
        detail="Second human operator granted confirmation for two-step high-risk action.",
    )
    telemetry.record(confirm_record)

    # Downgrade risk to medium so execute() bypasses the gate and runs the step
    step.status = "pending"
    step.risk_level = "medium"
    job.status = JobStatus.PENDING
    job.save()

    notify(approval_granted_event(job_id, gate="second"))
    result = execute(job, executor_fn)
    if result.status == JobStatus.COMPLETED:
        notify(job_completed_event(result.job_id, result.objective))
    return result


# ---------------------------------------------------------------------------
# CLI convenience
# ---------------------------------------------------------------------------

def _print_job_summary(job: Job) -> None:
    print(f"\nJob {job.job_id} | {job.objective}")
    print(f"Status : {job.status.value}")
    for s in job.steps:
        icon = {"done": "✓", "failed": "✗", "pending_approval": "⏸", "pending": "○", "running": "▶"}.get(s.status, "?")
        print(f"  [{icon}] Step {s.index}: {s.description} ({s.risk_level}) — {s.detail or s.status}")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Helix Operator runner")
    sub = parser.add_subparsers(dest="cmd")

    run_p = sub.add_parser("run", help="Plan and execute a new objective")
    run_p.add_argument("objective", help="What to accomplish")

    resume_p = sub.add_parser("resume", help="Resume a checkpointed job")
    resume_p.add_argument("job_id")

    approve_p = sub.add_parser("approve", help="Grant first approval for a pending-approval job")
    approve_p.add_argument("job_id")

    confirm_p = sub.add_parser("confirm", help="Grant second approval for a two-step high-risk job")
    confirm_p.add_argument("job_id")

    args = parser.parse_args()

    # Stub executor for CLI usage — replace with real executor in production
    def _stub_executor(step: Step, attempt: int) -> ActionResult:
        print(f"  [STUB] Would execute: {step.description} (attempt {attempt})")
        return ActionResult(
            actor="stub",
            action=step.description,
            tool="stub",
            risk_level=RiskLevel(step.risk_level),
            result_code=ResultCode.SUCCESS,
            detail="Stub execution — no real action taken.",
        )

    if args.cmd == "run":
        job = run(args.objective, _stub_executor)
    elif args.cmd == "resume":
        job = resume(args.job_id, _stub_executor)
    elif args.cmd == "approve":
        job = approve_and_resume(args.job_id, _stub_executor)
    elif args.cmd == "confirm":
        job = confirm_and_resume(args.job_id, _stub_executor)
    else:
        parser.print_help()
        sys.exit(1)

    _print_job_summary(job)
    sys.exit(0 if job.status == JobStatus.COMPLETED else 1)
