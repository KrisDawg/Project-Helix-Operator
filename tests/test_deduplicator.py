"""Tests for src/deduplicator.py — Phase 15.

Covers:
- CacheEntry serialisation / deserialisation
- Fingerprinting consistency
- Config file loading: missing, malformed, valid
- DuplicateRequest exception attributes
- check_and_cache: first call, duplicate detection, expiration
- TTL matching (exact, prefix, default)
- clear() / flush() operations
- Persistence: save / load round-trip
- current_size() / status()
- Reload clears and restores state
- Thread-safety stress test
- Module-level helpers
- runner.run() integration
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

import src.deduplicator as dedup_mod
from src.deduplicator import (
    CacheEntry,
    DuplicateRequest,
    Deduplicator,
    _fingerprint,
    _load_config,
    check_and_cache,
    get_default_deduplicator,
)
from src.state_store import Job, JobStatus


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def reset_dedup_state():
    """Reset module-level deduplicator state before each test."""
    dedup_mod._default_dedup = None
    yield
    dedup_mod._default_dedup = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_dedup(
    config_file: Path | None = None,
    cache_file: Path | None = None,
    tmp_path: Path | None = None,
) -> Deduplicator:
    """Create an isolated Deduplicator with temp files (tests only)."""
    import tempfile
    if tmp_path is None:
        # Each call gets a unique temp directory
        tmp_path = Path(tempfile.mkdtemp(prefix="dedup_test_"))
    cf = config_file or tmp_path / "dedup.yaml"
    ca = cache_file or tmp_path / "cache.jsonl"
    return Deduplicator(config_file=cf, cache_file=ca)


# ---------------------------------------------------------------------------
# CacheEntry
# ---------------------------------------------------------------------------

class TestCacheEntry:
    def test_roundtrip_json(self):
        entry = CacheEntry(
            fingerprint="abc123",
            objective="fetch weather",
            result={"status": "ok", "temp": 72},
            cached_at=1000.0,
            ttl_seconds=3600,
        )
        d = entry.to_json_dict()
        restored = CacheEntry.from_json_dict(d)
        assert restored.fingerprint == "abc123"
        assert restored.result == {"status": "ok", "temp": 72}
        assert restored.ttl_seconds == 3600

    def test_is_expired_true(self):
        entry = CacheEntry(
            fingerprint="x", objective="y", result={},
            cached_at=time.time() - 10000,  # 10000 seconds ago
            ttl_seconds=60,  # only 60 second TTL
        )
        assert entry.is_expired()

    def test_is_expired_false(self):
        entry = CacheEntry(
            fingerprint="x", objective="y", result={},
            cached_at=time.time(),
            ttl_seconds=3600,
        )
        assert not entry.is_expired()


# ---------------------------------------------------------------------------
# Fingerprinting
# ---------------------------------------------------------------------------

class TestFingerprinting:
    def test_same_objective_same_priority_same_hash(self):
        fp1 = _fingerprint("fetch weather", "medium")
        fp2 = _fingerprint("fetch weather", "medium")
        assert fp1 == fp2

    def test_different_objective_different_hash(self):
        fp1 = _fingerprint("fetch weather", "medium")
        fp2 = _fingerprint("send email", "medium")
        assert fp1 != fp2

    def test_different_priority_different_hash(self):
        fp1 = _fingerprint("fetch weather", "medium")
        fp2 = _fingerprint("fetch weather", "high")
        assert fp1 != fp2

    def test_case_insensitive(self):
        fp1 = _fingerprint("Fetch Weather", "MEDIUM")
        fp2 = _fingerprint("fetch weather", "medium")
        assert fp1 == fp2


# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------

class TestLoadConfig:
    def test_missing_file_returns_defaults(self):
        cfg = _load_config(Path("/nonexistent_cfg.yaml"))
        assert "__default__" in cfg
        assert cfg["__default__"] == dedup_mod._DEFAULT_TTL

    def test_malformed_yaml_returns_defaults(self, tmp_path):
        f = tmp_path / "bad.yaml"
        f.write_text(": [invalid")
        cfg = _load_config(f)
        assert "__default__" in cfg

    def test_default_ttl_override(self, tmp_path):
        f = tmp_path / "cfg.yaml"
        f.write_text("default_ttl_seconds: 7200\n")
        cfg = _load_config(f)
        assert cfg["__default__"] == 7200

    def test_objective_patterns(self, tmp_path):
        f = tmp_path / "cfg.yaml"
        f.write_text(
            "objectives:\n"
            "  'fetch weather':\n"
            "    ttl_seconds: 300\n"
            "  'send email':\n"
            "    ttl_seconds: 600\n"
        )
        cfg = _load_config(f)
        assert cfg["fetch weather"] == 300
        assert cfg["send email"] == 600

    def test_invalid_objective_entry_skipped(self, tmp_path):
        f = tmp_path / "cfg.yaml"
        f.write_text("objectives:\n  bad_obj: not_a_dict\n")
        cfg = _load_config(f)
        assert "bad_obj" not in cfg


# ---------------------------------------------------------------------------
# DuplicateRequest exception
# ---------------------------------------------------------------------------

class TestDuplicateRequest:
    def test_attributes(self):
        exc = DuplicateRequest(
            fingerprint="abc123",
            cached_result={"data": "value"},
            cached_at=1000.0,
            ttl=3600,
        )
        assert exc.fingerprint == "abc123"
        assert exc.cached_result == {"data": "value"}
        assert exc.cached_at == 1000.0
        assert exc.ttl == 3600
        assert exc.expires_at == 4600.0

    def test_message(self):
        exc = DuplicateRequest(
            fingerprint="abc123",
            cached_result={},
            cached_at=time.time(),
            ttl=3600,
        )
        msg = str(exc)
        assert "Duplicate request" in msg


# ---------------------------------------------------------------------------
# check_and_cache — basic flow
# ---------------------------------------------------------------------------

class TestCheckAndCache:
    def test_first_call_returns_result(self):
        dedup = make_dedup()
        result = dedup.check_and_cache("test objective", "medium", {"answer": 42})
        assert result == {"answer": 42}

    def test_second_call_same_objective_raises(self):
        dedup = make_dedup()
        dedup.check_and_cache("test objective", "medium", {"v": 1})
        with pytest.raises(DuplicateRequest) as exc_info:
            dedup.check_and_cache("test objective", "medium")
        assert exc_info.value.cached_result == {"v": 1}

    def test_different_objective_not_duplicate(self):
        dedup = make_dedup()
        dedup.check_and_cache("obj A", "medium", {"a": 1})
        # Different objective should not be a duplicate
        result = dedup.check_and_cache("obj B", "medium", {"b": 2})
        assert result == {"b": 2}

    def test_different_priority_not_duplicate(self):
        dedup = make_dedup()
        dedup.check_and_cache("same", "low", {"low": 1})
        result = dedup.check_and_cache("same", "high", {"high": 2})
        assert result == {"high": 2}

    def test_expired_entry_not_duplicate(self):
        dedup = make_dedup()
        dedup.check_and_cache("test", "medium", {"v": 1})
        # Manually expire the entry
        fp = _fingerprint("test", "medium")
        dedup._cache[fp].cached_at = time.time() - 10000
        dedup._cache[fp].ttl_seconds = 60
        # Now checking should not raise (expired)
        result = dedup.check_and_cache("test", "medium", {"v": 2})
        assert result == {"v": 2}


# ---------------------------------------------------------------------------
# TTL matching
# ---------------------------------------------------------------------------

class TestTTLMatching:
    def test_get_ttl_exact_match(self, tmp_path):
        f = tmp_path / "cfg.yaml"
        f.write_text(
            "default_ttl_seconds: 100\n"
            "objectives:\n  exact: {ttl_seconds: 250}\n"
        )
        dedup = Deduplicator(config_file=f, cache_file=tmp_path / "c.jsonl")
        assert dedup._get_ttl("exact") == 250

    def test_get_ttl_prefix_match(self, tmp_path):
        f = tmp_path / "cfg.yaml"
        f.write_text(
            "objectives:\n"
            "  'fetch': {ttl_seconds: 300}\n"
            "  'send': {ttl_seconds: 600}\n"
        )
        dedup = Deduplicator(config_file=f, cache_file=tmp_path / "c.jsonl")
        assert dedup._get_ttl("fetch weather") == 300
        assert dedup._get_ttl("send email") == 600

    def test_get_ttl_default_fallback(self, tmp_path):
        f = tmp_path / "cfg.yaml"
        f.write_text("default_ttl_seconds: 7200\n")
        dedup = Deduplicator(config_file=f, cache_file=tmp_path / "c.jsonl")
        assert dedup._get_ttl("unknown objective") == 7200


# ---------------------------------------------------------------------------
# Cache management
# ---------------------------------------------------------------------------

class TestCacheManagement:
    def test_current_size(self):
        dedup = make_dedup()
        assert dedup.current_size() == 0
        dedup.check_and_cache("a", "medium", {"a": 1})
        assert dedup.current_size() == 1
        dedup.check_and_cache("b", "medium", {"b": 2})
        assert dedup.current_size() == 2

    def test_clear_removes_expired(self):
        dedup = make_dedup()
        dedup.check_and_cache("a", "medium", {"a": 1})
        dedup.check_and_cache("b", "medium", {"b": 2})
        # Manually expire 'a'
        fp_a = _fingerprint("a", "medium")
        dedup._cache[fp_a].cached_at = time.time() - 10000
        dedup._cache[fp_a].ttl_seconds = 60
        removed = dedup.clear()
        assert removed == 1
        assert dedup.current_size() == 1

    def test_flush_removes_all(self):
        dedup = make_dedup()
        dedup.check_and_cache("a", "medium", {"a": 1})
        dedup.check_and_cache("b", "medium", {"b": 2})
        dedup.flush()
        assert dedup.current_size() == 0

    def test_status(self):
        dedup = make_dedup()
        status = dedup.status()
        assert status["size"] == 0
        assert status["oldest_at"] is None
        dedup.check_and_cache("obj", "medium", {"v": 1})
        status = dedup.status()
        assert status["size"] == 1
        assert status["oldest_at"] is not None


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------

class TestPersistence:
    def test_save_and_load_round_trip(self, tmp_path):
        cf = tmp_path / "cfg.yaml"
        ca = tmp_path / "cache.jsonl"
        dedup1 = Deduplicator(config_file=cf, cache_file=ca)
        dedup1.check_and_cache("obj1", "medium", {"v": 1})
        dedup1.check_and_cache("obj2", "low", {"v": 2})
        # New instance should restore cache
        dedup2 = Deduplicator(config_file=cf, cache_file=ca)
        assert dedup2.current_size() == 2
        with pytest.raises(DuplicateRequest):
            dedup2.check_and_cache("obj1", "medium")

    def test_oserror_on_save_is_tolerated(self, tmp_path):
        # Path is unwritable (parent dir inside impossible path)
        ca = tmp_path / "nonexistent_dir" / "cache.jsonl"
        dedup = Deduplicator(config_file=tmp_path / "cfg.yaml", cache_file=ca)
        # Should not raise even if save fails
        dedup.check_and_cache("obj", "medium", {"v": 1})

    def test_corrupt_cache_file_ignored(self, tmp_path):
        ca = tmp_path / "cache.jsonl"
        ca.write_text("not valid json {{{")
        dedup = Deduplicator(config_file=tmp_path / "cfg.yaml", cache_file=ca)
        # Should not raise; cache loads empty
        assert dedup.current_size() == 0

    def test_reload_clears_and_restores(self, tmp_path):
        cf = tmp_path / "cfg.yaml"
        ca = tmp_path / "cache.jsonl"
        dedup = Deduplicator(config_file=cf, cache_file=ca)
        dedup.check_and_cache("obj", "medium", {"v": 1})
        assert dedup.current_size() == 1
        dedup.reload()
        # After reload, old cache should be restored from disk
        assert dedup.current_size() == 1


# ---------------------------------------------------------------------------
# Thread safety
# ---------------------------------------------------------------------------

class TestThreadSafety:
    def test_concurrent_caching_no_corruption(self):
        """Many threads caching different objectives concurrently."""
        dedup = make_dedup()
        barrier = threading.Barrier(20)

        def worker(idx):
            barrier.wait()
            dedup.check_and_cache(f"obj_{idx}", "medium", {"idx": idx})

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert dedup.current_size() == 20

    def test_concurrent_duplicates(self):
        """Many threads trying to cache the same objective concurrently."""
        dedup = make_dedup()
        barrier = threading.Barrier(10)
        duplicates = []

        def worker():
            barrier.wait()
            try:
                dedup.check_and_cache("same", "medium", {"v": 1})
            except DuplicateRequest:
                duplicates.append(1)

        threads = [threading.Thread(target=worker) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # Exactly 9 should be duplicates
        assert len(duplicates) == 9


# ---------------------------------------------------------------------------
# Module-level helpers
# ---------------------------------------------------------------------------

class TestModuleHelpers:
    def test_get_default_deduplicator_singleton(self):
        a = get_default_deduplicator()
        b = get_default_deduplicator()
        assert a is b

    def test_check_and_cache_convenience(self, monkeypatch):
        called = []
        dedup = get_default_deduplicator()
        monkeypatch.setattr(dedup, "check_and_cache", lambda *a, **kw: called.append((a, kw)))
        check_and_cache("obj", "high", {"result": 123})
        assert len(called) == 1


# ---------------------------------------------------------------------------
# runner.run() integration
# ---------------------------------------------------------------------------

class TestRunnerIntegration:
    def test_dedup_integrated_in_runner(self):
        """Verify that check_and_cache is imported and callable from runner."""
        from src.runner import check_and_cache, DuplicateRequest
        # Verify the imports succeeded; detailed integration testing
        # would require mocking the full planner/executor/telemetry chain
        assert callable(check_and_cache)
        assert issubclass(DuplicateRequest, Exception)
