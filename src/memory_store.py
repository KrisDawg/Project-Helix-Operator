"""Memory store — persistent task memory for improving repeat performance.

Addresses Experiment 4 (memory usefulness) from 06-Experiment-Backlog.md.

Records the outcome of each completed or failed job and supports similarity
lookup so the planner and replanner can prime new jobs with previously
successful step paths.

Storage layout:
  logs/memory/<objective_hash>.json  — latest record per objective
  logs/memory/index.jsonl            — append-only lookup index

Lookup strategy: keyword-overlap Jaccard scoring (no ML dependency).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from src.state_store import Job, JobStatus

_MEMORY_DIR = Path(os.getenv("HELIX_LOG_DIR", "logs")) / "memory"
_INDEX_FILE = _MEMORY_DIR / "index.jsonl"


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

class MemoryRecord(BaseModel):
    objective: str
    objective_hash: str
    job_id: str
    status: str                          # "completed" | "failed"
    step_count: int
    successful_steps: list[str]
    failed_steps: list[str]
    total_duration_seconds: float
    recorded_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    metadata: dict[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _objective_hash(objective: str) -> str:
    return hashlib.sha256(objective.strip().lower().encode()).hexdigest()[:16]


def _keywords(text: str) -> set[str]:
    """Return set of words with ≥3 characters from the text."""
    return set(re.findall(r"[a-zA-Z]{3,}", text.lower()))


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def record_outcome(job: Job) -> MemoryRecord:
    """Persist a job's outcome to memory.

    Safe to call for any terminal job status. Overwrites the per-objective
    file with the latest run result and appends to the index.
    """
    _MEMORY_DIR.mkdir(parents=True, exist_ok=True)

    duration = max(
        0.0,
        (job.updated_at - job.created_at).total_seconds(),
    )

    successful = [s.description for s in job.steps if s.status == "done"]
    failed = [s.description for s in job.steps if s.status == "failed"]

    rec = MemoryRecord(
        objective=job.objective,
        objective_hash=_objective_hash(job.objective),
        job_id=job.job_id,
        status=job.status.value,
        step_count=len(job.steps),
        successful_steps=successful,
        failed_steps=failed,
        total_duration_seconds=duration,
    )

    # Latest-wins per-objective file
    obj_path = _MEMORY_DIR / f"{rec.objective_hash}.json"
    obj_path.write_text(rec.model_dump_json(indent=2), encoding="utf-8")

    # Append to index for similarity search
    with _INDEX_FILE.open("a", encoding="utf-8") as fh:
        fh.write(rec.model_dump_json() + "\n")

    return rec


def lookup(objective: str) -> MemoryRecord | None:
    """Return the most recent memory record for this exact objective, or None."""
    path = _MEMORY_DIR / f"{_objective_hash(objective)}.json"
    if not path.exists():
        return None
    try:
        return MemoryRecord.model_validate_json(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def similar_objectives(objective: str, top_n: int = 3) -> list[MemoryRecord]:
    """Return up to top_n past records with the highest keyword overlap.

    Uses Jaccard-style scoring: |query ∩ candidate| / |query|
    """
    if not _INDEX_FILE.exists():
        return []

    query_kw = _keywords(objective)
    if not query_kw:
        return []

    scored: list[tuple[float, MemoryRecord]] = []
    seen: set[str] = set()

    for line in _INDEX_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = MemoryRecord.model_validate_json(line)
        except Exception:
            continue
        # Keep only the latest entry per objective hash
        if rec.objective_hash in seen:
            continue
        seen.add(rec.objective_hash)

        overlap = len(query_kw & _keywords(rec.objective)) / len(query_kw)
        if overlap > 0:
            scored.append((overlap, rec))

    scored.sort(key=lambda t: t[0], reverse=True)
    return [rec for _, rec in scored[:top_n]]


def list_records() -> list[MemoryRecord]:
    """Return all stored memory records (one per unique objective)."""
    if not _MEMORY_DIR.exists():
        return []
    records = []
    for path in sorted(_MEMORY_DIR.glob("*.json")):
        try:
            records.append(
                MemoryRecord.model_validate_json(path.read_text(encoding="utf-8"))
            )
        except Exception:
            pass
    return records


# ---------------------------------------------------------------------------
# CLI — python -m src.memory_store
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import sys

    records = list_records()
    if not records:
        print("No memory records found.")
        sys.exit(0)

    print(f"{'Objective':<50}  {'Status':<10}  {'Steps':>5}  {'Duration':>10}")
    print("-" * 82)
    for r in sorted(records, key=lambda x: x.recorded_at, reverse=True):
        obj = r.objective[:48] + ".." if len(r.objective) > 50 else r.objective
        print(
            f"{obj:<50}  {r.status:<10}  {r.step_count:>5}  "
            f"{r.total_duration_seconds:>9.1f}s"
        )
