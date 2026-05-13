"""Operator Dashboard — FastAPI HTTP server for Helix job observability.

Exposes read-only endpoints so an operator can inspect job state, memory
records, experiment stats, and live metrics without dropping to the CLI.

Start the server:
    uvicorn src.dashboard:app --reload --port 8765
    python -m src.dashboard               # same, without reload

Endpoints
---------
GET /                               Welcome payload with quick links
GET /health                          Liveness check
GET /jobs                            List all jobs (summary)
GET /jobs/{job_id}                   Full job detail
GET /metrics                         Live metric snapshot from actions log
GET /readiness                       Release readiness status from quality gates
GET /memory                          All memory records
GET /memory/{objective_hash}         Single memory record by hash
GET /experiments                     All experiment variant stats
GET /experiments/{name}              Stats for a single experiment
GET /experiments/memory-usefulness/summary  Focused summary for memory experiment
GET /experiments/memory-usefulness/trend    Daily trend for memory experiment
GET /report/latest                   Contents of the most recent weekly report
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from src.experiment_tracker import (
    compute_daily_stats,
    compute_windowed_stats,
    compute_stats,
    list_experiments,
    recommend_variant,
)
from src.memory_store import list_records, lookup
from src.metrics import (
    MetricSnapshot,
    compute,
    evaluate_readiness,
    get_top10_regression_info,
    failure_taxonomy,
)
from src.state_store import Job, JobStatus, _JOBS_DIR

app = FastAPI(
    title="Helix Operator Dashboard",
    version="0.1.0",
    description="Read-only observability API for the Helix autonomous operator.",
)

_REPORTS_DIR = Path(os.getenv("HELIX_LOG_DIR", "logs")) / "reports"


# ---------------------------------------------------------------------------
# Response models
# ---------------------------------------------------------------------------

class HealthResponse(BaseModel):
    status: str
    jobs_dir: str
    jobs_on_disk: int


class RootResponse(BaseModel):
    service: str
    status: str
    docs: str
    health: str
    jobs: str
    readiness: str


class JobSummary(BaseModel):
    job_id: str
    objective: str
    status: str
    current_step: int
    total_steps: int
    created_at: str
    updated_at: str
    memory_hints_used: int = 0
    memory_trace_refs_count: int = 0


class MetricsResponse(BaseModel):
    total_actions: int
    success_rate: float
    failure_rate: float
    approval_gates_triggered: int
    high_risk_false_negatives: int
    recovery_success_rate: float
    top_failures: list[str]
    failure_taxonomy: dict[str, int]


class ReadinessResponse(BaseModel):
    ready_for_release: bool
    top10_regression_passed: bool | None
    top10_regression_source: str | None
    top10_regression_updated_at: str | None
    gate_violations: list[str]
    reasons: list[str]


class ExperimentSummary(BaseModel):
    experiment: str
    variants: list[dict[str, Any]]


class MemoryUsefulnessSummary(BaseModel):
    experiment: str
    total_runs: int
    variants: list[dict[str, Any]]
    best_variant: str | None
    best_success_rate: float
    persistent_vs_no_memory_delta: float | None
    recommended_variant: str | None
    recommendation_reason: str


class MemoryUsefulnessTrendDay(BaseModel):
    date: str
    total_runs: int
    variant_success_rate: dict[str, float]
    persistent_vs_no_memory_delta: float | None


def _extract_memory_hint_fields(metadata: dict[str, Any]) -> tuple[int, int, list[str], list[dict[str, Any]]]:
    memory_hints = metadata.get("memory_hints")
    if not isinstance(memory_hints, dict):
        return 0, 0, [], []

    hints_used = memory_hints.get("hints_used", 0)
    trace_refs = memory_hints.get("trace_refs", [])
    if not isinstance(trace_refs, list):
        trace_refs = []
    selected = memory_hints.get("selected", [])
    if not isinstance(selected, list):
        selected = []

    try:
        hints_used_int = int(hints_used)
    except Exception:
        hints_used_int = 0

    normalized_selected: list[dict[str, Any]] = []
    for item in selected:
        if not isinstance(item, dict):
            continue
        normalized_selected.append(
            {
                "source": str(item.get("source", "unknown")),
                "ref": str(item.get("ref", "")),
                "text": str(item.get("text", "")),
                "score": float(item.get("score", 0.0) or 0.0),
                "reason": str(item.get("reason", "")),
                "tags": [str(tag) for tag in item.get("tags", [])] if isinstance(item.get("tags", []), list) else [],
            }
        )

    return max(0, hints_used_int), len(trace_refs), [str(item) for item in trace_refs], normalized_selected


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------

@app.get("/", response_model=RootResponse, tags=["health"])
def root() -> RootResponse:
    """Friendly root endpoint for interactive browser sessions."""
    return RootResponse(
        service="Helix Operator Dashboard",
        status="ok",
        docs="/docs",
        health="/health",
        jobs="/jobs",
        readiness="/readiness",
    )

@app.get("/health", response_model=HealthResponse, tags=["health"])
def health() -> HealthResponse:
    """Liveness check — always returns 200 if the server is running."""
    job_files = list(_JOBS_DIR.glob("*.json")) if _JOBS_DIR.exists() else []
    return HealthResponse(
        status="ok",
        jobs_dir=str(_JOBS_DIR),
        jobs_on_disk=len(job_files),
    )


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------

@app.get("/jobs", response_model=list[JobSummary], tags=["jobs"])
def list_jobs(
    status: str | None = None,
    min_memory_hints: int | None = None,
    hint_source: str | None = None,
    memory_variant: str | None = None,
) -> list[JobSummary]:
    """List persisted jobs with optional filters.

    Filters:
    - status: only include jobs with matching status value.
    - min_memory_hints: require at least this many selected memory hints.
    - hint_source: require at least one selected hint from this source.
    - memory_variant: require experiment_memory-usefulness metadata to match.
    """
    if not _JOBS_DIR.exists():
        return []

    source_filter = hint_source.strip().lower() if hint_source else None
    summaries: list[JobSummary] = []
    for path in sorted(_JOBS_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            job = Job.model_validate_json(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if status and job.status.value != status:
            continue
        if memory_variant and job.metadata.get("experiment_memory-usefulness") != memory_variant:
            continue
        hints_used, refs_count, _, selected = _extract_memory_hint_fields(job.metadata)
        if min_memory_hints is not None and hints_used < min_memory_hints:
            continue
        if source_filter and not any(item.get("source", "").lower() == source_filter for item in selected):
            continue
        summaries.append(
            JobSummary(
                job_id=job.job_id,
                objective=job.objective,
                status=job.status.value,
                current_step=job.current_step,
                total_steps=len(job.steps),
                created_at=job.created_at.isoformat(),
                updated_at=job.updated_at.isoformat(),
                memory_hints_used=hints_used,
                memory_trace_refs_count=refs_count,
            )
        )
    return summaries


@app.get("/jobs/{job_id}", tags=["jobs"])
def get_job(job_id: str) -> dict[str, Any]:
    """Return the full serialised job including all steps and metadata."""
    path = _JOBS_DIR / f"{job_id}.json"
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found.")
    try:
        job = Job.model_validate_json(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Could not parse job file: {exc}") from exc
    payload = job.model_dump(mode="json")
    hints_used, refs_count, refs, selected = _extract_memory_hint_fields(job.metadata)
    payload["memory_hint_summary"] = {
        "hints_used": hints_used,
        "trace_refs_count": refs_count,
        "trace_refs": refs,
        "selected": selected,
    }
    return payload


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------

@app.get("/metrics", response_model=MetricsResponse, tags=["metrics"])
def get_metrics() -> MetricsResponse:
    """Return a live metric snapshot computed from the current actions log."""
    snap: MetricSnapshot = compute()
    return MetricsResponse(
        total_actions=snap.total_actions,
        success_rate=snap.success_rate,
        failure_rate=snap.failure_rate,
        approval_gates_triggered=snap.approval_gates_triggered,
        high_risk_false_negatives=snap.high_risk_false_negatives,
        recovery_success_rate=snap.recovery_success_rate,
        top_failures=snap.top_failures,
        failure_taxonomy=failure_taxonomy(),
    )


@app.get("/readiness", response_model=ReadinessResponse, tags=["metrics"])
def get_readiness(top10_regression_passed: bool | None = None) -> ReadinessResponse:
    """Return release-readiness status from quality gates and regression state.

    Query params:
    - top10_regression_passed: optional explicit status for top-10 workflow regression.
      If omitted, readiness defaults to not ready because the required gate is unknown.
    """
    snap: MetricSnapshot = compute()
    top10_info = get_top10_regression_info(top10_regression_passed)
    readiness = evaluate_readiness(
        snap,
        top10_regression_passed=top10_info.passed,
    )
    return ReadinessResponse(
        ready_for_release=readiness.ready_for_release,
        top10_regression_passed=readiness.top10_regression_passed,
        top10_regression_source=top10_info.source,
        top10_regression_updated_at=top10_info.updated_at,
        gate_violations=readiness.gate_violations,
        reasons=readiness.reasons,
    )


# ---------------------------------------------------------------------------
# Memory
# ---------------------------------------------------------------------------

@app.get("/memory", tags=["memory"])
def get_memory() -> list[dict[str, Any]]:
    """Return all memory records as a list."""
    return [r.model_dump(mode="json") for r in list_records()]


@app.get("/memory/{objective_hash}", tags=["memory"])
def get_memory_record(objective_hash: str) -> dict[str, Any]:
    """Return a single memory record by its objective hash."""
    records = list_records()
    for record in records:
        if record.objective_hash == objective_hash:
            return record.model_dump(mode="json")
    raise HTTPException(status_code=404, detail=f"No memory record for hash '{objective_hash}'.")


# ---------------------------------------------------------------------------
# Experiments
# ---------------------------------------------------------------------------

@app.get("/experiments", response_model=list[ExperimentSummary], tags=["experiments"])
def get_experiments() -> list[ExperimentSummary]:
    """Return variant stats for every known experiment."""
    result: list[ExperimentSummary] = []
    for exp_def in list_experiments():
        stats = compute_stats(exp_def.name)
        result.append(
            ExperimentSummary(
                experiment=exp_def.name,
                variants=[s.model_dump() for s in stats],
            )
        )
    return result


@app.get("/experiments/{name}", response_model=ExperimentSummary, tags=["experiments"])
def get_experiment(name: str) -> ExperimentSummary:
    """Return variant stats for a single experiment by name."""
    experiments = {e.name: e for e in list_experiments()}
    if name not in experiments:
        raise HTTPException(status_code=404, detail=f"Experiment '{name}' not found.")
    stats = compute_stats(name)
    return ExperimentSummary(
        experiment=name,
        variants=[s.model_dump() for s in stats],
    )


def _build_memory_usefulness_summary(window_days: int | None) -> MemoryUsefulnessSummary:
    if window_days is not None and window_days <= 0:
        raise HTTPException(status_code=400, detail="window_days must be a positive integer.")

    stats = compute_windowed_stats("memory-usefulness", window_days=window_days)
    variants = [s.model_dump() for s in stats]
    total_runs = sum(item["runs"] for item in variants)
    min_runs = int(os.getenv("HELIX_MEMORY_RECOMMEND_MIN_RUNS", "10"))
    min_margin = float(os.getenv("HELIX_MEMORY_RECOMMEND_MIN_MARGIN", "0.05"))

    best_variant = None
    best_success = 0.0
    if variants:
        best = max(variants, key=lambda item: item["success_rate"])
        best_variant = str(best["variant"])
        best_success = float(best["success_rate"])

    by_name = {item["variant"]: item for item in variants}
    persistent = by_name.get("persistent-structured-memory")
    no_memory = by_name.get("no-memory")
    delta = None
    if persistent and no_memory:
        delta = float(persistent["success_rate"]) - float(no_memory["success_rate"])

    recommendation = recommend_variant(
        stats,
        min_runs=min_runs,
        min_margin=min_margin,
    )

    return MemoryUsefulnessSummary(
        experiment="memory-usefulness",
        total_runs=total_runs,
        variants=variants,
        best_variant=best_variant,
        best_success_rate=best_success,
        persistent_vs_no_memory_delta=delta,
        recommended_variant=recommendation.recommended_variant,
        recommendation_reason=recommendation.reason,
    )


@app.get(
    "/experiments/memory-usefulness/summary",
    response_model=MemoryUsefulnessSummary,
    tags=["experiments"],
)
def get_memory_usefulness_summary(window_days: int | None = None) -> MemoryUsefulnessSummary:
    """Return a focused summary for Experiment 4 (memory usefulness).

    Query params:
    - window_days: optional number of most-recent observed days to include.
    """
    return _build_memory_usefulness_summary(window_days)


@app.get(
    "/experiments/memory-usefulness/trend",
    response_model=list[MemoryUsefulnessTrendDay],
    tags=["experiments"],
)
def get_memory_usefulness_trend(window_days: int | None = None) -> list[MemoryUsefulnessTrendDay]:
    """Return per-day memory-usefulness success trends by variant.

    Query params:
    - window_days: optional number of most-recent observed days to include.
    """
    if window_days is not None and window_days <= 0:
        raise HTTPException(status_code=400, detail="window_days must be a positive integer.")

    daily = compute_daily_stats("memory-usefulness")
    by_date: dict[str, dict[str, Any]] = {}

    for stat in daily:
        entry = by_date.setdefault(
            stat.date,
            {
                "date": stat.date,
                "total_runs": 0,
                "variant_success_rate": {},
            },
        )
        entry["total_runs"] += stat.runs
        entry["variant_success_rate"][stat.variant] = float(stat.success_rate)

    ordered_dates = sorted(by_date)
    if window_days is not None:
        ordered_dates = ordered_dates[-window_days:]

    result: list[MemoryUsefulnessTrendDay] = []
    for date_key in ordered_dates:
        entry = by_date[date_key]
        rates = entry["variant_success_rate"]
        persistent = rates.get("persistent-structured-memory")
        no_memory = rates.get("no-memory")
        delta = None
        if persistent is not None and no_memory is not None:
            delta = float(persistent) - float(no_memory)
        result.append(
            MemoryUsefulnessTrendDay(
                date=entry["date"],
                total_runs=int(entry["total_runs"]),
                variant_success_rate={
                    str(k): float(v) for k, v in entry["variant_success_rate"].items()
                },
                persistent_vs_no_memory_delta=delta,
            )
        )

    return result


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------

@app.get("/report/latest", tags=["reports"])
def get_latest_report() -> dict[str, Any]:
    """Return the content of the most recent weekly Markdown report."""
    if not _REPORTS_DIR.exists():
        raise HTTPException(status_code=404, detail="No reports directory found.")
    reports = sorted(_REPORTS_DIR.glob("weekly-*.md"), reverse=True)
    if not reports:
        raise HTTPException(status_code=404, detail="No weekly reports found yet.")
    latest = reports[0]
    return {
        "filename": latest.name,
        "content": latest.read_text(encoding="utf-8"),
    }


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import uvicorn

    host = os.getenv("HELIX_DASHBOARD_HOST", "127.0.0.1")
    port = int(os.getenv("HELIX_DASHBOARD_PORT", "8765"))
    uvicorn.run("src.dashboard:app", host=host, port=port, reload=False)
