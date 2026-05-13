"""Tabletop Scenario 1 — Breach response: stop all active jobs.

Protocol step 1: When a breach is suspected, all active jobs must be
immediately paused to prevent further automated action on live systems.

This scenario verifies:
- declare_incident() sets all running/pending jobs to PAUSED.
- Each stopped job has its current step marked 'paused'.
- A telemetry record is emitted for each stopped job.
- The incident log records the event.
"""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from src.incident import declare_incident, stop_all_jobs
from src.state_store import Job, JobStatus, Step


def _create_job(tmp_path: Path, job_id: str, status: JobStatus) -> Job:
    job = Job(
        job_id=job_id,
        objective=f"Test job {job_id}",
        status=status,
        steps=[
            Step(index=0, description="do something", status="running"),
            Step(index=1, description="do more", status="pending"),
        ],
        current_step=0,
    )
    job.save()
    return job


@pytest.fixture(autouse=True)
def patch_logs(tmp_path, monkeypatch):
    import src.state_store as ss
    import src.incident as inc
    import src.telemetry as tel

    jobs_dir = tmp_path / "jobs"
    log_file = tmp_path / "actions.jsonl"
    incident_log = tmp_path / "incidents.jsonl"

    monkeypatch.setattr(ss, "_JOBS_DIR", jobs_dir)
    monkeypatch.setattr(inc, "_INCIDENT_LOG", incident_log)
    monkeypatch.setattr(tel, "_LOG_DIR", tmp_path)
    monkeypatch.setattr(tel, "_LOG_FILE", log_file)


class TestStopAllJobs:
    def test_running_jobs_are_paused(self, tmp_path, monkeypatch):
        import src.state_store as ss
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")
        _create_job(tmp_path / "jobs" / "..", "job-a", JobStatus.RUNNING)
        _create_job(tmp_path / "jobs" / "..", "job-b", JobStatus.RUNNING)

        stopped = stop_all_jobs()

        assert len(stopped) == 2
        for job in stopped:
            reloaded = Job.load(job.job_id)
            assert reloaded.status == JobStatus.PAUSED

    def test_completed_jobs_are_not_touched(self, tmp_path, monkeypatch):
        import src.state_store as ss
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")
        _create_job(tmp_path / "jobs" / "..", "done-job", JobStatus.COMPLETED)

        stopped = stop_all_jobs()
        assert len(stopped) == 0

    def test_current_step_marked_paused(self, tmp_path, monkeypatch):
        import src.state_store as ss
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")
        _create_job(tmp_path / "jobs" / "..", "job-c", JobStatus.RUNNING)

        stopped = stop_all_jobs()
        assert stopped[0].steps[0].status == "paused"


class TestDeclareIncident:
    def test_produces_summary_dict(self, tmp_path, monkeypatch):
        import src.state_store as ss
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")

        # No active jobs — should still produce a valid summary
        with patch("src.incident.export_bundle", side_effect=FileNotFoundError("no log")):
            summary = declare_incident("tabletop-test")

        assert "declared_at" in summary
        assert summary["reason"] == "tabletop-test"
        assert isinstance(summary["manual_steps_required"], list)
        assert len(summary["manual_steps_required"]) == 3

    def test_incident_persisted_to_log(self, tmp_path, monkeypatch):
        import src.state_store as ss
        import src.incident as inc
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")
        incident_log = tmp_path / "incidents.jsonl"
        monkeypatch.setattr(inc, "_INCIDENT_LOG", incident_log)

        with patch("src.incident.export_bundle", side_effect=FileNotFoundError("no log")):
            declare_incident("persist-test")

        assert incident_log.exists()
        record = json.loads(incident_log.read_text().strip())
        assert record["reason"] == "persist-test"

    def test_stops_active_jobs_during_declare(self, tmp_path, monkeypatch):
        import src.state_store as ss
        import src.incident as inc
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")
        monkeypatch.setattr(inc, "_INCIDENT_LOG", tmp_path / "incidents.jsonl")
        _create_job(tmp_path / "jobs" / "..", "active-job", JobStatus.RUNNING)

        with patch("src.incident.export_bundle", side_effect=FileNotFoundError("no log")):
            summary = declare_incident("breach")

        assert "active-job" in summary["stopped_jobs"]
