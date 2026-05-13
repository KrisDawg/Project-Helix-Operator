"""Scheduler — cron-style recurring skill execution.

Phase 9 of 05-Execution-Roadmap.md.

Reads schedule definitions from ``configs/schedules/<name>.yaml`` and fires
``run_skill()`` when a schedule comes due.  Integrates with the notifier so
that job failures and missed windows raise alerts automatically.

Schedule YAML schema
--------------------
    name: daily-metrics-check
    skill: generate-report
    enabled: true

    # Choose ONE of:
    interval_seconds: 3600       # run every N seconds (e.g. 3600 = hourly)
    time_of_day: "09:00"         # run once per day at HH:MM UTC

    variables:                   # passed verbatim to run_skill()
      format: markdown
    description: "Optional human-readable description"

State persistence
-----------------
Each schedule's last-run timestamp and run/fail counters are written to
``logs/schedule_state/<name>.json`` so the daemon survives restarts without
re-firing schedules that already ran.

Usage (daemon)
--------------
    python -m src.scheduler start        # blocks; runs pending every 30 s
    python -m src.scheduler list         # print all schedules and next-run times
    python -m src.scheduler run-now <name>   # fire one schedule immediately
    python -m src.scheduler reset <name>     # clear saved state for a schedule

Programmatic
------------
    from src.scheduler import Scheduler
    from src.skills import SkillRegistry

    sched = Scheduler()
    sched.start(registry=SkillRegistry(), executor_fn=my_executor)
    # ... later ...
    sched.stop()
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import yaml  # type: ignore
from pydantic import BaseModel, Field
from src.skill_runner import run_skill  # module-level so tests can patch src.scheduler.run_skill

_SCHEDULES_DIR  = Path(os.getenv("HELIX_CONFIG_DIR", "configs")) / "schedules"
_STATE_DIR      = Path(os.getenv("HELIX_LOG_DIR", "logs")) / "schedule_state"
_POLL_INTERVAL  = int(os.getenv("HELIX_SCHEDULER_POLL", "30"))   # seconds between checks

# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

class ScheduleDefinition(BaseModel):
    """A single schedule entry loaded from YAML."""
    name: str
    skill: str
    enabled: bool = True
    interval_seconds: int | None = None   # run every N seconds
    time_of_day: str | None = None        # "HH:MM" UTC — run once per day
    variables: dict[str, Any] = Field(default_factory=dict)
    description: str = ""

    def model_post_init(self, __context: Any) -> None:
        if self.interval_seconds is None and self.time_of_day is None:
            raise ValueError(
                f"Schedule '{self.name}' must specify either "
                "interval_seconds or time_of_day."
            )
        if self.interval_seconds is not None and self.time_of_day is not None:
            raise ValueError(
                f"Schedule '{self.name}' may not specify both "
                "interval_seconds and time_of_day."
            )
        if self.time_of_day is not None:
            # Validate HH:MM format
            try:
                _parse_hhmm(self.time_of_day)
            except ValueError as exc:
                raise ValueError(
                    f"Schedule '{self.name}' has invalid time_of_day: {exc}"
                ) from exc


class ScheduleState(BaseModel):
    """Mutable runtime state for one schedule, persisted across restarts."""
    name: str
    last_run: datetime | None = None
    next_run: datetime | None = None
    run_count: int = 0
    fail_count: int = 0


# ---------------------------------------------------------------------------
# Schedule directory helpers
# ---------------------------------------------------------------------------

def load_schedules(schedules_dir: Path | None = None) -> list[ScheduleDefinition]:
    """Load all enabled schedule YAML files from *schedules_dir*."""
    root = schedules_dir or _SCHEDULES_DIR
    if not root.exists():
        return []
    results: list[ScheduleDefinition] = []
    for path in sorted(root.glob("*.yaml")):
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                continue
            defn = ScheduleDefinition.model_validate(raw)
            results.append(defn)
        except Exception as exc:
            print(f"[scheduler] Warning: could not load {path.name}: {exc}")
    return results


# ---------------------------------------------------------------------------
# State persistence
# ---------------------------------------------------------------------------

def _state_path(name: str, state_dir: Path | None = None) -> Path:
    return (state_dir or _STATE_DIR) / f"{name}.json"


def load_state(name: str, state_dir: Path | None = None) -> ScheduleState:
    path = _state_path(name, state_dir)
    if path.exists():
        try:
            return ScheduleState.model_validate_json(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return ScheduleState(name=name)


def save_state(state: ScheduleState, state_dir: Path | None = None) -> None:
    (state_dir or _STATE_DIR).mkdir(parents=True, exist_ok=True)
    _state_path(state.name, state_dir).write_text(
        state.model_dump_json(indent=2), encoding="utf-8"
    )


def reset_state(name: str, state_dir: Path | None = None) -> None:
    """Delete persisted state for *name* (next run will be computed fresh)."""
    path = _state_path(name, state_dir)
    if path.exists():
        path.unlink()


# ---------------------------------------------------------------------------
# Scheduling logic
# ---------------------------------------------------------------------------

def _parse_hhmm(value: str) -> tuple[int, int]:
    parts = value.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"Expected HH:MM, got '{value}'")
    hh, mm = int(parts[0]), int(parts[1])
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError(f"Time out of range: {value}")
    return hh, mm


def compute_next_run(
    defn: ScheduleDefinition,
    after: datetime | None = None,
) -> datetime:
    """Return the next UTC datetime when *defn* should run.

    If *after* is None, uses the current UTC time.
    """
    now = after or datetime.now(timezone.utc)

    if defn.interval_seconds is not None:
        return now + timedelta(seconds=defn.interval_seconds)

    # time_of_day: next occurrence of HH:MM UTC after *now*
    hh, mm = _parse_hhmm(defn.time_of_day)  # type: ignore[arg-type]
    candidate = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if candidate <= now:
        candidate += timedelta(days=1)
    return candidate


def is_due(defn: ScheduleDefinition, state: ScheduleState) -> bool:
    """Return True if *defn* should run right now."""
    if not defn.enabled:
        return False
    now = datetime.now(timezone.utc)

    if state.next_run is None:
        # Never run before — compute initial next_run from *last_run* or now
        if state.last_run is not None:
            state.next_run = compute_next_run(defn, after=state.last_run)
        else:
            # First time: treat as immediately due only for interval schedules.
            # time_of_day schedules wait for their configured time.
            if defn.interval_seconds is not None:
                return True
            state.next_run = compute_next_run(defn, after=now - timedelta(seconds=1))

    return now >= state.next_run


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------

def run_pending(
    registry: Any,
    executor_fn: Callable | None = None,
    schedules_dir: Path | None = None,
    state_dir: Path | None = None,
) -> list[str]:
    """Check all schedules and fire any that are due.

    Returns a list of schedule names that were fired this cycle.
    """
    from src.notifier import job_failed_event, notify  # lazy import

    fired: list[str] = []
    for defn in load_schedules(schedules_dir):
        if not defn.enabled:
            continue
        state = load_state(defn.name, state_dir)
        if not is_due(defn, state):
            save_state(state, state_dir)  # persist any next_run we just computed
            continue

        fired.append(defn.name)
        now = datetime.now(timezone.utc)
        print(f"[scheduler] Firing schedule '{defn.name}' (skill: {defn.skill})")

        try:
            job = run_skill(
                skill_name=defn.skill,
                variables=defn.variables,
                executor_fn=executor_fn,
                registry=registry,
            )
            state.run_count += 1
            if job.status.value in ("failed",):
                state.fail_count += 1
                notify(job_failed_event(
                    job_id=job.job_id,
                    objective=job.objective,
                    detail=f"Scheduled skill '{defn.skill}' failed (schedule: {defn.name})",
                ))
        except Exception as exc:  # noqa: BLE001
            state.fail_count += 1
            print(f"[scheduler] Error running '{defn.name}': {exc}")
            from src.notifier import NotificationEvent, EventType
            notify(NotificationEvent(
                event_type=EventType.JOB_FAILED,
                severity="high",
                title=f"Scheduled skill '{defn.name}' raised an exception",
                detail=str(exc),
            ))

        state.last_run = now
        state.next_run = compute_next_run(defn, after=now)
        save_state(state, state_dir)

    return fired


# ---------------------------------------------------------------------------
# Daemon Scheduler class
# ---------------------------------------------------------------------------

class Scheduler:
    """Background thread that polls *run_pending()* every *poll_interval* seconds.

    Usage::

        sched = Scheduler()
        sched.start(registry=SkillRegistry(), executor_fn=my_executor)
        # ...
        sched.stop()
    """

    def __init__(
        self,
        poll_interval: int = _POLL_INTERVAL,
        schedules_dir: Path | None = None,
        state_dir: Path | None = None,
    ) -> None:
        self.poll_interval = poll_interval
        self.schedules_dir = schedules_dir
        self.state_dir = state_dir
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(
        self,
        registry: Any,
        executor_fn: Callable | None = None,
        block: bool = True,
    ) -> None:
        """Start the scheduler loop.

        If *block* is True (default for CLI), runs in the calling thread.
        If *block* is False, spins up a background daemon thread.
        """
        self._stop_event.clear()

        def _loop() -> None:
            print(f"[scheduler] Started (poll interval: {self.poll_interval}s)")
            while not self._stop_event.is_set():
                try:
                    fired = run_pending(
                        registry=registry,
                        executor_fn=executor_fn,
                        schedules_dir=self.schedules_dir,
                        state_dir=self.state_dir,
                    )
                    if fired:
                        print(f"[scheduler] Fired: {', '.join(fired)}")
                except Exception as exc:  # noqa: BLE001
                    print(f"[scheduler] Loop error: {exc}")
                self._stop_event.wait(self.poll_interval)
            print("[scheduler] Stopped.")

        if block:
            _loop()
        else:
            self._thread = threading.Thread(target=_loop, daemon=True, name="helix-scheduler")
            self._thread.start()

    def stop(self) -> None:
        """Signal the scheduler to stop after the current poll completes."""
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=self.poll_interval + 5)


# ---------------------------------------------------------------------------
# CLI helpers
# ---------------------------------------------------------------------------

def _cmd_list(schedules_dir: Path | None = None, state_dir: Path | None = None) -> None:
    schedules = load_schedules(schedules_dir)
    if not schedules:
        print("No schedules found in", schedules_dir or _SCHEDULES_DIR)
        return
    now = datetime.now(timezone.utc)
    print(f"\n{'Name':<30} {'Skill':<25} {'Enabled':<8} {'Next run (UTC)'}")
    print("-" * 85)
    for defn in schedules:
        state = load_state(defn.name, state_dir)
        if state.next_run is None and defn.enabled:
            # compute so it shows something useful
            if defn.interval_seconds is not None:
                next_str = "now (first run)"
            else:
                nr = compute_next_run(defn, after=now)
                next_str = nr.strftime("%Y-%m-%d %H:%M")
        elif state.next_run:
            next_str = state.next_run.strftime("%Y-%m-%d %H:%M")
        else:
            next_str = "—"
        enabled_str = "yes" if defn.enabled else "no"
        print(f"{defn.name:<30} {defn.skill:<25} {enabled_str:<8} {next_str}")
    print()


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import argparse

    from src.skills import SkillRegistry

    parser = argparse.ArgumentParser(description="Helix Scheduler")
    sub = parser.add_subparsers(dest="cmd")

    sub.add_parser("list", help="List all schedules and their next-run times")

    start_p = sub.add_parser("start", help="Start the scheduler daemon (blocking)")
    start_p.add_argument(
        "--poll", type=int, default=_POLL_INTERVAL,
        help=f"Seconds between schedule checks (default: {_POLL_INTERVAL})"
    )

    run_p = sub.add_parser("run-now", help="Fire one schedule immediately")
    run_p.add_argument("name", help="Schedule name")

    reset_p = sub.add_parser("reset", help="Clear persisted state for a schedule")
    reset_p.add_argument("name", help="Schedule name")

    args = parser.parse_args()

    if args.cmd == "list":
        _cmd_list()

    elif args.cmd == "start":
        registry = SkillRegistry()
        sched = Scheduler(poll_interval=args.poll)
        try:
            sched.start(registry=registry, executor_fn=None, block=True)
        except KeyboardInterrupt:
            sched.stop()

    elif args.cmd == "run-now":
        registry = SkillRegistry()
        defn_list = [d for d in load_schedules() if d.name == args.name]
        if not defn_list:
            print(f"Schedule '{args.name}' not found.")
            sys.exit(1)
        defn = defn_list[0]
        state = ScheduleState(name=defn.name)  # fresh state forces immediate run
        from src.skill_runner import run_skill
        job = run_skill(
            skill_name=defn.skill,
            variables=defn.variables,
            executor_fn=None,
            registry=registry,
        )
        # Persist updated state
        state.last_run = datetime.now(timezone.utc)
        state.next_run = compute_next_run(defn)
        state.run_count = 1
        save_state(state)
        print(f"Schedule '{args.name}' fired. Job: {job.job_id} | Status: {job.status.value}")

    elif args.cmd == "reset":
        reset_state(args.name)
        print(f"State for schedule '{args.name}' cleared.")

    else:
        parser.print_help()
        sys.exit(1)
