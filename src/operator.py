"""Operator — unified launcher for all Helix background services.

Phase 11 of 05-Execution-Roadmap.md.

``python -m src.operator start`` is the single production entry point that:

1. Validates all YAML configs (skills, experiments, schedules) via
   ``config_validator.assert_valid()``.  Aborts with a clear error report
   on any malformed file.
2. Checks for a stale PID lock file (``logs/operator.pid``) to prevent
   duplicate instances.
3. Starts the Scheduler daemon (background thread).
4. Starts the Watchdog daemon (background thread).
5. Optionally starts the FastAPI Dashboard via uvicorn (background thread)
   when ``HELIX_DASHBOARD_HOST`` is set and uvicorn is importable.
6. Blocks in the main thread, sleeping in a heartbeat loop.
7. On SIGINT / SIGTERM (or KeyboardInterrupt): stops all services gracefully,
   then removes the PID file.

PID lock
--------
Written to ``logs/operator.pid`` on start; deleted on clean shutdown.
If the file exists on startup and the PID is still alive, the operator
refuses to start.  If the PID is stale (process not found), the file is
removed automatically.

Usage
-----
    python -m src.operator start            # blocking; Ctrl-C to stop
    python -m src.operator start --no-dashboard
    python -m src.operator status           # show service state
    python -m src.operator validate         # validate configs only, no start
    python -m src.operator stop             # send SIGTERM to running instance

Programmatic
------------
    from src.operator import OperatorProcess

    op = OperatorProcess()
    op.start(block=False)   # background
    op.stop()
"""
from __future__ import annotations

import os
import signal
import sys
import threading
import time
from pathlib import Path


# ---------------------------------------------------------------------------
# Cross-platform process liveness check
# ---------------------------------------------------------------------------

def _is_process_alive(pid: int) -> bool:
    """Return True if *pid* refers to a running process.

    Uses ``OpenProcess`` on Windows to avoid sending CTRL_C_EVENT (signal 0),
    which would interrupt the current process.  Falls back to ``os.kill``
    signal 0 on POSIX.
    """
    if sys.platform == "win32":
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(  # type: ignore[attr-defined]
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid
        )
        if handle:
            ctypes.windll.kernel32.CloseHandle(handle)  # type: ignore[attr-defined]
            return True
        return False
    else:
        try:
            os.kill(pid, 0)
            return True
        except (ProcessLookupError, PermissionError):
            return False

_LOG_DIR  = Path(os.getenv("HELIX_LOG_DIR", "logs"))
_PID_FILE = _LOG_DIR / "operator.pid"

_HEARTBEAT_INTERVAL = 5  # seconds between heartbeat ticks

# Module-level imports so tests can patch src.operator.Scheduler / Watchdog / JobQueueWorker
from src.scheduler  import Scheduler       # noqa: E402
from src.watchdog   import Watchdog        # noqa: E402
from src.job_queue  import JobQueueWorker  # noqa: E402


# ---------------------------------------------------------------------------
# PID lock helpers
# ---------------------------------------------------------------------------

def _write_pid(pid_file: Path = _PID_FILE) -> None:
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    pid_file.write_text(str(os.getpid()), encoding="utf-8")


def _remove_pid(pid_file: Path = _PID_FILE) -> None:
    try:
        pid_file.unlink(missing_ok=True)
    except OSError:
        pass


def _check_pid_lock(pid_file: Path = _PID_FILE) -> None:
    """Raise ``SystemExit(1)`` if another instance is already running."""
    if not pid_file.exists():
        return
    try:
        existing_pid = int(pid_file.read_text(encoding="utf-8").strip())
    except (ValueError, OSError):
        # Unreadable — remove it
        _remove_pid(pid_file)
        return

    # Check if the process is still alive (Windows + Unix compatible)
    if _is_process_alive(existing_pid):
        print(
            f"[operator] Another instance is already running (PID {existing_pid}).\n"
            f"           PID file: {pid_file}\n"
            "           Use 'python -m src.operator stop' or delete the PID file manually."
        )
        raise SystemExit(1)
    else:
        # Stale PID file — process is gone
        print(f"[operator] Removing stale PID file (PID {existing_pid} not found).")
        _remove_pid(pid_file)


# ---------------------------------------------------------------------------
# Dashboard thread helper
# ---------------------------------------------------------------------------

def _start_dashboard_thread() -> threading.Thread | None:
    """Start the FastAPI dashboard in a daemon thread.  Returns None on failure."""
    host = os.getenv("HELIX_DASHBOARD_HOST", "127.0.0.1").strip()
    port = int(os.getenv("HELIX_DASHBOARD_PORT", "8765"))
    try:
        import uvicorn  # type: ignore
        from src.dashboard import app

        config = uvicorn.Config(app, host=host, port=port, log_level="warning")
        server = uvicorn.Server(config)

        def _run() -> None:
            server.run()

        thread = threading.Thread(target=_run, daemon=True, name="helix-dashboard")
        thread.start()
        print(f"[operator] Dashboard started on http://{host}:{port}")
        return thread
    except ImportError:
        print("[operator] uvicorn not available — dashboard will not start.")
        return None
    except Exception as exc:
        print(f"[operator] Dashboard failed to start: {exc}")
        return None


# ---------------------------------------------------------------------------
# OperatorProcess class
# ---------------------------------------------------------------------------

class OperatorProcess:
    """Coordinates all Helix background services in a single process.

    Usage::

        op = OperatorProcess()
        op.start(block=False)
        # ...
        op.stop()
    """

    def __init__(
        self,
        pid_file: Path | None = None,
        start_dashboard: bool = True,
        heartbeat_interval: int = _HEARTBEAT_INTERVAL,
    ) -> None:
        self.pid_file           = pid_file or _PID_FILE
        self.start_dashboard    = start_dashboard
        self.heartbeat_interval = heartbeat_interval
        self._stop_event        = threading.Event()
        self._thread: threading.Thread | None = None

        # Child service handles
        self._scheduler   = Scheduler()
        self._watchdog    = Watchdog()
        self._queue_worker = JobQueueWorker()
        self._dashboard_thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, block: bool = True) -> None:
        """Start all services.  If *block* is False, spins in a background thread."""
        from src.config_validator import assert_valid
        from src.skills import SkillRegistry

        # Validate configs before starting anything
        assert_valid()

        # PID lock
        _check_pid_lock(self.pid_file)
        _write_pid(self.pid_file)

        registry = SkillRegistry()
        self._stop_event.clear()

        def _run() -> None:
            print("[operator] Starting services…")

            # Start scheduler
            self._scheduler.start(registry=registry, executor_fn=None, block=False)
            print("[operator] Scheduler started.")

            # Start watchdog
            self._watchdog.start(block=False)
            print("[operator] Watchdog started.")

            # Start job queue worker
            self._queue_worker.start(block=False)
            print("[operator] Job queue worker started.")

            # Optionally start dashboard
            if self.start_dashboard:
                self._dashboard_thread = _start_dashboard_thread()

            print("[operator] All services running. Press Ctrl-C to stop.")

            # Heartbeat loop
            while not self._stop_event.is_set():
                self._stop_event.wait(self.heartbeat_interval)

            # Teardown
            print("[operator] Shutting down…")
            self._scheduler.stop()
            self._watchdog.stop()
            self._queue_worker.stop()
            _remove_pid(self.pid_file)
            print("[operator] Stopped.")

        if block:
            _run()
        else:
            self._thread = threading.Thread(target=_run, daemon=False, name="helix-operator")
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=30)


# ---------------------------------------------------------------------------
# Status helper
# ---------------------------------------------------------------------------

def _print_status(pid_file: Path = _PID_FILE) -> None:
    from src.watchdog import run_all_checks

    print("\nHelix Operator - Service Status")
    print("=" * 55)

    # PID / running state
    if pid_file.exists():
        try:
            pid = int(pid_file.read_text().strip())
            if _is_process_alive(pid):
                print(f"  Operator process : RUNNING (PID {pid})")
            else:
                print(f"  Operator process : STALE PID file (PID {pid} not found)")
        except ValueError:
            print("  Operator process : PID file unreadable")
    else:
        print("  Operator process : not running")

    # Scheduler schedules
    try:
        from src.scheduler import _SCHEDULES_DIR, _STATE_DIR, compute_next_run, load_schedules, load_state
        schedules = load_schedules(_SCHEDULES_DIR)
        enabled   = [s for s in schedules if s.enabled]
        print(f"  Schedules        : {len(enabled)} enabled / {len(schedules)} total")
    except Exception:
        print("  Schedules        : (unavailable)")

    # Job queue stats
    try:
        from src.job_queue import queue_stats
        stats = queue_stats()
        queued  = stats.get("queued", 0)
        running = stats.get("running", 0)
        print(f"  Job queue        : {queued} queued, {running} running")
    except Exception:
        print("  Job queue        : (unavailable)")

    # Watchdog health checks
    print("\n  Health checks:")
    try:
        checks = run_all_checks()
        for c in checks:
            icon = {"ok": "OK", "warning": "WARN", "critical": "FAIL"}.get(c.status, "UNK")
            print(f"    [{icon}] {c.name:<24} {c.status.upper()}")
    except Exception as exc:
        print(f"    (error running checks: {exc})")

    print()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Helix Operator launcher")
    sub = parser.add_subparsers(dest="cmd")

    start_p = sub.add_parser("start", help="Start all services (blocking)")
    start_p.add_argument(
        "--no-dashboard", dest="no_dashboard", action="store_true",
        help="Do not start the HTTP dashboard",
    )

    sub.add_parser("status",   help="Show service and health status")
    sub.add_parser("validate", help="Validate all configs and exit")

    stop_p = sub.add_parser("stop", help="Send SIGTERM to a running operator instance")

    args = parser.parse_args()

    if args.cmd == "validate":
        from src.config_validator import validate_all
        errors = validate_all()
        if not errors:
            print("[config_validator] All configs valid.")
            sys.exit(0)
        for e in errors:
            print(e)
        sys.exit(1)

    elif args.cmd == "status":
        _print_status()

    elif args.cmd == "stop":
        if not _PID_FILE.exists():
            print("[operator] No PID file found — operator may not be running.")
            sys.exit(1)
        try:
            pid = int(_PID_FILE.read_text().strip())
            os.kill(pid, signal.SIGTERM)
            print(f"[operator] SIGTERM sent to PID {pid}.")
        except (ValueError, OSError) as exc:
            print(f"[operator] Could not send signal: {exc}")
            sys.exit(1)

    elif args.cmd == "start":
        op = OperatorProcess(start_dashboard=not args.no_dashboard)
        try:
            op.start(block=True)
        except KeyboardInterrupt:
            op.stop()

    else:
        parser.print_help()
        sys.exit(1)
