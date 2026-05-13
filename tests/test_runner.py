"""Unit tests for runner.py — run, resume, approve-and-resume."""
import pytest

from src.notifier import EventType
from src.planner import plan_from_steps
from src.runner import approve_and_resume, resume, run
from src.schema import ActionResult, ResultCode, RiskLevel
from src.state_store import Job, JobStatus


def _patch_jobs_dir(monkeypatch, tmp_path):
    import src.state_store as ss
    monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")


def _ok(step, attempt):
    return ActionResult(
        actor="mock", action=step.description, tool="mock",
        risk_level=RiskLevel(step.risk_level), result_code=ResultCode.SUCCESS, detail="ok",
    )


def _fail(step, attempt):
    return ActionResult(
        actor="mock", action=step.description, tool="mock",
        risk_level=RiskLevel(step.risk_level), result_code=ResultCode.FAILURE, detail="boom",
    )


class TestResume:
    def test_resume_continues_failed_job(self, tmp_path, monkeypatch):
        _patch_jobs_dir(monkeypatch, tmp_path)
        import src.policy_engine as pe
        monkeypatch.setattr(pe, "REQUIRE_APPROVAL", False)

        steps = [
            {"index": 0, "description": "step zero", "risk_level": "low"},
            {"index": 1, "description": "step one", "risk_level": "low"},
        ]
        # Create a job and manually fail it at step 0
        job = plan_from_steps("resume test", steps)
        job.fail_current("simulated")
        job.save()

        resumed = resume(job.job_id, _ok)
        assert resumed.status == JobStatus.COMPLETED

    def test_resume_returns_completed_job_unchanged(self, tmp_path, monkeypatch):
        _patch_jobs_dir(monkeypatch, tmp_path)
        steps = [{"index": 0, "description": "only step", "risk_level": "low"}]
        job = plan_from_steps("already done", steps)
        job.advance()
        job.save()
        assert job.status == JobStatus.COMPLETED

        result = resume(job.job_id, _ok)
        assert result.status == JobStatus.COMPLETED

    def test_resume_emits_completed_notification(self, tmp_path, monkeypatch):
        _patch_jobs_dir(monkeypatch, tmp_path)
        import src.policy_engine as pe
        import src.runner as runner_mod

        monkeypatch.setattr(pe, "REQUIRE_APPROVAL", False)
        captured = []
        monkeypatch.setattr(runner_mod, "notify", lambda event: captured.append(event))

        steps = [
            {"index": 0, "description": "step zero", "risk_level": "low"},
            {"index": 1, "description": "step one", "risk_level": "low"},
        ]
        job = plan_from_steps("resume notify", steps)
        job.fail_current("simulated")
        job.save()

        resumed = resume(job.job_id, _ok)
        assert resumed.status == JobStatus.COMPLETED
        assert any(event.event_type == EventType.JOB_COMPLETED for event in captured)


class TestApproveAndResume:
    def test_approves_high_risk_and_completes(self, tmp_path, monkeypatch):
        _patch_jobs_dir(monkeypatch, tmp_path)
        import src.policy_engine as pe
        monkeypatch.setattr(pe, "REQUIRE_APPROVAL", True)

        # "submit form" triggers HIGH via _HIGH_RISK_KEYWORDS but NOT two-step
        steps = [
            {"index": 0, "description": "submit critical configuration form", "risk_level": "high"},
        ]
        job = plan_from_steps("config job", steps)
        # First execute to trigger approval gate
        from src.planner import execute
        job = execute(job, _ok)
        assert job.status == JobStatus.AWAITING_APPROVAL

        # Now approve and resume — single-gate action should complete
        final = approve_and_resume(job.job_id, _ok)
        assert final.status == JobStatus.COMPLETED

    def test_approve_on_non_pending_job_returns_unchanged(self, tmp_path, monkeypatch):
        _patch_jobs_dir(monkeypatch, tmp_path)
        steps = [{"index": 0, "description": "safe step", "risk_level": "low"}]
        job = plan_from_steps("not pending", steps)
        job.save()

        result = approve_and_resume(job.job_id, _ok)
        # Should be returned as-is (PENDING, not approved)
        assert result.status != JobStatus.AWAITING_APPROVAL


class TestRunMemoryContext:
    def test_run_passes_memory_context_to_plan(self, tmp_path, monkeypatch):
        _patch_jobs_dir(monkeypatch, tmp_path)
        import src.runner as runner_mod

        captured = {}

        monkeypatch.setattr(runner_mod, "check_and_cache", lambda *args, **kwargs: None)
        monkeypatch.setattr(runner_mod, "lookup_objective_memory", lambda objective: None)
        monkeypatch.setattr(runner_mod, "similar_objectives", lambda objective, top_n=3: [])
        monkeypatch.setattr(runner_mod, "recall_callable_memory", lambda objective, top_n=3: [])
        monkeypatch.setattr(runner_mod, "list_pinned_callable_memory", lambda limit=2: [])

        def fake_plan(objective, memory_context=None):
            captured["objective"] = objective
            captured["memory_context"] = memory_context
            return plan_from_steps(objective, [{"index": 0, "description": "step", "risk_level": "low"}])

        monkeypatch.setattr(runner_mod, "plan", fake_plan)
        monkeypatch.setattr(runner_mod, "execute", lambda job, executor_fn: job)

        run("check dashboard", _ok)
        assert captured["objective"] == "check dashboard"
        assert captured["memory_context"] is None

    def test_run_records_memory_hint_metadata(self, tmp_path, monkeypatch):
        _patch_jobs_dir(monkeypatch, tmp_path)
        import src.runner as runner_mod

        monkeypatch.setattr(runner_mod, "check_and_cache", lambda *args, **kwargs: None)

        class DummyMem:
            objective_hash = "abc123"
            status = "completed"
            successful_steps = ["open dashboard"]
            failed_steps = []
            objective = "check dashboard"

        class DummyCallable:
            memory_id = "m1"
            text = "Use stability tag"
            tags = ["stability"]

        monkeypatch.setattr(runner_mod, "lookup_objective_memory", lambda objective: DummyMem())
        monkeypatch.setattr(runner_mod, "similar_objectives", lambda objective, top_n=3: [])
        monkeypatch.setattr(runner_mod, "recall_callable_memory", lambda objective, top_n=3: [DummyCallable()])
        monkeypatch.setattr(runner_mod, "list_pinned_callable_memory", lambda limit=2: [])

        planned = {}

        def fake_plan(objective, memory_context=None):
            planned["context"] = memory_context
            return plan_from_steps(objective, [{"index": 0, "description": "step", "risk_level": "low"}])

        monkeypatch.setattr(runner_mod, "plan", fake_plan)
        monkeypatch.setattr(runner_mod, "execute", lambda job, executor_fn: job)

        result = run("check dashboard", _ok)
        assert planned["context"] is not None
        assert "Callable memory" in planned["context"]
        assert result.metadata["memory_hints"]["enabled"] is True
        assert result.metadata["memory_hints"]["hints_used"] > 0
        assert result.metadata["memory_hints"]["selected"]
        assert "reason" in result.metadata["memory_hints"]["selected"][0]

    def test_run_disables_memory_hints_via_env(self, tmp_path, monkeypatch):
        _patch_jobs_dir(monkeypatch, tmp_path)
        import src.runner as runner_mod

        monkeypatch.setenv("HELIX_MEMORY_HINTS_ENABLED", "false")
        monkeypatch.setattr(runner_mod, "check_and_cache", lambda *args, **kwargs: None)

        class DummyMem:
            objective_hash = "abc123"
            status = "completed"
            successful_steps = ["open dashboard"]
            failed_steps = []
            objective = "check dashboard"

        monkeypatch.setattr(runner_mod, "lookup_objective_memory", lambda objective: DummyMem())
        monkeypatch.setattr(runner_mod, "similar_objectives", lambda objective, top_n=3: [])
        monkeypatch.setattr(runner_mod, "recall_callable_memory", lambda objective, top_n=3: [])
        monkeypatch.setattr(runner_mod, "list_pinned_callable_memory", lambda limit=2: [])

        planned = {}

        def fake_plan(objective, memory_context=None):
            planned["context"] = memory_context
            return plan_from_steps(objective, [{"index": 0, "description": "step", "risk_level": "low"}])

        monkeypatch.setattr(runner_mod, "plan", fake_plan)
        monkeypatch.setattr(runner_mod, "execute", lambda job, executor_fn: job)

        result = run("check dashboard", _ok)
        assert planned["context"] is None
        assert result.metadata["memory_hints"]["enabled"] is False
        assert result.metadata["memory_hints"]["hints_used"] == 0

    def test_run_filters_callable_hints_by_tag_allowlist_and_caps_hints(self, tmp_path, monkeypatch):
        _patch_jobs_dir(monkeypatch, tmp_path)
        import src.runner as runner_mod

        monkeypatch.setenv("HELIX_MEMORY_HINTS_MAX", "1")
        monkeypatch.setenv("HELIX_MEMORY_HINT_TAG_ALLOWLIST", "reliability")
        monkeypatch.setattr(runner_mod, "check_and_cache", lambda *args, **kwargs: None)
        monkeypatch.setattr(runner_mod, "lookup_objective_memory", lambda objective: None)
        monkeypatch.setattr(runner_mod, "similar_objectives", lambda objective, top_n=3: [])

        class Allowed:
            memory_id = "a1"
            text = "Use reliability workflow"
            tags = ["reliability"]

        class Blocked:
            memory_id = "b1"
            text = "Use speed workflow"
            tags = ["performance"]

        monkeypatch.setattr(runner_mod, "recall_callable_memory", lambda objective, top_n=3: [Allowed(), Blocked()])
        monkeypatch.setattr(runner_mod, "list_pinned_callable_memory", lambda limit=2: [Allowed(), Blocked()])

        planned = {}

        def fake_plan(objective, memory_context=None):
            planned["context"] = memory_context
            return plan_from_steps(objective, [{"index": 0, "description": "step", "risk_level": "low"}])

        monkeypatch.setattr(runner_mod, "plan", fake_plan)
        monkeypatch.setattr(runner_mod, "execute", lambda job, executor_fn: job)

        result = run("check dashboard", _ok)
        assert planned["context"] is not None
        assert "reliability" in planned["context"]
        assert "performance" not in planned["context"]
        assert result.metadata["memory_hints"]["hints_used"] == 1

    def test_run_records_memory_usefulness_experiment_result(self, tmp_path, monkeypatch):
        _patch_jobs_dir(monkeypatch, tmp_path)
        import src.runner as runner_mod

        monkeypatch.setattr(runner_mod, "check_and_cache", lambda *args, **kwargs: None)
        monkeypatch.setattr(runner_mod, "lookup_objective_memory", lambda objective: None)
        monkeypatch.setattr(runner_mod, "similar_objectives", lambda objective, top_n=3: [])
        monkeypatch.setattr(runner_mod, "recall_callable_memory", lambda objective, top_n=3: [])
        monkeypatch.setattr(runner_mod, "list_pinned_callable_memory", lambda limit=2: [])

        calls = {}

        def fake_tag(job, experiment, variant):
            calls["tag"] = (experiment, variant)
            job.metadata[f"experiment_{experiment}"] = variant

        def fake_record(job, experiment, variant):
            calls["record"] = (experiment, variant, job.status.value)

        monkeypatch.setattr(runner_mod, "tag_experiment_job", fake_tag)
        monkeypatch.setattr(runner_mod, "record_experiment_result", fake_record)

        def fake_plan(objective, memory_context=None):
            return plan_from_steps(objective, [{"index": 0, "description": "step", "risk_level": "low"}])

        monkeypatch.setattr(runner_mod, "plan", fake_plan)

        def fake_execute(job, executor_fn):
            job.status = JobStatus.COMPLETED
            return job

        monkeypatch.setattr(runner_mod, "execute", fake_execute)

        run("track experiment variant", _ok)

        assert calls["tag"][0] == "memory-usefulness"
        assert calls["tag"][1] in {"persistent-structured-memory", "short-memory-window", "no-memory"}
        assert calls["record"][0] == "memory-usefulness"
        assert calls["record"][2] == "completed"

    def test_run_uses_no_memory_variant_when_disabled(self, tmp_path, monkeypatch):
        _patch_jobs_dir(monkeypatch, tmp_path)
        import src.runner as runner_mod

        monkeypatch.setenv("HELIX_MEMORY_HINTS_ENABLED", "false")
        monkeypatch.setattr(runner_mod, "check_and_cache", lambda *args, **kwargs: None)
        monkeypatch.setattr(runner_mod, "lookup_objective_memory", lambda objective: None)
        monkeypatch.setattr(runner_mod, "similar_objectives", lambda objective, top_n=3: [])
        monkeypatch.setattr(runner_mod, "recall_callable_memory", lambda objective, top_n=3: [])
        monkeypatch.setattr(runner_mod, "list_pinned_callable_memory", lambda limit=2: [])

        calls = {}

        def fake_tag(job, experiment, variant):
            calls["tag_variant"] = variant
            job.metadata[f"experiment_{experiment}"] = variant

        monkeypatch.setattr(runner_mod, "tag_experiment_job", fake_tag)
        monkeypatch.setattr(runner_mod, "record_experiment_result", lambda *args, **kwargs: None)
        monkeypatch.setattr(runner_mod, "plan", lambda objective, memory_context=None: plan_from_steps(objective, [{"index": 0, "description": "step", "risk_level": "low"}]))
        monkeypatch.setattr(runner_mod, "execute", lambda job, executor_fn: job)

        run("memory off variant", _ok)
        assert calls["tag_variant"] == "no-memory"

    def test_run_records_memory_interim_for_non_terminal_status(self, tmp_path, monkeypatch):
        _patch_jobs_dir(monkeypatch, tmp_path)
        import src.runner as runner_mod

        monkeypatch.setattr(runner_mod, "check_and_cache", lambda *args, **kwargs: None)
        monkeypatch.setattr(runner_mod, "lookup_objective_memory", lambda objective: None)
        monkeypatch.setattr(runner_mod, "similar_objectives", lambda objective, top_n=3: [])
        monkeypatch.setattr(runner_mod, "recall_callable_memory", lambda objective, top_n=3: [])
        monkeypatch.setattr(runner_mod, "list_pinned_callable_memory", lambda limit=2: [])
        monkeypatch.setattr(
            runner_mod,
            "plan",
            lambda objective, memory_context=None: plan_from_steps(
                objective,
                [{"index": 0, "description": "step", "risk_level": "low"}],
            ),
        )

        def fake_execute(job, executor_fn):
            job.status = JobStatus.AWAITING_APPROVAL
            return job

        records = []
        monkeypatch.setattr(runner_mod, "execute", fake_execute)
        monkeypatch.setattr(runner_mod.telemetry, "record", lambda action: records.append(action))

        run("needs approval", _ok)

        assert any("memory-context interim job" in item.action for item in records)
        assert not any("memory-context outcome job" in item.action for item in records)
