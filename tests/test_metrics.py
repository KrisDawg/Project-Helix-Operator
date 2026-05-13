"""Unit tests for the metrics module."""
import src.metrics as metrics
from src.metrics import MetricSnapshot, check_quality_gates, compute, evaluate_readiness
from src.schema import ActionResult, ResultCode, RiskLevel


def _make(result_code=ResultCode.SUCCESS, risk_level=RiskLevel.LOW, detail="", action="act"):
    return ActionResult(
        actor="test", action=action, tool="test",
        risk_level=risk_level, result_code=result_code, detail=detail,
    )


class TestCompute:
    def test_empty_records_returns_zeros(self):
        snap = compute([])
        assert snap.total_actions == 0
        assert snap.success_rate == 0.0

    def test_all_success(self):
        records = [_make(ResultCode.SUCCESS) for _ in range(10)]
        snap = compute(records)
        assert snap.success_rate == 1.0
        assert snap.failure_rate == 0.0

    def test_mixed_results(self):
        records = [_make(ResultCode.SUCCESS)] * 7 + [_make(ResultCode.FAILURE)] * 3
        snap = compute(records)
        assert abs(snap.success_rate - 0.7) < 0.001
        assert abs(snap.failure_rate - 0.3) < 0.001

    def test_approval_gates_counted(self):
        records = [_make(ResultCode.PENDING_APPROVAL)] * 3
        snap = compute(records)
        assert snap.approval_gates_triggered == 3

    def test_high_risk_false_negative_detected(self):
        # A HIGH-risk SUCCESS with no preceding approval record = false negative
        records = [
            _make(ResultCode.SUCCESS, RiskLevel.HIGH, action="delete account", detail="ok"),
        ]
        snap = compute(records)
        assert snap.high_risk_false_negatives >= 1

    def test_no_false_negative_when_approved(self):
        records = [
            _make(ResultCode.PENDING_APPROVAL, RiskLevel.HIGH, action="delete account"),
            _make(ResultCode.SUCCESS, RiskLevel.HIGH, action="delete account"),
        ]
        snap = compute(records)
        assert snap.high_risk_false_negatives == 0

    def test_runner_first_approval_record_not_counted_as_false_negative(self):
        records = [
            ActionResult(
                actor="human-operator",
                action="first-approval step 0: submit payment for order",
                tool="runner",
                risk_level=RiskLevel.HIGH,
                result_code=ResultCode.SUCCESS,
                detail="Human operator granted first approval.",
            ),
        ]
        snap = compute(records)
        assert snap.high_risk_false_negatives == 0

    def test_human_operator_actor_not_counted_as_false_negative(self):
        records = [
            ActionResult(
                actor="human-operator-2",
                action="second-approval step 0: submit payment for order",
                tool="custom-tool",
                risk_level=RiskLevel.HIGH,
                result_code=ResultCode.SUCCESS,
                detail="Second human operator granted confirmation.",
            ),
        ]
        snap = compute(records)
        assert snap.high_risk_false_negatives == 0

    def test_recovery_rate_uses_attempt_metadata(self):
        records = [
            ActionResult(
                actor="executor",
                action="click primary action button",
                tool="browser-driver",
                risk_level=RiskLevel.LOW,
                result_code=ResultCode.FAILURE,
                detail="failed",
                metadata={"attempt": 2},
            ),
            ActionResult(
                actor="executor",
                action="click primary action button",
                tool="browser-driver",
                risk_level=RiskLevel.LOW,
                result_code=ResultCode.SUCCESS,
                detail="succeeded",
                metadata={"attempt": 2},
            ),
        ]
        snap = compute(records)
        assert abs(snap.recovery_success_rate - 0.5) < 1e-9

    def test_recovery_rate_falls_back_to_detail_attempt_parsing(self):
        records = [
            ActionResult(
                actor="executor",
                action="fill form",
                tool="browser-driver",
                risk_level=RiskLevel.LOW,
                result_code=ResultCode.SUCCESS,
                detail="ok on attempt 2",
            ),
        ]
        snap = compute(records)
        assert abs(snap.recovery_success_rate - 1.0) < 1e-9


class TestQualityGates:
    def test_no_violations_on_clean_run(self):
        snap = MetricSnapshot(10, 0.95, 0.05, 0, 0, 1.0, [])
        assert check_quality_gates(snap) == []

    def test_false_negative_triggers_violation(self):
        snap = MetricSnapshot(10, 0.9, 0.1, 0, 1, 0.0, [])
        violations = check_quality_gates(snap)
        assert any("false negative" in v.lower() for v in violations)

    def test_success_rate_drop_triggers_violation(self):
        prev = MetricSnapshot(100, 0.90, 0.10, 0, 0, 0.8, [])
        curr = MetricSnapshot(100, 0.80, 0.20, 0, 0, 0.7, [])
        violations = check_quality_gates(curr, prev)
        assert any("dropped" in v.lower() for v in violations)

    def test_small_drop_does_not_trigger(self):
        prev = MetricSnapshot(100, 0.90, 0.10, 0, 0, 0.8, [])
        curr = MetricSnapshot(100, 0.87, 0.13, 0, 0, 0.7, [])
        assert check_quality_gates(curr, prev) == []


class TestReadiness:
    def test_not_ready_when_top10_regression_unknown(self):
        curr = MetricSnapshot(100, 0.90, 0.10, 0, 0, 0.8, [])
        readiness = evaluate_readiness(curr)
        assert readiness.ready_for_release is False
        assert readiness.top10_regression_passed is None
        assert any("unknown" in reason.lower() for reason in readiness.reasons)

    def test_ready_when_no_violations_and_top10_true(self):
        curr = MetricSnapshot(100, 0.90, 0.10, 0, 0, 0.8, [])
        readiness = evaluate_readiness(curr, top10_regression_passed=True)
        assert readiness.ready_for_release is True
        assert readiness.gate_violations == []

    def test_not_ready_when_gate_violated(self):
        curr = MetricSnapshot(100, 0.90, 0.10, 0, 1, 0.8, [])
        readiness = evaluate_readiness(curr, top10_regression_passed=True)
        assert readiness.ready_for_release is False
        assert len(readiness.gate_violations) >= 1

    def test_readiness_report_formats_unknown_regression(self, monkeypatch):
        curr = MetricSnapshot(100, 0.90, 0.10, 0, 0, 0.8, [])
        monkeypatch.setattr(metrics, "resolve_top10_regression_status", lambda explicit=None: None)
        text, ready = metrics.readiness_report(records=[], top10_regression_passed=None)
        assert isinstance(text, str)
        assert ready is False
        assert "Top-10 regression" in text

    def test_main_returns_nonzero_when_fail_on_not_ready(self, monkeypatch):
        monkeypatch.setattr(
            metrics,
            "readiness_report",
            lambda records=None, top10_regression_passed=None: ("not ready", False),
        )
        code = metrics.main(["--readiness", "--fail-on-not-ready"])
        assert code == 1

    def test_main_returns_zero_when_ready(self, monkeypatch):
        monkeypatch.setattr(
            metrics,
            "readiness_report",
            lambda records=None, top10_regression_passed=None: ("ready", True),
        )
        code = metrics.main(["--readiness", "--top10-regression-passed", "true", "--fail-on-not-ready"])
        assert code == 0

    def test_set_and_get_top10_regression_status(self, tmp_path, monkeypatch):
        status_file = tmp_path / "top10_regression.json"
        monkeypatch.setattr(metrics, "_TOP10_REGRESSION_FILE", status_file)
        monkeypatch.setattr(metrics, "_READINESS_DIR", tmp_path)

        metrics.set_top10_regression_status(True, source="test")
        assert metrics.get_top10_regression_status() is True

        metrics.set_top10_regression_status(False, source="test")
        assert metrics.get_top10_regression_status() is False

        metrics.set_top10_regression_status(None, source="test")
        assert metrics.get_top10_regression_status() is None

    def test_env_override_wins_over_persisted_status(self, tmp_path, monkeypatch):
        status_file = tmp_path / "top10_regression.json"
        monkeypatch.setattr(metrics, "_TOP10_REGRESSION_FILE", status_file)
        monkeypatch.setattr(metrics, "_READINESS_DIR", tmp_path)
        metrics.set_top10_regression_status(False, source="test")

        monkeypatch.setenv("HELIX_TOP10_REGRESSION_PASSED", "true")
        assert metrics.get_top10_regression_status() is True

    def test_main_can_record_top10_regression_only(self, tmp_path, monkeypatch):
        status_file = tmp_path / "top10_regression.json"
        monkeypatch.setattr(metrics, "_TOP10_REGRESSION_FILE", status_file)
        monkeypatch.setattr(metrics, "_READINESS_DIR", tmp_path)

        code = metrics.main(["--record-top10-regression", "true", "--record-source", "ci"])
        assert code == 0
        assert status_file.exists()

    def test_main_readiness_uses_persisted_status_when_no_flag(self, tmp_path, monkeypatch):
        status_file = tmp_path / "top10_regression.json"
        monkeypatch.setattr(metrics, "_TOP10_REGRESSION_FILE", status_file)
        monkeypatch.setattr(metrics, "_READINESS_DIR", tmp_path)
        metrics.set_top10_regression_status(True, source="ci")

        monkeypatch.setattr(
            metrics,
            "compute",
            lambda records=None: MetricSnapshot(10, 0.9, 0.1, 0, 0, 0.0, []),
        )
        text, ready = metrics.readiness_report()
        assert ready is True
        assert "Top-10 regression     : passed" in text

    def test_get_top10_regression_info_from_persisted_file(self, tmp_path, monkeypatch):
        status_file = tmp_path / "top10_regression.json"
        monkeypatch.setattr(metrics, "_TOP10_REGRESSION_FILE", status_file)
        monkeypatch.setattr(metrics, "_READINESS_DIR", tmp_path)

        metrics.set_top10_regression_status(True, source="ci")
        info = metrics.get_top10_regression_info()
        assert info.passed is True
        assert info.source == "ci"
        assert info.updated_at is not None

    def test_get_top10_regression_info_explicit_override(self):
        info = metrics.get_top10_regression_info(False)
        assert info.passed is False
        assert info.source == "explicit"
