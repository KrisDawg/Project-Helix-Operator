"""Policy engine — validates steps before execution.

Rules (from 04-Safety-and-Governance.md):
- HIGH-risk actions always require explicit human approval.
- Payments, legal submissions, account deletion are unconditionally HIGH.
- Domains not on the allowlist are unconditionally HIGH.
- Direct shell commands outside the allowlist are denied entirely.
"""
from __future__ import annotations

import os
from urllib.parse import urlparse

from dotenv import load_dotenv

from src.schema import ActionResult, ResultCode, RiskLevel
from src.rate_limiter import RateLimitExceeded, check_and_record as _rate_check
from src.circuit_breaker import CircuitBreakerOpen, check_and_allow as _cb_check

load_dotenv()

# Domains explicitly permitted for browser automation.
_RAW_DOMAINS = os.getenv("HELIX_ALLOWED_DOMAINS", "")
ALLOWED_DOMAINS: set[str] = (
    {d.strip().lower() for d in _RAW_DOMAINS.split(",") if d.strip()}
    if _RAW_DOMAINS
    else set()
)

# Keywords that unconditionally escalate a step to HIGH risk.
_HIGH_RISK_KEYWORDS = frozenset(
    ["payment", "pay", "legal", "submit", "delete account", "account deletion"]
)

# Subset of HIGH-risk keywords requiring TWO sequential human approvals
# (04-Safety-and-Governance.md: "payments, legal submission, account deletion").
_TWO_STEP_KEYWORDS = frozenset(
    ["payment", "pay", "legal", "delete account", "account deletion"]
)

# Shell commands that are explicitly allowed.
ALLOWED_SHELL_COMMANDS: frozenset[str] = frozenset(
    ["python", "pip", "pytest", "playwright"]
)

REQUIRE_APPROVAL: bool = os.getenv("HELIX_REQUIRE_APPROVAL", "true").lower() != "false"


class PolicyViolation(Exception):
    """Raised when a step is denied outright (not just gated)."""


def classify_risk(action: str, url: str | None = None) -> RiskLevel:
    """Return the risk level for a proposed action description."""
    action_lower = action.lower()

    if any(kw in action_lower for kw in _HIGH_RISK_KEYWORDS):
        return RiskLevel.HIGH

    if url:
        domain = urlparse(url).hostname or ""
        domain = domain.lower().removeprefix("www.")
        if ALLOWED_DOMAINS and domain not in ALLOWED_DOMAINS:
            return RiskLevel.HIGH

    return RiskLevel.LOW


def requires_two_step_approval(action: str) -> bool:
    """Return True if this action needs two sequential human approvals."""
    action_lower = action.lower()
    return any(kw in action_lower for kw in _TWO_STEP_KEYWORDS)


def validate(
    action: str,
    risk_level: RiskLevel,
    actor: str = "planner",
    tool: str = "policy-engine",
    second_approval_granted: bool = False,
) -> ActionResult:
    """Check whether a step may proceed.

    Returns an ActionResult with:
    - SUCCESS                  → execute
    - BLOCKED                  → denied, do not execute
    - PENDING_APPROVAL         → pause, surface to human operator (first gate)
    - PENDING_SECOND_APPROVAL  → first gate passed, second operator approval needed
    """
    if risk_level == RiskLevel.HIGH and REQUIRE_APPROVAL:
        if requires_two_step_approval(action) and not second_approval_granted:
            return ActionResult(
                actor=actor,
                action=action,
                tool=tool,
                risk_level=risk_level,
                result_code=ResultCode.PENDING_APPROVAL,
                detail=(
                    "Two-step approval required. "
                    "Grant first approval with: python -m src.runner approve <job_id>"
                ),
            )
        if requires_two_step_approval(action) and second_approval_granted:
            return ActionResult(
                actor=actor,
                action=action,
                tool=tool,
                risk_level=risk_level,
                result_code=ResultCode.PENDING_SECOND_APPROVAL,
                detail=(
                    "First approval recorded. "
                    "A second operator must confirm with: python -m src.runner confirm <job_id>"
                ),
            )
        # Single-step HIGH-risk: block if not yet approved, pass through if approved.
        if not second_approval_granted:
            return ActionResult(
                actor=actor,
                action=action,
                tool=tool,
                risk_level=risk_level,
                result_code=ResultCode.PENDING_APPROVAL,
                detail="High-risk action requires explicit human approval before execution.",
            )
        # Approval already granted for single-step — fall through to SUCCESS below.

    return ActionResult(
        actor=actor,
        action=action,
        tool=tool,
        risk_level=risk_level,
        result_code=ResultCode.SUCCESS,
        detail="Policy check passed.",
    )


def validate_with_rate_limit(
    action: str,
    risk_level: RiskLevel,
    url: str | None = None,
    actor: str = "planner",
    tool: str = "policy-engine",
    second_approval_granted: bool = False,
) -> ActionResult:
    """Like ``validate`` but also enforces per-domain rate limits when *url* is given.

    Returns a BLOCKED result with ``detail`` explaining the rate limit if the
    domain (or global) cap is exhausted.  All other semantics are identical to
    ``validate``.
    """
    result = validate(action, risk_level, actor=actor, tool=tool,
                      second_approval_granted=second_approval_granted)
    if result.result_code != ResultCode.SUCCESS:
        return result

    if url:
        from urllib.parse import urlparse as _urlparse
        domain = (_urlparse(url).hostname or "").lower().removeprefix("www.")
        if domain:
            try:
                _rate_check(domain)
            except RateLimitExceeded as exc:
                return ActionResult(
                    actor=actor,
                    action=action,
                    tool=tool,
                    risk_level=risk_level,
                    result_code=ResultCode.BLOCKED,
                    detail=str(exc),
                )
    return result


def validate_shell_command(command: str) -> None:
    """Raise PolicyViolation if the command is not on the allowlist."""
    base = command.strip().split()[0].lower() if command.strip() else ""
    if base not in ALLOWED_SHELL_COMMANDS:
        raise PolicyViolation(
            f"Shell command '{base}' is not on the allowlist. "
            f"Allowed: {sorted(ALLOWED_SHELL_COMMANDS)}"
        )


def validate_with_circuit_breaker(
    action: str,
    risk_level: RiskLevel,
    url: str | None = None,
    actor: str = "planner",
    tool: str = "policy-engine",
    second_approval_granted: bool = False,
) -> ActionResult:
    """Like ``validate_with_rate_limit`` but also checks the circuit breaker.

    Evaluation order:
      1. Policy approval gates (HIGH-risk, two-step)
      2. Rate limiter (per-domain + global window)
      3. Circuit breaker (fail-fast when domain is repeatedly broken)

    Returns BLOCKED if either the rate limit or the circuit breaker fires.
    """
    result = validate_with_rate_limit(
        action, risk_level, url=url, actor=actor, tool=tool,
        second_approval_granted=second_approval_granted,
    )
    if result.result_code != ResultCode.SUCCESS:
        return result

    if url:
        from urllib.parse import urlparse as _urlparse
        domain = (_urlparse(url).hostname or "").lower().removeprefix("www.")
        if domain:
            try:
                _cb_check(domain)
            except CircuitBreakerOpen as exc:
                return ActionResult(
                    actor=actor,
                    action=action,
                    tool=tool,
                    risk_level=risk_level,
                    result_code=ResultCode.BLOCKED,
                    detail=str(exc),
                )
    return result
