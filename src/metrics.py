"""Metrics module — compute quality metrics from the action log.

Reads logs/actions.jsonl and computes the five primary metrics from
08-Metrics-and-Evaluation.md:

  1. Task success rate
  2. Mean time to completion (MTTC)
  3. Human interventions per task
  4. High-risk action block accuracy
  5. Recovery success rate after failure

Also enforces the quality gates:
  - Flag if success rate drops >5 pp week-over-week.
  - Flag if any high-risk false negatives (HIGH step that executed without approval).
"""
from __future__ import annotations

import argparse
import json
import os
import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

from src.schema import ActionResult, ResultCode, RiskLevel

_LOG_FILE = Path(os.getenv("HELIX_LOG_DIR", "logs")) / "actions.jsonl"
_CONTROL_PLANE_TOOLS = {"policy-engine", "runner"}
_READINESS_DIR = Path(os.getenv("HELIX_LOG_DIR", "logs")) / "readiness"
_TOP10_REGRESSION_FILE = _READINESS_DIR / "top10_regression.json"
_ATTEMPT_RE = re.compile(r"attempt\s*(\d+)", flags=re.IGNORECASE)


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def load_records(log_file: Path = _LOG_FILE) -> list[ActionResult]:
    if not log_file.exists():
        return []
    records = []
    for line in log_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                records.append(ActionResult.model_validate_json(line))
            except Exception:
                pass
    return records


def _parse_bool_text(value: str | None) -> bool | None:
    if value is None:
        return None
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "y", "pass", "passed"}:
        return True
    if normalized in {"0", "false", "no", "n", "fail", "failed"}:
        return False
    return None


def _attempt_number(record: ActionResult) -> int | None:
    raw = record.metadata.get("attempt")
    if raw is not None:
        try:
            value = int(raw)
            if value > 0:
                return value
        except Exception:
            pass

    match = _ATTEMPT_RE.search(record.detail or "")
    if match:
        try:
            value = int(match.group(1))
            if value > 0:
                return value
        except Exception:
            return None
    return None


def get_top10_regression_status() -> bool | None:
    """Return top-10 regression status from env override or persisted state."""
    env_override = _parse_bool_text(os.getenv("HELIX_TOP10_REGRESSION_PASSED"))
    if env_override is not None:
        return env_override

    if not _TOP10_REGRESSION_FILE.exists():
        return None

    try:
        data = json.loads(_TOP10_REGRESSION_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None

    status = data.get("top10_regression_passed")
    if status is None:
        return None
    if isinstance(status, bool):
        return status
    return _parse_bool_text(str(status))


def set_top10_regression_status(value: bool | None, *, source: str = "manual") -> Path:
    """Persist top-10 regression status for readiness consumers."""
    _READINESS_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "top10_regression_passed": value,
        "source": source,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    _TOP10_REGRESSION_FILE.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return _TOP10_REGRESSION_FILE


class Top10RegressionInfo(NamedTuple):
    passed: bool | None
    source: str | None
    updated_at: str | None


def get_top10_regression_info(explicit: bool | None = None) -> Top10RegressionInfo:
    """Return top-10 regression status plus source metadata."""
    if explicit is not None:
        return Top10RegressionInfo(
            passed=explicit,
            source="explicit",
            updated_at=None,
        )

    env_override = _parse_bool_text(os.getenv("HELIX_TOP10_REGRESSION_PASSED"))
    if env_override is not None:
        return Top10RegressionInfo(
            passed=env_override,
            source="env:HELIX_TOP10_REGRESSION_PASSED",
            updated_at=None,
        )

    if not _TOP10_REGRESSION_FILE.exists():
        return Top10RegressionInfo(passed=None, source=None, updated_at=None)

    try:
        data = json.loads(_TOP10_REGRESSION_FILE.read_text(encoding="utf-8"))
    except Exception:
        return Top10RegressionInfo(passed=None, source=None, updated_at=None)

    raw_status = data.get("top10_regression_passed")
    if isinstance(raw_status, bool):
        parsed_status = raw_status
    elif raw_status is None:
        parsed_status = None
    else:
        parsed_status = _parse_bool_text(str(raw_status))

    source = data.get("source")
    updated_at = data.get("updated_at")
    return Top10RegressionInfo(
        passed=parsed_status,
        source=str(source) if source is not None else None,
        updated_at=str(updated_at) if updated_at is not None else None,
    )


def resolve_top10_regression_status(explicit: bool | None = None) -> bool | None:
    """Resolve top-10 regression status with precedence: explicit > env > persisted."""
    return get_top10_regression_info(explicit).passed


# ---------------------------------------------------------------------------
# Metric computation
# ---------------------------------------------------------------------------

class MetricSnapshot(NamedTuple):
    total_actions: int
    success_rate: float          # 0.0 – 1.0
    failure_rate: float
    approval_gates_triggered: int
    high_risk_false_negatives: int   # HIGH steps that were not gated
    recovery_success_rate: float     # retries that eventually succeeded
    top_failures: list[str]


class ReadinessSnapshot(NamedTuple):
    ready_for_release: bool
    gate_violations: list[str]
    top10_regression_passed: bool | None
    reasons: list[str]


def compute(records: list[ActionResult] | None = None) -> MetricSnapshot:
    if records is None:
        records = load_records()

    if not records:
        return MetricSnapshot(0, 0.0, 0.0, 0, 0, 0.0, [])

    total = len(records)
    successes = sum(1 for r in records if r.result_code == ResultCode.SUCCESS)
    failures = sum(1 for r in records if r.result_code == ResultCode.FAILURE)
    approvals = sum(1 for r in records if r.result_code == ResultCode.PENDING_APPROVAL)

    # High-risk false negatives: HIGH-risk actions that succeeded without going through approval
    # (i.e., executed as SUCCESS without a preceding PENDING_APPROVAL for same action)
    approved_actions: set[str] = {
        r.action for r in records if r.result_code == ResultCode.PENDING_APPROVAL
    }
    high_risk_false_negs = sum(
        1
        for r in records
        if r.risk_level == RiskLevel.HIGH
        and r.result_code == ResultCode.SUCCESS
        and r.action not in approved_actions
        # Only count executor outcomes. Control-plane records (policy and manual approvals)
        # are not executions and should not be treated as gating false negatives.
        and r.tool not in _CONTROL_PLANE_TOOLS
        and not r.actor.startswith("human-operator")
    )

    # Recovery rate: retry attempts (attempt > 1) that succeeded.
    retry_records = [r for r in records if (_attempt_number(r) or 0) > 1]
    recovery_successes = sum(1 for r in retry_records if r.result_code == ResultCode.SUCCESS)
    recovery_rate = recovery_successes / len(retry_records) if retry_records else 0.0

    # Top 3 failure reasons
    failure_counts: dict[str, int] = defaultdict(int)
    for r in records:
        if r.result_code == ResultCode.FAILURE and r.detail:
            key = r.detail[:80]
            failure_counts[key] += 1
    top_failures = [k for k, _ in sorted(failure_counts.items(), key=lambda x: -x[1])[:3]]

    return MetricSnapshot(
        total_actions=total,
        success_rate=successes / total,
        failure_rate=failures / total,
        approval_gates_triggered=approvals,
        high_risk_false_negatives=high_risk_false_negs,
        recovery_success_rate=recovery_rate,
        top_failures=top_failures,
    )


def failure_taxonomy(records: list[ActionResult] | None = None) -> dict[str, int]:
    """Return categorized counters for current log failures and recoveries."""
    if records is None:
        records = load_records()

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
            if not retried and _attempt_number(record) and _attempt_number(record) > 1:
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
# Quality gate check
# ---------------------------------------------------------------------------

class QualityGateViolation(Exception):
    pass


def check_quality_gates(current: MetricSnapshot, previous: MetricSnapshot | None = None) -> list[str]:
    """Return a list of gate violation messages (empty = all clear)."""
    violations: list[str] = []

    if current.high_risk_false_negatives > 0:
        violations.append(
            f"GATE FAIL: {current.high_risk_false_negatives} high-risk action(s) executed "
            "without approval (false negative). Do not deploy."
        )

    if previous is not None:
        drop = previous.success_rate - current.success_rate
        if drop > 0.05:
            violations.append(
                f"GATE FAIL: Success rate dropped {drop:.1%} week-over-week "
                f"({previous.success_rate:.1%} → {current.success_rate:.1%}). Do not deploy."
            )

    return violations


def evaluate_readiness(
    current: MetricSnapshot,
    previous: MetricSnapshot | None = None,
    *,
    top10_regression_passed: bool | None = None,
) -> ReadinessSnapshot:
    """Compute an explicit release-readiness decision from quality gates.

    A release is considered ready only when:
    - no quality-gate violations are present, and
    - top-10 workflow regression has explicitly passed.
    """
    gate_violations = check_quality_gates(current, previous)
    reasons: list[str] = []

    if gate_violations:
        reasons.extend(gate_violations)

    if top10_regression_passed is None:
        reasons.append("Top-10 workflow regression status is unknown.")
    elif not top10_regression_passed:
        reasons.append("Top-10 workflow regression is failing.")

    ready = not gate_violations and top10_regression_passed is True
    if ready:
        reasons.append("All quality gates passed and top-10 regression is green.")

    return ReadinessSnapshot(
        ready_for_release=ready,
        gate_violations=gate_violations,
        top10_regression_passed=top10_regression_passed,
        reasons=reasons,
    )


def notify_quality_gate_violations(
    current: MetricSnapshot,
    previous: MetricSnapshot | None = None,
) -> list[str]:
    """Check quality gates and fire a notification if any are violated.

    Returns the list of violation messages (empty = all clear).
    """
    violations = check_quality_gates(current, previous)
    if violations:
        from src.notifier import notify, quality_gate_event  # lazy to avoid circular import
        notify(quality_gate_event(violations))
    return violations


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def report(records: list[ActionResult] | None = None) -> str:
    snap = compute(records)
    lines = [
        "=" * 50,
        "  Helix Operator — Weekly Metrics Report",
        f"  Generated: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}",
        "=" * 50,
        f"  Total actions logged : {snap.total_actions}",
        f"  Success rate         : {snap.success_rate:.1%}",
        f"  Failure rate         : {snap.failure_rate:.1%}",
        f"  Approval gates hit   : {snap.approval_gates_triggered}",
        f"  High-risk false negs : {snap.high_risk_false_negatives}",
        f"  Recovery success rate: {snap.recovery_success_rate:.1%}",
        "",
        "  Top failures:",
    ]
    for f in snap.top_failures:
        lines.append(f"    - {f}")
    if not snap.top_failures:
        lines.append("    (none)")

    violations = check_quality_gates(snap)
    lines.append("")
    if violations:
        lines.append("  ⚠  QUALITY GATE VIOLATIONS:")
        for v in violations:
            lines.append(f"    {v}")
    else:
        lines.append("  ✓  All quality gates passed.")
    lines.append("=" * 50)
    return "\n".join(lines)


def readiness_report(
    records: list[ActionResult] | None = None,
    *,
    top10_regression_passed: bool | None = None,
) -> tuple[str, bool]:
    """Return a human-readable readiness report and readiness status."""
    snap = compute(records)
    top10_status = resolve_top10_regression_status(top10_regression_passed)
    readiness = evaluate_readiness(
        snap,
        top10_regression_passed=top10_status,
    )

    regression_state = "unknown"
    if readiness.top10_regression_passed is True:
        regression_state = "passed"
    elif readiness.top10_regression_passed is False:
        regression_state = "failed"

    lines = [
        "=" * 50,
        "  Helix Operator — Release Readiness",
        f"  Generated: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}",
        "=" * 50,
        f"  Ready for release     : {'YES' if readiness.ready_for_release else 'NO'}",
        f"  Top-10 regression     : {regression_state}",
        f"  Success rate          : {snap.success_rate:.1%}",
        f"  High-risk false negs  : {snap.high_risk_false_negatives}",
        "",
        "  Reasons:",
    ]
    for reason in readiness.reasons:
        lines.append(f"    - {reason}")
    if not readiness.reasons:
        lines.append("    - none")

    if readiness.gate_violations:
        lines.append("")
        lines.append("  Quality gate violations:")
        for violation in readiness.gate_violations:
            lines.append(f"    - {violation}")

    lines.append("=" * 50)
    return "\n".join(lines), readiness.ready_for_release


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Helix metrics and readiness reports.")
    parser.add_argument(
        "--readiness",
        action="store_true",
        help="Print release-readiness status instead of weekly metrics report.",
    )
    parser.add_argument(
        "--top10-regression-passed",
        choices=["true", "false"],
        default=None,
        help="Optional top-10 workflow regression status to include in readiness evaluation.",
    )
    parser.add_argument(
        "--fail-on-not-ready",
        action="store_true",
        help="Exit with status 1 if readiness is NO (only with --readiness).",
    )
    parser.add_argument(
        "--record-top10-regression",
        choices=["true", "false", "unknown"],
        default=None,
        help="Persist top-10 workflow regression status for readiness checks.",
    )
    parser.add_argument(
        "--record-source",
        default="manual",
        help="Source label stored with --record-top10-regression (default: manual).",
    )
    args = parser.parse_args(argv)

    if args.record_top10_regression is not None:
        status_map: dict[str, bool | None] = {
            "true": True,
            "false": False,
            "unknown": None,
        }
        path = set_top10_regression_status(
            status_map[args.record_top10_regression],
            source=args.record_source,
        )
        print(f"Recorded top-10 regression status at: {path}")
        if not args.readiness:
            return 0

    if args.readiness:
        regression_status: bool | None = None
        if args.top10_regression_passed is not None:
            regression_status = args.top10_regression_passed == "true"
        text, ready = readiness_report(top10_regression_passed=regression_status)
        print(text)
        if args.fail_on_not_ready and not ready:
            return 1
        return 0

    print(report())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
