"""Skill Runner — closes the feedback loop between skill execution, memory, and experiments.

Phase 7 of 05-Execution-Roadmap.md.

``run_skill()`` is the single entry point for running a named skill.  It:

1. Looks up any prior memory record for the same objective and injects the
   previously successful step descriptions as a hint in job.metadata so the
   replanner can prefer paths that worked before.
2. Instantiates the skill into a Job via SkillRegistry.
3. Tags the job with any experiment variants found in the experiment tracker
   that match by skill name (convention: experiment name == skill name or
   listed in skill YAML ``experiments`` field).
4. Executes the job using the supplied executor function.
5. After reaching a terminal state, records the outcome in both:
   - memory_store  (persistent task memory)
   - experiment_tracker  (per-variant A/B stats) for all tagged experiments
6. Returns the finished Job.

CLI:
    python -m src.skill_runner <skill_name> [key=value ...]
    python -m src.skill_runner open-url-screenshot url=https://example.com
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Callable

from src.experiment_tracker import list_experiments, record_result, tag_job
from src.memory_store import lookup, record_outcome, similar_objectives
from src.planner import execute
from src.schema import ResultCode
from src.skills import SkillRegistry
from src.state_store import Job, JobStatus

_REGISTRY = None  # lazy singleton


def _registry() -> SkillRegistry:
    global _REGISTRY
    if _REGISTRY is None:
        _REGISTRY = SkillRegistry()
    return _REGISTRY


# ---------------------------------------------------------------------------
# Memory hint injection
# ---------------------------------------------------------------------------

_MEMORY_HINT_KEY = "memory_hints"


def _parse_optional_positive_int(value: str | None) -> int | None:
    if value is None:
        return None
    parsed = int(value)
    if parsed <= 0:
        raise ValueError("value must be a positive integer")
    return parsed


def _inject_memory_hints(job: Job) -> None:
    """Populate job.metadata[memory_hints] from the memory store.

    Searches for:
    1. An exact match on objective (highest priority).
    2. Up to 2 similar objectives by keyword overlap.

    The replanner reads these hints when available to prefer previously
    successful step paths.
    """
    hints: list[dict[str, Any]] = []

    exact = lookup(job.objective)
    if exact and exact.successful_steps:
        hints.append({
            "source": "exact",
            "objective": exact.objective,
            "status": exact.status,
            "successful_steps": exact.successful_steps,
            "failed_steps": exact.failed_steps,
        })

    similar = similar_objectives(job.objective, top_n=2)
    for rec in similar:
        # Don't duplicate the exact match
        if exact and rec.objective_hash == exact.objective_hash:
            continue
        if rec.successful_steps:
            hints.append({
                "source": "similar",
                "objective": rec.objective,
                "status": rec.status,
                "successful_steps": rec.successful_steps,
                "failed_steps": rec.failed_steps,
            })

    if hints:
        job.metadata[_MEMORY_HINT_KEY] = hints
        job.save()


# ---------------------------------------------------------------------------
# Experiment auto-tagging
# ---------------------------------------------------------------------------

def _auto_tag_experiments(job: Job, skill_name: str) -> list[tuple[str, str]]:
    """Tag the job with matching experiment variants and return (exp, variant) pairs.

    Matching rule: if the experiment name equals the skill name OR the skill
    metadata lists the experiment under an ``experiments`` key, tag the job
    with the *first* variant of that experiment that has fewest recorded runs
    (round-robin load-balancing across variants — ensures even coverage).
    """
    from src.experiment_tracker import compute_stats

    tagged: list[tuple[str, str]] = []

    # Read the raw YAML to check for an explicit ``experiments`` list
    from src.skills import _SKILLS_DIR
    import yaml
    skill_experiments: list[str] = []
    skill_path = _SKILLS_DIR / f"{skill_name}.yaml"
    if skill_path.exists():
        raw = yaml.safe_load(skill_path.read_text(encoding="utf-8"))
        skill_experiments = raw.get("experiments", [])

    for exp_def in list_experiments():
        if exp_def.name not in skill_experiments and exp_def.name != skill_name:
            continue
        # Pick the variant with the fewest runs for balanced coverage
        stats = compute_stats(exp_def.name)
        run_counts = {s.variant: s.runs for s in stats}
        chosen = min(exp_def.variants, key=lambda v: run_counts.get(v, 0))
        tag_job(job, exp_def.name, chosen)
        tagged.append((exp_def.name, chosen))

    return tagged


# ---------------------------------------------------------------------------
# Post-run recording
# ---------------------------------------------------------------------------

def _record_all_outcomes(job: Job, tagged: list[tuple[str, str]]) -> None:
    """Write memory record and experiment results for all tagged experiments."""
    record_outcome(job)
    for exp_name, variant in tagged:
        record_result(job, exp_name, variant)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def run_skill(
    skill_name: str,
    variables: dict[str, str] | None = None,
    objective: str | None = None,
    executor_fn: Callable[[Any, int], Any] | None = None,
    *,
    registry: SkillRegistry | None = None,
) -> Job:
    """Instantiate and execute a skill, recording memory and experiment outcomes.

    Parameters
    ----------
    skill_name:
        Name of the skill as registered in configs/skills/.
    variables:
        Variable substitutions for ``{{placeholder}}`` tokens in the skill.
    objective:
        Custom objective string; defaults to "<skill_name>: <description>".
    executor_fn:
        Callable ``(step, attempt) -> ActionResult``.  If None, a no-op stub
        is used (useful in tests that only verify the metadata side-effects).
    registry:
        Override the SkillRegistry (primarily for testing).
    """
    reg = registry or _registry()

    # 1. Instantiate
    job = reg.instantiate(skill_name, variables, objective)

    # 2. Inject memory hints
    _inject_memory_hints(job)

    # 3. Auto-tag matching experiments
    tagged = _auto_tag_experiments(job, skill_name)

    # 4. Execute
    if executor_fn is None:
        if skill_name == "generate-report":
            from src.reporter import generate

            report_state: dict[str, str | None] = {"path": None}
            report_note: dict[str, str] = {"text": ""}

            def _generate_report_executor(step, attempt):
                from src.schema import ActionResult, RiskLevel

                action = step.description.strip().lower()
                try:
                    if "generate weekly operator report" in action and report_state["path"] is None:
                        window_raw = (variables or {}).get("memory_window_days")
                        try:
                            window_days = _parse_optional_positive_int(window_raw)
                        except ValueError:
                            window_days = None
                            report_note["text"] = (
                                "invalid memory_window_days provided; defaulted to full-history summary"
                            )
                        report_path = generate(memory_window_days=window_days)
                        report_state["path"] = str(report_path)
                        note_suffix = f" ({report_note['text']})" if report_note["text"] else ""
                        return ActionResult(
                            actor="skill-runner",
                            action=step.description,
                            tool="reporter",
                            risk_level=RiskLevel(step.risk_level),
                            result_code=ResultCode.SUCCESS,
                            detail=f"Generated report at {report_path}{note_suffix}",
                            evidence_path=str(report_path),
                        )

                    return ActionResult(
                        actor="skill-runner",
                        action=step.description,
                        tool="skill-runner",
                        risk_level=RiskLevel(step.risk_level),
                        result_code=ResultCode.SUCCESS,
                        detail="Generate-report orchestration step completed",
                        evidence_path=report_state["path"],
                    )
                except Exception as exc:  # noqa: BLE001
                    return ActionResult(
                        actor="skill-runner",
                        action=step.description,
                        tool="reporter",
                        risk_level=RiskLevel(step.risk_level),
                        result_code=ResultCode.FAILURE,
                        detail=f"Generate-report failed: {exc}",
                    )

            executor_fn = _generate_report_executor
        else:
            # Stub: mark every step done without side effects
            def _noop(step, attempt):
                from src.schema import ActionResult, RiskLevel
                return ActionResult(
                    actor="stub",
                    action=step.description,
                    tool="noop",
                    risk_level=RiskLevel(step.risk_level),
                    result_code=ResultCode.SUCCESS,
                    detail="no-op stub execution",
                )

            executor_fn = _noop

    job = execute(job, executor_fn)

    # 5. Record outcomes
    _record_all_outcomes(job, tagged)

    return job


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _parse_kv_args(args: list[str]) -> dict[str, str]:
    variables: dict[str, str] = {}
    for arg in args:
        if "=" in arg:
            k, _, v = arg.partition("=")
            variables[k.strip()] = v.strip()
    return variables


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python -m src.skill_runner <skill_name> [key=value ...]")
        sys.exit(1)

    _skill_name = sys.argv[1]
    _variables = _parse_kv_args(sys.argv[2:])

    print(f"Running skill '{_skill_name}' with variables: {_variables}")
    _job = run_skill(_skill_name, _variables)
    print(f"Job {_job.job_id} finished with status: {_job.status.value}")
    if _job.metadata.get(_MEMORY_HINT_KEY):
        print(f"  Memory hints used: {len(_job.metadata[_MEMORY_HINT_KEY])}")
