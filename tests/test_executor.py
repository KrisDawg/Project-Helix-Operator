"""Unit tests for src/executor.py."""
from __future__ import annotations

import time

import pytest

import src.executor as ex
from src.schema import ActionResult, ResultCode, RiskLevel
from src.state_store import Step


@pytest.fixture(autouse=True)
def _fast_retries(monkeypatch):
    monkeypatch.setattr(ex, "_MAX_RETRIES", 2)
    monkeypatch.setattr(ex, "_BACKOFF_BASE_SECS", 0)
    monkeypatch.setattr(ex, "_RETRY_TIMEOUT_MULTIPLIER", 1.5)


def _step() -> Step:
    return Step(index=0, description="test-step", risk_level="low")


def test_run_step_with_retry_success_first_attempt(monkeypatch):
    events = []
    monkeypatch.setattr(ex.telemetry, "record", lambda result: events.append(result))

    def ok_executor(step, attempt):
        return ActionResult(
            actor="test",
            action=step.description,
            tool="mock",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
        )

    result = ex.run_step_with_retry(_step(), ok_executor)
    assert result.result_code == ResultCode.SUCCESS
    assert result.metadata["attempt"] == 1
    assert result.metadata["max_attempts"] == 2
    assert result.metadata["retried"] is False
    assert len(events) == 1


def test_run_step_with_retry_escalates_after_retries(monkeypatch):
    events = []
    monkeypatch.setattr(ex.telemetry, "record", lambda result: events.append(result))

    def fail_executor(step, attempt):
        return ActionResult(
            actor="test",
            action=step.description,
            tool="mock",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.FAILURE,
            detail=f"fail-attempt-{attempt + 1}",
        )

    result = ex.run_step_with_retry(_step(), fail_executor)
    assert result.result_code == ResultCode.FAILURE
    assert "Escalated after 2 retries" in result.detail
    assert events[0].metadata["attempt"] == 1
    assert events[1].metadata["attempt"] == 2
    assert events[1].metadata["retried"] is True
    assert len(events) == 2


def test_run_step_with_retry_converts_exception(monkeypatch):
    events = []
    monkeypatch.setattr(ex.telemetry, "record", lambda result: events.append(result))

    def broken_executor(step, attempt):
        raise RuntimeError("boom")

    result = ex.run_step_with_retry(_step(), broken_executor)
    assert result.result_code == ResultCode.FAILURE
    assert "Executor exception" in result.detail
    assert len(events) == 2


def test_run_step_with_retry_times_out(monkeypatch):
    monkeypatch.setattr(ex, "_MAX_RETRIES", 1)
    monkeypatch.setattr(ex, "_STEP_TIMEOUT_SECS", 0.01)

    def slow_executor(step, attempt):
        time.sleep(0.1)
        return ActionResult(
            actor="test",
            action=step.description,
            tool="mock",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="late-success",
        )

    result = ex.run_step_with_retry(_step(), slow_executor)
    assert result.result_code == ResultCode.FAILURE
    assert "timed out" in result.detail.lower()
    assert result.metadata["timeout_seconds"] == pytest.approx(0.01)


def test_run_step_with_retry_increases_timeout_on_retry(monkeypatch):
    monkeypatch.setattr(ex, "_MAX_RETRIES", 2)
    monkeypatch.setattr(ex, "_STEP_TIMEOUT_SECS", 0.01)
    monkeypatch.setattr(ex, "_RETRY_TIMEOUT_MULTIPLIER", 3.0)

    events = []
    monkeypatch.setattr(ex.telemetry, "record", lambda result: events.append(result))

    def transient_slow_executor(step, attempt):
        # Force deterministic behavior:
        # - attempt 1 sleeps 50ms and must timeout at 10ms
        # - attempt 2 sleeps 5ms and should pass at 30ms
        time.sleep(0.05 if attempt == 0 else 0.005)
        return ActionResult(
            actor="test",
            action=step.description,
            tool="mock",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail=f"success-attempt-{attempt + 1}",
        )

    result = ex.run_step_with_retry(_step(), transient_slow_executor)
    assert result.result_code == ResultCode.SUCCESS
    assert len(events) == 2
    assert events[0].result_code == ResultCode.FAILURE
    assert events[1].result_code == ResultCode.SUCCESS
    assert events[0].metadata["timeout_seconds"] == pytest.approx(0.01)
    assert events[1].metadata["timeout_seconds"] == pytest.approx(0.03)


def test_run_step_with_retry_accepts_blocked_like_codes(monkeypatch):
    events = []
    monkeypatch.setattr(ex.telemetry, "record", lambda result: events.append(result))

    def blocked_executor(step, attempt):
        return ActionResult(
            actor="test",
            action=step.description,
            tool="mock",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.BLOCKED,
            detail="blocked",
        )

    result = ex.run_step_with_retry(_step(), blocked_executor)
    assert result.result_code == ResultCode.BLOCKED
    assert len(events) == 1
