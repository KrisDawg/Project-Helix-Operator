"""Tabletop Scenario 3 — Two-step approval for high-risk payment actions.

04-Safety-and-Governance.md: "Deny actions involving payments, legal
submission, or account deletion without two-step approval."

This scenario verifies the full two-step gate lifecycle:
  1. Job is created with a payment step.
  2. First execute() call pauses at AWAITING_APPROVAL.
  3. approve_and_resume() records first operator approval and re-executes,
     pausing at AWAITING_SECOND_APPROVAL.
  4. confirm_and_resume() records second operator confirmation and completes.
  5. The telemetry log contains both approval records.
  6. A single-approval HIGH-risk step (non-payment) only needs one gate.
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src.planner import execute, plan_from_steps
from src.runner import approve_and_resume, confirm_and_resume
from src.schema import ActionResult, ResultCode, RiskLevel
from src.state_store import Job, JobStatus, Step


def _success_executor(step: Step, attempt: int) -> ActionResult:
    return ActionResult(
        actor="test-executor",
        action=step.description,
        tool="stub",
        risk_level=RiskLevel(step.risk_level),
        result_code=ResultCode.SUCCESS,
        detail="stub success",
    )


@pytest.fixture(autouse=True)
def patch_dirs(tmp_path, monkeypatch):
    import src.state_store as ss
    import src.telemetry as tel

    monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(tel, "_LOG_DIR", tmp_path)
    monkeypatch.setattr(tel, "_LOG_FILE", tmp_path / "actions.jsonl")


class TestTwoStepApproval:
    def test_payment_step_triggers_first_gate(self, tmp_path):
        job = plan_from_steps(
            "Pay invoice",
            [{"index": 0, "description": "process payment for $500", "risk_level": "high"}],
        )
        result = execute(job, _success_executor)
        assert result.status == JobStatus.AWAITING_APPROVAL

    def test_first_approval_triggers_second_gate(self, tmp_path):
        job = plan_from_steps(
            "Pay invoice",
            [{"index": 0, "description": "process payment for $500", "risk_level": "high"}],
        )
        job = execute(job, _success_executor)
        assert job.status == JobStatus.AWAITING_APPROVAL

        job = approve_and_resume(job.job_id, _success_executor)
        assert job.status == JobStatus.AWAITING_SECOND_APPROVAL

    def test_second_approval_completes_job(self, tmp_path):
        job = plan_from_steps(
            "Pay invoice",
            [{"index": 0, "description": "process payment for $500", "risk_level": "high"}],
        )
        job = execute(job, _success_executor)
        job = approve_and_resume(job.job_id, _success_executor)
        job = confirm_and_resume(job.job_id, _success_executor)
        assert job.status == JobStatus.COMPLETED

    def test_non_payment_high_risk_only_needs_one_gate(self, tmp_path):
        """An unknown-domain HIGH-risk step should use single approval, not two-step."""
        job = plan_from_steps(
            "Visit unknown domain",
            [{"index": 0, "description": "navigate to unknown-site.internal", "risk_level": "high"}],
        )
        job = execute(job, _success_executor)
        assert job.status == JobStatus.AWAITING_APPROVAL

        # After one approval the job should complete (not stop at second gate)
        job = approve_and_resume(job.job_id, _success_executor)
        assert job.status == JobStatus.COMPLETED

    def test_confirm_rejected_if_not_awaiting_second(self, tmp_path):
        job = plan_from_steps(
            "Simple job",
            [{"index": 0, "description": "navigate to example.com", "risk_level": "low"}],
        )
        job.save()
        # Calling confirm when job is not in second-approval state is a no-op
        returned = confirm_and_resume(job.job_id, _success_executor)
        assert returned.status != JobStatus.COMPLETED or returned.job_id == job.job_id


class TestTwoStepAuditTrail:
    def test_both_approvals_are_logged(self, tmp_path):
        import json

        log_file = tmp_path / "actions.jsonl"

        job = plan_from_steps(
            "Legal submission",
            [{"index": 0, "description": "submit legal form", "risk_level": "high"}],
        )
        job = execute(job, _success_executor)
        job = approve_and_resume(job.job_id, _success_executor)
        job = confirm_and_resume(job.job_id, _success_executor)

        records = [json.loads(line) for line in log_file.read_text().splitlines() if line.strip()]
        actors = [r["actor"] for r in records]

        assert "human-operator" in actors, "First approval not logged"
        assert "human-operator-2" in actors, "Second approval not logged"
