"""Interaction memory pipeline — automatic extraction from chat exchanges.

Stores lightweight records for each user/assistant interaction and extracts:
- memory cues (user preferences, constraints, intent)
- factual statements (simple sentence heuristics)
- vocabulary tokens (domain terms)

Storage:
  logs/memory/interactions.jsonl
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel, Field

def _memory_dir() -> Path:
    return Path(os.getenv("HELIX_LOG_DIR", "logs")) / "memory"


def _interactions_file() -> Path:
    return _memory_dir() / "interactions.jsonl"

_STOPWORDS = {
    "the", "and", "that", "with", "from", "this", "there", "have", "will", "your",
    "you", "for", "into", "about", "what", "when", "where", "which", "their", "they",
    "them", "just", "like", "need", "want", "could", "would", "should", "can", "able",
}


class InteractionMemoryRecord(BaseModel):
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    source: str
    user_text: str
    assistant_text: str
    memory_cues: list[str] = Field(default_factory=list)
    facts: list[str] = Field(default_factory=list)
    vocabulary: list[str] = Field(default_factory=list)


def _extract_memory_cues(user_text: str) -> list[str]:
    text = user_text.strip()
    cues: list[str] = []

    patterns = (
        r"\b(i want|i need|i prefer|remember|must|should|needs to)\b.*",
        r"\bcontinue\b.*",
        r"\bnext steps?\b.*",
    )
    for pattern in patterns:
        for match in re.finditer(pattern, text, flags=re.IGNORECASE):
            cue = match.group(0).strip()
            if cue and cue not in cues:
                cues.append(cue)

    if not cues and text:
        cues.append(text[:160])
    return cues[:5]


def _extract_facts(text: str) -> list[str]:
    facts: list[str] = []
    for sentence in re.split(r"(?<=[.!?])\s+", text.strip()):
        s = sentence.strip()
        if not s:
            continue
        if re.search(r"\b(is|are|has|have|supports|can|includes|contains|uses)\b", s, flags=re.IGNORECASE):
            facts.append(s)
    return facts[:8]


def _extract_vocabulary(*texts: str) -> list[str]:
    vocab: set[str] = set()
    for text in texts:
        for token in re.findall(r"[a-zA-Z][a-zA-Z0-9_-]{3,}", text.lower()):
            if token in _STOPWORDS:
                continue
            vocab.add(token)
    return sorted(vocab)[:30]


def build_interaction_memory(user_text: str, assistant_text: str, source: str) -> InteractionMemoryRecord:
    memory_cues = _extract_memory_cues(user_text)
    facts = _extract_facts(assistant_text)
    vocabulary = _extract_vocabulary(user_text, assistant_text)
    return InteractionMemoryRecord(
        source=source,
        user_text=user_text,
        assistant_text=assistant_text,
        memory_cues=memory_cues,
        facts=facts,
        vocabulary=vocabulary,
    )


def record_interaction(user_text: str, assistant_text: str, source: str) -> InteractionMemoryRecord:
    memory_dir = _memory_dir()
    interactions_file = _interactions_file()

    memory_dir.mkdir(parents=True, exist_ok=True)
    record = build_interaction_memory(user_text, assistant_text, source)
    with interactions_file.open("a", encoding="utf-8") as fh:
        fh.write(record.model_dump_json() + "\n")
    return record
