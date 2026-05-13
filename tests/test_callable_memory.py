"""Tests for callable memory primitives."""
from __future__ import annotations

from src.callable_memory import clear_all, forget, get, list_pinned, list_recent, list_tagged, pin, recall, remember, rename_tag, suggest_tags, tag, unpin, untag


def test_callable_memory_remember_and_list(monkeypatch, tmp_path):
    monkeypatch.setenv("HELIX_LOG_DIR", str(tmp_path))

    remember("I prefer concise summaries", source="user")
    remember("Use queue status first", source="agent")

    recent = list_recent(limit=5)
    assert len(recent) >= 2
    assert any("concise summaries" in item.text for item in recent)


def test_callable_memory_recall_by_keywords(monkeypatch, tmp_path):
    monkeypatch.setenv("HELIX_LOG_DIR", str(tmp_path))

    remember("Always check scheduler health before queue ops", source="user")
    remember("Use terminal command for queue status", source="user")

    hits = recall("queue status", top_n=3)
    assert hits
    assert any("queue" in item.text.lower() for item in hits)


def test_callable_memory_pin_forget_and_clear(monkeypatch, tmp_path):
    monkeypatch.setenv("HELIX_LOG_DIR", str(tmp_path))

    record = remember("Track this important memory", source="user")

    pinned = pin(record.memory_id)
    assert pinned is not None
    assert pinned.pinned is True

    recent = list_recent(limit=3)
    assert recent[0].memory_id == record.memory_id
    assert recent[0].pinned is True

    forgotten = forget(record.memory_id)
    assert forgotten is not None
    assert get(record.memory_id) is None
    assert recall("important memory", top_n=3) == []

    second = remember("Keep this memory for clear", source="user")
    assert get(second.memory_id) is not None

    removed = clear_all()
    assert removed == 1
    assert list_recent(limit=3) == []

    memory_file = tmp_path / "memory" / "callable_memory.jsonl"
    lines = [line for line in memory_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) >= 5


def test_callable_memory_unpin_and_list_pinned(monkeypatch, tmp_path):
    monkeypatch.setenv("HELIX_LOG_DIR", str(tmp_path))

    one = remember("Pinned memory one", source="user")
    two = remember("Pinned memory two", source="user")

    pin(one.memory_id)
    pin(two.memory_id)

    pinned = list_pinned(limit=10)
    pinned_ids = {item.memory_id for item in pinned}
    assert one.memory_id in pinned_ids
    assert two.memory_id in pinned_ids

    unpinned = unpin(one.memory_id)
    assert unpinned is not None
    assert unpinned.pinned is False

    after = list_pinned(limit=10)
    after_ids = {item.memory_id for item in after}
    assert one.memory_id not in after_ids
    assert two.memory_id in after_ids


def test_callable_memory_tag_and_query(monkeypatch, tmp_path):
    monkeypatch.setenv("HELIX_LOG_DIR", str(tmp_path))

    memory = remember("Improve reliability gate coverage", source="user")
    tagged = tag(memory.memory_id, ["Reliability", "QA", "reliability"])

    assert tagged is not None
    assert tagged.tags == ["qa", "reliability"]

    qa_hits = list_tagged("qa", limit=5)
    assert qa_hits
    assert qa_hits[0].memory_id == memory.memory_id

    none_hits = list_tagged("unknown-tag", limit=5)
    assert none_hits == []


def test_callable_memory_recall_prefers_tag_matches(monkeypatch, tmp_path):
    monkeypatch.setenv("HELIX_LOG_DIR", str(tmp_path))

    tagged = remember("Keep this note concise", source="user")
    tag(tagged.memory_id, ["reliability"])

    remember("Reliability is important for this workflow", source="user")

    hits = recall("reliability", top_n=2)
    assert len(hits) == 2
    assert hits[0].memory_id == tagged.memory_id


def test_callable_memory_untag_and_rename_tag(monkeypatch, tmp_path):
    monkeypatch.setenv("HELIX_LOG_DIR", str(tmp_path))

    one = remember("First memory", source="user")
    two = remember("Second memory", source="user")

    tag(one.memory_id, ["reliability", "workflow"])
    tag(two.memory_id, ["reliability"])

    updated = untag(one.memory_id, ["workflow"])
    assert updated is not None
    assert updated.tags == ["reliability"]

    workflow_hits = list_tagged("workflow", limit=5)
    assert workflow_hits == []

    changed = rename_tag("reliability", "stability")
    assert changed == 2

    stability_hits = list_tagged("stability", limit=5)
    stability_ids = {item.memory_id for item in stability_hits}
    assert one.memory_id in stability_ids
    assert two.memory_id in stability_ids

    reliability_hits = list_tagged("reliability", limit=5)
    assert reliability_hits == []


def test_callable_memory_tag_normalizes_sparse_inputs(monkeypatch, tmp_path):
    monkeypatch.setenv("HELIX_LOG_DIR", str(tmp_path))

    memory = remember("Normalization memory", source="user")
    tagged = tag(memory.memory_id, [" reliability ", "", "reliability", "planning", "   "])

    assert tagged is not None
    assert tagged.tags == ["planning", "reliability"]


def test_callable_memory_rename_tag_same_value_is_noop(monkeypatch, tmp_path):
    monkeypatch.setenv("HELIX_LOG_DIR", str(tmp_path))

    memory = remember("Rename no-op memory", source="user")
    tag(memory.memory_id, ["reliability"])

    changed = rename_tag("reliability", "reliability")
    assert changed == 0

    hits = list_tagged("reliability", limit=5)
    assert hits and hits[0].memory_id == memory.memory_id


def test_callable_memory_suggest_tags(monkeypatch, tmp_path):
    monkeypatch.setenv("HELIX_LOG_DIR", str(tmp_path))

    memory = remember("Investigate retry behavior for dashboard sync", source="user")
    tag(memory.memory_id, ["reliability", "dashboard"])

    suggestions = suggest_tags("stabilize dashboard retries", limit=5)
    assert suggestions
    assert "dashboard" in suggestions


def test_callable_memory_skips_corrupted_lines(monkeypatch, tmp_path):
    monkeypatch.setenv("HELIX_LOG_DIR", str(tmp_path))

    first = remember("First valid memory", source="user")
    memory_file = tmp_path / "memory" / "callable_memory.jsonl"

    with memory_file.open("a", encoding="utf-8") as fh:
        fh.write("{bad-json-line\n")

    second = remember("Second valid memory", source="user")

    recent = list_recent(limit=10)
    ids = {item.memory_id for item in recent}
    assert first.memory_id in ids
    assert second.memory_id in ids
