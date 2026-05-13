"""Job Queue — priority-ordered, persisted submission queue for Helix jobs.

Phase 12 of 05-Execution-Roadmap.md.

Decouples job *submission* from *execution*.  Operators and scheduled tasks
enqueue objectives; a ``JobQueueWorker`` background thread pulls entries in
priority order and calls ``runner.run()`` with a concurrency cap.

Queue state is persisted to ``logs/queue.jsonl`` (one JSON record per line)
so entries survive process restarts.  The worker scans for QUEUED entries on
startup, so unprocessed work is never silently lost.

Priority
--------
Three levels — lower integer = runs first:

    Priority.HIGH   = 1
    Priority.MEDIUM = 2   (default)
    Priority.LOW    = 3

Within the same priority, entries are processed in FIFO (submission) order.

Concurrency
-----------
``JobQueueWorker`` enforces a maximum number of concurrently running jobs
controlled by ``HELIX_QUEUE_MAX_CONCURRENT`` (default: 2).  If the cap is
reached the worker sleeps and retries.

Usage
-----
    python -m src.job_queue list            # show queued / running entries
    python -m src.job_queue enqueue "obj"   # submit a new job (medium priority)
    python -m src.job_queue enqueue "obj" --priority high
    python -m src.job_queue cancel <entry_id>
    python -m src.job_queue clear           # remove all QUEUED entries

Programmatic
------------
    from src.job_queue import enqueue, JobQueueWorker, Priority

    entry_id = enqueue("Research competitor pricing", priority=Priority.HIGH)

    worker = JobQueueWorker(executor_fn=my_executor)
    worker.start(block=False)
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from enum import IntEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

_LOG_DIR   = Path(os.getenv("HELIX_LOG_DIR", "logs"))
_QUEUE_FILE = _LOG_DIR / "queue.jsonl"
_MAX_CONCURRENT = int(os.getenv("HELIX_QUEUE_MAX_CONCURRENT", "2"))
_POLL_INTERVAL  = int(os.getenv("HELIX_QUEUE_POLL", "5"))
_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# Priority
# ---------------------------------------------------------------------------

class Priority(IntEnum):
    HIGH   = 1
    MEDIUM = 2
    LOW    = 3

    @classmethod
    def parse(cls, value: str | int) -> "Priority":
        if isinstance(value, int):
            return cls(value)
        return cls[value.upper()]


# ---------------------------------------------------------------------------
# Queue entry schema
# ---------------------------------------------------------------------------

class QueueEntryStatus(str):
    QUEUED    = "queued"
    RUNNING   = "running"
    DONE      = "done"
    FAILED    = "failed"
    CANCELLED = "cancelled"


class QueueEntry(BaseModel):
    entry_id:    str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    objective:   str
    priority:    int = Priority.MEDIUM          # stored as int for sorting
    status:      str = QueueEntryStatus.QUEUED
    job_id:      str | None = None             # set when runner.run() starts
    submitted_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    started_at:   datetime | None = None
    finished_at:  datetime | None = None
    error:        str | None = None
    metadata:     dict[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# Persistence helpers
# ---------------------------------------------------------------------------

def _load_all(queue_file: Path = _QUEUE_FILE) -> list[QueueEntry]:
    """Load all entries from the JSONL queue file."""
    if not queue_file.exists():
        return []
    entries: list[QueueEntry] = []
    for line in queue_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                entries.append(QueueEntry.model_validate_json(line))
            except Exception:
                pass  # skip corrupt lines
    return entries


def _save_all(entries: list[QueueEntry], queue_file: Path = _QUEUE_FILE) -> None:
    """Rewrite the entire JSONL queue file (called under lock)."""
    queue_file.parent.mkdir(parents=True, exist_ok=True)
    lines = [e.model_dump_json() for e in entries]
    queue_file.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def _update_entry(
    entry_id: str,
    queue_file: Path = _QUEUE_FILE,
    **kwargs: Any,
) -> QueueEntry | None:
    """Atomically update a single entry's fields; return updated entry or None."""
    with _LOCK:
        entries = _load_all(queue_file)
        for e in entries:
            if e.entry_id == entry_id:
                for k, v in kwargs.items():
                    setattr(e, k, v)
                _save_all(entries, queue_file)
                return e
        return None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def enqueue(
    objective: str,
    priority: Priority | int | str = Priority.MEDIUM,
    metadata: dict[str, Any] | None = None,
    queue_file: Path = _QUEUE_FILE,
) -> str:
    """Add a job objective to the queue.  Returns the ``entry_id``."""
    if isinstance(priority, str):
        priority = Priority.parse(priority)
    entry = QueueEntry(
        objective=objective,
        priority=int(priority),
        metadata=metadata or {},
    )
    with _LOCK:
        _QUEUE_FILE.parent.mkdir(parents=True, exist_ok=True)
        with queue_file.open("a", encoding="utf-8") as fh:
            fh.write(entry.model_dump_json() + "\n")
    return entry.entry_id


def cancel(entry_id: str, queue_file: Path = _QUEUE_FILE) -> bool:
    """Cancel a QUEUED entry.  Returns True if cancelled, False if not found/not queued."""
    with _LOCK:
        entries = _load_all(queue_file)
        for e in entries:
            if e.entry_id == entry_id:
                if e.status != QueueEntryStatus.QUEUED:
                    return False
                e.status = QueueEntryStatus.CANCELLED
                _save_all(entries, queue_file)
                return True
    return False


def list_queue(
    status_filter: str | None = None,
    queue_file: Path = _QUEUE_FILE,
) -> list[QueueEntry]:
    """Return entries, optionally filtered by status, sorted by priority then submission time."""
    entries = _load_all(queue_file)
    if status_filter:
        entries = [e for e in entries if e.status == status_filter]
    return sorted(entries, key=lambda e: (e.priority, e.submitted_at))


def clear_queue(queue_file: Path = _QUEUE_FILE) -> int:
    """Remove all QUEUED (not yet started) entries.  Returns count removed."""
    with _LOCK:
        entries = _load_all(queue_file)
        before = len(entries)
        entries = [e for e in entries if e.status != QueueEntryStatus.QUEUED]
        _save_all(entries, queue_file)
        return before - len(entries)


def queue_stats(queue_file: Path = _QUEUE_FILE) -> dict[str, int]:
    """Return a count dict keyed by status."""
    counts: dict[str, int] = {}
    for e in _load_all(queue_file):
        counts[e.status] = counts.get(e.status, 0) + 1
    return counts


def _next_queued(queue_file: Path = _QUEUE_FILE) -> QueueEntry | None:
    """Return the highest-priority QUEUED entry without modifying the queue."""
    queued = [e for e in _load_all(queue_file) if e.status == QueueEntryStatus.QUEUED]
    if not queued:
        return None
    return sorted(queued, key=lambda e: (e.priority, e.submitted_at))[0]


def _running_count(queue_file: Path = _QUEUE_FILE) -> int:
    return sum(1 for e in _load_all(queue_file) if e.status == QueueEntryStatus.RUNNING)


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------

class JobQueueWorker:
    """Background thread that drains the queue up to *max_concurrent* jobs.

    Parameters
    ----------
    executor_fn:
        Passed directly to ``runner.run(objective, executor_fn)``.
        May be ``None`` — in that case the worker uses a no-op stub so the
        queue mechanics can be tested without a real browser/desktop driver.
    max_concurrent:
        Maximum number of simultaneously RUNNING queue entries.
    poll_interval:
        Seconds to sleep between queue polls when the queue is empty or at
        the concurrency cap.
    queue_file:
        Path to the JSONL queue file (defaults to ``logs/queue.jsonl``).
    """

    def __init__(
        self,
        executor_fn=None,
        max_concurrent: int = _MAX_CONCURRENT,
        poll_interval: int = _POLL_INTERVAL,
        queue_file: Path = _QUEUE_FILE,
    ) -> None:
        self.executor_fn    = executor_fn
        self.max_concurrent = max_concurrent
        self.poll_interval  = poll_interval
        self.queue_file     = queue_file
        self._stop_event    = threading.Event()
        self._thread: threading.Thread | None = None
        self._active: dict[str, threading.Thread] = {}   # entry_id → thread

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, block: bool = True) -> None:
        """Start the worker.  If *block* is False, runs in a background thread."""
        self._stop_event.clear()

        def _run() -> None:
            while not self._stop_event.is_set():
                self._tick()
                self._stop_event.wait(self.poll_interval)

        if block:
            _run()
        else:
            self._thread = threading.Thread(target=_run, daemon=True, name="helix-queue-worker")
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=15)

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _tick(self) -> None:
        """Single poll cycle: launch a new job if under the concurrency cap."""
        # Reap finished threads
        done = [eid for eid, t in self._active.items() if not t.is_alive()]
        for eid in done:
            del self._active[eid]

        current = _running_count(self.queue_file)
        if current >= self.max_concurrent:
            return

        entry = _next_queued(self.queue_file)
        if entry is None:
            return

        # Mark as RUNNING atomically before spawning the thread
        with _LOCK:
            entries = _load_all(self.queue_file)
            for e in entries:
                if e.entry_id == entry.entry_id and e.status == QueueEntryStatus.QUEUED:
                    e.status     = QueueEntryStatus.RUNNING
                    e.started_at = datetime.now(timezone.utc)
                    _save_all(entries, self.queue_file)
                    break
            else:
                # Race condition — another worker grabbed it
                return

        job_thread = threading.Thread(
            target=self._run_entry,
            args=(entry,),
            daemon=True,
            name=f"helix-job-{entry.entry_id}",
        )
        self._active[entry.entry_id] = job_thread
        job_thread.start()

    def _run_entry(self, entry: QueueEntry) -> None:
        """Execute one queue entry in its own thread."""
        from src.runner import run as runner_run  # lazy import avoids circular dep

        executor = self.executor_fn or _noop_executor
        try:
            job = runner_run(entry.objective, executor)
            _update_entry(
                entry.entry_id,
                self.queue_file,
                status=QueueEntryStatus.DONE,
                job_id=job.job_id,
                finished_at=datetime.now(timezone.utc),
            )
        except Exception as exc:
            _update_entry(
                entry.entry_id,
                self.queue_file,
                status=QueueEntryStatus.FAILED,
                error=str(exc),
                finished_at=datetime.now(timezone.utc),
            )


# ---------------------------------------------------------------------------
# No-op executor stub (for testing / queue-mechanics verification)
# ---------------------------------------------------------------------------

def _noop_executor(action_request):
    """Stub executor that immediately returns success without side effects."""
    from src.schema import ActionResult, ResultCode, RiskLevel
    return ActionResult(
        actor="noop-executor",
        action=str(action_request),
        tool="noop",
        risk_level=RiskLevel.LOW,
        result_code=ResultCode.SUCCESS,
        detail="noop",
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="Helix job queue manager")
    sub = parser.add_subparsers(dest="cmd")

    enq = sub.add_parser("enqueue", help="Add a job to the queue")
    enq.add_argument("objective", help="Job objective text")
    enq.add_argument(
        "--priority", default="medium",
        choices=["high", "medium", "low"],
        help="Scheduling priority (default: medium)",
    )

    cancel_p = sub.add_parser("cancel", help="Cancel a queued entry")
    cancel_p.add_argument("entry_id", help="Entry ID to cancel")

    sub.add_parser("list",  help="List all queue entries")
    sub.add_parser("clear", help="Remove all QUEUED entries")
    sub.add_parser("stats", help="Show queue statistics")

    start_p = sub.add_parser("start", help="Start the queue worker (blocking)")
    start_p.add_argument(
        "--concurrency", type=int, default=_MAX_CONCURRENT,
        help=f"Max concurrent jobs (default: {_MAX_CONCURRENT})",
    )

    args = parser.parse_args()

    if args.cmd == "enqueue":
        eid = enqueue(args.objective, priority=Priority.parse(args.priority))
        print(f"Enqueued: {eid}  (priority={args.priority})")

    elif args.cmd == "cancel":
        ok = cancel(args.entry_id)
        print("Cancelled." if ok else f"Entry '{args.entry_id}' not found or not queued.")

    elif args.cmd == "list":
        entries = list_queue()
        if not entries:
            print("Queue is empty.")
        else:
            hdr = f"{'ID':12}  {'PRI':3}  {'STATUS':10}  {'OBJECTIVE'}"
            print(hdr)
            print("-" * len(hdr))
            for e in entries:
                pri = {1: "HI", 2: "MED", 3: "LO"}.get(e.priority, str(e.priority))
                print(f"{e.entry_id:12}  {pri:3}  {e.status:10}  {e.objective[:60]}")

    elif args.cmd == "clear":
        n = clear_queue()
        print(f"Cleared {n} queued entry/entries.")

    elif args.cmd == "stats":
        stats = queue_stats()
        if not stats:
            print("No entries.")
        else:
            for status, count in sorted(stats.items()):
                print(f"  {status:12} {count}")

    elif args.cmd == "start":
        worker = JobQueueWorker(max_concurrent=args.concurrency)
        print(f"[queue-worker] Starting (max_concurrent={args.concurrency}). Ctrl-C to stop.")
        try:
            worker.start(block=True)
        except KeyboardInterrupt:
            worker.stop()

    else:
        parser.print_help()
        sys.exit(1)
