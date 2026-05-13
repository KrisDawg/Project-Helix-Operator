"""Tests for src/skill_runner.py — Phase 7 skill execution tracing."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

import src.skill_runner as sr
import src.state_store as ss
import src.memory_store as ms
import src.experiment_tracker as et
from src.schema import ActionResult, ResultCode, RiskLevel
from src.skills import SkillRegistry, Skill, SkillStep
from src.state_store import Job, JobStatus, Step


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _noop_executor(step: Step, attempt: int) -> ActionResult:
    return ActionResult(
        actor="test",
        action=step.description,
        tool="noop",
        risk_level=RiskLevel(step.risk_level),
        result_code=ResultCode.SUCCESS,
        detail="test stub",
    )


def _fail_executor(step: Step, attempt: int) -> ActionResult:
    return ActionResult(
        actor="test",
        action=step.description,
        tool="noop",
        risk_level=RiskLevel(step.risk_level),
        result_code=ResultCode.FAILURE,
        detail="deliberate test failure",
    )


def _make_registry(skills_dir: Path) -> SkillRegistry:
    """Build a registry backed by a temp skills directory."""
    (skills_dir / "test-skill.yaml").write_text(
        "name: test-skill\n"
        "description: A test skill\n"
        "variables: [url]\n"
        "steps:\n"
        "  - index: 0\n"
        "    description: open {{url}}\n"
        "    risk_level: low\n",
        encoding="utf-8",
    )
    return SkillRegistry(skills_dir)


def _make_generate_report_registry(skills_dir: Path) -> SkillRegistry:
    """Build a registry containing a generate-report skill template."""
    (skills_dir / "generate-report.yaml").write_text(
        "name: generate-report\n"
        "description: Generate report\n"
        "variables: []\n"
        "steps:\n"
        "  - index: 0\n"
        "    description: collect current metrics snapshot\n"
        "    risk_level: low\n"
        "  - index: 1\n"
        "    description: generate weekly operator report\n"
        "    risk_level: low\n"
        "  - index: 2\n"
        "    description: review memory-usefulness summary and recommendation\n"
        "    risk_level: low\n",
        encoding="utf-8",
    )
    return SkillRegistry(skills_dir)


def _make_exp_registry(experiments_dir: Path) -> None:
    """Create a YAML experiment that matches the skill name."""
    experiments_dir.mkdir(parents=True, exist_ok=True)
    (experiments_dir / "test-skill.yaml").write_text(
        "name: test-skill\n"
        "question: Does this skill work?\n"
        "variants:\n"
        "  - variant-a\n"
        "  - variant-b\n"
        "metric: task success rate\n",
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# _inject_memory_hints
# ---------------------------------------------------------------------------

class TestInjectMemoryHints:
    def test_no_hints_when_memory_empty(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ms, "_MEMORY_DIR", tmp_path / "memory")
        monkeypatch.setattr(ms, "_INDEX_FILE", tmp_path / "memory" / "index.jsonl")
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")

        skills_dir = tmp_path / "skills"
        skills_dir.mkdir()
        reg = _make_registry(skills_dir)
        job = reg.instantiate("test-skill", {"url": "https://example.com"})

        sr._inject_memory_hints(job)
        assert sr._MEMORY_HINT_KEY not in job.metadata

    def test_exact_hint_injected(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ms, "_MEMORY_DIR", tmp_path / "memory")
        monkeypatch.setattr(ms, "_INDEX_FILE", tmp_path / "memory" / "index.jsonl")
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")

        skills_dir = tmp_path / "skills"
        skills_dir.mkdir()
        reg = _make_registry(skills_dir)
        job = reg.instantiate("test-skill", {"url": "https://example.com"})

        # Pre-populate memory with a record for the same objective
        prior = Job(
            job_id="prior-1",
            objective=job.objective,
            status=JobStatus.COMPLETED,
            steps=[Step(index=0, description="open https://example.com", risk_level="low", status="done")],
        )
        ms.record_outcome(prior)

        sr._inject_memory_hints(job)
        hints = job.metadata.get(sr._MEMORY_HINT_KEY, [])
        assert len(hints) >= 1
        assert hints[0]["source"] == "exact"
        assert "open https://example.com" in hints[0]["successful_steps"]


# ---------------------------------------------------------------------------
# _auto_tag_experiments
# ---------------------------------------------------------------------------

class TestAutoTagExperiments:
    def test_no_tags_when_no_matching_experiment(self, tmp_path, monkeypatch):
        monkeypatch.setattr(et, "_EXPERIMENTS_DIR", tmp_path / "experiments")
        monkeypatch.setattr(et, "_RESULTS_DIR", tmp_path / "exp_results")
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")

        skills_dir = tmp_path / "skills"
        skills_dir.mkdir()
        reg = _make_registry(skills_dir)
        job = reg.instantiate("test-skill", {"url": "https://example.com"})

        import src.skills as sk
        monkeypatch.setattr(sk, "_SKILLS_DIR", skills_dir)

        tagged = sr._auto_tag_experiments(job, "test-skill")
        assert tagged == []

    def test_tags_matching_experiment(self, tmp_path, monkeypatch):
        experiments_dir = tmp_path / "experiments"
        monkeypatch.setattr(et, "_EXPERIMENTS_DIR", experiments_dir)
        monkeypatch.setattr(et, "_RESULTS_DIR", tmp_path / "exp_results")
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")

        skills_dir = tmp_path / "skills"
        skills_dir.mkdir()
        _make_exp_registry(experiments_dir)
        reg = _make_registry(skills_dir)
        job = reg.instantiate("test-skill", {"url": "https://example.com"})

        import src.skills as sk
        monkeypatch.setattr(sk, "_SKILLS_DIR", skills_dir)

        tagged = sr._auto_tag_experiments(job, "test-skill")
        assert len(tagged) == 1
        exp_name, variant = tagged[0]
        assert exp_name == "test-skill"
        assert variant in ("variant-a", "variant-b")

    def test_picks_least_run_variant(self, tmp_path, monkeypatch):
        experiments_dir = tmp_path / "experiments"
        results_dir = tmp_path / "exp_results"
        monkeypatch.setattr(et, "_EXPERIMENTS_DIR", experiments_dir)
        monkeypatch.setattr(et, "_RESULTS_DIR", results_dir)
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")

        skills_dir = tmp_path / "skills"
        skills_dir.mkdir()
        _make_exp_registry(experiments_dir)
        reg = _make_registry(skills_dir)

        # Seed variant-a with 3 runs so variant-b should be picked next
        results_dir.mkdir(parents=True)
        from src.experiment_tracker import ExperimentResult
        from datetime import datetime, timezone
        for i in range(3):
            r = ExperimentResult(
                experiment="test-skill", variant="variant-a",
                job_id=f"job-{i}", objective="x", status="completed",
            )
            with (results_dir / "test-skill.jsonl").open("a") as fh:
                fh.write(r.model_dump_json() + "\n")

        job = reg.instantiate("test-skill", {"url": "https://example.com"})
        import src.skills as sk
        monkeypatch.setattr(sk, "_SKILLS_DIR", skills_dir)

        tagged = sr._auto_tag_experiments(job, "test-skill")
        assert tagged[0][1] == "variant-b"


# ---------------------------------------------------------------------------
# run_skill — integration
# ---------------------------------------------------------------------------

class TestRunSkill:
    def test_returns_completed_job(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")
        monkeypatch.setattr(ms, "_MEMORY_DIR", tmp_path / "memory")
        monkeypatch.setattr(ms, "_INDEX_FILE", tmp_path / "memory" / "index.jsonl")
        monkeypatch.setattr(et, "_EXPERIMENTS_DIR", tmp_path / "experiments")
        monkeypatch.setattr(et, "_RESULTS_DIR", tmp_path / "exp_results")

        skills_dir = tmp_path / "skills"
        skills_dir.mkdir()
        reg = _make_registry(skills_dir)
        import src.skills as sk
        monkeypatch.setattr(sk, "_SKILLS_DIR", skills_dir)

        job = sr.run_skill(
            "test-skill",
            {"url": "https://example.com"},
            executor_fn=_noop_executor,
            registry=reg,
        )
        assert job.status == JobStatus.COMPLETED

    def test_memory_record_written(self, tmp_path, monkeypatch):
        memory_dir = tmp_path / "memory"
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")
        monkeypatch.setattr(ms, "_MEMORY_DIR", memory_dir)
        monkeypatch.setattr(ms, "_INDEX_FILE", memory_dir / "index.jsonl")
        monkeypatch.setattr(et, "_EXPERIMENTS_DIR", tmp_path / "experiments")
        monkeypatch.setattr(et, "_RESULTS_DIR", tmp_path / "exp_results")

        skills_dir = tmp_path / "skills"
        skills_dir.mkdir()
        reg = _make_registry(skills_dir)
        import src.skills as sk
        monkeypatch.setattr(sk, "_SKILLS_DIR", skills_dir)

        sr.run_skill("test-skill", {"url": "https://example.com"}, executor_fn=_noop_executor, registry=reg)

        records = ms.list_records()
        assert len(records) == 1
        assert records[0].status == "completed"

    def test_experiment_result_written(self, tmp_path, monkeypatch):
        experiments_dir = tmp_path / "experiments"
        results_dir = tmp_path / "exp_results"
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")
        monkeypatch.setattr(ms, "_MEMORY_DIR", tmp_path / "memory")
        monkeypatch.setattr(ms, "_INDEX_FILE", tmp_path / "memory" / "index.jsonl")
        monkeypatch.setattr(et, "_EXPERIMENTS_DIR", experiments_dir)
        monkeypatch.setattr(et, "_RESULTS_DIR", results_dir)

        skills_dir = tmp_path / "skills"
        skills_dir.mkdir()
        _make_exp_registry(experiments_dir)
        reg = _make_registry(skills_dir)
        import src.skills as sk
        monkeypatch.setattr(sk, "_SKILLS_DIR", skills_dir)

        sr.run_skill("test-skill", {"url": "https://example.com"}, executor_fn=_noop_executor, registry=reg)

        result_file = results_dir / "test-skill.jsonl"
        assert result_file.exists()
        lines = [l for l in result_file.read_text().splitlines() if l.strip()]
        assert len(lines) == 1

    def test_second_run_uses_memory_hint(self, tmp_path, monkeypatch):
        memory_dir = tmp_path / "memory"
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")
        monkeypatch.setattr(ms, "_MEMORY_DIR", memory_dir)
        monkeypatch.setattr(ms, "_INDEX_FILE", memory_dir / "index.jsonl")
        monkeypatch.setattr(et, "_EXPERIMENTS_DIR", tmp_path / "experiments")
        monkeypatch.setattr(et, "_RESULTS_DIR", tmp_path / "exp_results")

        skills_dir = tmp_path / "skills"
        skills_dir.mkdir()
        reg = _make_registry(skills_dir)
        import src.skills as sk
        monkeypatch.setattr(sk, "_SKILLS_DIR", skills_dir)

        # First run — no hints
        job1 = sr.run_skill("test-skill", {"url": "https://example.com"}, executor_fn=_noop_executor, registry=reg)
        assert sr._MEMORY_HINT_KEY not in job1.metadata

        # Second run — exact match from first run's memory record
        job2 = sr.run_skill("test-skill", {"url": "https://example.com"}, executor_fn=_noop_executor, registry=reg)
        assert sr._MEMORY_HINT_KEY in job2.metadata
        assert job2.metadata[sr._MEMORY_HINT_KEY][0]["source"] == "exact"

    def test_noop_executor_used_when_none_provided(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")
        monkeypatch.setattr(ms, "_MEMORY_DIR", tmp_path / "memory")
        monkeypatch.setattr(ms, "_INDEX_FILE", tmp_path / "memory" / "index.jsonl")
        monkeypatch.setattr(et, "_EXPERIMENTS_DIR", tmp_path / "experiments")
        monkeypatch.setattr(et, "_RESULTS_DIR", tmp_path / "exp_results")

        skills_dir = tmp_path / "skills"
        skills_dir.mkdir()
        reg = _make_registry(skills_dir)
        import src.skills as sk
        monkeypatch.setattr(sk, "_SKILLS_DIR", skills_dir)

        job = sr.run_skill("test-skill", {"url": "https://example.com"}, registry=reg)
        assert job.status == JobStatus.COMPLETED

    def test_generate_report_skill_invokes_reporter(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")
        monkeypatch.setattr(ms, "_MEMORY_DIR", tmp_path / "memory")
        monkeypatch.setattr(ms, "_INDEX_FILE", tmp_path / "memory" / "index.jsonl")
        monkeypatch.setattr(et, "_EXPERIMENTS_DIR", tmp_path / "experiments")
        monkeypatch.setattr(et, "_RESULTS_DIR", tmp_path / "exp_results")

        skills_dir = tmp_path / "skills"
        skills_dir.mkdir()
        reg = _make_generate_report_registry(skills_dir)
        import src.skills as sk
        monkeypatch.setattr(sk, "_SKILLS_DIR", skills_dir)

        generated = tmp_path / "reports" / "weekly-test.md"
        generated.parent.mkdir(parents=True, exist_ok=True)
        generated.write_text("# report\n", encoding="utf-8")

        with patch("src.reporter.generate", return_value=generated) as mock_generate:
            job = sr.run_skill(
                "generate-report",
                {"memory_window_days": "7"},
                registry=reg,
            )

        assert job.status == JobStatus.COMPLETED
        mock_generate.assert_called_once_with(memory_window_days=7)
        assert any(step.evidence_path == str(generated) for step in job.steps)

    def test_generate_report_skill_invalid_window_defaults(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")
        monkeypatch.setattr(ms, "_MEMORY_DIR", tmp_path / "memory")
        monkeypatch.setattr(ms, "_INDEX_FILE", tmp_path / "memory" / "index.jsonl")
        monkeypatch.setattr(et, "_EXPERIMENTS_DIR", tmp_path / "experiments")
        monkeypatch.setattr(et, "_RESULTS_DIR", tmp_path / "exp_results")

        skills_dir = tmp_path / "skills"
        skills_dir.mkdir()
        reg = _make_generate_report_registry(skills_dir)
        import src.skills as sk
        monkeypatch.setattr(sk, "_SKILLS_DIR", skills_dir)

        generated = tmp_path / "reports" / "weekly-test.md"
        generated.parent.mkdir(parents=True, exist_ok=True)
        generated.write_text("# report\n", encoding="utf-8")

        with patch("src.reporter.generate", return_value=generated) as mock_generate:
            job = sr.run_skill(
                "generate-report",
                {"memory_window_days": "0"},
                registry=reg,
            )

        assert job.status == JobStatus.COMPLETED
        mock_generate.assert_called_once_with(memory_window_days=None)


# ---------------------------------------------------------------------------
# _format_memory_hints
# ---------------------------------------------------------------------------

class TestFormatMemoryHints:
    def test_empty_returns_empty_string(self):
        from src.replanner import _format_memory_hints
        assert _format_memory_hints([]) == ""

    def test_renders_successful_steps(self):
        from src.replanner import _format_memory_hints
        hints = [{
            "source": "exact",
            "objective": "do the thing",
            "status": "completed",
            "successful_steps": ["click button", "fill form"],
            "failed_steps": [],
        }]
        result = _format_memory_hints(hints)
        assert "click button" in result
        assert "fill form" in result
        assert "exact" in result

    def test_capped_at_three_hints(self):
        from src.replanner import _format_memory_hints
        hints = [
            {"source": "similar", "objective": f"obj {i}", "status": "completed",
             "successful_steps": [f"step {i}"], "failed_steps": []}
            for i in range(5)
        ]
        result = _format_memory_hints(hints)
        # Only first 3 hints should appear
        assert "obj 0" in result
        assert "obj 2" in result
        assert "obj 4" not in result
