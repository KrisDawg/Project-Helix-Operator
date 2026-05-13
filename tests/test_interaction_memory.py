"""Tests for automatic interaction memory extraction pipeline."""
from __future__ import annotations

from src.interaction_memory import build_interaction_memory, record_interaction


def test_build_interaction_memory_extracts_fields():
    record = build_interaction_memory(
        user_text="I need this agent to support powershell and remember my preferences.",
        assistant_text="The assistant supports safe powershell routing and includes memory extraction.",
        source="agentic",
    )

    assert record.source == "agentic"
    assert record.memory_cues
    assert record.facts
    assert "powershell" in " ".join(record.vocabulary)


def test_record_interaction_persists_jsonl(monkeypatch, tmp_path):
    monkeypatch.setenv("HELIX_LOG_DIR", str(tmp_path))

    record = record_interaction(
        user_text="remember this",
        assistant_text="stored memory",
        source="assistant-fallback",
    )

    assert record.source == "assistant-fallback"
    log_file = tmp_path / "memory" / "interactions.jsonl"
    assert log_file.exists()
    content = log_file.read_text(encoding="utf-8")
    assert "stored memory" in content
