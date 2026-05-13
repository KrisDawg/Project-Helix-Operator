"""Unit tests for src/reporter.py."""
import uuid
from pathlib import Path

import pytest

import src.reporter as rep
from src.metrics import failure_taxonomy
from src.reporter import _corrective_actions, _top_failures, generate
from src.experiment_tracker import VariantStats
from src.metrics import MetricSnapshot
from src.schema import ActionResult, ResultCode, RiskLevel


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_result(
    action: str,
    result_code: ResultCode,
    risk_level: RiskLevel = RiskLevel.LOW,
    detail: str = "",
) -> ActionResult:
    return ActionResult(
        actor="test",
        action=action,
        tool="test-tool",
        risk_level=risk_level,
        result_code=result_code,
        detail=detail,
    )


def _seed_log(tmp_path: Path, records: list[ActionResult]) -> Path:
    import os
    os.environ["HELIX_LOG_DIR"] = str(tmp_path)
    log_dir = tmp_path / "logs"
    log_dir.mkdir(exist_ok=True)
    log_file = log_dir / "actions.jsonl"
    log_file.write_text(
        "\n".join(r.model_dump_json() for r in records), encoding="utf-8"
    )
    return log_file


# ---------------------------------------------------------------------------
# _top_failures
# ---------------------------------------------------------------------------

class TestTopFailures:
    def test_returns_failures_only(self, tmp_path, monkeypatch):
        import src.reporter as r
        records = [
            _make_result("step A", ResultCode.SUCCESS),
            _make_result("step B", ResultCode.FAILURE, detail="timeout"),
            _make_result("step C", ResultCode.FAILURE, detail="not found"),
        ]
        monkeypatch.setattr(r, "load_records", lambda: records)

        failures = _top_failures(n=5)
        actions = {f[0] for f in failures}
        assert "step B" in actions
        assert "step C" in actions
        assert "step A" not in actions

    def test_limits_to_n(self, tmp_path, monkeypatch):
        import src.reporter as r
        records = [_make_result(f"step {i}", ResultCode.FAILURE) for i in range(10)]
        monkeypatch.setattr(r, "load_records", lambda: records)

        failures = _top_failures(n=3)
        assert len(failures) == 3

    def test_deduplicates_by_action(self, tmp_path, monkeypatch):
        import src.reporter as r
        records = [_make_result("same-step", ResultCode.FAILURE) for _ in range(5)]
        monkeypatch.setattr(r, "load_records", lambda: records)

        failures = _top_failures(n=5)
        assert len(failures) == 1

    def test_empty_log_returns_empty(self, tmp_path, monkeypatch):
        import src.reporter as r
        monkeypatch.setattr(r, "load_records", lambda: [])

        assert _top_failures() == []


# ---------------------------------------------------------------------------
# _corrective_actions
# ---------------------------------------------------------------------------

class TestCorrectiveActions:
    def _snapshot(self, **kwargs) -> MetricSnapshot:
        defaults = dict(
            total_actions=100,
            success_rate=0.95,
            failure_rate=0.05,
            approval_gates_triggered=2,
            high_risk_false_negatives=0,
            recovery_success_rate=0.8,
            top_failures=[],
        )
        defaults.update(kwargs)
        return MetricSnapshot(**defaults)

    def test_critical_for_false_negatives(self):
        snap = self._snapshot(high_risk_false_negatives=2)
        actions = _corrective_actions(snap, [])
        assert any("CRITICAL" in a for a in actions)

    def test_low_success_rate_flagged(self):
        snap = self._snapshot(success_rate=0.70)
        actions = _corrective_actions(snap, [])
        assert any("85" in a for a in actions)

    def test_low_recovery_rate_flagged(self):
        snap = self._snapshot(recovery_success_rate=0.3)
        actions = _corrective_actions(snap, [])
        assert any("50" in a or "replan" in a.lower() for a in actions)

    def test_healthy_snapshot_returns_no_issues(self):
        snap = self._snapshot()
        actions = _corrective_actions(snap, [])
        assert any("No critical issues" in a for a in actions)

    def test_failure_detail_included(self):
        snap = self._snapshot()
        actions = _corrective_actions(snap, [("bad-step", "connection refused")])
        assert any("bad-step" in a for a in actions)


# ---------------------------------------------------------------------------
# failure_taxonomy
# ---------------------------------------------------------------------------

class TestFailureTaxonomy:
    def test_classifies_failures_and_recovery(self):
        records = [
            ActionResult(
                actor="runner",
                action="retry succeeded",
                tool="executor",
                risk_level=RiskLevel.LOW,
                result_code=ResultCode.SUCCESS,
                detail="ok",
                metadata={"retried": True, "attempt": 2},
            ),
            _make_result("validate report args", ResultCode.FAILURE, detail="value must be a positive integer"),
            _make_result("wait for response", ResultCode.FAILURE, detail="request timed out after 20s"),
            _make_result("open page", ResultCode.FAILURE, detail="connection refused by peer"),
            ActionResult(
                actor="policy",
                action="blocked high risk action",
                tool="policy-engine",
                risk_level=RiskLevel.HIGH,
                result_code=ResultCode.BLOCKED,
                detail="blocked by policy",
            ),
            _make_result("unmapped", ResultCode.FAILURE, detail="unexpected runtime error"),
        ]

        counters = failure_taxonomy(records)
        assert counters["transient_recovered"] == 1
        assert counters["validation_failures"] == 1
        assert counters["timeout_failures"] == 1
        assert counters["transient_unrecovered"] == 1
        assert counters["policy_blocked"] == 1
        assert counters["other_failures"] == 1


# ---------------------------------------------------------------------------
# generate
# ---------------------------------------------------------------------------

class TestGenerate:
    def test_creates_file(self, tmp_path, monkeypatch):
        import src.metrics as m
        log_file = tmp_path / "actions.jsonl"
        log_file.write_text("")
        monkeypatch.setattr(m, "_LOG_FILE", log_file)
        rep._REPORTS_DIR = tmp_path / "reports"

        path = generate()
        assert path.exists()

    def test_returns_path(self, tmp_path, monkeypatch):
        import src.metrics as m
        log_file = tmp_path / "actions.jsonl"
        log_file.write_text("")
        monkeypatch.setattr(m, "_LOG_FILE", log_file)
        rep._REPORTS_DIR = tmp_path / "reports"

        path = generate()
        assert isinstance(path, Path)

    def test_report_contains_required_sections(self, tmp_path, monkeypatch):
        import src.metrics as m
        log_file = tmp_path / "actions.jsonl"
        log_file.write_text("")
        monkeypatch.setattr(m, "_LOG_FILE", log_file)
        rep._REPORTS_DIR = tmp_path / "reports"

        path = generate()
        content = path.read_text(encoding="utf-8")
        assert "## Release Readiness" in content
        assert "## Metric Snapshot" in content
        assert "## Failure Taxonomy" in content
        assert "## Professional Completion Scorecard" in content
        assert "## Top 3 Failures" in content
        assert "## Corrective Actions" in content
        assert "## Next Week Experiments" in content

    def test_report_includes_failure_taxonomy_counts(self, tmp_path, monkeypatch):
        records = [
            ActionResult(
                actor="runner",
                action="retry succeeded",
                tool="executor",
                risk_level=RiskLevel.LOW,
                result_code=ResultCode.SUCCESS,
                detail="ok",
                metadata={"retried": True, "attempt": 2},
            ),
            _make_result("validate report args", ResultCode.FAILURE, detail="value must be a positive integer"),
            _make_result("wait for response", ResultCode.FAILURE, detail="request timed out after 20s"),
            ActionResult(
                actor="policy",
                action="blocked action",
                tool="policy-engine",
                risk_level=RiskLevel.HIGH,
                result_code=ResultCode.BLOCKED,
                detail="blocked by policy",
            ),
        ]
        monkeypatch.setattr(rep, "load_records", lambda: records)
        rep._REPORTS_DIR = tmp_path / "reports"

        path = generate()
        content = path.read_text(encoding="utf-8")
        assert "- Transient recovered: 1" in content
        assert "- Validation failures: 1" in content
        assert "- Timeout failures: 1" in content
        assert "- Policy blocked: 1" in content

    def test_report_defaults_to_no_go_when_top10_status_unknown(self, tmp_path, monkeypatch):
        import src.metrics as m

        log_file = tmp_path / "actions.jsonl"
        log_file.write_text("")
        monkeypatch.setattr(m, "_LOG_FILE", log_file)
        rep._REPORTS_DIR = tmp_path / "reports"
        monkeypatch.delenv("HELIX_TOP10_REGRESSION_PASSED", raising=False)
        monkeypatch.setattr(
            rep,
            "get_top10_regression_info",
            lambda explicit=None: m.Top10RegressionInfo(None, None, None),
        )

        path = generate()
        content = path.read_text(encoding="utf-8")
        assert "Deployment decision: **NO-GO**" in content
        assert "Top-10 regression status: unknown" in content
        assert "Top-10 regression source: unknown" in content
        assert "Top-10 regression updated at: unknown" in content

    def test_report_marks_go_when_top10_passed_and_no_gate_violations(self, tmp_path, monkeypatch):
        import src.metrics as m

        monkeypatch.setattr(
            rep,
            "compute",
            lambda records=None: MetricSnapshot(
                total_actions=0,
                success_rate=0.0,
                failure_rate=0.0,
                approval_gates_triggered=0,
                high_risk_false_negatives=0,
                recovery_success_rate=0.0,
                top_failures=[],
            ),
        )
        monkeypatch.setattr(
            rep,
            "get_top10_regression_info",
            lambda explicit=None: m.Top10RegressionInfo(True, "ci", "2026-05-10T00:00:00+00:00"),
        )
        rep._REPORTS_DIR = tmp_path / "reports"

        path = generate()
        content = path.read_text(encoding="utf-8")
        assert "Deployment decision: **GO**" in content
        assert "Top-10 regression status: passed" in content
        assert "Top-10 regression source: ci" in content

    def test_report_includes_scorecard_value(self, tmp_path, monkeypatch):
        import src.metrics as m
        log_file = tmp_path / "actions.jsonl"
        log_file.write_text("")
        monkeypatch.setattr(m, "_LOG_FILE", log_file)
        rep._REPORTS_DIR = tmp_path / "reports"
        monkeypatch.setattr(
            rep,
            "_completion_scorecard_lines",
            lambda: ["Professional completion: **97.00%**"],
        )

        path = generate()
        content = path.read_text(encoding="utf-8")
        assert "Professional completion: **97.00%**" in content

    def test_report_handles_scorecard_unavailable(self, tmp_path, monkeypatch):
        import src.metrics as m
        log_file = tmp_path / "actions.jsonl"
        log_file.write_text("")
        monkeypatch.setattr(m, "_LOG_FILE", log_file)
        rep._REPORTS_DIR = tmp_path / "reports"
        monkeypatch.setattr(
            rep,
            "_completion_scorecard_lines",
            lambda: ["Completion scorecard unavailable: simulated"],
        )

        path = generate()
        content = path.read_text(encoding="utf-8")
        assert "Completion scorecard unavailable: simulated" in content

    def test_custom_output_path(self, tmp_path, monkeypatch):
        import src.metrics as m
        log_file = tmp_path / "actions.jsonl"
        log_file.write_text("")
        monkeypatch.setattr(m, "_LOG_FILE", log_file)

        out = tmp_path / "custom-report.md"
        path = generate(output_path=out)
        assert path == out
        assert out.exists()

    def test_zero_actions_handled_gracefully(self, tmp_path, monkeypatch):
        import src.metrics as m
        log_file = tmp_path / "actions.jsonl"
        log_file.write_text("")
        monkeypatch.setattr(m, "_LOG_FILE", log_file)
        rep._REPORTS_DIR = tmp_path / "reports"

        path = generate()
        content = path.read_text(encoding="utf-8")
        assert "0" in content  # total_actions = 0 appears somewhere

    def test_high_risk_false_negative_critical_in_report(self, tmp_path, monkeypatch):
        # Simulate one high-risk false negative in the computed snapshot.
        monkeypatch.setattr(
            rep,
            "compute",
            lambda records=None: MetricSnapshot(
                total_actions=1,
                success_rate=1.0,
                failure_rate=0.0,
                approval_gates_triggered=0,
                high_risk_false_negatives=1,
                recovery_success_rate=0.0,
                top_failures=[],
            ),
        )
        rep._REPORTS_DIR = tmp_path / "reports"

        path = generate()
        content = path.read_text(encoding="utf-8")
        assert "CRITICAL" in content

    def test_report_includes_memory_usefulness_metrics(self, tmp_path, monkeypatch):
        import src.metrics as m
        records = [
            _make_result(
                "memory-context selected job abc123",
                ResultCode.SUCCESS,
                RiskLevel.LOW,
                detail="enabled=true;hints_used=3;refs=3",
            ),
            _make_result(
                "memory-context outcome job abc123",
                ResultCode.SUCCESS,
                RiskLevel.LOW,
                detail="enabled=true;hints_used=3;status=completed",
            ),
            _make_result(
                "memory-context selected job def456",
                ResultCode.SUCCESS,
                RiskLevel.LOW,
                detail="enabled=false;hints_used=0;refs=0",
            ),
            _make_result(
                "memory-context outcome job def456",
                ResultCode.FAILURE,
                RiskLevel.LOW,
                detail="enabled=false;hints_used=0;status=failed",
            ),
        ]
        log_file = tmp_path / "actions.jsonl"
        log_file.write_text("\n".join(r.model_dump_json() for r in records), encoding="utf-8")
        monkeypatch.setattr(m, "_LOG_FILE", log_file)
        rep._REPORTS_DIR = tmp_path / "reports"

        path = generate()
        content = path.read_text(encoding="utf-8")
        assert "Memory hits used per run" in content
        assert "Runs improved after memory hit" in content
        assert "Memory-hints ON run success" in content
        assert "Memory-hints OFF run success" in content

    def test_report_includes_memory_usefulness_experiment_summary(self, tmp_path, monkeypatch):
        import src.metrics as m

        log_file = tmp_path / "actions.jsonl"
        log_file.write_text("", encoding="utf-8")
        monkeypatch.setattr(m, "_LOG_FILE", log_file)
        rep._REPORTS_DIR = tmp_path / "reports"

        monkeypatch.setattr(
            rep,
            "_memory_usefulness_experiment_summary",
            lambda window_days=None: [
                "Total runs: 30",
                "Best variant: `persistent-structured-memory` (75.0% success)",
                "Persistent vs no-memory delta: +25.0% (75.0% vs 50.0%)",
            ],
        )

        path = generate()
        content = path.read_text(encoding="utf-8")
        assert "## Memory Usefulness Experiment" in content
        assert "Total runs: 30" in content
        assert "Persistent vs no-memory delta: +25.0%" in content

    def test_memory_usefulness_experiment_summary_handles_missing_baseline(self, monkeypatch):
        import src.experiment_tracker as et

        monkeypatch.setattr(
            et,
            "compute_stats",
            lambda name: [
                VariantStats(
                    variant="short-memory-window",
                    runs=4,
                    successes=2,
                    success_rate=0.5,
                )
            ] if name == "memory-usefulness" else [],
        )

        lines = rep._memory_usefulness_experiment_summary()
        assert any("Best variant" in line for line in lines)
        assert any("unavailable" in line for line in lines)
        assert any("Recommendation: none yet" in line for line in lines)

    def test_memory_usefulness_summary_with_window(self, monkeypatch):
        import src.experiment_tracker as et

        monkeypatch.setattr(
            et,
            "compute_windowed_stats",
            lambda name, window_days=None: [
                VariantStats(
                    variant="persistent-structured-memory",
                    runs=12,
                    successes=9,
                    success_rate=0.75,
                ),
                VariantStats(
                    variant="no-memory",
                    runs=12,
                    successes=6,
                    success_rate=0.5,
                ),
            ] if name == "memory-usefulness" else [],
        )

        lines = rep._memory_usefulness_experiment_summary(window_days=7)
        assert any("Window: last 7 observed day(s)" in line for line in lines)
        assert any("Persistent vs no-memory delta" in line for line in lines)

    def test_generate_rejects_invalid_memory_window(self, tmp_path):
        with pytest.raises(ValueError):
            generate(output_path=tmp_path / "report.md", memory_window_days=0)

    def test_generate_forwards_memory_window_to_summary(self, tmp_path, monkeypatch):
        import src.metrics as m

        log_file = tmp_path / "actions.jsonl"
        log_file.write_text("", encoding="utf-8")
        monkeypatch.setattr(m, "_LOG_FILE", log_file)
        rep._REPORTS_DIR = tmp_path / "reports"

        seen: list[int | None] = []

        def fake_summary(window_days=None):
            seen.append(window_days)
            return ["No runs recorded for `memory-usefulness` yet."]

        monkeypatch.setattr(rep, "_memory_usefulness_experiment_summary", fake_summary)

        path = generate(memory_window_days=5)
        assert path.exists()
        assert seen == [5]

    def test_memory_usefulness_experiment_summary_includes_recommendation(self, monkeypatch):
        import src.experiment_tracker as et

        monkeypatch.setattr(
            et,
            "compute_stats",
            lambda name: [
                VariantStats(
                    variant="persistent-structured-memory",
                    runs=20,
                    successes=16,
                    success_rate=0.8,
                ),
                VariantStats(
                    variant="no-memory",
                    runs=20,
                    successes=10,
                    success_rate=0.5,
                ),
            ] if name == "memory-usefulness" else [],
        )

        lines = rep._memory_usefulness_experiment_summary()
        assert any("Recommendation: `persistent-structured-memory`" in line for line in lines)
        assert any("Recommendation rationale" in line for line in lines)
