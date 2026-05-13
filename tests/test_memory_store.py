"""Unit tests for src/memory_store.py."""
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.memory_store import (
    MemoryRecord,
    _keywords,
    _objective_hash,
    list_records,
    lookup,
    record_outcome,
    similar_objectives,
)
from src.state_store import Job, JobStatus, Step


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_job(tmp_path: Path, objective: str, status: JobStatus) -> Job:
    import os
    os.environ["HELIX_LOG_DIR"] = str(tmp_path)
    job = Job(
        job_id=str(uuid.uuid4()),
        objective=objective,
        status=status,
        steps=[
            Step(index=0, description="step one", status="done"),
            Step(index=1, description="step two", status="done" if status == JobStatus.COMPLETED else "failed"),
        ],
    )
    job.save()
    return job


# ---------------------------------------------------------------------------
# _keywords helper
# ---------------------------------------------------------------------------

class TestKeywords:
    def test_extracts_words_over_2_chars(self):
        kw = _keywords("open the browser and navigate")
        assert "open" in kw
        assert "the" in kw    # 3 chars — correctly included
        assert "an" not in kw  # 2 chars — correctly excluded

    def test_lowercases(self):
        kw = _keywords("Navigate Browser")
        assert "navigate" in kw
        assert "Navigate" not in kw

    def test_empty_string(self):
        assert _keywords("") == set()

    def test_numbers_excluded(self):
        kw = _keywords("12345 abc")
        assert "abc" in kw
        assert "12345" not in kw


# ---------------------------------------------------------------------------
# _objective_hash
# ---------------------------------------------------------------------------

class TestObjectiveHash:
    def test_same_input_same_hash(self):
        assert _objective_hash("open google") == _objective_hash("open google")

    def test_different_input_different_hash(self):
        assert _objective_hash("open google") != _objective_hash("close browser")

    def test_case_and_whitespace_normalised(self):
        assert _objective_hash("  Open Google  ") == _objective_hash("open google")

    def test_length_is_16(self):
        assert len(_objective_hash("anything")) == 16


# ---------------------------------------------------------------------------
# record_outcome
# ---------------------------------------------------------------------------

class TestRecordOutcome:
    def test_returns_memory_record(self, tmp_path):
        job = _make_job(tmp_path, "open example.com", JobStatus.COMPLETED)
        import src.memory_store as ms
        ms._MEMORY_DIR = tmp_path / "memory"
        ms._INDEX_FILE = ms._MEMORY_DIR / "index.jsonl"

        rec = record_outcome(job)
        assert isinstance(rec, MemoryRecord)
        assert rec.status == "completed"
        assert rec.job_id == job.job_id

    def test_writes_per_objective_file(self, tmp_path):
        job = _make_job(tmp_path, "write a file", JobStatus.COMPLETED)
        import src.memory_store as ms
        ms._MEMORY_DIR = tmp_path / "memory"
        ms._INDEX_FILE = ms._MEMORY_DIR / "index.jsonl"

        rec = record_outcome(job)
        obj_file = ms._MEMORY_DIR / f"{rec.objective_hash}.json"
        assert obj_file.exists()

    def test_appends_to_index(self, tmp_path):
        job = _make_job(tmp_path, "navigate site", JobStatus.FAILED)
        import src.memory_store as ms
        ms._MEMORY_DIR = tmp_path / "memory"
        ms._INDEX_FILE = ms._MEMORY_DIR / "index.jsonl"

        record_outcome(job)
        assert ms._INDEX_FILE.exists()
        lines = [l for l in ms._INDEX_FILE.read_text().splitlines() if l.strip()]
        assert len(lines) >= 1

    def test_failed_job_records_failed_status(self, tmp_path):
        job = _make_job(tmp_path, "submit payment form", JobStatus.FAILED)
        import src.memory_store as ms
        ms._MEMORY_DIR = tmp_path / "memory"
        ms._INDEX_FILE = ms._MEMORY_DIR / "index.jsonl"

        rec = record_outcome(job)
        assert rec.status == "failed"
        assert len(rec.failed_steps) >= 1


# ---------------------------------------------------------------------------
# lookup
# ---------------------------------------------------------------------------

class TestLookup:
    def test_returns_record_for_known_objective(self, tmp_path):
        job = _make_job(tmp_path, "search for cats", JobStatus.COMPLETED)
        import src.memory_store as ms
        ms._MEMORY_DIR = tmp_path / "memory"
        ms._INDEX_FILE = ms._MEMORY_DIR / "index.jsonl"
        record_outcome(job)

        result = lookup("search for cats")
        assert result is not None
        assert result.job_id == job.job_id

    def test_returns_none_for_unknown_objective(self, tmp_path):
        import src.memory_store as ms
        ms._MEMORY_DIR = tmp_path / "memory"
        ms._INDEX_FILE = ms._MEMORY_DIR / "index.jsonl"

        assert lookup("totally unknown objective xyz") is None


# ---------------------------------------------------------------------------
# similar_objectives
# ---------------------------------------------------------------------------

class TestSimilarObjectives:
    def test_returns_empty_when_no_index(self, tmp_path):
        import src.memory_store as ms
        ms._MEMORY_DIR = tmp_path / "memory"
        ms._INDEX_FILE = ms._MEMORY_DIR / "index.jsonl"

        result = similar_objectives("open browser")
        assert result == []

    def test_returns_ranked_results(self, tmp_path):
        import src.memory_store as ms
        ms._MEMORY_DIR = tmp_path / "memory"
        ms._INDEX_FILE = ms._MEMORY_DIR / "index.jsonl"

        for obj, st in [
            ("open the browser and navigate to site", JobStatus.COMPLETED),
            ("open a different browser window", JobStatus.COMPLETED),
            ("submit payment form", JobStatus.FAILED),
        ]:
            record_outcome(_make_job(tmp_path, obj, st))

        results = similar_objectives("open browser navigate")
        assert len(results) >= 1
        # Top result should be most keyword-overlapping
        assert "open" in results[0].objective.lower() or "browser" in results[0].objective.lower()

    def test_unrelated_query_returns_empty(self, tmp_path):
        import src.memory_store as ms
        ms._MEMORY_DIR = tmp_path / "memory"
        ms._INDEX_FILE = ms._MEMORY_DIR / "index.jsonl"

        record_outcome(_make_job(tmp_path, "navigate to google", JobStatus.COMPLETED))
        results = similar_objectives("zxqwerty completely unrelated")
        assert results == []


# ---------------------------------------------------------------------------
# list_records
# ---------------------------------------------------------------------------

class TestListRecords:
    def test_empty_when_no_memory_dir(self, tmp_path):
        import src.memory_store as ms
        ms._MEMORY_DIR = tmp_path / "nonexistent"
        ms._INDEX_FILE = ms._MEMORY_DIR / "index.jsonl"
        assert list_records() == []

    def test_returns_one_per_objective(self, tmp_path):
        import src.memory_store as ms
        ms._MEMORY_DIR = tmp_path / "memory"
        ms._INDEX_FILE = ms._MEMORY_DIR / "index.jsonl"

        record_outcome(_make_job(tmp_path, "objective alpha", JobStatus.COMPLETED))
        record_outcome(_make_job(tmp_path, "objective beta", JobStatus.FAILED))

        records = list_records()
        objectives = {r.objective for r in records}
        assert "objective alpha" in objectives
        assert "objective beta" in objectives
