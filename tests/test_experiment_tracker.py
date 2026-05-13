"""Unit tests for src/experiment_tracker.py."""
import uuid
from pathlib import Path

import pytest
import yaml

import src.experiment_tracker as et
from src.experiment_tracker import (
    DailyVariantStats,
    ExperimentDefinition,
    ExperimentResult,
    VariantStats,
    compute_daily_stats,
    compute_stats,
    compute_windowed_stats,
    list_experiments,
    load_experiment,
    recommend_variant,
    record_result,
    tag_job,
)
from src.state_store import Job, JobStatus, Step


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _write_exp(tmp_path: Path, data: dict) -> Path:
    d = tmp_path / "experiments"
    d.mkdir(exist_ok=True)
    p = d / f"{data['name']}.yaml"
    p.write_text(yaml.dump(data), encoding="utf-8")
    return p


def _make_job(tmp_path: Path, objective: str, status: JobStatus) -> Job:
    import os
    os.environ["HELIX_LOG_DIR"] = str(tmp_path)
    job = Job(
        job_id=str(uuid.uuid4()),
        objective=objective,
        status=status,
        steps=[Step(index=0, description="do thing", status="done")],
    )
    job.save()
    return job


# ---------------------------------------------------------------------------
# load_experiment
# ---------------------------------------------------------------------------

class TestLoadExperiment:
    def test_loads_valid_yaml(self, tmp_path, monkeypatch):
        _write_exp(tmp_path, {
            "name": "my-exp",
            "question": "Does X improve Y?",
            "variants": ["a", "b"],
            "metric": "success rate",
        })
        monkeypatch.setattr(et, "_EXPERIMENTS_DIR", tmp_path / "experiments")

        exp = load_experiment("my-exp")
        assert exp.name == "my-exp"
        assert exp.variants == ["a", "b"]

    def test_raises_for_missing_file(self, tmp_path, monkeypatch):
        monkeypatch.setattr(et, "_EXPERIMENTS_DIR", tmp_path / "experiments")
        with pytest.raises(FileNotFoundError):
            load_experiment("does-not-exist")


# ---------------------------------------------------------------------------
# list_experiments
# ---------------------------------------------------------------------------

class TestListExperiments:
    def test_returns_all_yaml_files(self, tmp_path, monkeypatch):
        for name in ["exp-a", "exp-b", "exp-c"]:
            _write_exp(tmp_path, {
                "name": name,
                "question": "Q?",
                "variants": ["v1"],
                "metric": "m",
            })
        monkeypatch.setattr(et, "_EXPERIMENTS_DIR", tmp_path / "experiments")

        exps = list_experiments()
        names = {e.name for e in exps}
        assert {"exp-a", "exp-b", "exp-c"} == names

    def test_returns_empty_for_missing_dir(self, tmp_path, monkeypatch):
        monkeypatch.setattr(et, "_EXPERIMENTS_DIR", tmp_path / "no-such-dir")
        assert list_experiments() == []

    def test_four_built_in_experiments(self, monkeypatch):
        """Built-in configs/experiments/ directory has all 4 defined experiments."""
        from pathlib import Path
        monkeypatch.setattr(et, "_EXPERIMENTS_DIR", Path("configs/experiments"))
        exps = list_experiments()
        names = {e.name for e in exps}
        assert "element-targeting" in names
        assert "replan-threshold" in names
        assert "approval-friction" in names
        assert "memory-usefulness" in names


# ---------------------------------------------------------------------------
# tag_job
# ---------------------------------------------------------------------------

class TestTagJob:
    def test_sets_metadata_key(self, tmp_path):
        job = _make_job(tmp_path, "some objective", JobStatus.RUNNING)
        tag_job(job, "replan-threshold", "replan-after-first-failure")
        assert job.metadata.get("experiment_replan-threshold") == "replan-after-first-failure"

    def test_saves_job(self, tmp_path):
        job = _make_job(tmp_path, "another objective", JobStatus.RUNNING)
        tag_job(job, "my-exp", "variant-a")
        reloaded = Job.load(job.job_id)
        assert reloaded.metadata.get("experiment_my-exp") == "variant-a"


# ---------------------------------------------------------------------------
# record_result
# ---------------------------------------------------------------------------

class TestRecordResult:
    def test_returns_experiment_result(self, tmp_path):
        et._RESULTS_DIR = tmp_path / "experiments"
        job = _make_job(tmp_path, "obj", JobStatus.COMPLETED)
        res = record_result(job, "exp-x", "variant-a")
        assert isinstance(res, ExperimentResult)
        assert res.status == "completed"

    def test_appends_to_jsonl(self, tmp_path):
        et._RESULTS_DIR = tmp_path / "experiments"
        job1 = _make_job(tmp_path, "obj1", JobStatus.COMPLETED)
        job2 = _make_job(tmp_path, "obj2", JobStatus.FAILED)
        record_result(job1, "exp-y", "variant-a")
        record_result(job2, "exp-y", "variant-b")

        log = et._RESULTS_DIR / "exp-y.jsonl"
        lines = [l for l in log.read_text().splitlines() if l.strip()]
        assert len(lines) == 2


# ---------------------------------------------------------------------------
# compute_stats
# ---------------------------------------------------------------------------

class TestComputeStats:
    def test_returns_empty_when_no_log(self, tmp_path):
        et._RESULTS_DIR = tmp_path / "experiments"
        assert compute_stats("nonexistent") == []

    def test_correct_success_rate(self, tmp_path):
        et._RESULTS_DIR = tmp_path / "experiments"
        completed = _make_job(tmp_path, "c", JobStatus.COMPLETED)
        failed1 = _make_job(tmp_path, "f1", JobStatus.FAILED)
        failed2 = _make_job(tmp_path, "f2", JobStatus.FAILED)

        record_result(completed, "test-exp", "variant-a")
        record_result(failed1, "test-exp", "variant-a")
        record_result(failed2, "test-exp", "variant-a")

        stats = compute_stats("test-exp")
        assert len(stats) == 1
        assert stats[0].runs == 3
        assert stats[0].successes == 1
        assert abs(stats[0].success_rate - 1 / 3) < 0.001

    def test_multiple_variants(self, tmp_path):
        et._RESULTS_DIR = tmp_path / "experiments"
        job_a = _make_job(tmp_path, "a", JobStatus.COMPLETED)
        job_b = _make_job(tmp_path, "b", JobStatus.FAILED)

        record_result(job_a, "multi", "variant-a")
        record_result(job_b, "multi", "variant-b")

        stats = compute_stats("multi")
        variants = {s.variant for s in stats}
        assert "variant-a" in variants
        assert "variant-b" in variants


# ---------------------------------------------------------------------------
# compute_daily_stats
# ---------------------------------------------------------------------------

class TestComputeDailyStats:
    def test_returns_empty_when_no_log(self, tmp_path):
        et._RESULTS_DIR = tmp_path / "experiments"
        assert compute_daily_stats("nonexistent") == []

    def test_groups_by_utc_day_and_variant(self, tmp_path):
        et._RESULTS_DIR = tmp_path / "experiments"
        et._RESULTS_DIR.mkdir(parents=True, exist_ok=True)

        log = et._RESULTS_DIR / "memory-usefulness.jsonl"
        lines = [
            ExperimentResult(
                experiment="memory-usefulness",
                variant="no-memory",
                job_id="j1",
                objective="o1",
                status="completed",
                recorded_at="2026-05-08T10:00:00+00:00",
            ).model_dump_json(),
            ExperimentResult(
                experiment="memory-usefulness",
                variant="no-memory",
                job_id="j2",
                objective="o2",
                status="failed",
                recorded_at="2026-05-08T15:00:00+00:00",
            ).model_dump_json(),
            ExperimentResult(
                experiment="memory-usefulness",
                variant="persistent-structured-memory",
                job_id="j3",
                objective="o3",
                status="completed",
                recorded_at="2026-05-09T09:00:00+00:00",
            ).model_dump_json(),
        ]
        log.write_text("\n".join(lines), encoding="utf-8")

        stats = compute_daily_stats("memory-usefulness")
        assert len(stats) == 2

        first = stats[0]
        assert isinstance(first, DailyVariantStats)
        assert first.date == "2026-05-08"
        assert first.variant == "no-memory"
        assert first.runs == 2
        assert first.successes == 1
        assert abs(first.success_rate - 0.5) < 1e-9

        second = stats[1]
        assert second.date == "2026-05-09"
        assert second.variant == "persistent-structured-memory"
        assert second.runs == 1
        assert second.successes == 1
        assert abs(second.success_rate - 1.0) < 1e-9

    def test_skips_invalid_lines(self, tmp_path):
        et._RESULTS_DIR = tmp_path / "experiments"
        et._RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        log = et._RESULTS_DIR / "memory-usefulness.jsonl"
        log.write_text(
            "\n".join(
                [
                    "{not valid json}",
                    ExperimentResult(
                        experiment="memory-usefulness",
                        variant="short-memory-window",
                        job_id="j4",
                        objective="o4",
                        status="failed",
                        recorded_at="2026-05-10T12:00:00+00:00",
                    ).model_dump_json(),
                ]
            ),
            encoding="utf-8",
        )

        stats = compute_daily_stats("memory-usefulness")
        assert len(stats) == 1
        assert stats[0].variant == "short-memory-window"
        assert stats[0].runs == 1


# ---------------------------------------------------------------------------
# recommend_variant
# ---------------------------------------------------------------------------

class TestRecommendVariant:
    def test_no_data_returns_none(self):
        result = recommend_variant([], min_runs=5, min_margin=0.05)
        assert result.recommended_variant is None
        assert "No experiment runs" in result.reason

    def test_insufficient_runs_returns_none(self):
        stats = [
            VariantStats(variant="persistent-structured-memory", runs=3, successes=3, success_rate=1.0),
            VariantStats(variant="no-memory", runs=12, successes=6, success_rate=0.5),
        ]
        result = recommend_variant(stats, min_runs=5, min_margin=0.05)
        assert result.recommended_variant is None
        assert "Insufficient evidence" in result.reason

        relaxed = recommend_variant(stats, min_runs=3, min_margin=0.05)
        assert relaxed.recommended_variant == "persistent-structured-memory"

    def test_small_margin_returns_none(self):
        stats = [
            VariantStats(variant="persistent-structured-memory", runs=20, successes=12, success_rate=0.60),
            VariantStats(variant="no-memory", runs=20, successes=11, success_rate=0.55),
        ]
        result = recommend_variant(stats, min_runs=10, min_margin=0.10)
        assert result.recommended_variant is None
        assert "No clear winner" in result.reason

    def test_clear_winner_returns_variant(self):
        stats = [
            VariantStats(variant="persistent-structured-memory", runs=20, successes=16, success_rate=0.80),
            VariantStats(variant="no-memory", runs=20, successes=10, success_rate=0.50),
        ]
        result = recommend_variant(stats, min_runs=10, min_margin=0.05)
        assert result.recommended_variant == "persistent-structured-memory"
        assert "Recommended" in result.reason


# ---------------------------------------------------------------------------
# compute_windowed_stats
# ---------------------------------------------------------------------------

class TestComputeWindowedStats:
    def test_none_window_matches_compute_stats(self, tmp_path):
        et._RESULTS_DIR = tmp_path / "experiments"
        completed = _make_job(tmp_path, "a", JobStatus.COMPLETED)
        failed = _make_job(tmp_path, "b", JobStatus.FAILED)

        record_result(completed, "memory-usefulness", "persistent-structured-memory")
        record_result(failed, "memory-usefulness", "no-memory")

        full = compute_stats("memory-usefulness")
        windowed = compute_windowed_stats("memory-usefulness", window_days=None)
        assert [item.model_dump() for item in windowed] == [item.model_dump() for item in full]

    def test_windowed_aggregates_recent_observed_days(self, tmp_path):
        et._RESULTS_DIR = tmp_path / "experiments"
        et._RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        log = et._RESULTS_DIR / "memory-usefulness.jsonl"
        log.write_text(
            "\n".join(
                [
                    ExperimentResult(
                        experiment="memory-usefulness",
                        variant="no-memory",
                        job_id="old",
                        objective="o-old",
                        status="failed",
                        recorded_at="2026-05-07T12:00:00+00:00",
                    ).model_dump_json(),
                    ExperimentResult(
                        experiment="memory-usefulness",
                        variant="no-memory",
                        job_id="new-1",
                        objective="o-new-1",
                        status="completed",
                        recorded_at="2026-05-08T12:00:00+00:00",
                    ).model_dump_json(),
                    ExperimentResult(
                        experiment="memory-usefulness",
                        variant="persistent-structured-memory",
                        job_id="new-2",
                        objective="o-new-2",
                        status="completed",
                        recorded_at="2026-05-09T12:00:00+00:00",
                    ).model_dump_json(),
                ]
            ),
            encoding="utf-8",
        )

        stats = compute_windowed_stats("memory-usefulness", window_days=2)
        by_variant = {item.variant: item for item in stats}
        assert by_variant["no-memory"].runs == 1
        assert by_variant["no-memory"].successes == 1
        assert by_variant["persistent-structured-memory"].runs == 1
        assert by_variant["persistent-structured-memory"].successes == 1

    def test_windowed_rejects_non_positive_days(self):
        with pytest.raises(ValueError):
            compute_windowed_stats("memory-usefulness", window_days=0)


# ---------------------------------------------------------------------------
# _print_report
# ---------------------------------------------------------------------------

class TestPrintReport:
    def test_print_report_with_window_and_recommendation(self, monkeypatch, capsys):
        monkeypatch.setattr(
            et,
            "list_experiments",
            lambda: [
                ExperimentDefinition(
                    name="memory-usefulness",
                    question="Does memory help?",
                    variants=["no-memory", "persistent-structured-memory"],
                    metric="success rate",
                )
            ],
        )
        monkeypatch.setattr(
            et,
            "compute_windowed_stats",
            lambda name, window_days=None: [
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
            ],
        )

        et._print_report(window_days=7)
        out = capsys.readouterr().out
        assert "Window     : last 7 observed day(s)" in out
        assert "Recommendation:" in out
        assert "persistent-structured-memory" in out

    def test_print_report_rejects_invalid_window(self):
        with pytest.raises(SystemExit):
            et._print_report(window_days=0)
