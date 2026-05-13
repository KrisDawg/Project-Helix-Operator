"""Request Deduplicator — idempotency cache for Helix jobs.

Phase 15 of 05-Execution-Roadmap.md.

Prevents redundant planning and execution by fingerprinting requests and
caching results within a configurable TTL window. Detects duplicate objectives
submitted within a time window and returns the cached result instead of
re-planning.

Use cases
---------
- Same objective submitted twice (user clicks submit twice)
- Network retries causing duplicate submissions
- Concurrent submissions of the same job

Config (in order of precedence)
---------------------------------
  1. ``configs/dedup.yaml``         per-objective-type TTLs
  2. Environment variables          ``HELIX_DEDUP_DEFAULT_TTL``
  3. Hard-coded defaults            3600 s (1 hour)

YAML schema
-----------
    default_ttl_seconds: 3600

    objectives:
      "fetch weather":
        ttl_seconds: 300
      "send email":
        ttl_seconds: 600

Persistence
-----------
Cache entries are persisted to ``logs/dedup_cache.jsonl`` (JSONL format).
The cache survives process restarts and is automatically pruned of expired
entries on each operation.

Usage
-----
    from src.deduplicator import Deduplicator, DuplicateRequest

    dedup = Deduplicator()

    try:
        # Returns cached result if recent duplicate
        result = dedup.check_and_cache(
            objective="fetch weather for NYC",
            result=some_job_object,
        )
    except DuplicateRequest as exc:
        print(f"Using cached result from {exc.cached_at}")
        return exc.cached_result

CLI
---
    python -m src.deduplicator status         # show cache size and oldest/newest entries
    python -m src.deduplicator clear          # remove all expired entries
    python -m src.deduplicator flush          # remove ALL entries (hard reset)
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
import time
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml  # type: ignore

_CONFIG_DIR   = Path(os.getenv("HELIX_CONFIG_DIR", "configs"))
_CONFIG_FILE  = _CONFIG_DIR / "dedup.yaml"
_LOG_DIR      = Path(os.getenv("HELIX_LOG_DIR", "logs"))
_CACHE_FILE   = _LOG_DIR / "dedup_cache.jsonl"

# Environment-variable defaults
_DEFAULT_TTL = int(os.getenv("HELIX_DEDUP_DEFAULT_TTL", "3600"))


# ---------------------------------------------------------------------------
# Exception
# ---------------------------------------------------------------------------

class DuplicateRequest(Exception):
    """Raised when a duplicate request is detected in cache.

    Attributes
    ----------
    fingerprint   : str
    cached_result : Any    — the cached job/result object
    cached_at     : float  — unix timestamp when cached
    ttl           : int    — time-to-live for this cache entry (seconds)
    expires_at    : float  — unix timestamp when this entry expires
    """

    def __init__(
        self,
        fingerprint: str,
        cached_result: Any,
        cached_at: float,
        ttl: int,
    ) -> None:
        self.fingerprint   = fingerprint
        self.cached_result = cached_result
        self.cached_at     = cached_at
        self.ttl           = ttl
        self.expires_at    = cached_at + ttl
        super().__init__(
            f"Duplicate request (fingerprint: {fingerprint[:12]}...) "
            f"found in cache, expires in {max(0, self.expires_at - time.time()):.0f}s"
        )


# ---------------------------------------------------------------------------
# Cache entry
# ---------------------------------------------------------------------------

@dataclass
class CacheEntry:
    """Single dedup cache entry."""

    fingerprint: str           # hash of objective + params
    objective: str             # original objective string (for logging)
    result: dict[str, Any]     # serialised job/result (must be JSON-able)
    cached_at: float           # unix timestamp
    ttl_seconds: int           # time-to-live for this entry

    def is_expired(self) -> bool:
        """Return True if this entry has exceeded its TTL."""
        return (time.time() - self.cached_at) > self.ttl_seconds

    def to_json_dict(self) -> dict[str, Any]:
        """Convert to JSON-serialisable dict."""
        return asdict(self)

    @classmethod
    def from_json_dict(cls, d: dict[str, Any]) -> "CacheEntry":
        """Restore from JSON dict."""
        return cls(
            fingerprint=d["fingerprint"],
            objective=d["objective"],
            result=d["result"],
            cached_at=d["cached_at"],
            ttl_seconds=d["ttl_seconds"],
        )


# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------

def _load_config(path: Path = _CONFIG_FILE) -> dict[str, int]:
    """Parse dedup.yaml; return dict of objective patterns → TTLs in seconds.

    Returns
    -------
    dict[str, int]
        Keys are objective patterns (lowercase); values are TTLs in seconds.
        Special key "__default__" holds the global default TTL.
    """
    config: dict[str, int] = {"__default__": _DEFAULT_TTL}
    if not path.exists():
        return config

    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (yaml.YAMLError, OSError):
        return config

    if isinstance(data.get("default_ttl_seconds"), int):
        config["__default__"] = data["default_ttl_seconds"]

    for obj_pattern, cfg in (data.get("objectives") or {}).items():
        if isinstance(cfg, dict) and "ttl_seconds" in cfg:
            try:
                config[str(obj_pattern).lower()] = int(cfg["ttl_seconds"])
            except (ValueError, TypeError):
                pass

    return config


# ---------------------------------------------------------------------------
# Fingerprinting
# ---------------------------------------------------------------------------

def _fingerprint(objective: str, priority: str = "medium") -> str:
    """Create a stable hash fingerprint for an objective + priority combo."""
    key = f"{objective.lower().strip()}|{priority.lower()}".encode("utf-8")
    return hashlib.sha256(key).hexdigest()


# ---------------------------------------------------------------------------
# Deduplicator — public API
# ---------------------------------------------------------------------------

class Deduplicator:
    """Thread-safe request deduplication cache.

    Maintains an in-memory cache of recent requests and their results.
    Expired entries are automatically pruned on each operation.
    State is optionally persisted to a JSONL file.
    """

    def __init__(
        self,
        config_file: Path = _CONFIG_FILE,
        cache_file: Path = _CACHE_FILE,
    ) -> None:
        self._config_file = config_file
        self._cache_file  = cache_file
        self._config: dict[str, int] = {}
        self._cache: dict[str, CacheEntry] = {}
        self._lock = threading.Lock()
        self.reload()

    # ------------------------------------------------------------------
    # Configuration
    # ------------------------------------------------------------------

    def reload(self) -> None:
        """Re-read config file and restore cache from disk."""
        with self._lock:
            self._config = _load_config(self._config_file)
            self._cache.clear()
            self._load_cache_locked()

    def _get_ttl(self, objective: str) -> int:
        """Get the TTL for a given objective (by pattern matching)."""
        objective_l = objective.lower()
        # Exact match
        if objective_l in self._config:
            return self._config[objective_l]
        # Prefix match
        for pattern in sorted(self._config.keys()):
            if pattern.startswith("__"):
                continue
            if objective_l.startswith(pattern):
                return self._config[pattern]
        # Default
        return self._config.get("__default__", _DEFAULT_TTL)

    # ------------------------------------------------------------------
    # Core dedup logic
    # ------------------------------------------------------------------

    def check_and_cache(
        self,
        objective: str,
        priority: str = "medium",
        result: Any | None = None,
    ) -> Any:
        """Check for a duplicate; if found and not expired, raise DuplicateRequest.

        Otherwise, if *result* is provided, cache it and return it.

        Parameters
        ----------
        objective : str
            The job objective
        priority : str
            Priority level (default: "medium")
        result : Any
            The result to cache (if not a duplicate). If None, only checks for
            duplicates without caching.

        Returns
        -------
        Any
            The result passed in (or None if not provided).

        Raises
        ------
        DuplicateRequest
            If a non-expired cache entry exists for this (objective, priority) pair.
        """
        fp = _fingerprint(objective, priority)

        with self._lock:
            self._prune_expired_locked()
            if fp in self._cache:
                entry = self._cache[fp]
                if not entry.is_expired():
                    raise DuplicateRequest(
                        fingerprint=fp,
                        cached_result=entry.result,
                        cached_at=entry.cached_at,
                        ttl=entry.ttl_seconds,
                    )
                # Expired; remove it
                del self._cache[fp]

            if result is not None:
                ttl = self._get_ttl(objective)
                entry = CacheEntry(
                    fingerprint=fp,
                    objective=objective,
                    result=result if isinstance(result, dict) else {"_raw": str(result)},
                    cached_at=time.time(),
                    ttl_seconds=ttl,
                )
                self._cache[fp] = entry
                self._save_cache_locked()

        return result

    # ------------------------------------------------------------------
    # Cache management
    # ------------------------------------------------------------------

    def _prune_expired_locked(self) -> None:
        """Remove expired entries from the in-memory cache (must hold lock)."""
        expired = [fp for fp, e in self._cache.items() if e.is_expired()]
        for fp in expired:
            del self._cache[fp]

    def clear(self) -> int:
        """Remove all expired entries; return count removed."""
        with self._lock:
            before = len(self._cache)
            self._prune_expired_locked()
            after = len(self._cache)
            self._save_cache_locked()
        return before - after

    def flush(self) -> None:
        """Remove ALL entries (hard reset)."""
        with self._lock:
            self._cache.clear()
            self._save_cache_locked()

    def current_size(self) -> int:
        """Return count of non-expired cached entries."""
        with self._lock:
            self._prune_expired_locked()
            return len(self._cache)

    def status(self) -> dict[str, Any]:
        """Return cache metadata."""
        with self._lock:
            self._prune_expired_locked()
            if not self._cache:
                return {"size": 0, "oldest_at": None, "newest_at": None}
            times = [e.cached_at for e in self._cache.values()]
            return {
                "size": len(self._cache),
                "oldest_at": min(times),
                "newest_at": max(times),
            }

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def _save_cache_locked(self) -> None:
        """Write cache to JSONL (must hold lock; best-effort)."""
        try:
            self._cache_file.parent.mkdir(parents=True, exist_ok=True)
            lines = [json.dumps(e.to_json_dict()) for e in self._cache.values()]
            self._cache_file.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        except OSError:
            pass

    def _load_cache_locked(self) -> None:
        """Restore cache from JSONL (must hold lock)."""
        if not self._cache_file.exists():
            return
        try:
            content = self._cache_file.read_text(encoding="utf-8")
            for line in content.strip().split("\n"):
                if not line.strip():
                    continue
                try:
                    d = json.loads(line)
                    entry = CacheEntry.from_json_dict(d)
                    if not entry.is_expired():
                        self._cache[entry.fingerprint] = entry
                except (json.JSONDecodeError, KeyError, TypeError, ValueError):
                    pass
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Module-level default instance
# ---------------------------------------------------------------------------

_default_dedup: Deduplicator | None = None
_default_lock = threading.Lock()


def get_default_deduplicator() -> Deduplicator:
    """Return (and lazily create) the process-wide default ``Deduplicator``."""
    global _default_dedup
    with _default_lock:
        if _default_dedup is None:
            _default_dedup = Deduplicator()
    return _default_dedup


def check_and_cache(objective: str, priority: str = "medium", result: Any | None = None) -> Any:
    """Convenience wrapper around the default deduplicator."""
    return get_default_deduplicator().check_and_cache(objective, priority, result)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Helix request deduplicator")
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("status", help="Show cache size and age info")
    sub.add_parser("clear",  help="Remove expired entries")
    sub.add_parser("flush",  help="Remove all entries (hard reset)")

    args = parser.parse_args()

    dedup = get_default_deduplicator()

    if args.cmd == "status":
        info = dedup.status()
        print(f"Dedup cache size: {info['size']} entries")
        if info["oldest_at"]:
            oldest_age = time.time() - info["oldest_at"]
            newest_age = time.time() - info["newest_at"]
            print(f"  Oldest: {oldest_age:.0f}s ago")
            print(f"  Newest: {newest_age:.0f}s ago")

    elif args.cmd == "clear":
        removed = dedup.clear()
        print(f"Removed {removed} expired entries.")

    elif args.cmd == "flush":
        dedup.flush()
        print("Cache flushed (all entries removed).")

    else:
        parser.print_help()
        sys.exit(1)
