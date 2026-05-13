"""Executor — single-step execution with retry, timeout, and telemetry.

Provides a dedicated execution layer for running one step through an executor
adapter under Protocol D controls:
- per-attempt timeout
- bounded retries
- exponential backoff
- structured ActionResult telemetry for every attempt

CLI
---
    python -m src.executor run '{"index":0,"description":"take screenshot","risk_level":"low"}'
"""
from __future__ import annotations

import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError

from src import telemetry
from src.schema import ActionResult, ResultCode, RiskLevel
from src.state_store import Step

_MAX_RETRIES = int(os.getenv("HELIX_MAX_RETRIES", "2"))
_STEP_TIMEOUT_SECS = float(os.getenv("HELIX_STEP_TIMEOUT", "30"))
_BACKOFF_BASE_SECS = float(os.getenv("HELIX_BACKOFF_BASE", "2"))
_RETRY_TIMEOUT_MULTIPLIER = float(os.getenv("HELIX_RETRY_TIMEOUT_MULTIPLIER", "1.5"))


def _coerce_risk_level(value: str) -> RiskLevel:
    try:
        return RiskLevel(value)
    except ValueError:
        return RiskLevel.MEDIUM


def _timeout_result(step: Step, attempt: int, timeout_secs: float) -> ActionResult:
    return ActionResult(
        actor="executor",
        action=step.description,
        tool="executor-timeout",
        risk_level=_coerce_risk_level(step.risk_level),
        result_code=ResultCode.FAILURE,
        detail=f"Step timed out after {timeout_secs}s (attempt {attempt + 1})",
        metadata={"attempt": attempt + 1, "timeout_seconds": timeout_secs},
    )


def _exception_result(step: Step, attempt: int, exc: Exception) -> ActionResult:
    return ActionResult(
        actor="executor",
        action=step.description,
        tool="executor-exception",
        risk_level=_coerce_risk_level(step.risk_level),
        result_code=ResultCode.FAILURE,
        detail=f"Executor exception on attempt {attempt + 1}: {exc}",
    )


def _timeout_for_attempt(attempt: int) -> float:
    """Increase timeout for later attempts to absorb transient UI delays."""
    if attempt <= 0:
        return _STEP_TIMEOUT_SECS
    return _STEP_TIMEOUT_SECS * (_RETRY_TIMEOUT_MULTIPLIER ** attempt)


def _run_once_with_timeout(step: Step, executor_fn, attempt: int) -> ActionResult:
    timeout_secs = _timeout_for_attempt(attempt)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(executor_fn, step, attempt)
        try:
            result = future.result(timeout=timeout_secs)
        except FuturesTimeoutError:
            return _timeout_result(step, attempt, timeout_secs)
        except Exception as exc:  # pragma: no cover - defensive conversion path
            return _exception_result(step, attempt, exc)

    if not isinstance(result, ActionResult):
        return ActionResult(
            actor="executor",
            action=step.description,
            tool="executor-invalid-result",
            risk_level=_coerce_risk_level(step.risk_level),
            result_code=ResultCode.FAILURE,
            detail="Executor returned a non-ActionResult value.",
        )
    return result


def run_step_with_retry(step: Step, executor_fn) -> ActionResult:
    """Run a single step with Protocol D retry controls and telemetry."""
    retries = max(1, _MAX_RETRIES)
    last_result: ActionResult | None = None

    for attempt in range(retries):
        result = _run_once_with_timeout(step, executor_fn, attempt)
        # Normalize retry metadata for downstream observability metrics.
        result.metadata["attempt"] = attempt + 1
        result.metadata["max_attempts"] = retries
        result.metadata["retried"] = attempt > 0
        result.metadata.setdefault("timeout_seconds", _timeout_for_attempt(attempt))
        telemetry.record(result)

        if result.succeeded() or result.result_code in (
            ResultCode.BLOCKED,
            ResultCode.PENDING_APPROVAL,
            ResultCode.PENDING_SECOND_APPROVAL,
        ):
            return result

        last_result = result
        if attempt < retries - 1:
            backoff = _BACKOFF_BASE_SECS * (2 ** attempt)
            time.sleep(backoff)

    assert last_result is not None
    last_result.detail = f"[Escalated after {retries} retries] " + last_result.detail
    return last_result


def _stub_executor(step: Step, attempt: int) -> ActionResult:
    return ActionResult(
        actor="executor-cli",
        action=step.description,
        tool="executor-stub",
        risk_level=_coerce_risk_level(step.risk_level),
        result_code=ResultCode.SUCCESS,
        detail=f"Debug stub executed step at attempt {attempt + 1}.",
    )


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Helix step executor")
    sub = parser.add_subparsers(dest="cmd")

    run_p = sub.add_parser("run", help="Execute a single step from JSON")
    run_p.add_argument("step_json", help='JSON step payload, e.g. {"index":0,"description":"x","risk_level":"low"}')

    args = parser.parse_args()

    if args.cmd != "run":
        parser.print_help()
        sys.exit(1)

    try:
        payload = json.loads(args.step_json)
        step = Step(
            index=int(payload["index"]),
            description=str(payload["description"]),
            risk_level=str(payload.get("risk_level", "low")),
        )
    except Exception as exc:
        print(f"Invalid step JSON: {exc}")
        sys.exit(2)

    result = run_step_with_retry(step, _stub_executor)
    print(result.model_dump_json(indent=2))
    sys.exit(0 if result.succeeded() else 1)
