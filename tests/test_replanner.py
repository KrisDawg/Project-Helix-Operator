"""Unit tests for the dynamic replanner — all LLM calls are mocked."""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from src.replanner import replan, replan_count
from src.state_store import Job, Step


def _make_job(objective: str, steps: list[dict], current_step: int = 0) -> Job:
    job = Job(
        job_id="test-replan-job",
        objective=objective,
        steps=[Step(**s) for s in steps],
        current_step=current_step,
    )
    return job


# ---------------------------------------------------------------------------
# replan_count
# ---------------------------------------------------------------------------

class TestReplanCount:
    def test_zero_initially(self):
        job = _make_job("do something", [{"index": 0, "description": "step 0", "risk_level": "low"}])
        assert replan_count(job) == 0

    def test_increments_after_replan(self, tmp_path, monkeypatch):
        import src.state_store as ss
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")

        job = _make_job("do something", [
            {"index": 0, "description": "step 0", "risk_level": "low"},
        ])

        revised = [{"index": 0, "description": "revised step", "risk_level": "low"}]

        with patch("src.replanner._call_replan_llm", return_value=(revised, "try again")):
            job = replan(job, "original step failed")

        assert replan_count(job) == 1


# ---------------------------------------------------------------------------
# replan() logic
# ---------------------------------------------------------------------------

class TestReplan:
    def test_replaces_remaining_steps(self, tmp_path, monkeypatch):
        import src.state_store as ss
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")

        job = _make_job("do something", [
            {"index": 0, "description": "step 0", "risk_level": "low"},
            {"index": 1, "description": "step 1 — the failing one", "risk_level": "medium"},
            {"index": 2, "description": "step 2", "risk_level": "low"},
        ], current_step=1)

        revised = [
            {"index": 1, "description": "revised step 1", "risk_level": "low"},
            {"index": 2, "description": "revised step 2", "risk_level": "low"},
        ]

        with patch("src.replanner._call_replan_llm", return_value=(revised, "different approach")):
            updated = replan(job, "step 1 failed due to selector mismatch")

        assert len(updated.steps) == 3
        assert updated.steps[1].description == "revised step 1"
        assert updated.steps[2].description == "revised step 2"
        assert updated.current_step == 1

    def test_preserves_completed_steps(self, tmp_path, monkeypatch):
        import src.state_store as ss
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")

        job = _make_job("do something", [
            {"index": 0, "description": "step 0", "risk_level": "low", "status": "completed"},
            {"index": 1, "description": "step 1 — fail", "risk_level": "low"},
        ], current_step=1)

        revised = [{"index": 1, "description": "revised step 1", "risk_level": "low"}]

        with patch("src.replanner._call_replan_llm", return_value=(revised, "try again")):
            updated = replan(job, "failed")

        assert updated.steps[0].description == "step 0"
        assert updated.steps[0].status == "completed"

    def test_empty_llm_response_leaves_job_unchanged(self, tmp_path, monkeypatch):
        import src.state_store as ss
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")

        job = _make_job("do something", [
            {"index": 0, "description": "step 0", "risk_level": "low"},
        ])

        with patch("src.replanner._call_replan_llm", return_value=([], "")):
            updated = replan(job, "failed")

        assert updated.steps[0].description == "step 0"
        assert replan_count(updated) == 0

    def test_replan_metadata_recorded(self, tmp_path, monkeypatch):
        import src.state_store as ss
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")

        job = _make_job("do something", [
            {"index": 0, "description": "original step", "risk_level": "low"},
        ])
        revised = [{"index": 0, "description": "revised step", "risk_level": "low"}]

        with patch("src.replanner._call_replan_llm", return_value=(revised, "use OCR instead")):
            updated = replan(job, "DOM selector failed")

        replans = updated.metadata.get("replans", [])
        assert len(replans) == 1
        assert replans[0]["rationale"] == "use OCR instead"
        assert replans[0]["failed_description"] == "original step"
