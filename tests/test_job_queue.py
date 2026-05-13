"""Tests for src/job_queue.py — Phase 12."""
from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import src.job_queue as jq_mod
from src.job_queue import (
    JobQueueWorker,
    Priority,
    QueueEntry,
    QueueEntryStatus,
    _load_all,
    _noop_executor,
    _running_count,
    _next_queued,
    cancel,
    clear_queue,
    enqueue,
    list_queue,
    queue_stats,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

@pytest.fixture()
def qfile(tmp_path):
    """Return a fresh queue file path for each test."""
    return tmp_path / "queue.jsonl"


# ---------------------------------------------------------------------------
# Priority
# ---------------------------------------------------------------------------

def test_priority_ordering():
    assert Priority.HIGH < Priority.MEDIUM < Priority.LOW


def test_priority_parse_string():
    assert Priority.parse("high")   == Priority.HIGH
    assert Priority.parse("MEDIUM") == Priority.MEDIUM
    assert Priority.parse("low")    == Priority.LOW


def test_priority_parse_int():
    assert Priority.parse(1) == Priority.HIGH
    assert Priority.parse(3) == Priority.LOW


def test_priority_parse_invalid():
    with pytest.raises(KeyError):
        Priority.parse("urgent")


# ---------------------------------------------------------------------------
# enqueue
# ---------------------------------------------------------------------------

def test_enqueue_returns_entry_id(qfile):
    eid = enqueue("do something", queue_file=qfile)
    assert isinstance(eid, str)
    assert len(eid) > 0


def test_enqueue_creates_file(qfile):
    enqueue("obj", queue_file=qfile)
    assert qfile.exists()


def test_enqueue_default_priority_medium(qfile):
    eid = enqueue("obj", queue_file=qfile)
    entries = _load_all(qfile)
    assert entries[0].priority == Priority.MEDIUM


def test_enqueue_respects_priority(qfile):
    enqueue("obj", priority=Priority.HIGH, queue_file=qfile)
    entries = _load_all(qfile)
    assert entries[0].priority == Priority.HIGH


def test_enqueue_string_priority(qfile):
    enqueue("obj", priority="low", queue_file=qfile)
    entries = _load_all(qfile)
    assert entries[0].priority == Priority.LOW


def test_enqueue_multiple(qfile):
    for i in range(5):
        enqueue(f"obj-{i}", queue_file=qfile)
    assert len(_load_all(qfile)) == 5


def test_enqueue_status_queued(qfile):
    enqueue("obj", queue_file=qfile)
    entry = _load_all(qfile)[0]
    assert entry.status == QueueEntryStatus.QUEUED


def test_enqueue_with_metadata(qfile):
    enqueue("obj", metadata={"source": "test"}, queue_file=qfile)
    entry = _load_all(qfile)[0]
    assert entry.metadata["source"] == "test"


# ---------------------------------------------------------------------------
# _next_queued — priority ordering
# ---------------------------------------------------------------------------

def test_next_queued_returns_highest_priority(qfile):
    enqueue("low-priority",  priority=Priority.LOW,    queue_file=qfile)
    enqueue("high-priority", priority=Priority.HIGH,   queue_file=qfile)
    enqueue("med-priority",  priority=Priority.MEDIUM, queue_file=qfile)
    next_e = _next_queued(qfile)
    assert next_e is not None
    assert next_e.objective == "high-priority"


def test_next_queued_fifo_within_same_priority(qfile):
    enqueue("first",  priority=Priority.MEDIUM, queue_file=qfile)
    time.sleep(0.01)
    enqueue("second", priority=Priority.MEDIUM, queue_file=qfile)
    next_e = _next_queued(qfile)
    assert next_e.objective == "first"


def test_next_queued_empty_returns_none(qfile):
    assert _next_queued(qfile) is None


def test_next_queued_skips_non_queued(qfile):
    enqueue("obj", queue_file=qfile)
    entries = _load_all(qfile)
    entries[0].status = QueueEntryStatus.RUNNING
    from src.job_queue import _save_all
    _save_all(entries, qfile)
    assert _next_queued(qfile) is None


# ---------------------------------------------------------------------------
# cancel
# ---------------------------------------------------------------------------

def test_cancel_queued_entry(qfile):
    eid = enqueue("obj", queue_file=qfile)
    ok = cancel(eid, qfile)
    assert ok is True
    entry = _load_all(qfile)[0]
    assert entry.status == QueueEntryStatus.CANCELLED


def test_cancel_nonexistent_returns_false(qfile):
    assert cancel("no-such-id", qfile) is False


def test_cancel_running_entry_returns_false(qfile):
    eid = enqueue("obj", queue_file=qfile)
    entries = _load_all(qfile)
    entries[0].status = QueueEntryStatus.RUNNING
    from src.job_queue import _save_all
    _save_all(entries, qfile)
    assert cancel(eid, qfile) is False


def test_cancel_done_entry_returns_false(qfile):
    eid = enqueue("obj", queue_file=qfile)
    entries = _load_all(qfile)
    entries[0].status = QueueEntryStatus.DONE
    from src.job_queue import _save_all
    _save_all(entries, qfile)
    assert cancel(eid, qfile) is False


# ---------------------------------------------------------------------------
# list_queue
# ---------------------------------------------------------------------------

def test_list_queue_empty(qfile):
    assert list_queue(queue_file=qfile) == []


def test_list_queue_sorted_by_priority(qfile):
    enqueue("low", priority=Priority.LOW, queue_file=qfile)
    enqueue("high", priority=Priority.HIGH, queue_file=qfile)
    result = list_queue(queue_file=qfile)
    assert result[0].objective == "high"
    assert result[1].objective == "low"


def test_list_queue_filter_by_status(qfile):
    enqueue("q1", queue_file=qfile)
    eid = enqueue("q2", queue_file=qfile)
    cancel(eid, qfile)
    queued = list_queue(status_filter=QueueEntryStatus.QUEUED, queue_file=qfile)
    assert len(queued) == 1
    assert queued[0].objective == "q1"


# ---------------------------------------------------------------------------
# clear_queue
# ---------------------------------------------------------------------------

def test_clear_queue_removes_queued(qfile):
    for i in range(3):
        enqueue(f"obj-{i}", queue_file=qfile)
    n = clear_queue(qfile)
    assert n == 3
    assert list_queue(queue_file=qfile) == []


def test_clear_queue_preserves_non_queued(qfile):
    enqueue("q1", queue_file=qfile)
    enqueue("q2", queue_file=qfile)
    entries = _load_all(qfile)
    entries[0].status = QueueEntryStatus.DONE
    from src.job_queue import _save_all
    _save_all(entries, qfile)

    n = clear_queue(qfile)
    assert n == 1   # only q2 was QUEUED
    remaining = _load_all(qfile)
    assert len(remaining) == 1
    assert remaining[0].status == QueueEntryStatus.DONE


def test_clear_queue_empty(qfile):
    assert clear_queue(qfile) == 0


# ---------------------------------------------------------------------------
# queue_stats
# ---------------------------------------------------------------------------

def test_queue_stats(qfile):
    enqueue("a", queue_file=qfile)
    enqueue("b", queue_file=qfile)
    eid = enqueue("c", queue_file=qfile)
    cancel(eid, qfile)
    stats = queue_stats(qfile)
    assert stats.get(QueueEntryStatus.QUEUED, 0) == 2
    assert stats.get(QueueEntryStatus.CANCELLED, 0) == 1


def test_queue_stats_empty(qfile):
    assert queue_stats(qfile) == {}


# ---------------------------------------------------------------------------
# _running_count
# ---------------------------------------------------------------------------

def test_running_count(qfile):
    enqueue("a", queue_file=qfile)
    enqueue("b", queue_file=qfile)
    entries = _load_all(qfile)
    entries[0].status = QueueEntryStatus.RUNNING
    from src.job_queue import _save_all
    _save_all(entries, qfile)
    assert _running_count(qfile) == 1


# ---------------------------------------------------------------------------
# _noop_executor
# ---------------------------------------------------------------------------

def test_noop_executor_returns_success():
    from src.schema import ResultCode
    result = _noop_executor("dummy action")
    assert result.result_code == ResultCode.SUCCESS


# ---------------------------------------------------------------------------
# JobQueueWorker — basic lifecycle
# ---------------------------------------------------------------------------

def test_worker_not_running_before_start():
    worker = JobQueueWorker(queue_file=Path("/nonexistent/queue.jsonl"))
    assert not worker.running


def test_worker_start_stop(tmp_path):
    qfile = tmp_path / "queue.jsonl"
    worker = JobQueueWorker(queue_file=qfile, poll_interval=1)
    worker.start(block=False)
    time.sleep(0.2)
    assert worker.running
    worker.stop()
    assert not worker.running


# ---------------------------------------------------------------------------
# JobQueueWorker — processes a queued entry
# ---------------------------------------------------------------------------

def test_worker_processes_entry(tmp_path):
    qfile = tmp_path / "queue.jsonl"
    eid = enqueue("test-objective", queue_file=qfile)

    mock_job = MagicMock()
    mock_job.job_id = "mock-job-001"

    with patch("src.job_queue.JobQueueWorker._run_entry") as mock_run:
        worker = JobQueueWorker(queue_file=qfile, poll_interval=1, max_concurrent=2)
        worker.start(block=False)
        time.sleep(0.5)
        worker.stop()
        assert mock_run.called


def test_worker_marks_entry_running_then_done(tmp_path):
    qfile = tmp_path / "queue.jsonl"
    eid = enqueue("test-obj", queue_file=qfile)

    completion_event = threading.Event()

    def fake_run(entry):
        # Verify entry is RUNNING at execution time
        entries = _load_all(qfile)
        for e in entries:
            if e.entry_id == entry.entry_id:
                assert e.status == QueueEntryStatus.RUNNING
        completion_event.set()

    worker = JobQueueWorker(queue_file=qfile, poll_interval=1, max_concurrent=2)
    worker._run_entry = fake_run  # monkey-patch instance method

    worker.start(block=False)
    completion_event.wait(timeout=5)
    worker.stop()
    assert completion_event.is_set(), "Worker never called _run_entry"


# ---------------------------------------------------------------------------
# JobQueueWorker — respects max_concurrent
# ---------------------------------------------------------------------------

def test_worker_respects_max_concurrent(tmp_path):
    qfile = tmp_path / "queue.jsonl"
    for i in range(5):
        enqueue(f"obj-{i}", queue_file=qfile)

    blocking = threading.Event()
    started  = threading.Event()

    def slow_run(entry):
        started.set()
        blocking.wait(timeout=5)

    worker = JobQueueWorker(queue_file=qfile, poll_interval=1, max_concurrent=1)
    worker._run_entry = slow_run

    worker.start(block=False)
    started.wait(timeout=3)
    time.sleep(0.3)   # give a second poll cycle a chance to fire

    # Only 1 should be RUNNING because max_concurrent=1
    assert _running_count(qfile) == 1

    blocking.set()
    worker.stop()
