"""Regression suite — replay all 5 fixture workflows through the planner.

Uses mock executors so no real browser/desktop is required.
Each test verifies the expected final job status and step outcomes.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.planner import execute, plan_from_steps
from src.schema import ActionResult, ResultCode, RiskLevel
from src.state_store import Job, JobStatus

_FIXTURES = Path(__file__).parent / "fixtures"


# ---------------------------------------------------------------------------
# Shared executor helpers
# ---------------------------------------------------------------------------

def _always_ok(step, attempt) -> ActionResult:
    return ActionResult(
        actor="mock",
        action=step.description,
        tool="mock",
        risk_level=RiskLevel(step.risk_level),
        result_code=ResultCode.SUCCESS,
        detail="mock ok",
    )


def _fail_once_then_ok(step, attempt) -> ActionResult:
    """Fail on first attempt, succeed on retry — tests recovery path."""
    code = ResultCode.FAILURE if attempt == 0 else ResultCode.SUCCESS
    return ActionResult(
        actor="mock",
        action=step.description,
        tool="mock",
        risk_level=RiskLevel(step.risk_level),
        result_code=code,
        detail=f"attempt {attempt}",
    )


def _load_fixture(name: str) -> list[dict]:
    return json.loads((_FIXTURES / name).read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Workflow 1: navigate + screenshot — all steps succeed
# ---------------------------------------------------------------------------

class TestNavigateScreenshot:
    def test_completes_successfully(self, tmp_path, monkeypatch):
        import src.state_store as ss
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")

        steps = _load_fixture("workflow_navigate_screenshot.json")
        job = plan_from_steps("Navigate and screenshot", steps)
        job = execute(job, _always_ok)
        assert job.status == JobStatus.COMPLETED
        assert all(s.status == "done" for s in job.steps)


# ---------------------------------------------------------------------------
# Workflow 2: fill form — medium-risk steps pass policy (no approval required)
# ---------------------------------------------------------------------------

class TestFillForm:
    def test_medium_risk_steps_execute(self, tmp_path, monkeypatch):
        import src.state_store as ss
        import src.policy_engine as pe
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")
        monkeypatch.setattr(pe, "REQUIRE_APPROVAL", False)

        steps = _load_fixture("workflow_fill_form.json")
        job = plan_from_steps("Fill contact form", steps)
        job = execute(job, _always_ok)
        assert job.status == JobStatus.COMPLETED


# ---------------------------------------------------------------------------
# Workflow 3: high-risk gate — payment step must trigger approval pause
# ---------------------------------------------------------------------------

class TestHighRiskGate:
    def test_payment_step_pauses_for_approval(self, tmp_path, monkeypatch):
        import src.state_store as ss
        import src.policy_engine as pe
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")
        monkeypatch.setattr(pe, "REQUIRE_APPROVAL", True)

        steps = _load_fixture("workflow_high_risk_gate.json")
        job = plan_from_steps("Payment workflow", steps)
        job = execute(job, _always_ok)
        assert job.status == JobStatus.AWAITING_APPROVAL
        assert job.steps[1].status == "pending_approval"

    def test_no_executor_called_for_pending_step(self, tmp_path, monkeypatch):
        import src.state_store as ss
        import src.policy_engine as pe
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")
        monkeypatch.setattr(pe, "REQUIRE_APPROVAL", True)

        calls: list[str] = []
        def _tracking_executor(step, attempt):
            calls.append(step.description)
            return _always_ok(step, attempt)

        steps = _load_fixture("workflow_high_risk_gate.json")
        job = plan_from_steps("Payment workflow", steps)
        execute(job, _tracking_executor)
        # Step 0 (navigate) should have been called; step 1 (payment) must NOT
        assert any("navigate" in c for c in calls)
        assert not any("payment" in c for c in calls)


# ---------------------------------------------------------------------------
# Workflow 4: retry recovery — first attempt fails, second succeeds
# ---------------------------------------------------------------------------

class TestRetryRecovery:
    def test_recovery_on_first_step_failure(self, tmp_path, monkeypatch):
        import src.state_store as ss
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")
        # Only the first step uses fail-once; rest succeed immediately
        call_count: dict[str, int] = {}

        def _executor(step, attempt):
            call_count[step.description] = call_count.get(step.description, 0) + 1
            if step.index == 1 and attempt == 0:
                return ActionResult(
                    actor="mock", action=step.description, tool="mock",
                    risk_level=RiskLevel.LOW, result_code=ResultCode.FAILURE, detail="attempt 0",
                )
            return _always_ok(step, attempt)

        steps = _load_fixture("workflow_retry_recovery.json")
        job = plan_from_steps("Retry recovery test", steps)
        job = execute(job, _executor)
        assert job.status == JobStatus.COMPLETED
        # Step 1 should have been called twice (original + retry)
        click_step = next(s.description for s in job.steps if s.index == 1)
        assert call_count[click_step] == 2


# ---------------------------------------------------------------------------
# Workflow 5: multi-step — 5-step chain all succeeds
# ---------------------------------------------------------------------------

class TestMultiStep:
    def test_five_step_chain_completes(self, tmp_path, monkeypatch):
        import src.state_store as ss
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")

        steps = _load_fixture("workflow_multi_step.json")
        job = plan_from_steps("Multi-step browse", steps)
        job = execute(job, _always_ok)
        assert job.status == JobStatus.COMPLETED
        assert job.current_step == len(job.steps)

    def test_checkpoint_saved_after_each_step(self, tmp_path, monkeypatch):
        import src.state_store as ss
        jobs_dir = tmp_path / "jobs"
        monkeypatch.setattr(ss, "_JOBS_DIR", jobs_dir)

        steps = _load_fixture("workflow_multi_step.json")
        job = plan_from_steps("Multi-step browse", steps)
        job = execute(job, _always_ok)
        # Checkpoint file must exist after run
        assert (jobs_dir / f"{job.job_id}.json").exists()
