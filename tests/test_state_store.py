"""Unit tests for the state store."""
import pytest

from src.state_store import Job, JobStatus, Step, list_jobs


def _make_job(tmp_path, monkeypatch) -> Job:
    import src.state_store as ss
    monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")
    return Job(
        job_id="testjob",
        objective="test objective",
        steps=[
            Step(index=0, description="step 0", risk_level="low"),
            Step(index=1, description="step 1", risk_level="medium"),
        ],
    )


class TestJob:
    def test_save_and_load(self, tmp_path, monkeypatch):
        import src.state_store as ss
        jobs_dir = tmp_path / "jobs"
        monkeypatch.setattr(ss, "_JOBS_DIR", jobs_dir)

        job = _make_job(tmp_path, monkeypatch)
        job.save()
        loaded = ss.Job.load("testjob")
        assert loaded.job_id == "testjob"
        assert loaded.objective == "test objective"

    def test_advance_moves_current_step(self, tmp_path, monkeypatch):
        job = _make_job(tmp_path, monkeypatch)
        job.advance()
        assert job.current_step == 1
        assert job.steps[0].status == "done"

    def test_advance_to_completion(self, tmp_path, monkeypatch):
        job = _make_job(tmp_path, monkeypatch)
        job.advance()
        job.advance()
        assert job.status == JobStatus.COMPLETED

    def test_fail_current(self, tmp_path, monkeypatch):
        job = _make_job(tmp_path, monkeypatch)
        job.fail_current("something broke")
        assert job.status == JobStatus.FAILED
        assert job.steps[0].status == "failed"

    def test_load_missing_raises(self, tmp_path, monkeypatch):
        import src.state_store as ss
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")
        with pytest.raises(FileNotFoundError):
            ss.Job.load("doesnotexist")
