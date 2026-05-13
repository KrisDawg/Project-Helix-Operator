"""Callable memory — explicit remember/recall primitives.

This complements automatic interaction memory by providing user-invoked memory
operations similar to CLI copilots that support explicit memory calls.

Storage:
  logs/memory/callable_memory.jsonl
"""
from __future__ import annotations

import hashlib
import os
import re
import threading
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel, Field

_MEMORY_LOCK = threading.RLock()


def _memory_file() -> Path:
    memory_dir = Path(os.getenv("HELIX_LOG_DIR", "logs")) / "memory"
    memory_dir.mkdir(parents=True, exist_ok=True)
    return memory_dir / "callable_memory.jsonl"


def _keywords(text: str) -> set[str]:
    return set(re.findall(r"[a-zA-Z]{3,}", text.lower()))


def _normalize_tag(token: str) -> str:
    return re.sub(r"[^a-z0-9_-]+", "-", token.strip().lower()).strip("-")


class CallableMemoryRecord(BaseModel):
    memory_id: str
    text: str
    source: str = "user"
    tags: list[str] = Field(default_factory=list)
    pinned: bool = False
    deleted: bool = False
    action: str = "remember"
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


def _load_records() -> list[CallableMemoryRecord]:
    file_path = _memory_file()
    if not file_path.exists():
        return []

    records: list[CallableMemoryRecord] = []
    with _MEMORY_LOCK:
        for line in file_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                records.append(CallableMemoryRecord.model_validate_json(line))
            except Exception:
                # Corrupted or partial lines are skipped to keep reads resilient.
                continue
    return records


def _append_records(records: list[CallableMemoryRecord]) -> None:
    if not records:
        return

    payload = "".join(record.model_dump_json() + "\n" for record in records)
    with _MEMORY_LOCK:
        file_path = _memory_file()
        with file_path.open("a", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())


def _current_records() -> list[CallableMemoryRecord]:
    latest: OrderedDict[str, CallableMemoryRecord] = OrderedDict()
    for record in _load_records():
        latest[record.memory_id] = record
    return [record for record in latest.values() if not record.deleted]


def remember(text: str, source: str = "user") -> CallableMemoryRecord:
    payload = text.strip()
    digest = hashlib.sha256(f"{payload}|{datetime.now(timezone.utc).isoformat()}".encode()).hexdigest()[:12]
    record = CallableMemoryRecord(memory_id=digest, text=payload, source=source, action="remember")

    _append_records([record])
    return record


def get(memory_id: str) -> CallableMemoryRecord | None:
    for record in reversed(_load_records()):
        if record.memory_id == memory_id:
            return record if not record.deleted else None
    return None


def pin(memory_id: str) -> CallableMemoryRecord | None:
    current = get(memory_id)
    if current is None:
        return None

    record = CallableMemoryRecord(
        memory_id=current.memory_id,
        text=current.text,
        source=current.source,
        tags=current.tags,
        pinned=True,
        deleted=False,
        action="pin",
    )
    _append_records([record])
    return record


def unpin(memory_id: str) -> CallableMemoryRecord | None:
    current = get(memory_id)
    if current is None:
        return None

    record = CallableMemoryRecord(
        memory_id=current.memory_id,
        text=current.text,
        source=current.source,
        tags=current.tags,
        pinned=False,
        deleted=False,
        action="unpin",
    )
    _append_records([record])
    return record


def forget(memory_id: str) -> CallableMemoryRecord | None:
    current = get(memory_id)
    if current is None:
        return None

    record = CallableMemoryRecord(
        memory_id=current.memory_id,
        text=current.text,
        source=current.source,
        tags=current.tags,
        pinned=False,
        deleted=True,
        action="forget",
    )
    _append_records([record])
    return record


def clear_all() -> int:
    current = _current_records()
    if not current:
        return 0

    tombstones: list[CallableMemoryRecord] = []
    for item in current:
        tombstones.append(
            CallableMemoryRecord(
                memory_id=item.memory_id,
                text=item.text,
                source=item.source,
                tags=item.tags,
                pinned=False,
                deleted=True,
                action="clear",
            )
        )
    _append_records(tombstones)
    return len(current)


def tag(memory_id: str, tags: list[str]) -> CallableMemoryRecord | None:
    current = get(memory_id)
    if current is None:
        return None

    clean_tags = sorted({item.strip().lower() for item in tags if item and item.strip()})
    merged_tags = sorted(set(current.tags) | set(clean_tags))

    record = CallableMemoryRecord(
        memory_id=current.memory_id,
        text=current.text,
        source=current.source,
        tags=merged_tags,
        pinned=current.pinned,
        deleted=False,
        action="tag",
    )
    _append_records([record])
    return record


def untag(memory_id: str, tags: list[str]) -> CallableMemoryRecord | None:
    current = get(memory_id)
    if current is None:
        return None

    to_remove = {item.strip().lower() for item in tags if item and item.strip()}
    remaining = sorted(item for item in current.tags if item not in to_remove)

    record = CallableMemoryRecord(
        memory_id=current.memory_id,
        text=current.text,
        source=current.source,
        tags=remaining,
        pinned=current.pinned,
        deleted=False,
        action="untag",
    )
    _append_records([record])
    return record


def rename_tag(old_tag: str, new_tag: str) -> int:
    old_clean = old_tag.strip().lower()
    new_clean = new_tag.strip().lower()
    if not old_clean or not new_clean or old_clean == new_clean:
        return 0

    changed = 0
    current_records = _current_records()
    updates: list[CallableMemoryRecord] = []
    for item in current_records:
        if old_clean not in item.tags:
            continue

        updated_tags = sorted({new_clean if tag_item == old_clean else tag_item for tag_item in item.tags})
        updates.append(
            CallableMemoryRecord(
                memory_id=item.memory_id,
                text=item.text,
                source=item.source,
                tags=updated_tags,
                pinned=item.pinned,
                deleted=False,
                action="rename_tag",
            )
        )
        changed += 1

    _append_records(updates)
    return changed


def list_recent(limit: int = 8) -> list[CallableMemoryRecord]:
    records = _current_records()
    records.sort(key=lambda item: (item.pinned, item.created_at), reverse=True)
    return records[:limit]


def list_pinned(limit: int = 8) -> list[CallableMemoryRecord]:
    records = [item for item in _current_records() if item.pinned]
    records.sort(key=lambda item: item.created_at, reverse=True)
    return records[:limit]


def list_tagged(tag: str, limit: int = 8) -> list[CallableMemoryRecord]:
    query = tag.strip().lower()
    if not query:
        return []
    records = [item for item in _current_records() if query in item.tags]
    records.sort(key=lambda item: item.created_at, reverse=True)
    return records[:limit]


def suggest_tags(query: str, limit: int = 5) -> list[str]:
    tokens = [_normalize_tag(item) for item in _keywords(query)]
    query_tags = [item for item in tokens if item]

    current = _current_records()
    tag_counts: dict[str, int] = {}
    for record in current:
        for tag_item in record.tags:
            tag_counts[tag_item] = tag_counts.get(tag_item, 0) + 1

    matched_existing = [
        tag_item
        for tag_item in sorted(tag_counts, key=lambda k: (-tag_counts[k], k))
        if any(tag_item in q or q in tag_item for q in query_tags)
    ]

    combined: list[str] = []
    for candidate in [*matched_existing, *query_tags]:
        if candidate and candidate not in combined:
            combined.append(candidate)
        if len(combined) >= limit:
            break

    return combined[:limit]


def recall(query: str, top_n: int = 5) -> list[CallableMemoryRecord]:
    q = query.strip()
    if not q:
        return []

    query_kw = _keywords(q)
    if not query_kw:
        return []

    scored: list[tuple[float, CallableMemoryRecord]] = []
    for record in _current_records():
        record_kw = _keywords(record.text)
        record_tags = {item.strip().lower() for item in record.tags if item and item.strip()}
        if not record_kw and not record_tags:
            continue
        text_overlap = len(query_kw & record_kw) / max(1, len(query_kw)) if record_kw else 0.0
        tag_overlap = len(query_kw & record_tags) / max(1, len(query_kw)) if record_tags else 0.0

        # Favor explicit tag matches while keeping text relevance in the score.
        score = text_overlap + (1.25 * tag_overlap)
        if score > 0:
            scored.append((score, record))

    scored.sort(key=lambda item: item[0], reverse=True)
    return [record for _, record in scored[:top_n]]
