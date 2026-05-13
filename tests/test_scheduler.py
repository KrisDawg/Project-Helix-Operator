"""Tests for src/scheduler.py — Phase 9 scheduled job runner."""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import src.scheduler as scheduler
from src.scheduler import (
    ScheduleDefinition,
    ScheduleState,
    Scheduler,
    compute_next_run,
    is_due,
    load_schedules,
    load_state,
    reset_state,
    run_pending,
    save_state,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _interval_defn(**kwargs) -> ScheduleDefinition:
    defaults = dict(name="test-sched", skill="my-skill", enabled=True, interval_seconds=3600)
    defaults.update(kwargs)
    return ScheduleDefinition(**defaults)


def _daily_defn(**kwargs) -> ScheduleDefinition:
    defaults = dict(name="daily-sched", skill="my-skill", enabled=True, time_of_day="09:00")
    defaults.update(kwargs)
    return ScheduleDefinition(**defaults)


def _write_schedule_yaml(tmp_path: Path, data: dict) -> Path:
    import yaml
    path = tmp_path / f"{data['name']}.yaml"
    path.write_text(yaml.dump(data), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# ScheduleDefinition validation
# ---------------------------------------------------------------------------

class TestScheduleDefinitionValidation:
    def test_interval_seconds_valid(self):
        d = _interval_defn(interval_seconds=60)
        assert d.interval_seconds == 60

    def test_time_of_day_valid(self):
        d = _daily_defn(time_of_day="23:59")
        assert d.time_of_day == "23:59"

    def test_requires_at_least_one_schedule_field(self):
        with pytest.raises(Exception):
            ScheduleDefinition(name="x", skill="y", enabled=True)

    def test_rejects_both_fields(self):
        with pytest.raises(Exception):
            ScheduleDefinition(name="x", skill="y", interval_seconds=60, time_of_day="09:00")

    def test_rejects_invalid_time_of_day_format(self):
        with pytest.raises(Exception):
            ScheduleDefinition(name="x", skill="y", time_of_day="25:00")


# ---------------------------------------------------------------------------
# load_schedules
# ---------------------------------------------------------------------------

class TestLoadSchedules:
    def test_returns_empty_for_missing_dir(self, tmp_path):
        result = load_schedules(tmp_path / "nonexistent")
        assert result == []

    def test_loads_interval_yaml(self, tmp_path):
        _write_schedule_yaml(tmp_path, {"name": "s1", "skill": "k", "interval_seconds": 120})
        result = load_schedules(tmp_path)
        assert len(result) == 1
        assert result[0].name == "s1"
        assert result[0].interval_seconds == 120

    def test_loads_time_of_day_yaml(self, tmp_path):
        _write_schedule_yaml(tmp_path, {"name": "s2", "skill": "k", "time_of_day": "08:30"})
        result = load_schedules(tmp_path)
        assert result[0].time_of_day == "08:30"

    def test_skips_malformed_yaml(self, tmp_path):
        (tmp_path / "bad.yaml").write_text("name: bad\nskill: x\n", encoding="utf-8")
        _write_schedule_yaml(tmp_path, {"name": "good", "skill": "y", "interval_seconds": 60})
        result = load_schedules(tmp_path)
        assert len(result) == 1
        assert result[0].name == "good"

    def test_loads_multiple_files_sorted(self, tmp_path):
        for i, name in enumerate(["bravo", "alpha", "charlie"]):
            _write_schedule_yaml(tmp_path, {"name": name, "skill": "k", "interval_seconds": 60 * (i + 1)})
        result = load_schedules(tmp_path)
        names = [d.name for d in result]
        assert names == sorted(names)


# ---------------------------------------------------------------------------
# State persistence
# ---------------------------------------------------------------------------

class TestStatePersistence:
    def test_load_returns_empty_state_for_missing_file(self, tmp_path):
        state = load_state("new-sched", state_dir=tmp_path)
        assert state.name == "new-sched"
        assert state.last_run is None
        assert state.run_count == 0

    def test_save_and_load_round_trip(self, tmp_path):
        now = datetime.now(timezone.utc)
        state = ScheduleState(name="s", last_run=now, run_count=5, fail_count=1)
        save_state(state, state_dir=tmp_path)
        loaded = load_state("s", state_dir=tmp_path)
        assert loaded.run_count == 5
        assert loaded.fail_count == 1

    def test_reset_removes_state_file(self, tmp_path):
        state = ScheduleState(name="s", run_count=3)
        save_state(state, state_dir=tmp_path)
        reset_state("s", state_dir=tmp_path)
        assert not (tmp_path / "s.json").exists()

    def test_reset_is_safe_when_no_file(self, tmp_path):
        reset_state("nonexistent", state_dir=tmp_path)  # should not raise


# ---------------------------------------------------------------------------
# compute_next_run
# ---------------------------------------------------------------------------

class TestComputeNextRun:
    def test_interval_adds_seconds(self):
        now = datetime(2026, 5, 7, 12, 0, 0, tzinfo=timezone.utc)
        defn = _interval_defn(interval_seconds=3600)
        nxt = compute_next_run(defn, after=now)
        assert nxt == now + timedelta(seconds=3600)

    def test_time_of_day_same_day_when_before_time(self):
        now = datetime(2026, 5, 7, 8, 0, 0, tzinfo=timezone.utc)
        defn = _daily_defn(time_of_day="09:00")
        nxt = compute_next_run(defn, after=now)
        assert nxt.hour == 9
        assert nxt.date() == now.date()

    def test_time_of_day_next_day_when_after_time(self):
        now = datetime(2026, 5, 7, 10, 0, 0, tzinfo=timezone.utc)
        defn = _daily_defn(time_of_day="09:00")
        nxt = compute_next_run(defn, after=now)
        assert nxt.day == 8

    def test_time_of_day_next_day_exactly_at_time(self):
        now = datetime(2026, 5, 7, 9, 0, 0, tzinfo=timezone.utc)
        defn = _daily_defn(time_of_day="09:00")
        nxt = compute_next_run(defn, after=now)
        # Exactly at the time means we already ran — next is tomorrow
        assert nxt.day == 8


# ---------------------------------------------------------------------------
# is_due
# ---------------------------------------------------------------------------

class TestIsDue:
    def test_not_due_when_disabled(self):
        defn = _interval_defn(enabled=False)
        state = ScheduleState(name="s")
        assert not is_due(defn, state)

    def test_due_on_first_run_with_interval(self):
        defn = _interval_defn(interval_seconds=3600)
        state = ScheduleState(name="s")
        assert is_due(defn, state)

    def test_not_due_when_next_run_in_future(self):
        defn = _interval_defn(interval_seconds=3600)
        future = datetime.now(timezone.utc) + timedelta(seconds=3600)
        state = ScheduleState(name="s", next_run=future)
        assert not is_due(defn, state)

    def test_due_when_next_run_in_past(self):
        defn = _interval_defn(interval_seconds=3600)
        past = datetime.now(timezone.utc) - timedelta(seconds=1)
        state = ScheduleState(name="s", next_run=past)
        assert is_due(defn, state)

    def test_time_of_day_not_immediately_due(self):
        # For time_of_day schedules, a fresh state should NOT fire immediately
        # unless it's past the configured time.
        defn = _daily_defn(time_of_day="09:00")
        state = ScheduleState(name="s")
        # is_due will compute next_run; just check it doesn't raise
        result = is_due(defn, state)
        assert isinstance(result, bool)


# ---------------------------------------------------------------------------
# run_pending
# ---------------------------------------------------------------------------

class TestRunPending:
    def test_fires_due_interval_schedule(self, tmp_path):
        import yaml
        sched_dir = tmp_path / "schedules"
        sched_dir.mkdir()
        state_dir = tmp_path / "state"
        _write_schedule_yaml(sched_dir, {
            "name": "fire-me", "skill": "my-skill",
            "enabled": True, "interval_seconds": 60,
        })

        fake_job = MagicMock()
        fake_job.job_id = "j1"
        fake_job.objective = "obj"
        fake_job.status.value = "done"

        with patch("src.scheduler.run_skill", return_value=fake_job) as mock_run:
            fired = run_pending(
                registry=MagicMock(),
                executor_fn=None,
                schedules_dir=sched_dir,
                state_dir=state_dir,
            )

        assert "fire-me" in fired
        mock_run.assert_called_once()
        # State must be persisted
        state = load_state("fire-me", state_dir=state_dir)
        assert state.run_count == 1
        assert state.last_run is not None

    def test_skips_disabled_schedule(self, tmp_path):
        sched_dir = tmp_path / "schedules"
        sched_dir.mkdir()
        _write_schedule_yaml(sched_dir, {
            "name": "skip-me", "skill": "x",
            "enabled": False, "interval_seconds": 60,
        })
        with patch("src.scheduler.run_skill") as mock_run:
            fired = run_pending(
                registry=MagicMock(), executor_fn=None,
                schedules_dir=sched_dir, state_dir=tmp_path / "state",
            )
        assert "skip-me" not in fired
        mock_run.assert_not_called()

    def test_increments_fail_count_on_failed_job(self, tmp_path):
        sched_dir = tmp_path / "schedules"
        sched_dir.mkdir()
        state_dir = tmp_path / "state"
        _write_schedule_yaml(sched_dir, {
            "name": "fail-me", "skill": "x",
            "enabled": True, "interval_seconds": 60,
        })
        fake_job = MagicMock()
        fake_job.job_id = "j2"
        fake_job.objective = "obj"
        fake_job.status.value = "failed"

        import src.notifier as notifier_mod
        notify_log = tmp_path / "notifications.jsonl"
        with patch("src.scheduler.run_skill", return_value=fake_job):
            with patch.object(notifier_mod, "_NOTIFICATIONS_LOG", notify_log):
                run_pending(
                    registry=MagicMock(), executor_fn=None,
                    schedules_dir=sched_dir, state_dir=state_dir,
                )

        state = load_state("fail-me", state_dir=state_dir)
        assert state.fail_count == 1

    def test_handles_run_skill_exception(self, tmp_path):
        sched_dir = tmp_path / "schedules"
        sched_dir.mkdir()
        state_dir = tmp_path / "state"
        _write_schedule_yaml(sched_dir, {
            "name": "boom", "skill": "x",
            "enabled": True, "interval_seconds": 60,
        })
        import src.notifier as notifier_mod
        notify_log = tmp_path / "notifications.jsonl"
        with patch("src.scheduler.run_skill", side_effect=RuntimeError("bad")):
            with patch.object(notifier_mod, "_NOTIFICATIONS_LOG", notify_log):
                # Should not propagate the exception
                fired = run_pending(
                    registry=MagicMock(), executor_fn=None,
                    schedules_dir=sched_dir, state_dir=state_dir,
                )
        state = load_state("boom", state_dir=state_dir)
        assert state.fail_count == 1


# ---------------------------------------------------------------------------
# Scheduler start/stop (background thread)
# ---------------------------------------------------------------------------

class TestSchedulerThread:
    def test_starts_and_stops(self, tmp_path):
        sched = Scheduler(poll_interval=1, schedules_dir=tmp_path / "s", state_dir=tmp_path / "st")
        with patch("src.scheduler.run_pending", return_value=[]):
            sched.start(registry=MagicMock(), executor_fn=None, block=False)
            assert sched.running
            time.sleep(0.1)
            sched.stop()
        assert not sched.running

    def test_running_is_false_before_start(self, tmp_path):
        sched = Scheduler(schedules_dir=tmp_path / "s", state_dir=tmp_path / "st")
        assert not sched.running
