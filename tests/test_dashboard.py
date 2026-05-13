"""Tests for the Operator Dashboard (src/dashboard.py).

Uses FastAPI's TestClient so no running server is needed.
All file-system side effects are isolated to tmp_path via monkeypatching.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import src.state_store as ss
import src.dashboard as dash
from src.dashboard import app
from src.state_store import Job, JobStatus, Step

client = TestClient(app)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_and_save_job(jobs_dir: Path, job_id: str, status: JobStatus = JobStatus.COMPLETED) -> Job:
    jobs_dir.mkdir(parents=True, exist_ok=True)
    job = Job(
        job_id=job_id,
        objective=f"objective for {job_id}",
        status=status,
        steps=[Step(index=0, description="do something", risk_level="low", status="done")],
    )
    path = jobs_dir / f"{job_id}.json"
    path.write_text(job.model_dump_json(indent=2), encoding="utf-8")
    return job


def _make_and_save_job_with_memory_hints(jobs_dir: Path, job_id: str) -> Job:
    jobs_dir.mkdir(parents=True, exist_ok=True)
    job = Job(
        job_id=job_id,
        objective=f"objective for {job_id}",
        status=JobStatus.COMPLETED,
        steps=[Step(index=0, description="do something", risk_level="low", status="done")],
        metadata={
            "memory_hints": {
                "hints_used": 3,
                "trace_refs": ["callable:m1", "memory_store:exact:abc123"],
                "selected": [
                    {
                        "source": "callable_pinned",
                        "ref": "callable:pinned:m1",
                        "text": "Pinned memory: verify retries",
                        "score": 0.98,
                        "reason": "User pinned this memory",
                        "tags": ["reliability"],
                    }
                ],
            }
        },
    )
    path = jobs_dir / f"{job_id}.json"
    path.write_text(job.model_dump_json(indent=2), encoding="utf-8")
    return job


def _make_and_save_job_with_memory_variant(jobs_dir: Path, job_id: str, variant: str) -> Job:
    jobs_dir.mkdir(parents=True, exist_ok=True)
    job = Job(
        job_id=job_id,
        objective=f"objective for {job_id}",
        status=JobStatus.COMPLETED,
        steps=[Step(index=0, description="do something", risk_level="low", status="done")],
        metadata={"experiment_memory-usefulness": variant},
    )
    path = jobs_dir / f"{job_id}.json"
    path.write_text(job.model_dump_json(indent=2), encoding="utf-8")
    return job


# ---------------------------------------------------------------------------
# /
# ---------------------------------------------------------------------------

class TestRoot:
    def test_root_returns_welcome_payload(self):
        r = client.get("/")
        assert r.status_code == 200
        data = r.json()
        assert data["service"] == "Helix Operator Dashboard"
        assert data["status"] == "ok"
        assert data["docs"] == "/docs"
        assert data["health"] == "/health"
        assert data["jobs"] == "/jobs"
        assert data["readiness"] == "/readiness"


# ---------------------------------------------------------------------------
# /health
# ---------------------------------------------------------------------------

class TestHealth:
    def test_returns_ok(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")
        monkeypatch.setattr(dash, "_JOBS_DIR", tmp_path / "jobs")
        r = client.get("/health")
        assert r.status_code == 200
        assert r.json()["status"] == "ok"

    def test_counts_jobs_on_disk(self, tmp_path, monkeypatch):
        jobs_dir = tmp_path / "jobs"
        monkeypatch.setattr(ss, "_JOBS_DIR", jobs_dir)
        monkeypatch.setattr(dash, "_JOBS_DIR", jobs_dir)
        _make_and_save_job(jobs_dir, "j1")
        _make_and_save_job(jobs_dir, "j2")
        r = client.get("/health")
        assert r.json()["jobs_on_disk"] == 2


# ---------------------------------------------------------------------------
# /jobs
# ---------------------------------------------------------------------------

class TestListJobs:
    def test_empty_when_no_jobs(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")
        monkeypatch.setattr(dash, "_JOBS_DIR", tmp_path / "jobs")
        r = client.get("/jobs")
        assert r.status_code == 200
        assert r.json() == []

    def test_returns_all_jobs(self, tmp_path, monkeypatch):
        jobs_dir = tmp_path / "jobs"
        monkeypatch.setattr(ss, "_JOBS_DIR", jobs_dir)
        monkeypatch.setattr(dash, "_JOBS_DIR", jobs_dir)
        _make_and_save_job(jobs_dir, "a1")
        _make_and_save_job(jobs_dir, "a2")
        r = client.get("/jobs")
        assert r.status_code == 200
        assert len(r.json()) == 2

    def test_status_filter(self, tmp_path, monkeypatch):
        jobs_dir = tmp_path / "jobs"
        monkeypatch.setattr(ss, "_JOBS_DIR", jobs_dir)
        monkeypatch.setattr(dash, "_JOBS_DIR", jobs_dir)
        _make_and_save_job(jobs_dir, "comp", JobStatus.COMPLETED)
        _make_and_save_job(jobs_dir, "fail", JobStatus.FAILED)
        r = client.get("/jobs?status=failed")
        assert r.status_code == 200
        data = r.json()
        assert len(data) == 1
        assert data[0]["status"] == "failed"

    def test_summary_fields_present(self, tmp_path, monkeypatch):
        jobs_dir = tmp_path / "jobs"
        monkeypatch.setattr(ss, "_JOBS_DIR", jobs_dir)
        monkeypatch.setattr(dash, "_JOBS_DIR", jobs_dir)
        _make_and_save_job(jobs_dir, "chk1")
        r = client.get("/jobs")
        job = r.json()[0]
        for field in ("job_id", "objective", "status", "current_step", "total_steps"):
            assert field in job, f"missing field: {field}"

    def test_summary_includes_memory_hint_fields(self, tmp_path, monkeypatch):
        jobs_dir = tmp_path / "jobs"
        monkeypatch.setattr(ss, "_JOBS_DIR", jobs_dir)
        monkeypatch.setattr(dash, "_JOBS_DIR", jobs_dir)
        _make_and_save_job_with_memory_hints(jobs_dir, "mh1")

        r = client.get("/jobs")
        assert r.status_code == 200
        job = r.json()[0]
        assert job["memory_hints_used"] == 3
        assert job["memory_trace_refs_count"] == 2

    def test_filter_min_memory_hints(self, tmp_path, monkeypatch):
        jobs_dir = tmp_path / "jobs"
        monkeypatch.setattr(ss, "_JOBS_DIR", jobs_dir)
        monkeypatch.setattr(dash, "_JOBS_DIR", jobs_dir)
        _make_and_save_job(jobs_dir, "plain")
        _make_and_save_job_with_memory_hints(jobs_dir, "mh-filter")

        r = client.get("/jobs?min_memory_hints=1")
        assert r.status_code == 200
        data = r.json()
        assert len(data) == 1
        assert data[0]["job_id"] == "mh-filter"

    def test_filter_hint_source(self, tmp_path, monkeypatch):
        jobs_dir = tmp_path / "jobs"
        monkeypatch.setattr(ss, "_JOBS_DIR", jobs_dir)
        monkeypatch.setattr(dash, "_JOBS_DIR", jobs_dir)
        _make_and_save_job(jobs_dir, "plain")
        _make_and_save_job_with_memory_hints(jobs_dir, "mh-source")

        r = client.get("/jobs?hint_source=callable_pinned")
        assert r.status_code == 200
        data = r.json()
        assert len(data) == 1
        assert data[0]["job_id"] == "mh-source"

    def test_filter_memory_variant(self, tmp_path, monkeypatch):
        jobs_dir = tmp_path / "jobs"
        monkeypatch.setattr(ss, "_JOBS_DIR", jobs_dir)
        monkeypatch.setattr(dash, "_JOBS_DIR", jobs_dir)
        _make_and_save_job_with_memory_variant(jobs_dir, "no-mem", "no-memory")
        _make_and_save_job_with_memory_variant(jobs_dir, "persist", "persistent-structured-memory")

        r = client.get("/jobs?memory_variant=no-memory")
        assert r.status_code == 200
        data = r.json()
        assert len(data) == 1
        assert data[0]["job_id"] == "no-mem"


# ---------------------------------------------------------------------------
# /jobs/{job_id}
# ---------------------------------------------------------------------------

class TestGetJob:
    def test_returns_full_job(self, tmp_path, monkeypatch):
        jobs_dir = tmp_path / "jobs"
        monkeypatch.setattr(ss, "_JOBS_DIR", jobs_dir)
        monkeypatch.setattr(dash, "_JOBS_DIR", jobs_dir)
        _make_and_save_job(jobs_dir, "full1")
        r = client.get("/jobs/full1")
        assert r.status_code == 200
        data = r.json()
        assert data["job_id"] == "full1"
        assert "steps" in data
        assert "metadata" in data

    def test_404_for_unknown_job(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")
        monkeypatch.setattr(dash, "_JOBS_DIR", tmp_path / "jobs")
        r = client.get("/jobs/does-not-exist")
        assert r.status_code == 404

    def test_job_detail_includes_memory_hint_summary(self, tmp_path, monkeypatch):
        jobs_dir = tmp_path / "jobs"
        monkeypatch.setattr(ss, "_JOBS_DIR", jobs_dir)
        monkeypatch.setattr(dash, "_JOBS_DIR", jobs_dir)
        _make_and_save_job_with_memory_hints(jobs_dir, "mh-full")

        r = client.get("/jobs/mh-full")
        assert r.status_code == 200
        data = r.json()
        assert "memory_hint_summary" in data
        assert data["memory_hint_summary"]["hints_used"] == 3
        assert data["memory_hint_summary"]["trace_refs_count"] == 2
        assert data["memory_hint_summary"]["trace_refs"] == ["callable:m1", "memory_store:exact:abc123"]
        assert data["memory_hint_summary"]["selected"][0]["source"] == "callable_pinned"
        assert data["memory_hint_summary"]["selected"][0]["reason"] == "User pinned this memory"


# ---------------------------------------------------------------------------
# /metrics
# ---------------------------------------------------------------------------

class TestGetMetrics:
    def test_returns_zero_snapshot_when_no_log(self, monkeypatch):
        from src.metrics import MetricSnapshot
        monkeypatch.setattr(dash, "compute", lambda: MetricSnapshot(0, 0.0, 0.0, 0, 0, 0.0, []))
        monkeypatch.setattr(
            dash,
            "failure_taxonomy",
            lambda records=None: {
                "transient_recovered": 0,
                "transient_unrecovered": 0,
                "validation_failures": 0,
                "policy_blocked": 0,
                "timeout_failures": 0,
                "other_failures": 0,
            },
        )
        r = client.get("/metrics")
        assert r.status_code == 200
        data = r.json()
        assert data["total_actions"] == 0
        assert data["success_rate"] == 0.0
        assert data["failure_taxonomy"]["validation_failures"] == 0

    def test_metrics_fields_present(self, monkeypatch):
        from src.metrics import MetricSnapshot
        monkeypatch.setattr(dash, "compute", lambda: MetricSnapshot(0, 0.0, 0.0, 0, 0, 0.0, []))
        monkeypatch.setattr(
            dash,
            "failure_taxonomy",
            lambda records=None: {
                "transient_recovered": 0,
                "transient_unrecovered": 0,
                "validation_failures": 0,
                "policy_blocked": 0,
                "timeout_failures": 0,
                "other_failures": 0,
            },
        )
        r = client.get("/metrics")
        for field in (
            "total_actions", "success_rate", "failure_rate",
            "approval_gates_triggered", "high_risk_false_negatives",
            "recovery_success_rate", "top_failures", "failure_taxonomy",
        ):
            assert field in r.json(), f"missing field: {field}"


# ---------------------------------------------------------------------------
# /readiness
# ---------------------------------------------------------------------------

class TestReadiness:
    def test_defaults_to_not_ready_when_regression_status_unknown(self, monkeypatch):
        from src.metrics import MetricSnapshot, Top10RegressionInfo

        monkeypatch.setattr(dash, "compute", lambda: MetricSnapshot(10, 0.9, 0.1, 0, 0, 0.8, []))
        monkeypatch.setattr(
            dash,
            "get_top10_regression_info",
            lambda explicit=None: Top10RegressionInfo(None, None, None),
        )
        r = client.get("/readiness")
        assert r.status_code == 200
        data = r.json()
        assert data["ready_for_release"] is False
        assert data["top10_regression_passed"] is None
        assert data["top10_regression_source"] is None
        assert data["top10_regression_updated_at"] is None
        assert any("unknown" in reason.lower() for reason in data["reasons"])

    def test_ready_when_gates_pass_and_regression_is_true(self, monkeypatch):
        from src.metrics import MetricSnapshot

        monkeypatch.setattr(dash, "compute", lambda: MetricSnapshot(10, 0.9, 0.1, 0, 0, 0.8, []))
        r = client.get("/readiness?top10_regression_passed=true")
        assert r.status_code == 200
        data = r.json()
        assert data["ready_for_release"] is True
        assert data["top10_regression_passed"] is True
        assert data["gate_violations"] == []

    def test_not_ready_when_quality_gate_violates(self, monkeypatch):
        from src.metrics import MetricSnapshot

        monkeypatch.setattr(dash, "compute", lambda: MetricSnapshot(10, 0.9, 0.1, 0, 2, 0.8, []))
        r = client.get("/readiness?top10_regression_passed=true")
        assert r.status_code == 200
        data = r.json()
        assert data["ready_for_release"] is False
        assert data["top10_regression_passed"] is True
        assert len(data["gate_violations"]) >= 1

    def test_uses_resolved_top10_status_when_query_not_provided(self, monkeypatch):
        from src.metrics import MetricSnapshot, Top10RegressionInfo

        monkeypatch.setattr(dash, "compute", lambda: MetricSnapshot(10, 0.9, 0.1, 0, 0, 0.8, []))
        monkeypatch.setattr(
            dash,
            "get_top10_regression_info",
            lambda explicit=None: Top10RegressionInfo(True, "ci", "2026-05-10T00:00:00+00:00"),
        )

        r = client.get("/readiness")
        assert r.status_code == 200
        data = r.json()
        assert data["top10_regression_passed"] is True
        assert data["top10_regression_source"] == "ci"
        assert data["top10_regression_updated_at"] == "2026-05-10T00:00:00+00:00"
        assert data["ready_for_release"] is True


# ---------------------------------------------------------------------------
# /memory
# ---------------------------------------------------------------------------

class TestGetMemory:
    def test_empty_list_when_no_records(self, tmp_path, monkeypatch):
        import src.memory_store as ms
        monkeypatch.setattr(ms, "_MEMORY_DIR", tmp_path / "memory")
        monkeypatch.setattr(ms, "_INDEX_FILE", tmp_path / "memory" / "index.jsonl")
        monkeypatch.setattr(dash, "list_records", ms.list_records)
        r = client.get("/memory")
        assert r.status_code == 200
        assert r.json() == []

    def test_404_for_unknown_hash(self, tmp_path, monkeypatch):
        import src.memory_store as ms
        monkeypatch.setattr(ms, "_MEMORY_DIR", tmp_path / "memory")
        monkeypatch.setattr(ms, "_INDEX_FILE", tmp_path / "memory" / "index.jsonl")
        monkeypatch.setattr(dash, "list_records", ms.list_records)
        r = client.get("/memory/nonexistenthash")
        assert r.status_code == 404


# ---------------------------------------------------------------------------
# /experiments
# ---------------------------------------------------------------------------

class TestGetExperiments:
    def test_returns_list_for_built_in_experiments(self, monkeypatch):
        import src.experiment_tracker as et
        monkeypatch.setattr(et, "_EXPERIMENTS_DIR", Path("configs/experiments"))
        monkeypatch.setattr(dash, "list_experiments", et.list_experiments)
        monkeypatch.setattr(dash, "compute_stats", et.compute_stats)
        r = client.get("/experiments")
        assert r.status_code == 200
        data = r.json()
        assert isinstance(data, list)
        assert len(data) == 4
        names = {e["experiment"] for e in data}
        assert "element-targeting" in names
        assert "memory-usefulness" in names

    def test_single_experiment_by_name(self, monkeypatch):
        import src.experiment_tracker as et
        monkeypatch.setattr(et, "_EXPERIMENTS_DIR", Path("configs/experiments"))
        monkeypatch.setattr(dash, "list_experiments", et.list_experiments)
        monkeypatch.setattr(dash, "compute_stats", et.compute_stats)
        r = client.get("/experiments/replan-threshold")
        assert r.status_code == 200
        data = r.json()
        assert data["experiment"] == "replan-threshold"
        assert "variants" in data

    def test_404_for_unknown_experiment(self, monkeypatch):
        import src.experiment_tracker as et
        monkeypatch.setattr(et, "_EXPERIMENTS_DIR", Path("configs/experiments"))
        monkeypatch.setattr(dash, "list_experiments", et.list_experiments)
        monkeypatch.setattr(dash, "compute_stats", et.compute_stats)
        r = client.get("/experiments/no-such-experiment")
        assert r.status_code == 404

    def test_memory_usefulness_summary_endpoint(self, monkeypatch):
        from src.experiment_tracker import VariantStats

        monkeypatch.setattr(
            dash,
            "compute_windowed_stats",
            lambda name, window_days=None: [
                VariantStats(variant="no-memory", runs=10, successes=5, success_rate=0.5),
                VariantStats(variant="persistent-structured-memory", runs=12, successes=9, success_rate=0.75),
                VariantStats(variant="short-memory-window", runs=8, successes=5, success_rate=0.625),
            ] if name == "memory-usefulness" else [],
        )

        r = client.get("/experiments/memory-usefulness/summary")
        assert r.status_code == 200
        data = r.json()
        assert data["experiment"] == "memory-usefulness"
        assert data["total_runs"] == 30
        assert data["best_variant"] == "persistent-structured-memory"
        assert abs(data["best_success_rate"] - 0.75) < 1e-9
        assert abs(data["persistent_vs_no_memory_delta"] - 0.25) < 1e-9
        assert data["recommended_variant"] == "persistent-structured-memory"
        assert "Recommended" in data["recommendation_reason"]

    def test_memory_usefulness_summary_without_baseline_delta(self, monkeypatch):
        from src.experiment_tracker import VariantStats

        monkeypatch.setattr(
            dash,
            "compute_windowed_stats",
            lambda name, window_days=None: [
                VariantStats(variant="short-memory-window", runs=4, successes=2, success_rate=0.5),
            ] if name == "memory-usefulness" else [],
        )

        r = client.get("/experiments/memory-usefulness/summary")
        assert r.status_code == 200
        data = r.json()
        assert data["best_variant"] == "short-memory-window"
        assert data["persistent_vs_no_memory_delta"] is None
        assert data["recommended_variant"] is None
        assert "Insufficient evidence" in data["recommendation_reason"]

    def test_memory_usefulness_summary_window_days_filter(self, monkeypatch):
        seen: list[int | None] = []

        from src.experiment_tracker import VariantStats

        def fake_windowed(name: str, window_days: int | None = None):
            seen.append(window_days)
            return [
                VariantStats(variant="no-memory", runs=2, successes=1, success_rate=0.5),
            ] if name == "memory-usefulness" else []

        monkeypatch.setattr(dash, "compute_windowed_stats", fake_windowed)

        r = client.get("/experiments/memory-usefulness/summary?window_days=7")
        assert r.status_code == 200
        assert seen == [7]

    def test_memory_usefulness_summary_rejects_invalid_window(self):
        r = client.get("/experiments/memory-usefulness/summary?window_days=0")
        assert r.status_code == 400
        assert "window_days" in r.json()["detail"]

    def test_memory_usefulness_trend_endpoint(self, monkeypatch):
        from src.experiment_tracker import DailyVariantStats

        monkeypatch.setattr(
            dash,
            "compute_daily_stats",
            lambda name: [
                DailyVariantStats(
                    date="2026-05-08",
                    variant="no-memory",
                    runs=2,
                    successes=1,
                    success_rate=0.5,
                ),
                DailyVariantStats(
                    date="2026-05-08",
                    variant="persistent-structured-memory",
                    runs=2,
                    successes=2,
                    success_rate=1.0,
                ),
                DailyVariantStats(
                    date="2026-05-09",
                    variant="short-memory-window",
                    runs=1,
                    successes=1,
                    success_rate=1.0,
                ),
            ] if name == "memory-usefulness" else [],
        )

        r = client.get("/experiments/memory-usefulness/trend")
        assert r.status_code == 200
        data = r.json()
        assert len(data) == 2

        day1 = data[0]
        assert day1["date"] == "2026-05-08"
        assert day1["total_runs"] == 4
        assert abs(day1["variant_success_rate"]["no-memory"] - 0.5) < 1e-9
        assert abs(day1["variant_success_rate"]["persistent-structured-memory"] - 1.0) < 1e-9
        assert abs(day1["persistent_vs_no_memory_delta"] - 0.5) < 1e-9

        day2 = data[1]
        assert day2["date"] == "2026-05-09"
        assert day2["total_runs"] == 1
        assert day2["persistent_vs_no_memory_delta"] is None

    def test_memory_usefulness_trend_empty(self, monkeypatch):
        monkeypatch.setattr(dash, "compute_daily_stats", lambda name: [])

        r = client.get("/experiments/memory-usefulness/trend")
        assert r.status_code == 200
        assert r.json() == []

    def test_memory_usefulness_trend_window_days_filter(self, monkeypatch):
        from src.experiment_tracker import DailyVariantStats

        monkeypatch.setattr(
            dash,
            "compute_daily_stats",
            lambda name: [
                DailyVariantStats(
                    date="2026-05-07",
                    variant="no-memory",
                    runs=1,
                    successes=0,
                    success_rate=0.0,
                ),
                DailyVariantStats(
                    date="2026-05-08",
                    variant="no-memory",
                    runs=1,
                    successes=1,
                    success_rate=1.0,
                ),
                DailyVariantStats(
                    date="2026-05-09",
                    variant="persistent-structured-memory",
                    runs=1,
                    successes=1,
                    success_rate=1.0,
                ),
            ] if name == "memory-usefulness" else [],
        )

        r = client.get("/experiments/memory-usefulness/trend?window_days=2")
        assert r.status_code == 200
        data = r.json()
        assert len(data) == 2
        assert data[0]["date"] == "2026-05-08"
        assert data[1]["date"] == "2026-05-09"

    def test_memory_usefulness_trend_rejects_invalid_window(self):
        r = client.get("/experiments/memory-usefulness/trend?window_days=0")
        assert r.status_code == 400
        assert "window_days" in r.json()["detail"]


# ---------------------------------------------------------------------------
# /report/latest
# ---------------------------------------------------------------------------

class TestGetLatestReport:
    def test_404_when_no_reports(self, tmp_path, monkeypatch):
        monkeypatch.setattr(dash, "_REPORTS_DIR", tmp_path / "reports")
        r = client.get("/report/latest")
        assert r.status_code == 404

    def test_returns_latest_report(self, tmp_path, monkeypatch):
        reports_dir = tmp_path / "reports"
        reports_dir.mkdir()
        (reports_dir / "weekly-2026-04-30.md").write_text("old report", encoding="utf-8")
        (reports_dir / "weekly-2026-05-07.md").write_text("# Latest\nGreat numbers.", encoding="utf-8")
        monkeypatch.setattr(dash, "_REPORTS_DIR", reports_dir)
        r = client.get("/report/latest")
        assert r.status_code == 200
        data = r.json()
        assert data["filename"] == "weekly-2026-05-07.md"
        assert "Latest" in data["content"]

    def test_response_contains_filename_and_content(self, tmp_path, monkeypatch):
        reports_dir = tmp_path / "reports"
        reports_dir.mkdir()
        (reports_dir / "weekly-2026-05-07.md").write_text("content here", encoding="utf-8")
        monkeypatch.setattr(dash, "_REPORTS_DIR", reports_dir)
        r = client.get("/report/latest")
        assert "filename" in r.json()
        assert "content" in r.json()
