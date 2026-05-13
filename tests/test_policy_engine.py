"""Unit tests for the policy engine."""
import pytest

from src.policy_engine import (
    ALLOWED_SHELL_COMMANDS,
    PolicyViolation,
    classify_risk,
    validate,
    validate_shell_command,
)
from src.schema import ResultCode, RiskLevel


class TestClassifyRisk:
    def test_low_risk_by_default(self):
        assert classify_risk("navigate to example.com") == RiskLevel.LOW

    def test_payment_keyword_is_high(self):
        assert classify_risk("submit payment for order") == RiskLevel.HIGH

    def test_legal_keyword_is_high(self):
        assert classify_risk("legal submission completed") == RiskLevel.HIGH

    def test_delete_account_is_high(self):
        assert classify_risk("delete account permanently") == RiskLevel.HIGH

    def test_unknown_domain_is_high_when_allowlist_set(self, monkeypatch):
        import src.policy_engine as pe
        monkeypatch.setattr(pe, "ALLOWED_DOMAINS", {"myapp.local"})
        assert classify_risk("navigate", url="https://evil.com") == RiskLevel.HIGH

    def test_allowed_domain_is_low(self, monkeypatch):
        import src.policy_engine as pe
        monkeypatch.setattr(pe, "ALLOWED_DOMAINS", {"example.com"})
        assert classify_risk("navigate", url="https://example.com/page") == RiskLevel.LOW

    def test_empty_allowlist_skips_domain_check(self):
        assert classify_risk("navigate", url="https://anything.io") == RiskLevel.LOW


class TestValidate:
    def test_low_risk_passes(self):
        result = validate("navigate", RiskLevel.LOW)
        assert result.result_code == ResultCode.SUCCESS

    def test_high_risk_requires_approval_when_enabled(self, monkeypatch):
        import src.policy_engine as pe
        monkeypatch.setattr(pe, "REQUIRE_APPROVAL", True)
        result = validate("delete account", RiskLevel.HIGH)
        assert result.result_code == ResultCode.PENDING_APPROVAL

    def test_high_risk_passes_when_approval_disabled(self, monkeypatch):
        import src.policy_engine as pe
        monkeypatch.setattr(pe, "REQUIRE_APPROVAL", False)
        result = validate("delete account", RiskLevel.HIGH)
        assert result.result_code == ResultCode.SUCCESS


class TestValidateShellCommand:
    def test_allowed_command_passes(self):
        validate_shell_command("python --version")  # should not raise

    def test_denied_command_raises(self):
        with pytest.raises(PolicyViolation):
            validate_shell_command("rm -rf /")

    def test_empty_command_raises(self):
        with pytest.raises(PolicyViolation):
            validate_shell_command("")
