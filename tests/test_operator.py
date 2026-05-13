"""Tests for src/operator.py — Phase 11."""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import src.operator as op_mod
from src.operator import (
    OperatorProcess,
    _check_pid_lock,
    _remove_pid,
    _write_pid,
)


# ---------------------------------------------------------------------------
# PID file helpers
# ---------------------------------------------------------------------------

def test_write_and_remove_pid(tmp_path):
    pid_file = tmp_path / "operator.pid"
    _write_pid(pid_file)
    assert pid_file.exists()
    assert int(pid_file.read_text()) == os.getpid()
    _remove_pid(pid_file)
    assert not pid_file.exists()


def test_remove_pid_tolerates_missing(tmp_path):
    _remove_pid(tmp_path / "nope.pid")   # should not raise


def test_check_pid_lock_no_file(tmp_path):
    # No file → no error
    _check_pid_lock(tmp_path / "no.pid")


def test_check_pid_lock_current_process_raises(tmp_path):
    """If the PID file contains the current process, refuse to start."""
    pid_file = tmp_path / "operator.pid"
    pid_file.write_text(str(os.getpid()))
    # Ensure _is_process_alive returns True so the check fires
    with patch("src.operator._is_process_alive", return_value=True):
        with pytest.raises(SystemExit) as exc_info:
            _check_pid_lock(pid_file)
    assert exc_info.value.code == 1


def test_check_pid_lock_stale_pid_is_cleaned(tmp_path):
    """A PID file pointing to a dead process is silently removed."""
    pid_file = tmp_path / "operator.pid"
    pid_file.write_text("9999999")
    with patch("src.operator._is_process_alive", return_value=False):
        _check_pid_lock(pid_file)
    assert not pid_file.exists()


def test_check_pid_lock_unreadable_removes_file(tmp_path):
    """An unreadable PID file (invalid content) is silently removed."""
    pid_file = tmp_path / "operator.pid"
    pid_file.write_text("not-a-pid")
    _check_pid_lock(pid_file)
    assert not pid_file.exists()


# ---------------------------------------------------------------------------
# OperatorProcess — start / stop lifecycle
# ---------------------------------------------------------------------------

@pytest.fixture()
def _mock_services(tmp_path, monkeypatch):
    """Patch scheduler, watchdog, config_validator so OperatorProcess is fast."""
    mock_scheduler = MagicMock()
    mock_watchdog  = MagicMock()

    monkeypatch.setattr(op_mod, "_PID_FILE", tmp_path / "operator.pid")

    with patch("src.operator.Scheduler", return_value=mock_scheduler), \
         patch("src.operator.Watchdog",  return_value=mock_watchdog), \
         patch("src.config_validator.validate_all", return_value=[]) as mock_validate, \
         patch("src.operator._start_dashboard_thread", return_value=None):
        yield mock_scheduler, mock_watchdog, mock_validate


def test_operator_starts_and_stops(_mock_services, tmp_path):
    mock_scheduler, mock_watchdog, _ = _mock_services

    op = OperatorProcess(
        pid_file=tmp_path / "operator.pid",
        heartbeat_interval=1,
        start_dashboard=False,
    )
    op.start(block=False)
    time.sleep(0.3)
    assert op.running

    op.stop()
    op._thread.join(timeout=5)
    assert not op.running

    mock_scheduler.start.assert_called_once()
    mock_watchdog.start.assert_called_once()
    mock_scheduler.stop.assert_called_once()
    mock_watchdog.stop.assert_called_once()


def test_operator_writes_pid_file(_mock_services, tmp_path):
    pid_file = tmp_path / "op.pid"
    op = OperatorProcess(
        pid_file=pid_file,
        heartbeat_interval=1,
        start_dashboard=False,
    )
    op.start(block=False)
    time.sleep(0.3)
    assert pid_file.exists()
    op.stop()
    op._thread.join(timeout=5)
    # PID file removed on clean shutdown
    assert not pid_file.exists()


def test_operator_removes_pid_on_stop(_mock_services, tmp_path):
    pid_file = tmp_path / "op2.pid"
    op = OperatorProcess(pid_file=pid_file, heartbeat_interval=1, start_dashboard=False)
    op.start(block=False)
    time.sleep(0.2)
    op.stop()
    op._thread.join(timeout=5)
    assert not pid_file.exists()


def test_operator_calls_assert_valid(_mock_services, tmp_path):
    _, _, mock_validate = _mock_services
    op = OperatorProcess(
        pid_file=tmp_path / "op3.pid",
        heartbeat_interval=1,
        start_dashboard=False,
    )
    op.start(block=False)
    time.sleep(0.3)
    op.stop()
    op._thread.join(timeout=5)
    mock_validate.assert_called()


# ---------------------------------------------------------------------------
# OperatorProcess — duplicate instance prevention
# ---------------------------------------------------------------------------

def test_operator_refuses_duplicate(tmp_path, monkeypatch):
    """If a PID file with the current PID exists, start() should raise SystemExit."""
    pid_file = tmp_path / "dup.pid"
    pid_file.write_text(str(os.getpid()))

    with patch("src.config_validator.validate_all", return_value=[]), \
         patch("src.operator.Scheduler"), \
         patch("src.operator.Watchdog"):

        op = OperatorProcess(pid_file=pid_file, heartbeat_interval=1, start_dashboard=False)
        with pytest.raises(SystemExit) as exc_info:
            op.start(block=True)
        assert exc_info.value.code == 1


# ---------------------------------------------------------------------------
# OperatorProcess — config validation failure aborts startup
# ---------------------------------------------------------------------------

def test_operator_aborts_on_invalid_config(tmp_path):
    from src.config_validator import ConfigError
    with patch("src.config_validator.validate_all", return_value=[
        ConfigError(Path("configs/skills/bad.yaml"), "broken"),
    ]):
        op = OperatorProcess(
            pid_file=tmp_path / "abort.pid",
            heartbeat_interval=1,
            start_dashboard=False,
        )
        with pytest.raises(SystemExit) as exc_info:
            op.start(block=True)
        assert exc_info.value.code == 1
        # PID file must NOT have been written
        assert not (tmp_path / "abort.pid").exists()


# ---------------------------------------------------------------------------
# Dashboard thread helper
# ---------------------------------------------------------------------------

def test_start_dashboard_thread_returns_none_without_uvicorn(monkeypatch):
    """When uvicorn is not importable, helper returns None without raising."""
    import builtins
    real_import = builtins.__import__

    def mock_import(name, *args, **kwargs):
        if name == "uvicorn":
            raise ImportError("no uvicorn")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", mock_import)
    result = op_mod._start_dashboard_thread()
    assert result is None


# ---------------------------------------------------------------------------
# running property
# ---------------------------------------------------------------------------

def test_running_false_before_start(tmp_path):
    with patch("src.operator.Scheduler"), patch("src.operator.Watchdog"):
        op = OperatorProcess(pid_file=tmp_path / "x.pid")
        assert not op.running


# ---------------------------------------------------------------------------
# _print_status — smoke test (doesn't raise)
# ---------------------------------------------------------------------------

def test_print_status_smoke(tmp_path, capsys):
    with patch("src.watchdog.run_all_checks", return_value=[]):
        op_mod._print_status(pid_file=tmp_path / "missing.pid")
    out = capsys.readouterr().out
    assert "Helix Operator" in out
