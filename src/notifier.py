"""Notifier — structured event dispatch for Helix operator alerts.

Phase 8 of 05-Execution-Roadmap.md.

Fires alerts when quality gates trip, incidents are declared, or jobs reach
approval gates.  Channels are pluggable and configured via environment
variables so nothing sensitive is ever committed to source control.

Channels
--------
- **file**    Always active; appends JSON events to logs/notifications.jsonl.
              Used as the ground-truth sink in tests and the operator daily review.
- **webhook** Activated when HELIX_WEBHOOK_URL is set.
              HTTP POST with JSON body; supports optional HELIX_WEBHOOK_SECRET
              for HMAC-SHA256 signature in the X-Helix-Signature header.
- **email**   Activated when HELIX_SMTP_HOST + HELIX_SMTP_TO are set.
              Connects via SMTP (optionally TLS on port 587).

Event types (EventType enum)
-----------------------------
- QUALITY_GATE_VIOLATION  — success-rate drop or high-risk false negative
- INCIDENT_DECLARED       — incident protocol triggered
- APPROVAL_REQUIRED       — job is paused awaiting human approval
- APPROVAL_GRANTED        — first or second approval recorded
- JOB_FAILED              — job reached terminal FAILED state
- TEST_PING               — fired by ``python -m src.notifier test``

Usage (programmatic)
--------------------
    from src.notifier import notify, NotificationEvent, EventType

    notify(NotificationEvent(
        event_type=EventType.JOB_FAILED,
        severity="high",
        title="Job abc123 failed",
        detail="Selector not found on step 2",
        job_id="abc123",
    ))

CLI
---
    python -m src.notifier test          # send a TEST_PING to all channels
    python -m src.notifier status        # show configured channels
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import smtplib
import ssl
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from email.mime.text import MIMEText
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

_NOTIFICATIONS_LOG = Path(os.getenv("HELIX_LOG_DIR", "logs")) / "notifications.jsonl"


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

class EventType(str, Enum):
    QUALITY_GATE_VIOLATION = "quality_gate_violation"
    INCIDENT_DECLARED      = "incident_declared"
    APPROVAL_REQUIRED      = "approval_required"
    APPROVAL_GRANTED       = "approval_granted"
    JOB_FAILED             = "job_failed"
    JOB_COMPLETED          = "job_completed"
    TEST_PING              = "test_ping"


class NotificationEvent(BaseModel):
    event_type: EventType
    severity: str = "info"           # "info" | "warning" | "high" | "critical"
    title: str
    detail: str = ""
    job_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    fired_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


# ---------------------------------------------------------------------------
# Channel: file sink
# ---------------------------------------------------------------------------

def _send_to_file(event: NotificationEvent) -> None:
    _NOTIFICATIONS_LOG.parent.mkdir(parents=True, exist_ok=True)
    with _NOTIFICATIONS_LOG.open("a", encoding="utf-8") as fh:
        fh.write(event.model_dump_json() + "\n")


# ---------------------------------------------------------------------------
# Channel: webhook
# ---------------------------------------------------------------------------

def _webhook_signature(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _send_webhook(event: NotificationEvent) -> None:
    url = os.getenv("HELIX_WEBHOOK_URL", "").strip()
    if not url:
        return

    payload = event.model_dump_json().encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "User-Agent": "helix-operator/1.0",
        },
    )

    secret = os.getenv("HELIX_WEBHOOK_SECRET", "").strip()
    if secret:
        req.add_header("X-Helix-Signature", _webhook_signature(payload, secret))

    try:
        with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310
            _ = resp.read()
    except (urllib.error.URLError, OSError):
        # Non-fatal: log to file but do not crash the operator
        pass


# ---------------------------------------------------------------------------
# Channel: email (SMTP)
# ---------------------------------------------------------------------------

def _send_email(event: NotificationEvent) -> None:
    smtp_host = os.getenv("HELIX_SMTP_HOST", "").strip()
    smtp_to   = os.getenv("HELIX_SMTP_TO", "").strip()
    if not smtp_host or not smtp_to:
        return

    smtp_port     = int(os.getenv("HELIX_SMTP_PORT", "587"))
    smtp_user     = os.getenv("HELIX_SMTP_USER", "").strip()
    smtp_password = os.getenv("HELIX_SMTP_PASSWORD", "").strip()
    smtp_from     = os.getenv("HELIX_SMTP_FROM", smtp_user or "helix-operator@localhost")

    subject = f"[Helix] [{event.severity.upper()}] {event.title}"
    body = (
        f"Event type : {event.event_type.value}\n"
        f"Severity   : {event.severity}\n"
        f"Job ID     : {event.job_id or '—'}\n"
        f"Time (UTC) : {event.fired_at.isoformat()}\n\n"
        f"{event.detail}\n"
    )
    if event.metadata:
        body += f"\nMetadata:\n{json.dumps(event.metadata, indent=2)}\n"

    msg = MIMEText(body)
    msg["Subject"] = subject
    msg["From"]    = smtp_from
    msg["To"]      = smtp_to

    try:
        context = ssl.create_default_context()
        with smtplib.SMTP(smtp_host, smtp_port, timeout=10) as server:
            server.ehlo()
            if smtp_port == 587:
                server.starttls(context=context)
                server.ehlo()
            if smtp_user and smtp_password:
                server.login(smtp_user, smtp_password)
            server.sendmail(smtp_from, [smtp_to], msg.as_string())
    except (smtplib.SMTPException, OSError):
        # Non-fatal: email is best-effort
        pass


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def notify(event: NotificationEvent) -> None:
    """Dispatch *event* to all configured channels.

    Always writes to the file sink; conditionally sends via webhook and email
    based on environment variable configuration.
    """
    _send_to_file(event)
    _send_webhook(event)
    _send_email(event)


def load_events(log_file: Path | None = None) -> list[NotificationEvent]:
    """Load all notification events from the file sink."""
    path = log_file or _NOTIFICATIONS_LOG
    if not path.exists():
        return []
    events: list[NotificationEvent] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                events.append(NotificationEvent.model_validate_json(line))
            except Exception:
                pass
    return events


def configured_channels() -> list[str]:
    """Return the names of active notification channels."""
    channels = ["file"]
    if os.getenv("HELIX_WEBHOOK_URL", "").strip():
        channels.append("webhook")
    if os.getenv("HELIX_SMTP_HOST", "").strip() and os.getenv("HELIX_SMTP_TO", "").strip():
        channels.append("email")
    return channels


# ---------------------------------------------------------------------------
# Convenience constructors
# ---------------------------------------------------------------------------

def quality_gate_event(violations: list[str]) -> NotificationEvent:
    return NotificationEvent(
        event_type=EventType.QUALITY_GATE_VIOLATION,
        severity="critical",
        title=f"Quality gate violated ({len(violations)} issue(s))",
        detail="\n".join(violations),
    )


def incident_event(summary: dict[str, Any]) -> NotificationEvent:
    stopped = summary.get("stopped_count", 0)
    return NotificationEvent(
        event_type=EventType.INCIDENT_DECLARED,
        severity="critical",
        title=f"Incident declared — {stopped} job(s) stopped",
        detail=summary.get("reason", "manual"),
        metadata=summary,
    )


def approval_required_event(job_id: str, objective: str, step_description: str) -> NotificationEvent:
    return NotificationEvent(
        event_type=EventType.APPROVAL_REQUIRED,
        severity="warning",
        title=f"Job {job_id} awaiting approval",
        detail=f"Step: {step_description}\nObjective: {objective}",
        job_id=job_id,
    )


def approval_granted_event(job_id: str, gate: str = "first") -> NotificationEvent:
    return NotificationEvent(
        event_type=EventType.APPROVAL_GRANTED,
        severity="info",
        title=f"Job {job_id} — {gate} approval granted",
        job_id=job_id,
    )


def job_failed_event(job_id: str, objective: str, detail: str = "") -> NotificationEvent:
    return NotificationEvent(
        event_type=EventType.JOB_FAILED,
        severity="high",
        title=f"Job {job_id} failed",
        detail=detail or objective,
        job_id=job_id,
    )


def job_completed_event(job_id: str, objective: str, detail: str = "") -> NotificationEvent:
    return NotificationEvent(
        event_type=EventType.JOB_COMPLETED,
        severity="info",
        title=f"Job {job_id} completed",
        detail=detail or objective,
        job_id=job_id,
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"

    if cmd == "test":
        event = NotificationEvent(
            event_type=EventType.TEST_PING,
            severity="info",
            title="Helix Notifier — test ping",
            detail="This is a test notification from the Helix operator.",
        )
        notify(event)
        channels = configured_channels()
        print(f"Test ping sent to channels: {', '.join(channels)}")
        print(f"Event written to: {_NOTIFICATIONS_LOG}")

    elif cmd == "status":
        channels = configured_channels()
        print(f"Configured notification channels: {', '.join(channels)}")
        webhook = os.getenv("HELIX_WEBHOOK_URL", "(not set)")
        smtp    = os.getenv("HELIX_SMTP_HOST", "(not set)")
        print(f"  HELIX_WEBHOOK_URL : {webhook}")
        print(f"  HELIX_SMTP_HOST   : {smtp}")
        print(f"  HELIX_SMTP_TO     : {os.getenv('HELIX_SMTP_TO', '(not set)')}")

    else:
        print(f"Unknown command '{cmd}'. Use: test | status")
        sys.exit(1)
