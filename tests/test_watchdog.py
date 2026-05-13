"""Tests for src/watchdog.py — Phase 10 health monitor."""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import src.watchdog as watchdog
import src.notifier as notifier_mod
from src.watchdog import (
    CheckStatus,
    HealthCheck,
    Watchdog,
    WatchdogState,
    _load_state,
    _reset_state,
    _save_state,
    check_log_disk_usage,
    check_missed_schedules,
    check_notification_sink,
    check_stale_jobs,
    evaluate_and_notify,
    run_all_checks,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _write_job(jobs_dir: Path, job_id: str, status: str, updated_at: datetime) -> None:
    jobs_dir.mkdir(parents=True, exist_ok=True)
    data = {
        "job_id": job_id,
        "objective": "test",
        "status": status,
        "updated_at": updated_at.isoformat(),
    }
    (jobs_dir / f"{job_id}.json").write_text(json.dumps(data), encoding="utf-8")


# ---------------------------------------------------------------------------
# check_stale_jobs
# ---------------------------------------------------------------------------

class TestCheckStaleJobs:
    def test_ok_when_no_jobs_dir(self, tmp_path):
        result = check_stale_jobs(jobs_dir=tmp_path / "nonexistent")
        assert result.ok

    def test_ok_when_no_active_jobs(self, tmp_path):
        jobs_dir = tmp_path / "jobs"
        _write_job(jobs_dir, "j1", "completed", datetime.now(timezone.utc) - timedelta(hours=5))
        result = check_stale_jobs(jobs_dir=jobs_dir, max_age_seconds=600)
        assert result.ok

    def test_critical_when_job_stuck(self, tmp_path):
        jobs_dir = tmp_path / "jobs"
        old_time = datetime.now(timezone.utc) - timedelta(hours=3)
        _write_job(jobs_dir, "stuck-job", "running", old_time)
        result = check_stale_jobs(jobs_dir=jobs_dir, max_age_seconds=600)
        assert result.status == CheckStatus.CRITICAL
        assert "stuck-job" in result.detail.get("stale_job_ids", [])

    def test_ok_when_recently_active(self, tmp_path):
        jobs_dir = tmp_path / "jobs"
        _write_job(jobs_dir, "fresh-job", "running", datetime.now(timezone.utc))
        result = check_stale_jobs(jobs_dir=jobs_dir, max_age_seconds=600)
        assert result.ok

    def test_skips_terminal_statuses(self, tmp_path):
        jobs_dir = tmp_path / "jobs"
        old_time = datetime.now(timezone.utc) - timedelta(hours=10)
        for s in ("completed", "failed", "paused"):
            _write_job(jobs_dir, f"job-{s}", s, old_time)
        result = check_stale_jobs(jobs_dir=jobs_dir, max_age_seconds=60)
        assert result.ok

    def test_awaiting_approval_counts_as_active(self, tmp_path):
        jobs_dir = tmp_path / "jobs"
        old_time = datetime.now(timezone.utc) - timedelta(hours=2)
        _write_job(jobs_dir, "blocked", "awaiting_approval", old_time)
        result = check_stale_jobs(jobs_dir=jobs_dir, max_age_seconds=600)
        assert result.status == CheckStatus.CRITICAL


# ---------------------------------------------------------------------------
# check_log_disk_usage
# ---------------------------------------------------------------------------

class TestCheckLogDiskUsage:
    def test_ok_when_dir_missing(self, tmp_path):
        result = check_log_disk_usage(log_dir=tmp_path / "nologs", max_bytes=1000)
        assert result.ok

    def test_ok_when_under_limit(self, tmp_path):
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        (log_dir / "small.log").write_bytes(b"x" * 100)
        result = check_log_disk_usage(log_dir=log_dir, max_bytes=1024 * 1024)
        assert result.ok

    def test_warning_when_over_limit(self, tmp_path):
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        (log_dir / "big.log").write_bytes(b"x" * 2000)
        result = check_log_disk_usage(log_dir=log_dir, max_bytes=1000)
        assert result.status == CheckStatus.WARNING
        assert result.detail["used_bytes"] >= 2000

    def test_reports_used_bytes(self, tmp_path):
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        (log_dir / "a.log").write_bytes(b"y" * 500)
        result = check_log_disk_usage(log_dir=log_dir, max_bytes=10_000)
        assert result.detail["used_bytes"] >= 500


# ---------------------------------------------------------------------------
# check_notification_sink
# ---------------------------------------------------------------------------

class TestCheckNotificationSink:
    def test_ok_when_writable(self, tmp_path):
        result = check_notification_sink(log_dir=tmp_path)
        assert result.ok

    def test_probe_file_cleaned_up(self, tmp_path):
        check_notification_sink(log_dir=tmp_path)
        assert not (tmp_path / "watchdog_probe.jsonl").exists()

    def test_critical_on_write_error(self, tmp_path):
        with patch("pathlib.Path.write_text", side_effect=OSError("disk full")):
            result = check_notification_sink(log_dir=tmp_path)
        # Should return critical, not raise
        assert result.status == CheckStatus.CRITICAL


# ---------------------------------------------------------------------------
# check_missed_schedules
# ---------------------------------------------------------------------------

class TestCheckMissedSchedules:
    def test_ok_when_no_schedules(self, tmp_path):
        result = check_missed_schedules(
            state_dir=tmp_path / "state",
            schedules_dir=tmp_path / "schedules",
        )
        assert result.ok

    def test_ok_when_schedules_on_time(self, tmp_path):
        from src.scheduler import ScheduleState
        from src.scheduler import save_state as save_sched_state
        import yaml

        sched_dir = tmp_path / "schedules"
        sched_dir.mkdir()
        (sched_dir / "s1.yaml").write_text(
            yaml.dump({"name": "s1", "skill": "x", "enabled": True, "interval_seconds": 3600}),
            encoding="utf-8",
        )
        state_dir = tmp_path / "state"
        future = datetime.now(timezone.utc) + timedelta(seconds=3600)
        save_sched_state(ScheduleState(name="s1", next_run=future), state_dir=state_dir)

        result = check_missed_schedules(state_dir=state_dir, schedules_dir=sched_dir)
        assert result.ok

    def test_warning_when_schedule_overdue(self, tmp_path):
        from src.scheduler import ScheduleState
        from src.scheduler import save_state as save_sched_state
        import yaml

        sched_dir = tmp_path / "schedules"
        sched_dir.mkdir()
        (sched_dir / "s2.yaml").write_text(
            yaml.dump({"name": "s2", "skill": "x", "enabled": True, "interval_seconds": 60}),
            encoding="utf-8",
        )
        state_dir = tmp_path / "state"
        way_past = datetime.now(timezone.utc) - timedelta(hours=1)
        save_sched_state(ScheduleState(name="s2", next_run=way_past), state_dir=state_dir)

        result = check_missed_schedules(
            state_dir=state_dir,
            schedules_dir=sched_dir,
            max_overdue_seconds=60,
        )
        assert result.status == CheckStatus.WARNING
        assert "s2" in result.detail["overdue"][0]


# ---------------------------------------------------------------------------
# WatchdogState persistence
# ---------------------------------------------------------------------------

class TestWatchdogStatePersistence:
    def test_load_returns_empty_state_when_no_file(self, tmp_path, monkeypatch):
        monkeypatch.setattr(watchdog, "_WATCHDOG_STATE", tmp_path / "watchdog_state.json")
        state = _load_state()
        assert state.check_statuses == {}

    def test_save_and_load_round_trip(self, tmp_path, monkeypatch):
        state_file = tmp_path / "watchdog_state.json"
        monkeypatch.setattr(watchdog, "_WATCHDOG_STATE", state_file)
        monkeypatch.setattr(watchdog, "_LOG_DIR", tmp_path)
        state = WatchdogState(check_statuses={"stale_jobs": "ok"})
        _save_state(state)
        loaded = _load_state()
        assert loaded.check_statuses["stale_jobs"] == "ok"

    def test_reset_removes_file(self, tmp_path, monkeypatch):
        state_file = tmp_path / "watchdog_state.json"
        state_file.write_text("{}", encoding="utf-8")
        monkeypatch.setattr(watchdog, "_WATCHDOG_STATE", state_file)
        _reset_state()
        assert not state_file.exists()

    def test_reset_safe_when_no_file(self, tmp_path, monkeypatch):
        monkeypatch.setattr(watchdog, "_WATCHDOG_STATE", tmp_path / "missing.json")
        _reset_state()  # should not raise


# ---------------------------------------------------------------------------
# evaluate_and_notify
# ---------------------------------------------------------------------------

class TestEvaluateAndNotify:
    def _notify_log(self, tmp_path: Path) -> Path:
        return tmp_path / "notifications.jsonl"

    def test_fires_alert_on_degradation(self, tmp_path, monkeypatch):
        log = self._notify_log(tmp_path)
        monkeypatch.setattr(notifier_mod, "_NOTIFICATIONS_LOG", log)
        prev = WatchdogState(check_statuses={"stale_jobs": "ok"})
        checks = [HealthCheck("stale_jobs", CheckStatus.CRITICAL, "stuck job")]
        evaluate_and_notify(checks, prev)
        from src.notifier import load_events
        events = load_events(log)
        assert len(events) == 1
        assert "stale_jobs" in events[0].title

    def test_fires_recovery_alert(self, tmp_path, monkeypatch):
        log = self._notify_log(tmp_path)
        monkeypatch.setattr(notifier_mod, "_NOTIFICATIONS_LOG", log)
        prev = WatchdogState(check_statuses={"stale_jobs": "critical"})
        checks = [HealthCheck("stale_jobs", CheckStatus.OK, "all clear")]
        evaluate_and_notify(checks, prev)
        from src.notifier import load_events
        events = load_events(log)
        assert len(events) == 1
        assert "recovered" in events[0].title

    def test_no_alert_when_stable_ok(self, tmp_path, monkeypatch):
        log = self._notify_log(tmp_path)
        monkeypatch.setattr(notifier_mod, "_NOTIFICATIONS_LOG", log)
        prev = WatchdogState(check_statuses={"stale_jobs": "ok"})
        checks = [HealthCheck("stale_jobs", CheckStatus.OK, "still fine")]
        evaluate_and_notify(checks, prev)
        assert not log.exists()

    def test_no_alert_when_stable_degraded(self, tmp_path, monkeypatch):
        log = self._notify_log(tmp_path)
        monkeypatch.setattr(notifier_mod, "_NOTIFICATIONS_LOG", log)
        prev = WatchdogState(check_statuses={"stale_jobs": "critical"})
        checks = [HealthCheck("stale_jobs", CheckStatus.CRITICAL, "still stuck")]
        evaluate_and_notify(checks, prev)
        assert not log.exists()

    def test_returns_updated_state(self, tmp_path, monkeypatch):
        monkeypatch.setattr(notifier_mod, "_NOTIFICATIONS_LOG", tmp_path / "n.jsonl")
        prev = WatchdogState()
        checks = [
            HealthCheck("stale_jobs", CheckStatus.OK, "ok"),
            HealthCheck("log_disk_usage", CheckStatus.WARNING, "large"),
        ]
        new_state = evaluate_and_notify(checks, prev)
        assert new_state.check_statuses["stale_jobs"] == "ok"
        assert new_state.check_statuses["log_disk_usage"] == "warning"
        assert new_state.last_run is not None


# ---------------------------------------------------------------------------
# run_all_checks
# ---------------------------------------------------------------------------

class TestRunAllChecks:
    def test_returns_four_checks(self, tmp_path):
        results = run_all_checks(
            jobs_dir=tmp_path / "jobs",
            schedules_dir=tmp_path / "sched",
            sched_state_dir=tmp_path / "state",
            log_dir=tmp_path / "logs",
        )
        assert len(results) == 4
        names = {c.name for c in results}
        assert {"stale_jobs", "missed_schedules", "log_disk_usage", "notification_sink"} == names

    def test_all_ok_on_clean_state(self, tmp_path):
        results = run_all_checks(
            jobs_dir=tmp_path / "jobs",
            schedules_dir=tmp_path / "sched",
            sched_state_dir=tmp_path / "state",
            log_dir=tmp_path / "logs",
        )
        for c in results:
            assert c.ok, f"{c.name} was not ok: {c.message}"


# ---------------------------------------------------------------------------
# Watchdog daemon (thread)
# ---------------------------------------------------------------------------

class TestWatchdogDaemon:
    def test_starts_and_stops(self, tmp_path, monkeypatch):
        monkeypatch.setattr(watchdog, "_WATCHDOG_STATE", tmp_path / "ws.json")
        monkeypatch.setattr(watchdog, "_LOG_DIR", tmp_path)
        with patch("src.watchdog.run_all_checks", return_value=[]):
            with patch("src.watchdog.evaluate_and_notify", return_value=WatchdogState()):
                wd = Watchdog(poll_interval=1)
                wd.start(block=False)
                assert wd.running
                time.sleep(0.1)
                wd.stop()
        assert not wd.running

    def test_running_false_before_start(self, tmp_path):
        wd = Watchdog()
        assert not wd.running
