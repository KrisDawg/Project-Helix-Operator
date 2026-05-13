"""Watchdog — health monitor and self-healing daemon for the Helix operator.

Phase 10 of 05-Execution-Roadmap.md.

Runs a set of health checks on a configurable interval and fires notifier
alerts when something degrades.  Designed to run as a background thread
alongside the scheduler, or as a standalone process.

Health checks
-------------
- **stale_jobs**      Jobs stuck in PENDING/RUNNING/AWAITING_* longer than
                      ``HELIX_WATCHDOG_JOB_STALE_SECONDS`` (default 3600 s).
- **missed_schedules** Schedules overdue by more than
                       ``HELIX_WATCHDOG_SCHED_OVERDUE_SECONDS`` (default 1800 s).
- **log_disk_usage**  ``logs/`` directory exceeds
                      ``HELIX_WATCHDOG_LOG_MAX_MB`` megabytes (default 500 MB).
- **notification_sink`` Verifies the notifications log is writable by writing a
                       TEST_PING event and reading it back.

Alert deduplication
-------------------
The watchdog tracks the previous status of every named check in
``logs/watchdog_state.json``.  A notifier alert fires only when a check
transitions from OK → degraded (warning/critical) or recovers back to OK.
This prevents alert storms from repeated identical failures.

Usage (daemon)
--------------
    python -m src.watchdog start          # blocks; polls every 60 s
    python -m src.watchdog start --poll 10
    python -m src.watchdog status         # single-shot check, human-readable
    python -m src.watchdog reset          # clear persisted check states

Programmatic
------------
    from src.watchdog import Watchdog

    wd = Watchdog()
    wd.start(block=False)   # background thread
    # ...
    wd.stop()
"""
from __future__ import annotations

import os
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# Configuration (env-driven, all optional)
# ---------------------------------------------------------------------------

_LOG_DIR           = Path(os.getenv("HELIX_LOG_DIR", "logs"))
_JOBS_DIR          = _LOG_DIR / "jobs"
_SCHED_STATE_DIR   = _LOG_DIR / "schedule_state"
_WATCHDOG_STATE    = _LOG_DIR / "watchdog_state.json"

_JOB_STALE_SECS    = int(os.getenv("HELIX_WATCHDOG_JOB_STALE_SECONDS", "3600"))
_SCHED_OVERDUE_SECS= int(os.getenv("HELIX_WATCHDOG_SCHED_OVERDUE_SECONDS", "1800"))
_LOG_MAX_BYTES     = int(os.getenv("HELIX_WATCHDOG_LOG_MAX_MB", "500")) * 1024 * 1024
_POLL_INTERVAL     = int(os.getenv("HELIX_WATCHDOG_POLL", "60"))

# Job statuses that are "active" (should not stay active indefinitely)
_ACTIVE_STATUSES   = {"pending", "running", "awaiting_approval", "awaiting_second_approval"}


# ---------------------------------------------------------------------------
# Health check schema
# ---------------------------------------------------------------------------

class CheckStatus(str):
    OK       = "ok"
    WARNING  = "warning"
    CRITICAL = "critical"


@dataclass
class HealthCheck:
    name: str
    status: str          # "ok" | "warning" | "critical"
    message: str
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == CheckStatus.OK


# Persisted state: maps check_name → last known status
class WatchdogState(BaseModel):
    check_statuses: dict[str, str] = Field(default_factory=dict)
    last_run: datetime | None = None


def _load_state() -> WatchdogState:
    if _WATCHDOG_STATE.exists():
        try:
            return WatchdogState.model_validate_json(
                _WATCHDOG_STATE.read_text(encoding="utf-8")
            )
        except Exception:
            pass
    return WatchdogState()


def _save_state(state: WatchdogState) -> None:
    _LOG_DIR.mkdir(parents=True, exist_ok=True)
    _WATCHDOG_STATE.write_text(state.model_dump_json(indent=2), encoding="utf-8")


def _reset_state() -> None:
    if _WATCHDOG_STATE.exists():
        _WATCHDOG_STATE.unlink()


# ---------------------------------------------------------------------------
# Individual health checks
# ---------------------------------------------------------------------------

def check_stale_jobs(
    jobs_dir: Path | None = None,
    max_age_seconds: int = _JOB_STALE_SECS,
) -> HealthCheck:
    """Detect jobs stuck in an active status longer than *max_age_seconds*."""
    import json as _json

    root = jobs_dir or _JOBS_DIR
    if not root.exists():
        return HealthCheck("stale_jobs", CheckStatus.OK, "No jobs directory found.")

    stale: list[str] = []
    now = datetime.now(timezone.utc)
    cutoff = timedelta(seconds=max_age_seconds)

    for path in root.glob("*.json"):
        try:
            data = _json.loads(path.read_text(encoding="utf-8"))
            status = data.get("status", "")
            if status not in _ACTIVE_STATUSES:
                continue
            updated_raw = data.get("updated_at") or data.get("created_at")
            if updated_raw is None:
                continue
            updated = datetime.fromisoformat(updated_raw)
            if updated.tzinfo is None:
                updated = updated.replace(tzinfo=timezone.utc)
            if (now - updated) > cutoff:
                stale.append(data.get("job_id", path.stem))
        except Exception:
            pass

    if stale:
        return HealthCheck(
            "stale_jobs",
            CheckStatus.CRITICAL,
            f"{len(stale)} job(s) stuck in active status for >{max_age_seconds}s",
            {"stale_job_ids": stale},
        )
    return HealthCheck("stale_jobs", CheckStatus.OK, "No stale jobs detected.")


def check_missed_schedules(
    state_dir: Path | None = None,
    schedules_dir: Path | None = None,
    max_overdue_seconds: int = _SCHED_OVERDUE_SECS,
) -> HealthCheck:
    """Detect schedules whose next_run is overdue by more than *max_overdue_seconds*."""
    try:
        from src.scheduler import _SCHEDULES_DIR as _SCHED_DEFAULT
        from src.scheduler import _STATE_DIR as _STATE_DEFAULT
        from src.scheduler import load_schedules, load_state as load_sched_state
    except ImportError:
        return HealthCheck("missed_schedules", CheckStatus.OK, "Scheduler not available.")

    sched_root = schedules_dir or _SCHED_DEFAULT
    st_root    = state_dir or _STATE_DEFAULT
    schedules  = load_schedules(sched_root)
    if not schedules:
        return HealthCheck("missed_schedules", CheckStatus.OK, "No schedules configured.")

    now     = datetime.now(timezone.utc)
    overdue: list[str] = []

    for defn in schedules:
        if not defn.enabled:
            continue
        state = load_sched_state(defn.name, st_root)
        if state.next_run is None:
            continue
        overdue_by = (now - state.next_run).total_seconds()
        if overdue_by > max_overdue_seconds:
            overdue.append(f"{defn.name} ({overdue_by:.0f}s overdue)")

    if overdue:
        return HealthCheck(
            "missed_schedules",
            CheckStatus.WARNING,
            f"{len(overdue)} schedule(s) missed their window",
            {"overdue": overdue},
        )
    return HealthCheck("missed_schedules", CheckStatus.OK, "All schedules on track.")


def check_log_disk_usage(
    log_dir: Path | None = None,
    max_bytes: int = _LOG_MAX_BYTES,
) -> HealthCheck:
    """Check total size of the logs directory."""
    root = log_dir or _LOG_DIR
    if not root.exists():
        return HealthCheck("log_disk_usage", CheckStatus.OK, "Logs directory not yet created.")

    total = sum(f.stat().st_size for f in root.rglob("*") if f.is_file())
    max_mb = max_bytes / (1024 * 1024)
    used_mb = total / (1024 * 1024)

    if total > max_bytes:
        return HealthCheck(
            "log_disk_usage",
            CheckStatus.WARNING,
            f"Logs directory is {used_mb:.1f} MB (limit {max_mb:.0f} MB). Consider archiving.",
            {"used_bytes": total, "max_bytes": max_bytes},
        )
    return HealthCheck(
        "log_disk_usage",
        CheckStatus.OK,
        f"Logs directory is {used_mb:.1f} MB of {max_mb:.0f} MB limit.",
        {"used_bytes": total, "max_bytes": max_bytes},
    )


def check_notification_sink(log_dir: Path | None = None) -> HealthCheck:
    """Verify the notifications log is writable by writing and reading a test event."""
    import src.notifier as notifier_mod
    from src.notifier import EventType, NotificationEvent, load_events

    # Use a temp file under the log dir so we don't pollute the live notifications log
    root = log_dir or _LOG_DIR
    root.mkdir(parents=True, exist_ok=True)
    probe_path = root / "watchdog_probe.jsonl"

    try:
        event = NotificationEvent(
            event_type=EventType.TEST_PING,
            severity="info",
            title="watchdog probe",
            detail="health check",
        )
        # Write directly to probe file (not via notify() to avoid real webhook/email)
        probe_path.write_text(event.model_dump_json() + "\n", encoding="utf-8")
        events = load_events(probe_path)
        probe_path.unlink(missing_ok=True)
        if events and events[0].title == "watchdog probe":
            return HealthCheck(
                "notification_sink",
                CheckStatus.OK,
                "Notification file sink is writable and readable.",
            )
        return HealthCheck(
            "notification_sink",
            CheckStatus.CRITICAL,
            "Notification probe round-trip failed: event not read back correctly.",
        )
    except Exception as exc:
        probe_path.unlink(missing_ok=True)
        return HealthCheck(
            "notification_sink",
            CheckStatus.CRITICAL,
            f"Notification file sink error: {exc}",
        )


# ---------------------------------------------------------------------------
# Run all checks + alert on state transitions
# ---------------------------------------------------------------------------

def run_all_checks(
    jobs_dir: Path | None = None,
    schedules_dir: Path | None = None,
    sched_state_dir: Path | None = None,
    log_dir: Path | None = None,
) -> list[HealthCheck]:
    """Run every health check and return results."""
    return [
        check_stale_jobs(jobs_dir),
        check_missed_schedules(sched_state_dir, schedules_dir),
        check_log_disk_usage(log_dir),
        check_notification_sink(log_dir),
    ]


def evaluate_and_notify(
    checks: list[HealthCheck],
    previous_state: WatchdogState,
) -> WatchdogState:
    """Compare *checks* against *previous_state*; fire alerts only on transitions.

    Returns an updated ``WatchdogState`` — caller is responsible for persisting it.
    """
    from src.notifier import EventType, NotificationEvent, notify

    new_statuses: dict[str, str] = {}
    for check in checks:
        prev = previous_state.check_statuses.get(check.name, CheckStatus.OK)
        new_statuses[check.name] = check.status

        degraded   = prev == CheckStatus.OK and check.status != CheckStatus.OK
        recovered  = prev != CheckStatus.OK and check.status == CheckStatus.OK

        if degraded:
            severity = "critical" if check.status == CheckStatus.CRITICAL else "warning"
            notify(NotificationEvent(
                event_type=EventType.TEST_PING,   # re-used as a generic health event
                severity=severity,
                title=f"[Watchdog] {check.name} degraded — {check.status.upper()}",
                detail=check.message,
                metadata=check.detail,
            ))
        elif recovered:
            notify(NotificationEvent(
                event_type=EventType.TEST_PING,
                severity="info",
                title=f"[Watchdog] {check.name} recovered",
                detail=check.message,
            ))

    new_state = WatchdogState(
        check_statuses=new_statuses,
        last_run=datetime.now(timezone.utc),
    )
    return new_state


# ---------------------------------------------------------------------------
# Watchdog daemon
# ---------------------------------------------------------------------------

class Watchdog:
    """Background health monitor.

    Usage::

        wd = Watchdog()
        wd.start(block=False)
        # ...
        wd.stop()
    """

    def __init__(
        self,
        poll_interval: int = _POLL_INTERVAL,
        jobs_dir: Path | None = None,
        schedules_dir: Path | None = None,
        sched_state_dir: Path | None = None,
        log_dir: Path | None = None,
    ) -> None:
        self.poll_interval    = poll_interval
        self.jobs_dir         = jobs_dir
        self.schedules_dir    = schedules_dir
        self.sched_state_dir  = sched_state_dir
        self.log_dir          = log_dir
        self._stop_event      = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, block: bool = True) -> None:
        self._stop_event.clear()

        def _loop() -> None:
            print(f"[watchdog] Started (poll interval: {self.poll_interval}s)")
            state = _load_state()
            while not self._stop_event.is_set():
                try:
                    checks = run_all_checks(
                        jobs_dir=self.jobs_dir,
                        schedules_dir=self.schedules_dir,
                        sched_state_dir=self.sched_state_dir,
                        log_dir=self.log_dir,
                    )
                    state = evaluate_and_notify(checks, state)
                    _save_state(state)
                except Exception as exc:  # noqa: BLE001
                    print(f"[watchdog] Loop error: {exc}")
                self._stop_event.wait(self.poll_interval)
            print("[watchdog] Stopped.")

        if block:
            _loop()
        else:
            self._thread = threading.Thread(
                target=_loop, daemon=True, name="helix-watchdog"
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=self.poll_interval + 5)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _print_check(check: HealthCheck) -> None:
    icon = {"ok": "✓", "warning": "⚠", "critical": "✗"}.get(check.status, "?")
    print(f"  [{icon}] {check.name:<24} {check.status.upper():<10} {check.message}")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Helix Watchdog health monitor")
    sub = parser.add_subparsers(dest="cmd")

    start_p = sub.add_parser("start", help="Start watchdog daemon (blocking)")
    start_p.add_argument(
        "--poll", type=int, default=_POLL_INTERVAL,
        help=f"Seconds between health checks (default: {_POLL_INTERVAL})",
    )

    sub.add_parser("status", help="Run health checks once and print results")
    sub.add_parser("reset",  help="Clear persisted watchdog check state")

    args = parser.parse_args()

    if args.cmd == "status":
        checks = run_all_checks()
        print("\nHelix Watchdog — Health Status")
        print("=" * 60)
        for c in checks:
            _print_check(c)
        print()
        overall = CheckStatus.OK if all(c.ok for c in checks) else CheckStatus.CRITICAL
        print(f"  Overall: {overall.upper()}")
        print()
        sys.exit(0 if overall == CheckStatus.OK else 1)

    elif args.cmd == "reset":
        _reset_state()
        print("Watchdog state cleared.")

    elif args.cmd == "start":
        wd = Watchdog(poll_interval=args.poll)
        try:
            wd.start(block=True)
        except KeyboardInterrupt:
            wd.stop()

    else:
        parser.print_help()
        sys.exit(1)
