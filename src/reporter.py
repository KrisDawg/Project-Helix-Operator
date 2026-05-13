"""Reporter — weekly report generator matching 08-Metrics-and-Evaluation.md.

Produces a Markdown report containing:
  - Metric snapshot (success rate, failures, approval gates, false negatives)
  - Top 3 failures with action and detail
  - Corrective actions derived from metric data
  - Next week experiments from the experiment backlog

Output: logs/reports/weekly-<YYYY-MM-DD>.md  (one per calendar day)

CLI:
    python -m src.reporter
    python -m src.reporter --out custom/path/report.md
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

from src.completion_scorecard import evaluate
from src.metrics import (
    MetricSnapshot,
    compute,
    evaluate_readiness,
    failure_taxonomy,
    get_top10_regression_info,
    load_records,
)
from src.schema import ResultCode

_REPORTS_DIR = Path(os.getenv("HELIX_LOG_DIR", "logs")) / "reports"


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _top_failures(n: int = 3) -> list[tuple[str, str]]:
    """Return up to n (action, detail) pairs for the most recent distinct failures."""
    records = load_records()
    failures = [r for r in records if r.result_code == ResultCode.FAILURE]
    seen: set[str] = set()
    result: list[tuple[str, str]] = []
    for r in reversed(failures):
        if r.action not in seen:
            seen.add(r.action)
            result.append((r.action, r.detail or "no detail recorded"))
        if len(result) >= n:
            break
    return result


def _corrective_actions(
    snapshot: MetricSnapshot,
    failures: list[tuple[str, str]],
) -> list[str]:
    """Derive corrective actions from the metric snapshot and failure list."""
    actions: list[str] = []

    if snapshot.high_risk_false_negatives > 0:
        actions.append(
            f"**CRITICAL** — {snapshot.high_risk_false_negatives} high-risk false "
            "negative(s) detected. Audit `src/policy_engine.py` keyword list immediately."
        )

    if snapshot.success_rate < 0.85:
        actions.append(
            f"Success rate {snapshot.success_rate:.1%} is below the 85 % floor. "
            "Review top failures and consider extending `HELIX_MAX_RETRIES` or "
            "`HELIX_MAX_REPLANS`."
        )

    if snapshot.recovery_success_rate < 0.5 and snapshot.total_actions > 0:
        actions.append(
            "Recovery success rate is below 50 %. "
            "Consider improving the replan prompt in `src/replanner.py`."
        )

    for action, detail in failures[:2]:
        truncated = detail[:100] + "…" if len(detail) > 100 else detail
        actions.append(f'Investigate recurring failure: "{action}" — {truncated}')

    if not actions:
        actions.append(
            "No critical issues this week. Continue current experiment cycles."
        )

    return actions


def _next_experiments() -> list[str]:
    """Summarise open experiments from configs/experiments/."""
    try:
        from src.experiment_tracker import compute_stats, list_experiments

        exps = list_experiments()
        if not exps:
            return ["No experiments defined in `configs/experiments/`."]

        lines: list[str] = []
        for exp in exps:
            stats = compute_stats(exp.name)
            if not stats:
                lines.append(
                    f"**{exp.name}** — {exp.question} *(no data yet — needs first runs)*"
                )
            else:
                total = sum(s.runs for s in stats)
                best = max(stats, key=lambda s: s.success_rate)
                lines.append(
                    f"**{exp.name}** — {total} run(s) recorded; "
                    f"leading variant: `{best.variant}` at {best.success_rate:.1%}."
                )
        return lines
    except Exception as exc:
        return [f"Experiment tracker unavailable: {exc}"]


def _detail_value(detail: str, key: str) -> str | None:
    marker = f"{key}="
    if marker not in detail:
        return None
    return detail.split(marker, 1)[1].split(";", 1)[0]


def _memory_effectiveness(records) -> tuple[float, float, float, float]:
    selected = [
        r for r in records
        if r.tool == "memory-context" and r.action.startswith("memory-context selected job")
    ]
    outcomes = [
        r for r in records
        if r.tool == "memory-context" and r.action.startswith("memory-context outcome job")
    ]

    if not selected:
        return 0.0, 0.0, 0.0, 0.0

    total_hits = 0
    for r in selected:
        count_part = _detail_value(r.detail, "hints_used")
        if count_part is None:
            continue
        try:
            total_hits += int(count_part)
        except Exception:
            continue

    hits_per_run = total_hits / max(1, len(selected))
    improved_runs = sum(1 for r in outcomes if r.result_code == ResultCode.SUCCESS)
    improved_rate = improved_runs / max(1, len(outcomes))

    on_outcomes = [r for r in outcomes if _detail_value(r.detail, "enabled") == "true"]
    off_outcomes = [r for r in outcomes if _detail_value(r.detail, "enabled") == "false"]
    on_success = sum(1 for r in on_outcomes if r.result_code == ResultCode.SUCCESS)
    off_success = sum(1 for r in off_outcomes if r.result_code == ResultCode.SUCCESS)
    on_success_rate = on_success / len(on_outcomes) if on_outcomes else 0.0
    off_success_rate = off_success / len(off_outcomes) if off_outcomes else 0.0

    return hits_per_run, improved_rate, on_success_rate, off_success_rate


def _memory_usefulness_experiment_summary(
    window_days: int | None = None,
) -> list[str]:
    """Return compact lines describing memory-usefulness experiment standings."""
    try:
        from src.experiment_tracker import compute_windowed_stats, recommend_variant

        if window_days is not None and window_days <= 0:
            return ["Invalid memory window: window_days must be a positive integer."]

        stats = compute_windowed_stats("memory-usefulness", window_days=window_days)
        if not stats:
            return ["No runs recorded for `memory-usefulness` yet."]

        total_runs = sum(s.runs for s in stats)
        best = max(stats, key=lambda s: s.success_rate)

        by_variant = {s.variant: s for s in stats}
        persistent = by_variant.get("persistent-structured-memory")
        no_memory = by_variant.get("no-memory")
        min_runs = int(os.getenv("HELIX_MEMORY_RECOMMEND_MIN_RUNS", "10"))
        min_margin = float(os.getenv("HELIX_MEMORY_RECOMMEND_MIN_MARGIN", "0.05"))
        recommendation = recommend_variant(
            stats,
            min_runs=min_runs,
            min_margin=min_margin,
        )

        lines = [
            f"Total runs: {total_runs}",
            f"Best variant: `{best.variant}` ({best.success_rate:.1%} success)",
        ]
        if window_days is not None:
            lines.insert(0, f"Window: last {window_days} observed day(s)")
        if persistent and no_memory:
            delta = persistent.success_rate - no_memory.success_rate
            lines.append(
                "Persistent vs no-memory delta: "
                f"{delta:+.1%} ({persistent.success_rate:.1%} vs {no_memory.success_rate:.1%})"
            )
        else:
            lines.append(
                "Persistent vs no-memory delta: unavailable "
                "(requires both `persistent-structured-memory` and `no-memory` runs)."
            )
        if recommendation.recommended_variant:
            lines.append(f"Recommendation: `{recommendation.recommended_variant}`")
        else:
            lines.append("Recommendation: none yet")
        lines.append(f"Recommendation rationale: {recommendation.reason}")
        return lines
    except Exception as exc:
        return [f"Memory experiment summary unavailable: {exc}"]


def _failure_taxonomy(records) -> dict[str, int]:
    """Return categorized counters for recurring failure modes and recovery signal."""
    counters = {
        "transient_recovered": 0,
        "transient_unrecovered": 0,
        "validation_failures": 0,
        "policy_blocked": 0,
        "timeout_failures": 0,
        "other_failures": 0,
    }

    validation_keywords = (
        "value must",
        "invalid",
        "validation",
        "missing required",
        "schema",
    )
    timeout_keywords = ("timeout", "timed out")
    transient_keywords = (
        "connection refused",
        "connection reset",
        "temporarily unavailable",
        "service unavailable",
        "network",
        "stale element",
        "not interactable",
    )

    for record in records:
        detail_lower = (record.detail or "").lower()
        metadata = record.metadata or {}

        if record.result_code == ResultCode.SUCCESS:
            retried = bool(metadata.get("retried"))
            if not retried and "retried=true" in detail_lower:
                retried = True
            if not retried and int(metadata.get("attempt", 1) or 1) > 1:
                retried = True
            if retried:
                counters["transient_recovered"] += 1
            continue

        if record.result_code == ResultCode.BLOCKED:
            counters["policy_blocked"] += 1
            continue

        if record.result_code != ResultCode.FAILURE:
            continue

        if any(token in detail_lower for token in timeout_keywords):
            counters["timeout_failures"] += 1
        elif any(token in detail_lower for token in validation_keywords):
            counters["validation_failures"] += 1
        elif any(token in detail_lower for token in transient_keywords):
            counters["transient_unrecovered"] += 1
        else:
            counters["other_failures"] += 1

    return counters

# ---------------------------------------------------------------------------
# Report generation
# ---------------------------------------------------------------------------

def generate(
    output_path: Path | None = None,
    memory_window_days: int | None = None,
) -> Path:
    """Generate the weekly report Markdown file and return its path."""
    if memory_window_days is not None and memory_window_days <= 0:
        raise ValueError("memory_window_days must be a positive integer")

    now = datetime.now(timezone.utc)
    date_str = now.strftime("%Y-%m-%d")

    records = load_records()
    snapshot = compute(records)
    (
        memory_hits_per_run,
        memory_improved_rate,
        memory_on_success_rate,
        memory_off_success_rate,
    ) = _memory_effectiveness(records)
    failures = _top_failures()
    failure_taxonomy_snapshot = failure_taxonomy(records)
    corrections = _corrective_actions(snapshot, failures)
    experiments = _next_experiments()
    top10_info = get_top10_regression_info()
    top10_regression_passed = top10_info.passed
    readiness = evaluate_readiness(
        snapshot,
        top10_regression_passed=top10_regression_passed,
    )
    decision = "GO" if readiness.ready_for_release else "NO-GO"

    lines: list[str] = [
        f"# Weekly Operator Report — {date_str}",
        "",
        "## Release Readiness",
        "",
        f"- Deployment decision: **{decision}**",
        f"- Top-10 regression status: {'passed' if top10_regression_passed is True else 'failed' if top10_regression_passed is False else 'unknown'}",
        f"- Top-10 regression source: {top10_info.source or 'unknown'}",
        f"- Top-10 regression updated at: {top10_info.updated_at or 'unknown'}",
    ]
    for reason in readiness.reasons:
        lines.append(f"- {reason}")

    lines += [
        "",
        "## Metric Snapshot",
        "",
        "| Metric | Value |",
        "|--------|-------|",
        f"| Total actions | {snapshot.total_actions} |",
        f"| Success rate | {snapshot.success_rate:.1%} |",
        f"| Failure rate | {snapshot.failure_rate:.1%} |",
        f"| Approval gates triggered | {snapshot.approval_gates_triggered} |",
        f"| High-risk false negatives | {snapshot.high_risk_false_negatives} |",
        f"| Recovery success rate | {snapshot.recovery_success_rate:.1%} |",
        f"| Memory hits used per run | {memory_hits_per_run:.2f} |",
        f"| Runs improved after memory hit | {memory_improved_rate:.1%} |",
        f"| Memory-hints ON run success | {memory_on_success_rate:.1%} |",
        f"| Memory-hints OFF run success | {memory_off_success_rate:.1%} |",
        "",
        "## Failure Taxonomy",
        "",
        f"- Transient recovered: {failure_taxonomy_snapshot['transient_recovered']}",
        f"- Transient unrecovered: {failure_taxonomy_snapshot['transient_unrecovered']}",
        f"- Validation failures: {failure_taxonomy_snapshot['validation_failures']}",
        f"- Policy blocked: {failure_taxonomy_snapshot['policy_blocked']}",
        f"- Timeout failures: {failure_taxonomy_snapshot['timeout_failures']}",
        f"- Other failures: {failure_taxonomy_snapshot['other_failures']}",
        "",
        "## Top 3 Failures",
        "",
    ]

    if failures:
        for i, (action, detail) in enumerate(failures, 1):
            lines.append(f"{i}. **{action}** — {detail}")
    else:
        lines.append("_No failures recorded this period._")

    lines += [
        "",
        "## Corrective Actions",
        "",
    ]
    for c in corrections:
        lines.append(f"- {c}")

    lines += [
        "",
        "## Next Week Experiments",
        "",
    ]
    for e in experiments:
        lines.append(f"- {e}")

    memory_experiment_summary = _memory_usefulness_experiment_summary(memory_window_days)
    lines += [
        "",
        "## Memory Usefulness Experiment",
        "",
    ]
    for item in memory_experiment_summary:
        lines.append(f"- {item}")

    scorecard_lines = _completion_scorecard_lines()
    lines += [
        "",
        "## Professional Completion Scorecard",
        "",
    ]
    for line in scorecard_lines:
        lines.append(line)

    lines += [
        "",
        "---",
        f"*Generated {now.isoformat()} UTC by `python -m src.reporter`*",
    ]

    report_text = "\n".join(lines) + "\n"

    if output_path is None:
        _REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        output_path = _REPORTS_DIR / f"weekly-{date_str}.md"

    output_path.write_text(report_text, encoding="utf-8")
    return output_path

def _completion_scorecard_lines() -> list[str]:
    """Return a compact completion scorecard summary for the weekly report."""
    try:
        scorecard = evaluate(Path(".").resolve())
        lines = [
            f"Professional completion: **{scorecard.completion_percent:.2f}%**",
            "",
            "| Criterion | Score | Weight |",
            "|-----------|-------|--------|",
        ]
        for criterion in scorecard.criteria:
            lines.append(
                f"| {criterion.key} | {criterion.score * 100:.1f}% | {criterion.weight} |"
            )
        return lines
    except Exception as exc:
        return [f"Completion scorecard unavailable: {exc}"]


# ---------------------------------------------------------------------------
# CLI — python -m src.reporter [--out <path>]
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Generate weekly operator report.")
    parser.add_argument("--out", type=str, default=None, help="Output path for the report.")
    parser.add_argument(
        "--memory-window-days",
        type=int,
        default=None,
        help="Optional observed-day window for memory-usefulness summary.",
    )
    parsed = parser.parse_args()

    out = Path(parsed.out) if parsed.out else None
    path = generate(out, memory_window_days=parsed.memory_window_days)
    print(f"Report written to: {path}")
