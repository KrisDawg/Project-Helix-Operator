"""Rate Limiter — per-domain and global request throttling for Helix.

Phase 13 of 05-Execution-Roadmap.md.

Prevents runaway execution by enforcing a sliding-window request cap per
domain and an optional global cap across all domains.  Thread-safe; suitable
for multi-threaded job queue workers.

Limits are loaded (in order of precedence) from:
  1. ``configs/rate_limits.yaml``          — per-domain overrides
  2. Environment variables                 — ``HELIX_RATE_DEFAULT_REQUESTS``,
                                            ``HELIX_RATE_DEFAULT_WINDOW``
  3. Hard-coded defaults                   — 60 req / 60 s per domain,
                                            300 req / 60 s global

Rate limit config schema (YAML)
--------------------------------
    global:
      max_requests: 200
      window_seconds: 60

    domains:
      example.com:
        max_requests: 10
        window_seconds: 60
      api.openai.com:
        max_requests: 20
        window_seconds: 60

Usage
-----
    from src.rate_limiter import RateLimiter, RateLimitExceeded

    limiter = RateLimiter()
    try:
        limiter.check_and_record("example.com")
    except RateLimitExceeded as exc:
        print(f"Throttled: {exc}")

    # Reset all counters (e.g. for testing)
    limiter.reset()

    # Get current window counts
    counts = limiter.current_counts()

CLI
---
    python -m src.rate_limiter status         # show current window counts
    python -m src.rate_limiter reset          # clear all window counters
    python -m src.rate_limiter limits         # show configured limits
"""
from __future__ import annotations

import os
import sys
import threading
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml  # type: ignore

_CONFIG_DIR   = Path(os.getenv("HELIX_CONFIG_DIR", "configs"))
_LIMITS_FILE  = _CONFIG_DIR / "rate_limits.yaml"

# Environment-variable defaults
_DEFAULT_REQUESTS = int(os.getenv("HELIX_RATE_DEFAULT_REQUESTS", "60"))
_DEFAULT_WINDOW   = int(os.getenv("HELIX_RATE_DEFAULT_WINDOW",   "60"))
_GLOBAL_REQUESTS  = int(os.getenv("HELIX_RATE_GLOBAL_REQUESTS",  "300"))
_GLOBAL_WINDOW    = int(os.getenv("HELIX_RATE_GLOBAL_WINDOW",    "60"))

_GLOBAL_KEY = "__global__"


# ---------------------------------------------------------------------------
# Exception
# ---------------------------------------------------------------------------

class RateLimitExceeded(Exception):
    """Raised when a domain (or the global cap) is at capacity.

    Attributes
    ----------
    domain : str
    limit  : int   — max_requests for this window
    window : int   — window_seconds
    count  : int   — current request count in the window
    """

    def __init__(self, domain: str, limit: int, window: int, count: int) -> None:
        self.domain = domain
        self.limit  = limit
        self.window = window
        self.count  = count
        super().__init__(
            f"Rate limit exceeded for '{domain}': "
            f"{count}/{limit} requests in the last {window}s"
        )


# ---------------------------------------------------------------------------
# Limit config
# ---------------------------------------------------------------------------

class DomainLimit:
    """Immutable limit configuration for one domain (or global)."""

    def __init__(self, max_requests: int, window_seconds: int) -> None:
        if max_requests < 1:
            raise ValueError("max_requests must be >= 1")
        if window_seconds < 1:
            raise ValueError("window_seconds must be >= 1")
        self.max_requests  = max_requests
        self.window_seconds = window_seconds

    def __repr__(self) -> str:
        return f"DomainLimit(max={self.max_requests}, window={self.window_seconds}s)"


def _load_limits_file(path: Path = _LIMITS_FILE) -> dict[str, DomainLimit]:
    """Parse rate_limits.yaml; return a dict keyed by domain name + _GLOBAL_KEY."""
    limits: dict[str, DomainLimit] = {}
    if not path.exists():
        return limits
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (yaml.YAMLError, OSError):
        return limits

    # Global override
    if isinstance(data.get("global"), dict):
        g = data["global"]
        try:
            limits[_GLOBAL_KEY] = DomainLimit(
                max_requests=int(g.get("max_requests", _GLOBAL_REQUESTS)),
                window_seconds=int(g.get("window_seconds", _GLOBAL_WINDOW)),
            )
        except (ValueError, TypeError):
            pass

    # Per-domain overrides
    for domain, cfg in (data.get("domains") or {}).items():
        if not isinstance(cfg, dict):
            continue
        try:
            limits[str(domain).lower()] = DomainLimit(
                max_requests=int(cfg.get("max_requests", _DEFAULT_REQUESTS)),
                window_seconds=int(cfg.get("window_seconds", _DEFAULT_WINDOW)),
            )
        except (ValueError, TypeError):
            pass

    return limits


# ---------------------------------------------------------------------------
# Sliding-window counter
# ---------------------------------------------------------------------------

class _SlidingWindow:
    """Thread-safe sliding-window counter using a deque of timestamps."""

    def __init__(self, limit: DomainLimit) -> None:
        self._limit    = limit
        self._lock     = threading.Lock()
        self._timestamps: deque[float] = deque()

    def _purge_old(self, now: float) -> None:
        cutoff = now - self._limit.window_seconds
        while self._timestamps and self._timestamps[0] <= cutoff:
            self._timestamps.popleft()

    @property
    def limit(self) -> DomainLimit:
        return self._limit

    def count(self) -> int:
        """Return current in-window request count (does not record)."""
        now = datetime.now(timezone.utc).timestamp()
        with self._lock:
            self._purge_old(now)
            return len(self._timestamps)

    def check_and_record(self) -> int:
        """Increment counter if under limit; raise ``RateLimitExceeded`` otherwise.

        Returns the new count after recording.
        """
        now = datetime.now(timezone.utc).timestamp()
        with self._lock:
            self._purge_old(now)
            current = len(self._timestamps)
            if current >= self._limit.max_requests:
                raise RateLimitExceeded(
                    domain="",   # filled in by caller
                    limit=self._limit.max_requests,
                    window=self._limit.window_seconds,
                    count=current,
                )
            self._timestamps.append(now)
            return len(self._timestamps)

    def reset(self) -> None:
        with self._lock:
            self._timestamps.clear()


# ---------------------------------------------------------------------------
# RateLimiter — public API
# ---------------------------------------------------------------------------

class RateLimiter:
    """Singleton-friendly rate limiter.

    One ``_SlidingWindow`` per domain + one global window.  Limits are loaded
    from ``configs/rate_limits.yaml`` on construction; call ``reload()`` to
    re-read the file at runtime.
    """

    def __init__(self, limits_file: Path = _LIMITS_FILE) -> None:
        self._limits_file = limits_file
        self._file_limits: dict[str, DomainLimit] = {}
        self._windows: dict[str, _SlidingWindow] = {}
        self._lock = threading.Lock()
        self.reload()

    def reload(self) -> None:
        """Re-read ``limits_file`` and reset all counters."""
        with self._lock:
            self._file_limits = _load_limits_file(self._limits_file)
            self._windows.clear()

    def _get_limit(self, domain: str) -> DomainLimit:
        """Return the effective DomainLimit for *domain* (file → env default)."""
        domain_l = domain.lower()
        # Exact match
        if domain_l in self._file_limits:
            return self._file_limits[domain_l]
        # Subdomain match: check if any configured key is a suffix
        for key, lim in self._file_limits.items():
            if key != _GLOBAL_KEY and domain_l.endswith("." + key):
                return lim
        return DomainLimit(_DEFAULT_REQUESTS, _DEFAULT_WINDOW)

    def _get_global_limit(self) -> DomainLimit:
        return self._file_limits.get(
            _GLOBAL_KEY,
            DomainLimit(_GLOBAL_REQUESTS, _GLOBAL_WINDOW),
        )

    def _window_for(self, key: str, limit: DomainLimit) -> _SlidingWindow:
        """Get or create a sliding window for *key* under the lock."""
        if key not in self._windows:
            self._windows[key] = _SlidingWindow(limit)
        return self._windows[key]

    def check_and_record(self, domain: str) -> None:
        """Verify *domain* is within its rate limit and record the request.

        Raises ``RateLimitExceeded`` if the per-domain OR global limit is
        exceeded.  Both windows are checked atomically: if the global window
        would be exceeded the domain window is NOT incremented.
        """
        domain_l = domain.lower().removeprefix("www.")

        with self._lock:
            d_limit = self._get_limit(domain_l)
            g_limit = self._get_global_limit()
            d_win   = self._window_for(domain_l, d_limit)
            g_win   = self._window_for(_GLOBAL_KEY, g_limit)

        # Check domain window
        try:
            d_win.check_and_record()
        except RateLimitExceeded as exc:
            exc.domain = domain_l
            raise

        # Check global window (compensate if global is breached)
        try:
            g_win.check_and_record()
        except RateLimitExceeded as exc:
            # Roll back the domain increment
            with d_win._lock:
                if d_win._timestamps:
                    d_win._timestamps.pop()
            exc.domain = _GLOBAL_KEY
            raise

    def reset(self, domain: str | None = None) -> None:
        """Reset window(s).  If *domain* is None, resets all counters."""
        with self._lock:
            if domain is None:
                for w in self._windows.values():
                    w.reset()
            else:
                key = domain.lower().removeprefix("www.")
                if key in self._windows:
                    self._windows[key].reset()

    def current_counts(self) -> dict[str, int]:
        """Return a snapshot of current in-window counts, keyed by domain."""
        with self._lock:
            keys = list(self._windows.keys())
        return {k: self._windows[k].count() for k in keys}

    def configured_limits(self) -> dict[str, DomainLimit]:
        """Return the full map of configured limits (file + defaults placeholder)."""
        with self._lock:
            result = {_GLOBAL_KEY: self._get_global_limit()}
            for key, lim in self._file_limits.items():
                if key != _GLOBAL_KEY:
                    result[key] = lim
        return result


# ---------------------------------------------------------------------------
# Module-level default instance
# ---------------------------------------------------------------------------

_default_limiter: RateLimiter | None = None
_default_lock = threading.Lock()


def get_default_limiter() -> RateLimiter:
    """Return (and lazily create) the process-wide default ``RateLimiter``."""
    global _default_limiter
    with _default_lock:
        if _default_limiter is None:
            _default_limiter = RateLimiter()
    return _default_limiter


def check_and_record(domain: str) -> None:
    """Convenience wrapper around the default limiter's ``check_and_record``."""
    get_default_limiter().check_and_record(domain)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Helix rate limiter status")
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("status", help="Show current in-window request counts")
    sub.add_parser("reset",  help="Clear all sliding-window counters")
    sub.add_parser("limits", help="Show configured limits")

    args = parser.parse_args()

    limiter = get_default_limiter()

    if args.cmd == "status":
        counts = limiter.current_counts()
        if not counts:
            print("No requests recorded in any window.")
        else:
            print(f"{'DOMAIN':<30}  {'REQUESTS (in window)'}")
            print("-" * 55)
            for domain, count in sorted(counts.items()):
                print(f"  {domain:<28}  {count}")

    elif args.cmd == "reset":
        limiter.reset()
        print("All rate-limit counters cleared.")

    elif args.cmd == "limits":
        limits = limiter.configured_limits()
        print(f"{'DOMAIN':<30}  {'MAX':>6}  {'WINDOW (s)':>10}")
        print("-" * 55)
        for domain, lim in sorted(limits.items()):
            print(f"  {domain:<28}  {lim.max_requests:>6}  {lim.window_seconds:>10}")

    else:
        parser.print_help()
        sys.exit(1)
