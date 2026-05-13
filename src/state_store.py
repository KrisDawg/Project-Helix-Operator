"""State store — checkpointed job state with resume support.

Jobs are persisted as JSON files under logs/jobs/<job_id>.json so the
operator can inspect and resume interrupted runs without data loss.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

_JOBS_DIR = Path(os.getenv("HELIX_LOG_DIR", "logs")) / "jobs"


class JobStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    AWAITING_APPROVAL = "awaiting_approval"
    AWAITING_SECOND_APPROVAL = "awaiting_second_approval"  # Phase 4 two-step gate
    COMPLETED = "completed"
    FAILED = "failed"
    PAUSED = "paused"


class Step(BaseModel):
    index: int
    description: str
    risk_level: str = "low"
    status: str = "pending"        # pending | running | done | failed | skipped
    result_code: str | None = None
    detail: str = ""
    evidence_path: str | None = None


class Job(BaseModel):
    job_id: str
    objective: str
    status: JobStatus = JobStatus.PENDING
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    steps: list[Step] = Field(default_factory=list)
    current_step: int = 0
    metadata: dict[str, Any] = Field(default_factory=dict)

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def save(self) -> Path:
        _JOBS_DIR.mkdir(parents=True, exist_ok=True)
        path = _JOBS_DIR / f"{self.job_id}.json"
        self.updated_at = datetime.now(timezone.utc)
        path.write_text(self.model_dump_json(indent=2), encoding="utf-8")
        return path

    @classmethod
    def load(cls, job_id: str) -> "Job":
        path = _JOBS_DIR / f"{job_id}.json"
        if not path.exists():
            raise FileNotFoundError(f"No checkpoint found for job '{job_id}'")
        return cls.model_validate_json(path.read_text(encoding="utf-8"))

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def advance(self) -> None:
        """Mark current step done and move to next."""
        if self.current_step < len(self.steps):
            self.steps[self.current_step].status = "done"
        self.current_step += 1
        if self.current_step >= len(self.steps):
            self.status = JobStatus.COMPLETED

    def fail_current(self, detail: str) -> None:
        if self.current_step < len(self.steps):
            self.steps[self.current_step].status = "failed"
            self.steps[self.current_step].detail = detail
        self.status = JobStatus.FAILED

    def pending_second_approval(self) -> None:
        self.status = JobStatus.AWAITING_SECOND_APPROVAL

    def pending_approval(self) -> None:
        self.status = JobStatus.AWAITING_APPROVAL


def list_jobs() -> list[str]:
    """Return job IDs with saved checkpoints."""
    if not _JOBS_DIR.exists():
        return []
    return [p.stem for p in sorted(_JOBS_DIR.glob("*.json"))]
