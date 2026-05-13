"""Circuit Breaker — per-domain failure-state machine for Helix.

Phase 14 of 05-Execution-Roadmap.md.

Prevents cascading failures by fail-fast-ing requests to a domain that is
repeatedly returning errors.  Three states per domain:

  CLOSED    → normal; requests flow through; failures accumulate
  OPEN      → tripped; requests rejected immediately for ``recovery_timeout_s``
  HALF_OPEN → probe window; one test request is let through; success heals
              the circuit back to CLOSED, failure re-opens it

Config (in order of precedence)
---------------------------------
  1. ``configs/circuit_breaker.yaml``   per-domain + global defaults
  2. Environment variables              ``HELIX_CB_FAILURE_THRESHOLD``,
                                        ``HELIX_CB_RECOVERY_TIMEOUT``,
                                        ``HELIX_CB_HALF_OPEN_CALLS``
  3. Hard-coded defaults                5 failures / 60 s / 1 probe call

YAML schema
-----------
    global:
      failure_threshold: 5
      recovery_timeout_seconds: 60
      half_open_max_calls: 1

    domains:
      api.openai.com:
        failure_threshold: 3
        recovery_timeout_seconds: 30
        half_open_max_calls: 2

Persistence
-----------
Circuit state is optionally persisted to ``logs/circuit_breaker_state.json``
so that a tripped circuit survives a process restart.  Disable by setting
``HELIX_CB_PERSIST=false``.

Usage
-----
    from src.circuit_breaker import CircuitBreaker, CircuitBreakerOpen

    cb = CircuitBreaker()

    # Wrap a callable
    result = cb.call("example.com", requests.get, "https://example.com/api")

    # Or check + record manually
    if cb.is_available("example.com"):
        try:
            result = do_work()
            cb.record_success("example.com")
        except Exception:
            cb.record_failure("example.com")
            raise

CLI
---
    python -m src.circuit_breaker status         # show all circuit states
    python -m src.circuit_breaker reset          # reset all circuits to CLOSED
    python -m src.circuit_breaker reset <domain> # reset one domain
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from enum import Enum
from pathlib import Path
from typing import Any, Callable

import yaml  # type: ignore

_CONFIG_DIR   = Path(os.getenv("HELIX_CONFIG_DIR", "configs"))
_CONFIG_FILE  = _CONFIG_DIR / "circuit_breaker.yaml"
_LOG_DIR      = Path(os.getenv("HELIX_LOG_DIR", "logs"))
_STATE_FILE   = _LOG_DIR / "circuit_breaker_state.json"
_PERSIST      = os.getenv("HELIX_CB_PERSIST", "true").lower() not in ("false", "0", "no")

# Environment-variable defaults
_DEFAULT_FAILURE_THRESHOLD  = int(os.getenv("HELIX_CB_FAILURE_THRESHOLD", "5"))
_DEFAULT_RECOVERY_TIMEOUT   = int(os.getenv("HELIX_CB_RECOVERY_TIMEOUT",  "60"))
_DEFAULT_HALF_OPEN_CALLS    = int(os.getenv("HELIX_CB_HALF_OPEN_CALLS",   "1"))


# ---------------------------------------------------------------------------
# State and exceptions
# ---------------------------------------------------------------------------

class CircuitState(str, Enum):
    CLOSED    = "closed"
    OPEN      = "open"
    HALF_OPEN = "half_open"


class CircuitBreakerOpen(Exception):
    """Raised when a request is rejected because the circuit is OPEN.

    Attributes
    ----------
    domain          : str
    recovery_at     : float  — unix timestamp when the circuit may probe
    """

    def __init__(self, domain: str, recovery_at: float) -> None:
        self.domain       = domain
        self.recovery_at  = recovery_at
        remaining = max(0.0, recovery_at - time.time())
        super().__init__(
            f"Circuit open for '{domain}': retry after {remaining:.1f}s"
        )


# ---------------------------------------------------------------------------
# Per-domain config
# ---------------------------------------------------------------------------

class CircuitConfig:
    """Immutable configuration for one circuit."""

    def __init__(
        self,
        failure_threshold: int = _DEFAULT_FAILURE_THRESHOLD,
        recovery_timeout_s: int = _DEFAULT_RECOVERY_TIMEOUT,
        half_open_max_calls: int = _DEFAULT_HALF_OPEN_CALLS,
    ) -> None:
        if failure_threshold < 1:
            raise ValueError("failure_threshold must be >= 1")
        if recovery_timeout_s < 1:
            raise ValueError("recovery_timeout_s must be >= 1")
        if half_open_max_calls < 1:
            raise ValueError("half_open_max_calls must be >= 1")
        self.failure_threshold  = failure_threshold
        self.recovery_timeout_s = recovery_timeout_s
        self.half_open_max_calls = half_open_max_calls

    def __repr__(self) -> str:
        return (
            f"CircuitConfig(threshold={self.failure_threshold}, "
            f"timeout={self.recovery_timeout_s}s, "
            f"half_open_calls={self.half_open_max_calls})"
        )


def _load_config_file(path: Path = _CONFIG_FILE) -> dict[str, CircuitConfig]:
    """Parse circuit_breaker.yaml; return dict keyed by domain + '__global__'."""
    configs: dict[str, CircuitConfig] = {}
    if not path.exists():
        return configs
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (yaml.YAMLError, OSError):
        return configs

    def _parse(d: dict) -> CircuitConfig | None:
        try:
            return CircuitConfig(
                failure_threshold  = int(d.get("failure_threshold",  _DEFAULT_FAILURE_THRESHOLD)),
                recovery_timeout_s = int(d.get("recovery_timeout_seconds", _DEFAULT_RECOVERY_TIMEOUT)),
                half_open_max_calls= int(d.get("half_open_max_calls", _DEFAULT_HALF_OPEN_CALLS)),
            )
        except (ValueError, TypeError):
            return None

    if isinstance(data.get("global"), dict):
        cfg = _parse(data["global"])
        if cfg:
            configs["__global__"] = cfg

    for domain, raw in (data.get("domains") or {}).items():
        if not isinstance(raw, dict):
            continue
        cfg = _parse(raw)
        if cfg:
            configs[str(domain).lower()] = cfg

    return configs


# ---------------------------------------------------------------------------
# Per-domain state
# ---------------------------------------------------------------------------

class _CircuitEntry:
    """Mutable state for one domain's circuit."""

    __slots__ = (
        "state", "failure_count", "opened_at",
        "half_open_calls", "_lock",
    )

    def __init__(self) -> None:
        self.state            = CircuitState.CLOSED
        self.failure_count    = 0
        self.opened_at: float | None = None
        self.half_open_calls  = 0
        self._lock            = threading.Lock()

    def to_dict(self) -> dict:
        return {
            "state":          self.state.value,
            "failure_count":  self.failure_count,
            "opened_at":      self.opened_at,
            "half_open_calls": self.half_open_calls,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "_CircuitEntry":
        e = cls()
        e.state           = CircuitState(d.get("state", CircuitState.CLOSED))
        e.failure_count   = int(d.get("failure_count", 0))
        e.opened_at       = d.get("opened_at")
        e.half_open_calls = int(d.get("half_open_calls", 0))
        return e


# ---------------------------------------------------------------------------
# CircuitBreaker — public API
# ---------------------------------------------------------------------------

class CircuitBreaker:
    """Process-wide circuit breaker manager.

    Thread-safe.  Each domain gets its own ``_CircuitEntry`` + ``CircuitConfig``.
    """

    def __init__(
        self,
        config_file: Path = _CONFIG_FILE,
        state_file: Path  = _STATE_FILE,
        persist: bool     = _PERSIST,
    ) -> None:
        self._config_file = config_file
        self._state_file  = state_file
        self._persist     = persist
        self._file_configs: dict[str, CircuitConfig] = {}
        self._entries: dict[str, _CircuitEntry]      = {}
        self._lock = threading.Lock()
        self.reload()

    # ------------------------------------------------------------------
    # Configuration
    # ------------------------------------------------------------------

    def reload(self) -> None:
        """Re-read config file and restore persisted state."""
        with self._lock:
            self._file_configs = _load_config_file(self._config_file)
            self._entries = {}
            if self._persist:
                self._load_state_locked()

    def _get_config(self, domain: str) -> CircuitConfig:
        domain_l = domain.lower()
        if domain_l in self._file_configs:
            return self._file_configs[domain_l]
        # Subdomain suffix match
        for key, cfg in self._file_configs.items():
            if key not in ("__global__",) and domain_l.endswith("." + key):
                return cfg
        # Fall back to global override or defaults
        return self._file_configs.get("__global__", CircuitConfig())

    def _entry(self, domain: str) -> _CircuitEntry:
        """Get or create the _CircuitEntry for *domain* (must hold self._lock)."""
        if domain not in self._entries:
            self._entries[domain] = _CircuitEntry()
        return self._entries[domain]

    # ------------------------------------------------------------------
    # Core state machine
    # ------------------------------------------------------------------

    def is_available(self, domain: str) -> bool:
        """Return True if the domain circuit will accept a request right now."""
        domain_l = domain.lower().removeprefix("www.")
        with self._lock:
            entry  = self._entry(domain_l)
            config = self._get_config(domain_l)
        with entry._lock:
            return self._check_availability(entry, config)

    def _check_availability(self, entry: _CircuitEntry, config: CircuitConfig) -> bool:
        """Evaluate availability; may transition OPEN → HALF_OPEN."""
        if entry.state == CircuitState.CLOSED:
            return True
        if entry.state == CircuitState.OPEN:
            if entry.opened_at and (time.time() - entry.opened_at) >= config.recovery_timeout_s:
                entry.state = CircuitState.HALF_OPEN
                entry.half_open_calls = 0
                return True
            return False
        # HALF_OPEN
        return entry.half_open_calls < config.half_open_max_calls

    def check_and_allow(self, domain: str) -> None:
        """Raise ``CircuitBreakerOpen`` if the circuit rejects this request.

        If HALF_OPEN and under the probe cap, increments the probe counter.
        """
        domain_l = domain.lower().removeprefix("www.")
        with self._lock:
            entry  = self._entry(domain_l)
            config = self._get_config(domain_l)

        with entry._lock:
            available = self._check_availability(entry, config)
            if not available:
                recovery_at = (entry.opened_at or time.time()) + config.recovery_timeout_s
                raise CircuitBreakerOpen(domain=domain_l, recovery_at=recovery_at)
            if entry.state == CircuitState.HALF_OPEN:
                entry.half_open_calls += 1

    def record_success(self, domain: str) -> None:
        """Record a successful call; heals HALF_OPEN → CLOSED."""
        domain_l = domain.lower().removeprefix("www.")
        with self._lock:
            entry = self._entry(domain_l)
        with entry._lock:
            if entry.state in (CircuitState.HALF_OPEN, CircuitState.CLOSED):
                entry.state         = CircuitState.CLOSED
                entry.failure_count = 0
                entry.opened_at     = None
                entry.half_open_calls = 0
        if self._persist:
            self._save_state()

    def record_failure(self, domain: str) -> None:
        """Record a failed call; may trip CLOSED → OPEN or HALF_OPEN → OPEN."""
        domain_l = domain.lower().removeprefix("www.")
        with self._lock:
            entry  = self._entry(domain_l)
            config = self._get_config(domain_l)

        with entry._lock:
            if entry.state == CircuitState.OPEN:
                return  # already open; ignore further failures
            entry.failure_count += 1
            if entry.state == CircuitState.HALF_OPEN or entry.failure_count >= config.failure_threshold:
                entry.state     = CircuitState.OPEN
                entry.opened_at = time.time()
                entry.half_open_calls = 0
        if self._persist:
            self._save_state()

    def call(self, domain: str, fn: Callable, *args: Any, **kwargs: Any) -> Any:
        """Wrap *fn* with circuit-breaker semantics for *domain*.

        Raises ``CircuitBreakerOpen`` if the circuit is OPEN.
        On ``Exception`` from *fn*, records failure and re-raises.
        On success, records success and returns the result.
        """
        self.check_and_allow(domain)
        try:
            result = fn(*args, **kwargs)
            self.record_success(domain)
            return result
        except CircuitBreakerOpen:
            raise
        except Exception:
            self.record_failure(domain)
            raise

    # ------------------------------------------------------------------
    # Inspection helpers
    # ------------------------------------------------------------------

    def get_state(self, domain: str) -> CircuitState:
        domain_l = domain.lower().removeprefix("www.")
        with self._lock:
            entry  = self._entry(domain_l)
            config = self._get_config(domain_l)
        with entry._lock:
            # May transition OPEN → HALF_OPEN on inspection
            self._check_availability(entry, config)
            return entry.state

    def current_states(self) -> dict[str, dict]:
        """Return a snapshot of all tracked domain states."""
        with self._lock:
            keys = list(self._entries.keys())
        result = {}
        for k in keys:
            entry = self._entries[k]
            with entry._lock:
                result[k] = {
                    "state":         entry.state.value,
                    "failure_count": entry.failure_count,
                    "opened_at":     entry.opened_at,
                }
        return result

    def configured_limits(self) -> dict[str, CircuitConfig]:
        with self._lock:
            return dict(self._file_configs)

    # ------------------------------------------------------------------
    # Reset
    # ------------------------------------------------------------------

    def reset(self, domain: str | None = None) -> None:
        """Reset one domain (or all) back to CLOSED with zero counts."""
        with self._lock:
            if domain is None:
                for entry in self._entries.values():
                    with entry._lock:
                        entry.state         = CircuitState.CLOSED
                        entry.failure_count = 0
                        entry.opened_at     = None
                        entry.half_open_calls = 0
            else:
                domain_l = domain.lower().removeprefix("www.")
                if domain_l in self._entries:
                    entry = self._entries[domain_l]
                    with entry._lock:
                        entry.state         = CircuitState.CLOSED
                        entry.failure_count = 0
                        entry.opened_at     = None
                        entry.half_open_calls = 0
        if self._persist:
            self._save_state()

    # ------------------------------------------------------------------
    # State persistence
    # ------------------------------------------------------------------

    def _save_state(self) -> None:
        """Write circuit state to JSON (best-effort)."""
        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            with self._lock:
                data = {k: e.to_dict() for k, e in self._entries.items()}
            self._state_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except OSError:
            pass

    def _load_state_locked(self) -> None:
        """Restore state from JSON file (must hold self._lock)."""
        if not self._state_file.exists():
            return
        try:
            data = json.loads(self._state_file.read_text(encoding="utf-8"))
            for domain, d in data.items():
                self._entries[domain] = _CircuitEntry.from_dict(d)
        except (OSError, json.JSONDecodeError, KeyError, ValueError):
            pass


# ---------------------------------------------------------------------------
# Module-level default instance
# ---------------------------------------------------------------------------

_default_breaker: CircuitBreaker | None = None
_default_lock = threading.Lock()


def get_default_breaker() -> CircuitBreaker:
    """Return (and lazily create) the process-wide default ``CircuitBreaker``."""
    global _default_breaker
    with _default_lock:
        if _default_breaker is None:
            _default_breaker = CircuitBreaker()
    return _default_breaker


def check_and_allow(domain: str) -> None:
    """Module-level convenience wrapper — raises ``CircuitBreakerOpen`` if tripped."""
    get_default_breaker().check_and_allow(domain)


def record_success(domain: str) -> None:
    """Module-level convenience wrapper."""
    get_default_breaker().record_success(domain)


def record_failure(domain: str) -> None:
    """Module-level convenience wrapper."""
    get_default_breaker().record_failure(domain)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Helix circuit breaker status")
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("status", help="Show current circuit states")
    reset_p = sub.add_parser("reset",  help="Reset circuit(s) to CLOSED")
    reset_p.add_argument("domain", nargs="?", default=None, help="Domain to reset (omit for all)")
    sub.add_parser("limits", help="Show configured thresholds per domain")

    args = parser.parse_args()
    breaker = get_default_breaker()

    if args.cmd == "status":
        states = breaker.current_states()
        if not states:
            print("No circuits tracked yet.")
        else:
            print(f"{'DOMAIN':<30}  {'STATE':<10}  {'FAILURES':>8}  {'OPENED AT'}")
            print("-" * 72)
            for domain, info in sorted(states.items()):
                opened = (
                    time.strftime("%H:%M:%S", time.localtime(info["opened_at"]))
                    if info["opened_at"] else "-"
                )
                print(f"  {domain:<28}  {info['state']:<10}  {info['failure_count']:>8}  {opened}")

    elif args.cmd == "reset":
        breaker.reset(getattr(args, "domain", None))
        target = getattr(args, "domain", None) or "all circuits"
        print(f"Reset {target} to CLOSED.")

    elif args.cmd == "limits":
        limits = breaker.configured_limits()
        if not limits:
            print("No per-domain config loaded (using env/default values).")
        else:
            print(f"{'DOMAIN':<30}  {'THRESHOLD':>9}  {'TIMEOUT (s)':>11}  {'HALF-OPEN':>9}")
            print("-" * 72)
            for domain, cfg in sorted(limits.items()):
                print(f"  {domain:<28}  {cfg.failure_threshold:>9}  "
                      f"{cfg.recovery_timeout_s:>11}  {cfg.half_open_max_calls:>9}")

    else:
        parser.print_help()
        sys.exit(1)
