"""Unit tests for the planner execution loop (no LLM, no real tools)."""
from src.planner import execute, plan_from_steps
from src.schema import ActionResult, ResultCode, RiskLevel
from src.state_store import JobStatus


def _ok_executor(step, attempt):
    return ActionResult(
        actor="test",
        action=step.description,
        tool="mock",
        risk_level=RiskLevel.LOW,
        result_code=ResultCode.SUCCESS,
        detail="ok",
    )


def _fail_executor(step, attempt):
    return ActionResult(
        actor="test",
        action=step.description,
        tool="mock",
        risk_level=RiskLevel.LOW,
        result_code=ResultCode.FAILURE,
        detail="simulated failure",
    )


class TestPlannerExecute:
    def test_all_steps_succeed(self, tmp_path, monkeypatch):
        import src.state_store as ss
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")

        job = plan_from_steps(
            "open homepage",
            [
                {"index": 0, "description": "navigate to home", "risk_level": "low"},
                {"index": 1, "description": "take screenshot", "risk_level": "low"},
            ],
        )
        job = execute(job, _ok_executor)
        assert job.status == JobStatus.COMPLETED

    def test_high_risk_step_pauses_for_approval(self, tmp_path, monkeypatch):
        import src.state_store as ss
        import src.policy_engine as pe
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")
        monkeypatch.setattr(pe, "REQUIRE_APPROVAL", True)

        job = plan_from_steps(
            "payment task",
            [{"index": 0, "description": "submit payment for order", "risk_level": "high"}],
        )
        job = execute(job, _ok_executor)
        assert job.status == JobStatus.AWAITING_APPROVAL

    def test_failure_stops_job(self, tmp_path, monkeypatch):
        import src.state_store as ss
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")

        job = plan_from_steps(
            "failing task",
            [{"index": 0, "description": "do a thing", "risk_level": "low"}],
        )
        job = execute(job, _fail_executor)
        assert job.status == JobStatus.FAILED

    def test_execute_delegates_step_run_to_executor_layer(self, tmp_path, monkeypatch):
        import src.state_store as ss
        import src.planner as planner_mod

        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")

        calls = []

        def fake_run_step_with_retry(step, executor_fn):
            calls.append((step.description, executor_fn.__name__))
            return ActionResult(
                actor="test",
                action=step.description,
                tool="mock",
                risk_level=RiskLevel.LOW,
                result_code=ResultCode.SUCCESS,
                detail="delegated",
            )

        monkeypatch.setattr(planner_mod, "run_step_with_retry", fake_run_step_with_retry)

        job = plan_from_steps(
            "delegate execution",
            [{"index": 0, "description": "delegated step", "risk_level": "low"}],
        )
        result = execute(job, _ok_executor)
        assert result.status == JobStatus.COMPLETED
        assert calls == [("delegated step", "_ok_executor")]
