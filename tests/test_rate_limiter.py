"""Tests for src/rate_limiter.py — Phase 13.

Covers:
- DomainLimit validation
- _SlidingWindow: count, check_and_record, reset, eviction
- _load_limits_file: missing file, malformed YAML, valid YAML
- RateLimiter: domain match, subdomain match, global cap, reset, reload,
  current_counts, configured_limits
- Thread-safety smoke test
- Module-level helpers: get_default_limiter, check_and_record
- policy_engine.validate_with_rate_limit integration
"""
from __future__ import annotations

import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

import src.rate_limiter as rl_mod
from src.rate_limiter import (
    DomainLimit,
    RateLimitExceeded,
    RateLimiter,
    _SlidingWindow,
    _load_limits_file,
    check_and_record,
    get_default_limiter,
    _GLOBAL_KEY,
)
from src.schema import ResultCode, RiskLevel


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_limiter(max_requests: int = 5, window: int = 60) -> RateLimiter:
    """Return a RateLimiter backed by a tmp dir so no real YAML is needed."""
    return RateLimiter(limits_file=Path("/nonexistent_helix_test_limits.yaml"))


# ---------------------------------------------------------------------------
# DomainLimit
# ---------------------------------------------------------------------------

class TestDomainLimit:
    def test_valid(self):
        lim = DomainLimit(10, 60)
        assert lim.max_requests == 10
        assert lim.window_seconds == 60

    def test_repr(self):
        assert "DomainLimit" in repr(DomainLimit(5, 30))

    def test_invalid_max_requests(self):
        with pytest.raises(ValueError, match="max_requests"):
            DomainLimit(0, 60)

    def test_invalid_window(self):
        with pytest.raises(ValueError, match="window_seconds"):
            DomainLimit(5, 0)


# ---------------------------------------------------------------------------
# _SlidingWindow
# ---------------------------------------------------------------------------

class TestSlidingWindow:
    def _make(self, max_requests: int = 3, window: int = 60) -> _SlidingWindow:
        return _SlidingWindow(DomainLimit(max_requests, window))

    def test_initial_count_zero(self):
        w = self._make()
        assert w.count() == 0

    def test_check_and_record_increments(self):
        w = self._make(max_requests=3)
        assert w.check_and_record() == 1
        assert w.check_and_record() == 2

    def test_raises_when_at_limit(self):
        w = self._make(max_requests=2)
        w.check_and_record()
        w.check_and_record()
        with pytest.raises(RateLimitExceeded) as exc_info:
            w.check_and_record()
        assert exc_info.value.limit == 2
        assert exc_info.value.count == 2

    def test_reset_clears_window(self):
        w = self._make(max_requests=2)
        w.check_and_record()
        w.check_and_record()
        w.reset()
        assert w.count() == 0
        # Should allow new requests
        assert w.check_and_record() == 1

    def test_timestamps_evicted_after_window(self):
        """Entries older than window_seconds are not counted."""
        w = self._make(max_requests=3, window=1)
        w.check_and_record()
        # Travel past the 1-second window by injecting a stale timestamp
        past = time.time() - 5
        w._timestamps.appendleft(past)
        # purge_old will remove the stale entry on next count()
        assert w.count() == 1   # only the one real request, not the stale one


# ---------------------------------------------------------------------------
# _load_limits_file
# ---------------------------------------------------------------------------

class TestLoadLimitsFile:
    def test_missing_file_returns_empty(self, tmp_path):
        result = _load_limits_file(tmp_path / "no_such_file.yaml")
        assert result == {}

    def test_empty_file_returns_empty(self, tmp_path):
        f = tmp_path / "limits.yaml"
        f.write_text("")
        assert _load_limits_file(f) == {}

    def test_malformed_yaml_returns_empty(self, tmp_path):
        f = tmp_path / "bad.yaml"
        f.write_text(": [invalid")
        assert _load_limits_file(f) == {}

    def test_global_override(self, tmp_path):
        f = tmp_path / "limits.yaml"
        f.write_text("global:\n  max_requests: 100\n  window_seconds: 30\n")
        result = _load_limits_file(f)
        assert _GLOBAL_KEY in result
        assert result[_GLOBAL_KEY].max_requests == 100
        assert result[_GLOBAL_KEY].window_seconds == 30

    def test_domain_entries(self, tmp_path):
        f = tmp_path / "limits.yaml"
        f.write_text(
            "domains:\n"
            "  example.com:\n"
            "    max_requests: 20\n"
            "    window_seconds: 60\n"
        )
        result = _load_limits_file(f)
        assert "example.com" in result
        assert result["example.com"].max_requests == 20

    def test_invalid_domain_config_skipped(self, tmp_path):
        f = tmp_path / "limits.yaml"
        f.write_text("domains:\n  bad.com: not_a_dict\n")
        # Should not raise; bad entry is silently skipped
        result = _load_limits_file(f)
        assert "bad.com" not in result


# ---------------------------------------------------------------------------
# RateLimiter — basic
# ---------------------------------------------------------------------------

class TestRateLimiterBasic:
    def test_allows_up_to_limit(self, tmp_path):
        f = tmp_path / "limits.yaml"
        f.write_text(
            "global:\n  max_requests: 100\n  window_seconds: 60\n"
            "domains:\n  target.com:\n    max_requests: 3\n    window_seconds: 60\n"
        )
        limiter = RateLimiter(limits_file=f)
        for _ in range(3):
            limiter.check_and_record("target.com")   # should not raise

    def test_raises_on_domain_limit_exceeded(self, tmp_path):
        f = tmp_path / "limits.yaml"
        f.write_text(
            "global:\n  max_requests: 100\n  window_seconds: 60\n"
            "domains:\n  target.com:\n    max_requests: 2\n    window_seconds: 60\n"
        )
        limiter = RateLimiter(limits_file=f)
        limiter.check_and_record("target.com")
        limiter.check_and_record("target.com")
        with pytest.raises(RateLimitExceeded) as exc_info:
            limiter.check_and_record("target.com")
        assert exc_info.value.domain == "target.com"

    def test_subdomain_matches_parent(self, tmp_path):
        f = tmp_path / "limits.yaml"
        f.write_text(
            "global:\n  max_requests: 100\n  window_seconds: 60\n"
            "domains:\n  example.com:\n    max_requests: 2\n    window_seconds: 60\n"
        )
        limiter = RateLimiter(limits_file=f)
        limiter.check_and_record("sub.example.com")
        limiter.check_and_record("sub.example.com")
        with pytest.raises(RateLimitExceeded):
            limiter.check_and_record("sub.example.com")

    def test_www_prefix_stripped(self, tmp_path):
        f = tmp_path / "limits.yaml"
        f.write_text(
            "global:\n  max_requests: 100\n  window_seconds: 60\n"
            "domains:\n  example.com:\n    max_requests: 1\n    window_seconds: 60\n"
        )
        limiter = RateLimiter(limits_file=f)
        limiter.check_and_record("www.example.com")
        with pytest.raises(RateLimitExceeded):
            limiter.check_and_record("www.example.com")

    def test_fallback_to_env_default(self, monkeypatch, tmp_path):
        """When no domain config matches, use DomainLimit(_DEFAULT_REQUESTS, _DEFAULT_WINDOW)."""
        monkeypatch.setattr(rl_mod, "_DEFAULT_REQUESTS", 2)
        monkeypatch.setattr(rl_mod, "_DEFAULT_WINDOW", 60)
        limiter = RateLimiter(limits_file=tmp_path / "no_file.yaml")
        limiter.check_and_record("unknown.io")
        limiter.check_and_record("unknown.io")
        with pytest.raises(RateLimitExceeded):
            limiter.check_and_record("unknown.io")


# ---------------------------------------------------------------------------
# RateLimiter — global cap
# ---------------------------------------------------------------------------

class TestRateLimiterGlobalCap:
    def test_global_cap_blocks_cross_domain(self, tmp_path):
        f = tmp_path / "limits.yaml"
        f.write_text(
            "global:\n  max_requests: 2\n  window_seconds: 60\n"
            "domains:\n"
            "  a.com:\n    max_requests: 10\n    window_seconds: 60\n"
            "  b.com:\n    max_requests: 10\n    window_seconds: 60\n"
        )
        limiter = RateLimiter(limits_file=f)
        limiter.check_and_record("a.com")
        limiter.check_and_record("b.com")
        # Global cap of 2 is now exhausted
        with pytest.raises(RateLimitExceeded) as exc_info:
            limiter.check_and_record("a.com")
        assert exc_info.value.domain == _GLOBAL_KEY

    def test_domain_window_rolled_back_on_global_exceeded(self, tmp_path):
        """When global cap triggers, per-domain counter must not advance."""
        f = tmp_path / "limits.yaml"
        f.write_text(
            "global:\n  max_requests: 1\n  window_seconds: 60\n"
            "domains:\n  c.com:\n    max_requests: 10\n    window_seconds: 60\n"
        )
        limiter = RateLimiter(limits_file=f)
        limiter.check_and_record("c.com")  # uses global slot
        with pytest.raises(RateLimitExceeded):
            limiter.check_and_record("c.com")
        # Domain window should still reflect only 1 (the rollback happened)
        counts = limiter.current_counts()
        assert counts.get("c.com", 0) == 1


# ---------------------------------------------------------------------------
# RateLimiter — reset / reload / counts
# ---------------------------------------------------------------------------

class TestRateLimiterManagement:
    def test_reset_domain(self, tmp_path):
        f = tmp_path / "limits.yaml"
        f.write_text(
            "global:\n  max_requests: 100\n  window_seconds: 60\n"
            "domains:\n  x.com:\n    max_requests: 1\n    window_seconds: 60\n"
        )
        limiter = RateLimiter(limits_file=f)
        limiter.check_and_record("x.com")
        limiter.reset(domain="x.com")
        limiter.check_and_record("x.com")  # should not raise

    def test_reset_all(self, tmp_path):
        f = tmp_path / "limits.yaml"
        f.write_text(
            "global:\n  max_requests: 2\n  window_seconds: 60\n"
        )
        limiter = RateLimiter(limits_file=f)
        limiter.check_and_record("p.com")
        limiter.check_and_record("q.com")
        limiter.reset()
        counts = limiter.current_counts()
        assert all(v == 0 for v in counts.values())

    def test_current_counts_empty_initially(self):
        limiter = RateLimiter(limits_file=Path("/nonexistent_helix_test.yaml"))
        assert limiter.current_counts() == {}

    def test_reload_clears_counters(self, tmp_path):
        f = tmp_path / "limits.yaml"
        f.write_text(
            "global:\n  max_requests: 100\n  window_seconds: 60\n"
            "domains:\n  y.com:\n    max_requests: 1\n    window_seconds: 60\n"
        )
        limiter = RateLimiter(limits_file=f)
        limiter.check_and_record("y.com")
        limiter.reload()
        limiter.check_and_record("y.com")  # counters cleared, should not raise

    def test_configured_limits_includes_global(self, tmp_path):
        f = tmp_path / "limits.yaml"
        f.write_text(
            "global:\n  max_requests: 50\n  window_seconds: 10\n"
            "domains:\n  z.com:\n    max_requests: 5\n    window_seconds: 60\n"
        )
        limiter = RateLimiter(limits_file=f)
        limits = limiter.configured_limits()
        assert _GLOBAL_KEY in limits
        assert "z.com" in limits


# ---------------------------------------------------------------------------
# Thread-safety smoke test
# ---------------------------------------------------------------------------

class TestThreadSafety:
    def test_concurrent_requests_do_not_exceed_limit(self, tmp_path):
        """Flood the limiter from multiple threads; success count must equal limit."""
        f = tmp_path / "limits.yaml"
        cap = 20
        f.write_text(
            f"global:\n  max_requests: {cap}\n  window_seconds: 60\n"
            f"domains:\n  thread.test:\n    max_requests: {cap}\n    window_seconds: 60\n"
        )
        limiter = RateLimiter(limits_file=f)
        successes = []
        errors = []

        def attempt():
            try:
                limiter.check_and_record("thread.test")
                successes.append(1)
            except RateLimitExceeded:
                errors.append(1)

        threads = [threading.Thread(target=attempt) for _ in range(40)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(successes) == cap
        assert len(errors) == 40 - cap


# ---------------------------------------------------------------------------
# Module-level helpers
# ---------------------------------------------------------------------------

class TestModuleHelpers:
    def test_get_default_limiter_returns_same_instance(self):
        a = get_default_limiter()
        b = get_default_limiter()
        assert a is b

    def test_check_and_record_convenience(self, monkeypatch):
        """The module-level check_and_record should delegate to the default limiter."""
        called = []

        def mock_check(domain):
            called.append(domain)

        limiter = get_default_limiter()
        monkeypatch.setattr(limiter, "check_and_record", mock_check)
        check_and_record("monkeypatched.io")
        assert called == ["monkeypatched.io"]


# ---------------------------------------------------------------------------
# policy_engine.validate_with_rate_limit integration
# ---------------------------------------------------------------------------

class TestPolicyEngineIntegration:
    def test_success_without_url(self):
        from src.policy_engine import validate_with_rate_limit
        result = validate_with_rate_limit("read some data", RiskLevel.LOW)
        assert result.result_code == ResultCode.SUCCESS

    def test_success_with_url_under_limit(self, tmp_path):
        """Rate limit not exceeded — should return SUCCESS."""
        from src.policy_engine import validate_with_rate_limit
        f = tmp_path / "limits.yaml"
        f.write_text(
            "global:\n  max_requests: 100\n  window_seconds: 60\n"
            "domains:\n  safe.example.com:\n    max_requests: 10\n    window_seconds: 60\n"
        )
        new_limiter = RateLimiter(limits_file=f)
        with patch("src.policy_engine._rate_check", side_effect=lambda d: new_limiter.check_and_record(d)):
            result = validate_with_rate_limit(
                "browse",
                RiskLevel.LOW,
                url="https://safe.example.com/page",
            )
        assert result.result_code == ResultCode.SUCCESS

    def test_blocked_when_rate_limit_exceeded(self):
        """Simulates the limiter raising RateLimitExceeded; expects BLOCKED."""
        from src.policy_engine import validate_with_rate_limit

        def _always_raise(domain):
            raise RateLimitExceeded(domain=domain, limit=5, window=60, count=5)

        with patch("src.policy_engine._rate_check", side_effect=_always_raise):
            result = validate_with_rate_limit(
                "browse",
                RiskLevel.LOW,
                url="https://throttled.com/page",
            )
        assert result.result_code == ResultCode.BLOCKED
        assert "throttled.com" in result.detail.lower()

    def test_high_risk_blocked_before_rate_check(self):
        """HIGH-risk action is already PENDING_APPROVAL before rate limit is evaluated."""
        from src.policy_engine import validate_with_rate_limit
        import src.policy_engine as pe_mod
        old = pe_mod.REQUIRE_APPROVAL
        pe_mod.REQUIRE_APPROVAL = True
        try:
            result = validate_with_rate_limit(
                "delete everything",
                RiskLevel.HIGH,
                url="https://throttled.com/delete",
            )
            assert result.result_code in (
                ResultCode.PENDING_APPROVAL,
                ResultCode.PENDING_SECOND_APPROVAL,
                ResultCode.BLOCKED,
            )
        finally:
            pe_mod.REQUIRE_APPROVAL = old
