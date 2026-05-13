"""Shared ActionResult schema — all tool adapters must return this."""
from __future__ import annotations

from enum import Enum
from typing import Any
from pydantic import BaseModel, Field
from datetime import datetime, timezone


class RiskLevel(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class ResultCode(str, Enum):
    SUCCESS = "success"
    FAILURE = "failure"
    BLOCKED = "blocked"                    # policy gate stopped execution
    PENDING_APPROVAL = "pending_approval"  # first human approval required
    PENDING_SECOND_APPROVAL = "pending_second_approval"  # second approval required (two-step)
    RETRYING = "retrying"


class ActionResult(BaseModel):
    """Normalized output for every tool adapter call."""

    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    actor: str                          # module/agent that performed the action
    action: str                         # human-readable description
    tool: str                           # adapter name, e.g. "browser-driver"
    risk_level: RiskLevel
    result_code: ResultCode
    detail: str = ""                    # success message or error text
    evidence_path: str | None = None    # screenshot, log file, or artifact path
    metadata: dict[str, Any] = Field(default_factory=dict)

    def succeeded(self) -> bool:
        return self.result_code == ResultCode.SUCCESS

    def failed(self) -> bool:
        return self.result_code == ResultCode.FAILURE
