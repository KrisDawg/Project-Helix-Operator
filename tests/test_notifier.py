"""Tests for src/notifier.py — Phase 8 notification & alert layer."""
from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import src.notifier as notifier
from src.notifier import (
    EventType,
    NotificationEvent,
    approval_granted_event,
    approval_required_event,
    configured_channels,
    incident_event,
    job_completed_event,
    job_failed_event,
    load_events,
    notify,
    quality_gate_event,
    _send_to_file,
    _send_webhook,
    _webhook_signature,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_event(**kwargs) -> NotificationEvent:
    defaults = dict(event_type=EventType.TEST_PING, severity="info", title="test event")
    defaults.update(kwargs)
    return NotificationEvent(**defaults)


# ---------------------------------------------------------------------------
# File sink
# ---------------------------------------------------------------------------

class TestFileSink:
    def test_writes_event_to_file(self, tmp_path, monkeypatch):
        log = tmp_path / "notifications.jsonl"
        monkeypatch.setattr(notifier, "_NOTIFICATIONS_LOG", log)
        event = _make_event(title="hello")
        _send_to_file(event)
        assert log.exists()
        lines = [l for l in log.read_text().splitlines() if l.strip()]
        assert len(lines) == 1
        data = json.loads(lines[0])
        assert data["title"] == "hello"

    def test_appends_multiple_events(self, tmp_path, monkeypatch):
        log = tmp_path / "notifications.jsonl"
        monkeypatch.setattr(notifier, "_NOTIFICATIONS_LOG", log)
        for i in range(3):
            _send_to_file(_make_event(title=f"event {i}"))
        lines = [l for l in log.read_text().splitlines() if l.strip()]
        assert len(lines) == 3

    def test_creates_parent_directory(self, tmp_path, monkeypatch):
        log = tmp_path / "nested" / "dir" / "notifications.jsonl"
        monkeypatch.setattr(notifier, "_NOTIFICATIONS_LOG", log)
        _send_to_file(_make_event())
        assert log.exists()


# ---------------------------------------------------------------------------
# load_events
# ---------------------------------------------------------------------------

class TestLoadEvents:
    def test_empty_list_when_no_file(self, tmp_path):
        events = load_events(tmp_path / "missing.jsonl")
        assert events == []

    def test_loads_written_events(self, tmp_path, monkeypatch):
        log = tmp_path / "notifications.jsonl"
        monkeypatch.setattr(notifier, "_NOTIFICATIONS_LOG", log)
        notify(_make_event(title="first"))
        notify(_make_event(title="second"))
        events = load_events(log)
        assert len(events) == 2
        assert events[0].title == "first"
        assert events[1].title == "second"

    def test_skips_malformed_lines(self, tmp_path):
        log = tmp_path / "notifications.jsonl"
        log.write_text('{"bad json\n{"event_type":"test_ping","severity":"info","title":"ok","fired_at":"2026-05-07T00:00:00+00:00"}\n')
        events = load_events(log)
        assert len(events) == 1
        assert events[0].title == "ok"


# ---------------------------------------------------------------------------
# configured_channels
# ---------------------------------------------------------------------------

class TestConfiguredChannels:
    def test_file_always_present(self, monkeypatch):
        monkeypatch.delenv("HELIX_WEBHOOK_URL", raising=False)
        monkeypatch.delenv("HELIX_SMTP_HOST", raising=False)
        monkeypatch.delenv("HELIX_SMTP_TO", raising=False)
        assert "file" in configured_channels()

    def test_webhook_when_url_set(self, monkeypatch):
        monkeypatch.setenv("HELIX_WEBHOOK_URL", "https://example.com/hook")
        monkeypatch.delenv("HELIX_SMTP_HOST", raising=False)
        assert "webhook" in configured_channels()

    def test_email_when_host_and_to_set(self, monkeypatch):
        monkeypatch.delenv("HELIX_WEBHOOK_URL", raising=False)
        monkeypatch.setenv("HELIX_SMTP_HOST", "smtp.example.com")
        monkeypatch.setenv("HELIX_SMTP_TO", "ops@example.com")
        assert "email" in configured_channels()

    def test_no_webhook_when_url_empty(self, monkeypatch):
        monkeypatch.setenv("HELIX_WEBHOOK_URL", "")
        assert "webhook" not in configured_channels()


# ---------------------------------------------------------------------------
# Webhook channel
# ---------------------------------------------------------------------------

class TestWebhookChannel:
    def test_not_sent_when_no_url(self, monkeypatch):
        monkeypatch.delenv("HELIX_WEBHOOK_URL", raising=False)
        with patch("urllib.request.urlopen") as mock_open:
            _send_webhook(_make_event())
            mock_open.assert_not_called()

    def test_sends_post_request(self, monkeypatch):
        monkeypatch.setenv("HELIX_WEBHOOK_URL", "https://hooks.example.com/helix")
        monkeypatch.delenv("HELIX_WEBHOOK_SECRET", raising=False)
        mock_response = MagicMock()
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_response.read.return_value = b""
        with patch("urllib.request.urlopen", return_value=mock_response) as mock_open:
            _send_webhook(_make_event(title="ping"))
            mock_open.assert_called_once()
            req = mock_open.call_args[0][0]
            assert req.get_method() == "POST"
            assert b"ping" in req.data

    def test_adds_signature_header_when_secret_set(self, monkeypatch):
        monkeypatch.setenv("HELIX_WEBHOOK_URL", "https://hooks.example.com/helix")
        monkeypatch.setenv("HELIX_WEBHOOK_SECRET", "my-secret")
        mock_response = MagicMock()
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_response.read.return_value = b""
        with patch("urllib.request.urlopen", return_value=mock_response) as mock_open:
            _send_webhook(_make_event())
            req = mock_open.call_args[0][0]
            assert req.get_header("X-helix-signature").startswith("sha256=")

    def test_network_error_is_non_fatal(self, monkeypatch):
        import urllib.error
        monkeypatch.setenv("HELIX_WEBHOOK_URL", "https://unreachable.example.com/hook")
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("timeout")):
            # Should not raise
            _send_webhook(_make_event())

    def test_webhook_signature_matches(self):
        sig = _webhook_signature(b"hello", "secret")
        assert sig.startswith("sha256=")
        # Deterministic
        assert sig == _webhook_signature(b"hello", "secret")
        assert sig != _webhook_signature(b"hello", "other-secret")


# ---------------------------------------------------------------------------
# Convenience constructors
# ---------------------------------------------------------------------------

class TestConvenienceConstructors:
    def test_quality_gate_event_type(self):
        e = quality_gate_event(["GATE FAIL: false negative"])
        assert e.event_type == EventType.QUALITY_GATE_VIOLATION
        assert e.severity == "critical"
        assert "false negative" in e.detail

    def test_incident_event_type(self):
        summary = {"stopped_count": 2, "reason": "manual", "stopped_jobs": ["j1", "j2"]}
        e = incident_event(summary)
        assert e.event_type == EventType.INCIDENT_DECLARED
        assert e.severity == "critical"
        assert e.metadata["stopped_count"] == 2

    def test_approval_required_event(self):
        e = approval_required_event("job-1", "do the thing", "click submit")
        assert e.event_type == EventType.APPROVAL_REQUIRED
        assert e.job_id == "job-1"
        assert "click submit" in e.detail

    def test_approval_granted_event(self):
        e = approval_granted_event("job-1", gate="second")
        assert e.event_type == EventType.APPROVAL_GRANTED
        assert "second" in e.title

    def test_job_failed_event(self):
        e = job_failed_event("job-1", "do something", "selector not found")
        assert e.event_type == EventType.JOB_FAILED
        assert e.severity == "high"
        assert e.job_id == "job-1"

    def test_job_completed_event(self):
        e = job_completed_event("job-1", "do something")
        assert e.event_type == EventType.JOB_COMPLETED
        assert e.severity == "info"
        assert e.job_id == "job-1"


# ---------------------------------------------------------------------------
# notify() integration — file sink always active
# ---------------------------------------------------------------------------

class TestNotify:
    def test_notify_writes_to_file(self, tmp_path, monkeypatch):
        log = tmp_path / "notifications.jsonl"
        monkeypatch.setattr(notifier, "_NOTIFICATIONS_LOG", log)
        monkeypatch.delenv("HELIX_WEBHOOK_URL", raising=False)
        monkeypatch.delenv("HELIX_SMTP_HOST", raising=False)
        notify(_make_event(title="integration check"))
        events = load_events(log)
        assert len(events) == 1
        assert events[0].title == "integration check"

    def test_notify_event_type_preserved(self, tmp_path, monkeypatch):
        log = tmp_path / "notifications.jsonl"
        monkeypatch.setattr(notifier, "_NOTIFICATIONS_LOG", log)
        monkeypatch.delenv("HELIX_WEBHOOK_URL", raising=False)
        notify(job_failed_event("j42", "my task"))
        events = load_events(log)
        assert events[0].event_type == EventType.JOB_FAILED


# ---------------------------------------------------------------------------
# metrics integration — notify_quality_gate_violations
# ---------------------------------------------------------------------------

class TestNotifyQualityGates:
    def test_fires_notification_on_violation(self, tmp_path, monkeypatch):
        from src.metrics import MetricSnapshot, notify_quality_gate_violations
        log = tmp_path / "notifications.jsonl"
        monkeypatch.setattr(notifier, "_NOTIFICATIONS_LOG", log)
        monkeypatch.delenv("HELIX_WEBHOOK_URL", raising=False)
        bad_snap = MetricSnapshot(10, 0.5, 0.5, 0, 1, 0.0, [])  # false negative present
        violations = notify_quality_gate_violations(bad_snap)
        assert len(violations) == 1
        events = load_events(log)
        assert len(events) == 1
        assert events[0].event_type == EventType.QUALITY_GATE_VIOLATION

    def test_no_notification_when_gates_pass(self, tmp_path, monkeypatch):
        from src.metrics import MetricSnapshot, notify_quality_gate_violations
        log = tmp_path / "notifications.jsonl"
        monkeypatch.setattr(notifier, "_NOTIFICATIONS_LOG", log)
        good_snap = MetricSnapshot(10, 0.95, 0.05, 0, 0, 0.8, [])
        violations = notify_quality_gate_violations(good_snap)
        assert violations == []
        assert not log.exists()
