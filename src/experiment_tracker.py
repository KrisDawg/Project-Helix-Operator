"""Experiment tracker — A/B variant tracking for the four backlog experiments.

Experiment definitions live in configs/experiments/*.yaml (one file per
experiment). Each job can be tagged with a variant; outcomes are persisted
to logs/experiments/<experiment_name>.jsonl and per-variant success rates
are computed on demand.

This addresses all four experiments in 06-Experiment-Backlog.md:
  1. element-targeting
  2. replan-threshold
  3. approval-friction
  4. memory-usefulness

Usage (programmatic):
    from src.experiment_tracker import tag_job, record_result, compute_stats

    tag_job(job, "replan-threshold", "replan-after-second-failure")
    # ... run job ...
    record_result(job, "replan-threshold", "replan-after-second-failure")
    stats = compute_stats("replan-threshold")

CLI:
    python -m src.experiment_tracker report
    python -m src.experiment_tracker report --experiment replan-threshold
    python -m src.experiment_tracker report --experiment memory-usefulness --window-days 7
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

from src.state_store import Job, JobStatus

_EXPERIMENTS_DIR = Path(os.getenv("HELIX_CONFIG_DIR", "configs")) / "experiments"
_RESULTS_DIR = Path(os.getenv("HELIX_LOG_DIR", "logs")) / "experiments"


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

class ExperimentDefinition(BaseModel):
    name: str
    question: str
    variants: list[str]
    metric: str


class ExperimentResult(BaseModel):
    experiment: str
    variant: str
    job_id: str
    objective: str
    status: str                    # "completed" | "failed"
    recorded_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    metadata: dict[str, Any] = Field(default_factory=dict)


class VariantStats(BaseModel):
    variant: str
    runs: int
    successes: int
    success_rate: float


class DailyVariantStats(BaseModel):
    date: str
    variant: str
    runs: int
    successes: int
    success_rate: float


class VariantRecommendation(BaseModel):
    recommended_variant: str | None
    reason: str


# ---------------------------------------------------------------------------
# Experiment definitions
# ---------------------------------------------------------------------------

def load_experiment(name: str) -> ExperimentDefinition:
    """Load a single experiment definition by name."""
    path = _EXPERIMENTS_DIR / f"{name}.yaml"
    if not path.exists():
        raise FileNotFoundError(f"Experiment definition not found: {path}")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return ExperimentDefinition.model_validate(data)


def list_experiments() -> list[ExperimentDefinition]:
    """Load and return all experiment definitions from configs/experiments/."""
    if not _EXPERIMENTS_DIR.exists():
        return []
    results = []
    for p in sorted(_EXPERIMENTS_DIR.glob("*.yaml")):
        try:
            data = yaml.safe_load(p.read_text(encoding="utf-8"))
            results.append(ExperimentDefinition.model_validate(data))
        except Exception:
            pass
    return results


# ---------------------------------------------------------------------------
# Tagging and recording
# ---------------------------------------------------------------------------

def tag_job(job: Job, experiment: str, variant: str) -> None:
    """Tag a job with an experiment variant before running it.

    Persists the tag in job.metadata so it survives checkpointing.
    """
    job.metadata[f"experiment_{experiment}"] = variant
    job.save()


def record_result(job: Job, experiment: str, variant: str) -> ExperimentResult:
    """Persist the outcome of a job for the given experiment and variant.

    Call this after job reaches a terminal state (completed or failed).
    """
    _RESULTS_DIR.mkdir(parents=True, exist_ok=True)

    result = ExperimentResult(
        experiment=experiment,
        variant=variant,
        job_id=job.job_id,
        objective=job.objective,
        status=job.status.value,
    )

    log_path = _RESULTS_DIR / f"{experiment}.jsonl"
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(result.model_dump_json() + "\n")

    return result


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------

def compute_stats(experiment: str) -> list[VariantStats]:
    """Compute per-variant run counts and success rates for an experiment."""
    log_path = _RESULTS_DIR / f"{experiment}.jsonl"
    if not log_path.exists():
        return []

    counts: dict[str, int] = {}
    successes: dict[str, int] = {}

    for line in log_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            res = ExperimentResult.model_validate_json(line)
        except Exception:
            continue
        counts[res.variant] = counts.get(res.variant, 0) + 1
        if res.status == JobStatus.COMPLETED.value:
            successes[res.variant] = successes.get(res.variant, 0) + 1

    return [
        VariantStats(
            variant=v,
            runs=counts[v],
            successes=successes.get(v, 0),
            success_rate=successes.get(v, 0) / counts[v],
        )
        for v in sorted(counts)
    ]


def compute_daily_stats(experiment: str) -> list[DailyVariantStats]:
    """Compute per-day, per-variant run counts and success rates.

    Output is sorted by (date, variant) where date is UTC ISO day (YYYY-MM-DD).
    """
    log_path = _RESULTS_DIR / f"{experiment}.jsonl"
    if not log_path.exists():
        return []

    counts: dict[tuple[str, str], int] = {}
    successes: dict[tuple[str, str], int] = {}

    for line in log_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            res = ExperimentResult.model_validate_json(line)
        except Exception:
            continue

        date_key = res.recorded_at.astimezone(timezone.utc).date().isoformat()
        key = (date_key, res.variant)
        counts[key] = counts.get(key, 0) + 1
        if res.status == JobStatus.COMPLETED.value:
            successes[key] = successes.get(key, 0) + 1

    result: list[DailyVariantStats] = []
    for date_key, variant in sorted(counts):
        run_count = counts[(date_key, variant)]
        success_count = successes.get((date_key, variant), 0)
        result.append(
            DailyVariantStats(
                date=date_key,
                variant=variant,
                runs=run_count,
                successes=success_count,
                success_rate=success_count / run_count,
            )
        )
    return result


def compute_windowed_stats(
    experiment: str,
    window_days: int | None = None,
) -> list[VariantStats]:
    """Compute per-variant stats within an optional observed-day window.

    When window_days is None, this is equivalent to compute_stats(experiment).
    When window_days is provided, only the most recent observed days are used.
    """
    if window_days is not None and window_days <= 0:
        raise ValueError("window_days must be a positive integer")

    if window_days is None:
        return compute_stats(experiment)

    daily = compute_daily_stats(experiment)
    if not daily:
        return []

    all_dates = sorted({item.date for item in daily})
    selected_dates = set(all_dates[-window_days:])

    counts: dict[str, int] = {}
    successes: dict[str, int] = {}
    for item in daily:
        if item.date not in selected_dates:
            continue
        counts[item.variant] = counts.get(item.variant, 0) + item.runs
        successes[item.variant] = successes.get(item.variant, 0) + item.successes

    return [
        VariantStats(
            variant=v,
            runs=counts[v],
            successes=successes.get(v, 0),
            success_rate=successes.get(v, 0) / counts[v],
        )
        for v in sorted(counts)
    ]


def recommend_variant(
    stats: list[VariantStats],
    *,
    min_runs: int = 10,
    min_margin: float = 0.05,
) -> VariantRecommendation:
    """Recommend a winning variant only when evidence is strong enough.

    Rules:
    - Require at least one variant with min_runs.
    - If only one variant exists and has enough runs, recommend it.
    - With multiple variants, require top-1 margin over top-2 >= min_margin.
    """
    if not stats:
        return VariantRecommendation(
            recommended_variant=None,
            reason="No experiment runs recorded yet.",
        )

    ordered = sorted(stats, key=lambda item: item.success_rate, reverse=True)
    best = ordered[0]

    if best.runs < min_runs:
        return VariantRecommendation(
            recommended_variant=None,
            reason=(
                f"Insufficient evidence: best variant `{best.variant}` has "
                f"{best.runs} run(s), requires at least {min_runs}."
            ),
        )

    if len(ordered) == 1:
        return VariantRecommendation(
            recommended_variant=best.variant,
            reason=(
                f"Single variant with sufficient evidence ({best.runs} runs, "
                f"{best.success_rate:.1%} success)."
            ),
        )

    second = ordered[1]
    margin = best.success_rate - second.success_rate
    if margin < min_margin:
        return VariantRecommendation(
            recommended_variant=None,
            reason=(
                f"No clear winner: top margin {margin:.1%} is below required "
                f"{min_margin:.1%}."
            ),
        )

    return VariantRecommendation(
        recommended_variant=best.variant,
        reason=(
            f"Recommended `{best.variant}`: {best.success_rate:.1%} success "
            f"across {best.runs} runs; margin over next variant is {margin:.1%}."
        ),
    )


# ---------------------------------------------------------------------------
# CLI — python -m src.experiment_tracker report [--experiment <name>] [--window-days <int>]
# ---------------------------------------------------------------------------

def _print_report(target: str | None = None, window_days: int | None = None) -> None:
    if window_days is not None and window_days <= 0:
        print("window_days must be a positive integer.")
        sys.exit(1)

    experiments = [load_experiment(target)] if target else list_experiments()

    if not experiments:
        print("No experiment definitions found in configs/experiments/")
        sys.exit(0)

    for exp in experiments:
        print(f"\n{'=' * 64}")
        print(f"Experiment : {exp.name}")
        print(f"Question   : {exp.question}")
        print(f"Metric     : {exp.metric}")
        stats = compute_windowed_stats(exp.name, window_days=window_days)
        if not stats:
            print("  No results recorded yet.")
            continue
        if window_days is not None:
            print(f"Window     : last {window_days} observed day(s)")
        print(f"\n  {'Variant':<38}  {'Runs':>5}  {'Successes':>9}  {'Rate':>7}")
        print(f"  {'-' * 64}")
        for s in stats:
            print(
                f"  {s.variant:<38}  {s.runs:>5}  {s.successes:>9}  "
                f"{s.success_rate:>6.1%}"
            )

        min_runs = int(os.getenv("HELIX_MEMORY_RECOMMEND_MIN_RUNS", "10"))
        min_margin = float(os.getenv("HELIX_MEMORY_RECOMMEND_MIN_MARGIN", "0.05"))
        recommendation = recommend_variant(
            stats,
            min_runs=min_runs,
            min_margin=min_margin,
        )
        print(
            "\nRecommendation: "
            f"{recommendation.recommended_variant or 'none yet'}"
        )
        print(f"Reason       : {recommendation.reason}")


if __name__ == "__main__":
    args = sys.argv[1:]
    if not args or args[0] == "report":
        target = None
        window_days = None
        if "--experiment" in args:
            idx = args.index("--experiment")
            target = args[idx + 1] if idx + 1 < len(args) else None
        if "--window-days" in args:
            idx = args.index("--window-days")
            raw_value = args[idx + 1] if idx + 1 < len(args) else None
            try:
                window_days = int(raw_value) if raw_value is not None else None
            except Exception:
                print("--window-days must be an integer")
                sys.exit(1)
        _print_report(target, window_days=window_days)
    else:
        print(f"Unknown command: {args[0]}")
        print(
            "Usage: python -m src.experiment_tracker report "
            "[--experiment <name>] [--window-days <int>]"
        )
        sys.exit(1)
