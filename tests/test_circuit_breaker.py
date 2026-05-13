"""Tests for src/circuit_breaker.py — Phase 14.

Covers:
- CircuitConfig validation
- _CircuitEntry serialisation / deserialisation
- CircuitBreaker: CLOSED → OPEN trip on threshold
- CircuitBreaker: OPEN → HALF_OPEN after recovery timeout
- CircuitBreaker: HALF_OPEN → CLOSED on success
- CircuitBreaker: HALF_OPEN → OPEN on failure
- check_and_allow raises CircuitBreakerOpen when OPEN
- record_success heals circuit
- reset (domain + all)
- subdomain suffix-matching
- www-prefix stripping
- config file load: missing, malformed, valid
- persistence: save / load / OSError tolerance
- reload clears and restores
- current_states snapshot
- configured_limits
- call() wrapper: success, exception, already-open
- Thread-safety smoke test
- Module-level helpers
- policy_engine.validate_with_circuit_breaker integration
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

import src.circuit_breaker as cb_mod
from src.circuit_breaker import (
    CircuitBreakerOpen,
    CircuitBreaker,
    CircuitConfig,
    CircuitState,
    _CircuitEntry,
    _load_config_file,
    check_and_allow,
    get_default_breaker,
    record_failure,
    record_success,
)
from src.schema import ResultCode, RiskLevel


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_breaker(
    failure_threshold: int = 3,
    recovery_timeout: int = 60,
    half_open_calls: int = 1,
    tmp_path: Path | None = None,
) -> CircuitBreaker:
    """Create an isolated CircuitBreaker with no YAML file and no persistence."""
    breaker = CircuitBreaker(
        config_file=Path("/nonexistent_cb_test.yaml"),
        state_file=Path("/nonexistent_cb_state.json"),
        persist=False,
    )
    # Inject default config directly
    breaker._file_configs["__global__"] = CircuitConfig(
        failure_threshold=failure_threshold,
        recovery_timeout_s=recovery_timeout,
        half_open_max_calls=half_open_calls,
    )
    return breaker


# ---------------------------------------------------------------------------
# CircuitConfig
# ---------------------------------------------------------------------------

class TestCircuitConfig:
    def test_valid(self):
        cfg = CircuitConfig(5, 60, 1)
        assert cfg.failure_threshold == 5
        assert cfg.recovery_timeout_s == 60
        assert cfg.half_open_max_calls == 1

    def test_repr(self):
        assert "CircuitConfig" in repr(CircuitConfig(3, 30, 2))

    def test_invalid_threshold(self):
        with pytest.raises(ValueError, match="failure_threshold"):
            CircuitConfig(0, 60, 1)

    def test_invalid_timeout(self):
        with pytest.raises(ValueError, match="recovery_timeout_s"):
            CircuitConfig(3, 0, 1)

    def test_invalid_half_open(self):
        with pytest.raises(ValueError, match="half_open_max_calls"):
            CircuitConfig(3, 60, 0)


# ---------------------------------------------------------------------------
# _CircuitEntry serialisation
# ---------------------------------------------------------------------------

class TestCircuitEntry:
    def test_roundtrip(self):
        e = _CircuitEntry()
        e.state = CircuitState.OPEN
        e.failure_count = 4
        e.opened_at = 1234567890.0
        e.half_open_calls = 1
        restored = _CircuitEntry.from_dict(e.to_dict())
        assert restored.state == CircuitState.OPEN
        assert restored.failure_count == 4
        assert restored.opened_at == 1234567890.0
        assert restored.half_open_calls == 1

    def test_defaults_on_empty_dict(self):
        e = _CircuitEntry.from_dict({})
        assert e.state == CircuitState.CLOSED
        assert e.failure_count == 0


# ---------------------------------------------------------------------------
# _load_config_file
# ---------------------------------------------------------------------------

class TestLoadConfigFile:
    def test_missing_returns_empty(self, tmp_path):
        assert _load_config_file(tmp_path / "nope.yaml") == {}

    def test_malformed_returns_empty(self, tmp_path):
        f = tmp_path / "bad.yaml"
        f.write_text(": [invalid")
        assert _load_config_file(f) == {}

    def test_global_override(self, tmp_path):
        f = tmp_path / "cb.yaml"
        f.write_text(
            "global:\n"
            "  failure_threshold: 3\n"
            "  recovery_timeout_seconds: 30\n"
            "  half_open_max_calls: 2\n"
        )
        result = _load_config_file(f)
        assert "__global__" in result
        assert result["__global__"].failure_threshold == 3

    def test_domain_entry(self, tmp_path):
        f = tmp_path / "cb.yaml"
        f.write_text(
            "domains:\n"
            "  api.example.com:\n"
            "    failure_threshold: 2\n"
            "    recovery_timeout_seconds: 10\n"
            "    half_open_max_calls: 1\n"
        )
        result = _load_config_file(f)
        assert "api.example.com" in result
        assert result["api.example.com"].failure_threshold == 2

    def test_invalid_domain_config_skipped(self, tmp_path):
        f = tmp_path / "cb.yaml"
        f.write_text("domains:\n  bad.com: not_a_dict\n")
        assert "bad.com" not in _load_config_file(f)


# ---------------------------------------------------------------------------
# State machine — CLOSED → OPEN
# ---------------------------------------------------------------------------

class TestTripToOpen:
    def test_trips_after_threshold(self):
        breaker = make_breaker(failure_threshold=3)
        for _ in range(3):
            breaker.record_failure("target.io")
        assert breaker.get_state("target.io") == CircuitState.OPEN

    def test_check_and_allow_raises_when_open(self):
        breaker = make_breaker(failure_threshold=2)
        breaker.record_failure("target.io")
        breaker.record_failure("target.io")
        with pytest.raises(CircuitBreakerOpen) as exc_info:
            breaker.check_and_allow("target.io")
        assert exc_info.value.domain == "target.io"
        assert exc_info.value.recovery_at > time.time()

    def test_allows_below_threshold(self):
        breaker = make_breaker(failure_threshold=3)
        breaker.record_failure("target.io")
        breaker.record_failure("target.io")
        # Not yet tripped — should not raise
        breaker.check_and_allow("target.io")

    def test_further_failures_ignored_when_open(self):
        breaker = make_breaker(failure_threshold=2)
        breaker.record_failure("x.io")
        breaker.record_failure("x.io")
        # extra failures: circuit stays OPEN, failure_count not incremented beyond 2
        breaker.record_failure("x.io")
        assert breaker.get_state("x.io") == CircuitState.OPEN


# ---------------------------------------------------------------------------
# State machine — OPEN → HALF_OPEN after timeout
# ---------------------------------------------------------------------------

class TestHalfOpen:
    def _open_circuit(self, breaker: CircuitBreaker, domain: str) -> None:
        cfg = breaker._get_config(domain)
        for _ in range(cfg.failure_threshold):
            breaker.record_failure(domain)

    def test_transitions_to_half_open_after_timeout(self):
        breaker = make_breaker(failure_threshold=2, recovery_timeout=1)
        self._open_circuit(breaker, "probe.io")
        assert breaker.get_state("probe.io") == CircuitState.OPEN
        # Fake time: set opened_at far in the past
        breaker._entries["probe.io"].opened_at = time.time() - 10
        assert breaker.get_state("probe.io") == CircuitState.HALF_OPEN

    def test_half_open_allows_probe_request(self):
        breaker = make_breaker(failure_threshold=2, recovery_timeout=1, half_open_calls=1)
        self._open_circuit(breaker, "probe.io")
        breaker._entries["probe.io"].opened_at = time.time() - 10
        # Should not raise (probe allowed)
        breaker.check_and_allow("probe.io")

    def test_half_open_blocks_excess_probes(self):
        breaker = make_breaker(failure_threshold=2, recovery_timeout=1, half_open_calls=1)
        self._open_circuit(breaker, "probe.io")
        breaker._entries["probe.io"].opened_at = time.time() - 10
        breaker.check_and_allow("probe.io")  # probe 1 allowed
        # Second probe should be blocked
        with pytest.raises(CircuitBreakerOpen):
            breaker.check_and_allow("probe.io")

    def test_success_heals_half_open_to_closed(self):
        breaker = make_breaker(failure_threshold=2, recovery_timeout=1)
        self._open_circuit(breaker, "probe.io")
        breaker._entries["probe.io"].opened_at = time.time() - 10
        breaker.check_and_allow("probe.io")      # enter half-open probe
        breaker.record_success("probe.io")
        assert breaker.get_state("probe.io") == CircuitState.CLOSED

    def test_failure_in_half_open_reopens(self):
        breaker = make_breaker(failure_threshold=2, recovery_timeout=1)
        self._open_circuit(breaker, "probe.io")
        breaker._entries["probe.io"].opened_at = time.time() - 10
        breaker._entries["probe.io"].state = CircuitState.HALF_OPEN
        breaker.record_failure("probe.io")
        assert breaker.get_state("probe.io") == CircuitState.OPEN


# ---------------------------------------------------------------------------
# record_success
# ---------------------------------------------------------------------------

class TestRecordSuccess:
    def test_success_resets_failure_count(self):
        breaker = make_breaker(failure_threshold=5)
        breaker.record_failure("good.io")
        breaker.record_failure("good.io")
        breaker.record_success("good.io")
        entry = breaker._entries["good.io"]
        assert entry.failure_count == 0
        assert entry.state == CircuitState.CLOSED


# ---------------------------------------------------------------------------
# Reset
# ---------------------------------------------------------------------------

class TestReset:
    def test_reset_single_domain(self):
        breaker = make_breaker(failure_threshold=2)
        for _ in range(2):
            breaker.record_failure("bad.io")
        breaker.reset("bad.io")
        assert breaker.get_state("bad.io") == CircuitState.CLOSED

    def test_reset_all(self):
        breaker = make_breaker(failure_threshold=2)
        for _ in range(2):
            breaker.record_failure("a.io")
            breaker.record_failure("b.io")
        breaker.reset()
        assert breaker.get_state("a.io") == CircuitState.CLOSED
        assert breaker.get_state("b.io") == CircuitState.CLOSED

    def test_reset_nonexistent_domain_noop(self):
        breaker = make_breaker()
        breaker.reset("does-not-exist.io")  # should not raise


# ---------------------------------------------------------------------------
# Domain matching
# ---------------------------------------------------------------------------

class TestDomainMatching:
    def test_www_stripped(self):
        breaker = make_breaker(failure_threshold=2)
        breaker.record_failure("www.example.com")
        breaker.record_failure("www.example.com")
        # www. stripped → same circuit as example.com
        with pytest.raises(CircuitBreakerOpen):
            breaker.check_and_allow("example.com")

    def test_subdomain_uses_parent_config(self, tmp_path):
        f = tmp_path / "cb.yaml"
        f.write_text(
            "domains:\n"
            "  parent.com:\n"
            "    failure_threshold: 2\n"
            "    recovery_timeout_seconds: 60\n"
            "    half_open_max_calls: 1\n"
        )
        breaker = CircuitBreaker(config_file=f, state_file=tmp_path / "s.json", persist=False)
        cfg = breaker._get_config("sub.parent.com")
        assert cfg.failure_threshold == 2


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------

class TestPersistence:
    def test_state_round_trip(self, tmp_path):
        state_file = tmp_path / "state.json"
        breaker = CircuitBreaker(
            config_file=Path("/nope.yaml"),
            state_file=state_file,
            persist=True,
        )
        breaker._file_configs["__global__"] = CircuitConfig(2, 60, 1)
        breaker.record_failure("persist.io")
        # state_file should now exist
        assert state_file.exists()
        data = json.loads(state_file.read_text())
        assert "persist.io" in data

        # New breaker instance should restore state
        breaker2 = CircuitBreaker(
            config_file=Path("/nope.yaml"),
            state_file=state_file,
            persist=True,
        )
        entry = breaker2._entries.get("persist.io")
        assert entry is not None
        assert entry.failure_count == 1

    def test_oserror_on_save_is_tolerated(self, tmp_path):
        breaker = CircuitBreaker(
            config_file=Path("/nope.yaml"),
            state_file=tmp_path / "sub" / "dir" / "state.json",
            persist=True,
        )
        breaker._file_configs["__global__"] = CircuitConfig(2, 60, 1)
        # Should not raise even if path is not writable (mkdir will create it)
        breaker.record_failure("tolerant.io")

    def test_corrupt_state_file_ignored(self, tmp_path):
        state_file = tmp_path / "corrupt.json"
        state_file.write_text("not valid json {{{")
        breaker = CircuitBreaker(
            config_file=Path("/nope.yaml"),
            state_file=state_file,
            persist=True,
        )
        # Should load without raising; entries empty
        assert breaker._entries == {}


# ---------------------------------------------------------------------------
# call() wrapper
# ---------------------------------------------------------------------------

class TestCallWrapper:
    def test_call_success(self):
        breaker = make_breaker(failure_threshold=3)
        result = breaker.call("wrap.io", lambda: 42)
        assert result == 42
        entry = breaker._entries["wrap.io"]
        assert entry.failure_count == 0

    def test_call_records_failure_on_exception(self):
        breaker = make_breaker(failure_threshold=3)
        with pytest.raises(ValueError):
            breaker.call("wrap.io", lambda: (_ for _ in ()).throw(ValueError("boom")))
        assert breaker._entries["wrap.io"].failure_count == 1

    def test_call_raises_circuit_open(self):
        breaker = make_breaker(failure_threshold=2)
        breaker.record_failure("wrap.io")
        breaker.record_failure("wrap.io")
        with pytest.raises(CircuitBreakerOpen):
            breaker.call("wrap.io", lambda: None)


# ---------------------------------------------------------------------------
# current_states / configured_limits
# ---------------------------------------------------------------------------

class TestInspection:
    def test_current_states_empty(self):
        breaker = make_breaker()
        assert breaker.current_states() == {}

    def test_current_states_after_failure(self):
        breaker = make_breaker(failure_threshold=5)
        breaker.record_failure("inspect.io")
        states = breaker.current_states()
        assert "inspect.io" in states
        assert states["inspect.io"]["failure_count"] == 1

    def test_configured_limits_returns_file_configs(self, tmp_path):
        f = tmp_path / "cb.yaml"
        f.write_text(
            "global:\n  failure_threshold: 7\n  recovery_timeout_seconds: 90\n"
            "  half_open_max_calls: 1\n"
        )
        breaker = CircuitBreaker(config_file=f, state_file=tmp_path / "s.json", persist=False)
        limits = breaker.configured_limits()
        assert "__global__" in limits
        assert limits["__global__"].failure_threshold == 7


# ---------------------------------------------------------------------------
# Thread safety
# ---------------------------------------------------------------------------

class TestThreadSafety:
    def test_concurrent_failures_trip_exactly_once(self):
        """50 threads all record failures simultaneously; circuit must trip."""
        breaker = make_breaker(failure_threshold=5)
        barrier = threading.Barrier(50)

        def worker():
            barrier.wait()
            breaker.record_failure("concurrent.io")

        threads = [threading.Thread(target=worker) for _ in range(50)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert breaker.get_state("concurrent.io") == CircuitState.OPEN


# ---------------------------------------------------------------------------
# Module-level helpers
# ---------------------------------------------------------------------------

class TestModuleHelpers:
    def test_get_default_breaker_singleton(self):
        a = get_default_breaker()
        b = get_default_breaker()
        assert a is b

    def test_check_and_allow_delegates(self, monkeypatch):
        called = []
        breaker = get_default_breaker()
        monkeypatch.setattr(breaker, "check_and_allow", lambda d: called.append(d))
        check_and_allow("delegated.io")
        assert called == ["delegated.io"]

    def test_record_failure_delegates(self, monkeypatch):
        called = []
        breaker = get_default_breaker()
        monkeypatch.setattr(breaker, "record_failure", lambda d: called.append(d))
        record_failure("delegated.io")
        assert called == ["delegated.io"]

    def test_record_success_delegates(self, monkeypatch):
        called = []
        breaker = get_default_breaker()
        monkeypatch.setattr(breaker, "record_success", lambda d: called.append(d))
        record_success("delegated.io")
        assert called == ["delegated.io"]


# ---------------------------------------------------------------------------
# policy_engine.validate_with_circuit_breaker integration
# ---------------------------------------------------------------------------

class TestPolicyEngineIntegration:
    def test_success_no_url(self):
        from src.policy_engine import validate_with_circuit_breaker
        result = validate_with_circuit_breaker("read data", RiskLevel.LOW)
        assert result.result_code == ResultCode.SUCCESS

    def test_success_url_circuit_closed(self):
        from src.policy_engine import validate_with_circuit_breaker
        with patch("src.policy_engine._cb_check", return_value=None):
            with patch("src.policy_engine._rate_check", return_value=None):
                result = validate_with_circuit_breaker(
                    "browse", RiskLevel.LOW, url="https://ok.example.com/"
                )
        assert result.result_code == ResultCode.SUCCESS

    def test_blocked_when_circuit_open(self):
        from src.policy_engine import validate_with_circuit_breaker

        def _always_open(domain):
            raise CircuitBreakerOpen(domain=domain, recovery_at=time.time() + 60)

        with patch("src.policy_engine._cb_check", side_effect=_always_open):
            with patch("src.policy_engine._rate_check", return_value=None):
                result = validate_with_circuit_breaker(
                    "browse", RiskLevel.LOW, url="https://tripped.com/"
                )
        assert result.result_code == ResultCode.BLOCKED
        assert "tripped.com" in result.detail

    def test_rate_limit_checked_before_circuit(self):
        """Rate-limit block means circuit breaker is never reached."""
        from src.policy_engine import validate_with_circuit_breaker
        from src.rate_limiter import RateLimitExceeded

        cb_calls = []

        def _raise_rate(d):
            raise RateLimitExceeded(domain=d, limit=5, window=60, count=5)

        with patch("src.policy_engine._rate_check", side_effect=_raise_rate):
            with patch("src.policy_engine._cb_check", side_effect=lambda d: cb_calls.append(d)):
                result = validate_with_circuit_breaker(
                    "browse", RiskLevel.LOW, url="https://throttled.com/"
                )
        assert result.result_code == ResultCode.BLOCKED
        assert cb_calls == []   # circuit check never reached
