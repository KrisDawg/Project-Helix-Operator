"""Unit tests for the ActionResult schema."""
from datetime import timezone

from src.schema import ActionResult, ResultCode, RiskLevel


def _make(**kwargs) -> ActionResult:
    defaults = dict(
        actor="test",
        action="test action",
        tool="test-tool",
        risk_level=RiskLevel.LOW,
        result_code=ResultCode.SUCCESS,
    )
    defaults.update(kwargs)
    return ActionResult(**defaults)


class TestActionResult:
    def test_succeeded_true_on_success(self):
        assert _make(result_code=ResultCode.SUCCESS).succeeded()

    def test_succeeded_false_on_failure(self):
        assert not _make(result_code=ResultCode.FAILURE).succeeded()

    def test_failed_true_on_failure(self):
        assert _make(result_code=ResultCode.FAILURE).failed()

    def test_timestamp_is_utc(self):
        r = _make()
        assert r.timestamp.tzinfo == timezone.utc

    def test_round_trip_json(self):
        r = _make(detail="hello", evidence_path="logs/x.png")
        restored = ActionResult.model_validate_json(r.model_dump_json())
        assert restored.detail == "hello"
        assert restored.evidence_path == "logs/x.png"
