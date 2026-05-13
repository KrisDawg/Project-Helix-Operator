"""Tests for src/config_validator.py — Phase 11."""
from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

import src.config_validator as cv_mod
from src.config_validator import (
    ConfigError,
    validate_all,
    validate_experiments,
    validate_schedules,
    validate_skills,
    assert_valid,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _write(tmp_path: Path, name: str, content: str) -> Path:
    p = tmp_path / name
    p.write_text(textwrap.dedent(content), encoding="utf-8")
    return p


# ---------------------------------------------------------------------------
# ConfigError __str__
# ---------------------------------------------------------------------------

def test_config_error_str():
    e = ConfigError(Path("configs/skills/foo.yaml"), "some error")
    assert "foo.yaml" in str(e)
    assert "some error" in str(e)


# ---------------------------------------------------------------------------
# validate_skills — happy path
# ---------------------------------------------------------------------------

def test_validate_skills_valid(tmp_path):
    d = tmp_path / "skills"
    d.mkdir()
    _write(d, "my-skill.yaml", """
        name: my-skill
        description: does something
        variables: [url]
        steps:
          - index: 1
            description: Open {{url}}
            risk_level: low
    """)
    errors = validate_skills(d)
    assert errors == []


# ---------------------------------------------------------------------------
# validate_skills — bad YAML syntax
# ---------------------------------------------------------------------------

def test_validate_skills_bad_yaml(tmp_path):
    d = tmp_path / "skills"
    d.mkdir()
    _write(d, "bad.yaml", "key: [unclosed")
    errors = validate_skills(d)
    assert len(errors) == 1
    assert "YAML parse error" in errors[0].message


# ---------------------------------------------------------------------------
# validate_skills — missing required field
# ---------------------------------------------------------------------------

def test_validate_skills_missing_steps(tmp_path):
    d = tmp_path / "skills"
    d.mkdir()
    _write(d, "broken.yaml", """
        name: broken
        description: no steps here
        steps: []
    """)
    errors = validate_skills(d)
    assert len(errors) == 1
    assert "Invalid skill definition" in errors[0].message


# ---------------------------------------------------------------------------
# validate_skills — non-dict root
# ---------------------------------------------------------------------------

def test_validate_skills_list_root(tmp_path):
    d = tmp_path / "skills"
    d.mkdir()
    _write(d, "list.yaml", "- item: 1\n")
    errors = validate_skills(d)
    assert len(errors) == 1
    assert "mapping" in errors[0].message.lower()


# ---------------------------------------------------------------------------
# validate_skills — empty directory returns no errors
# ---------------------------------------------------------------------------

def test_validate_skills_empty_dir(tmp_path):
    d = tmp_path / "skills"
    d.mkdir()
    assert validate_skills(d) == []


# ---------------------------------------------------------------------------
# validate_skills — nonexistent directory is safe
# ---------------------------------------------------------------------------

def test_validate_skills_missing_dir(tmp_path):
    errors = validate_skills(tmp_path / "no_such_dir")
    assert errors == []


# ---------------------------------------------------------------------------
# validate_experiments — happy path
# ---------------------------------------------------------------------------

def test_validate_experiments_valid(tmp_path):
    d = tmp_path / "experiments"
    d.mkdir()
    _write(d, "exp.yaml", """
        name: my-exp
        question: Does A beat B?
        variants: [a, b]
        metric: success_rate
    """)
    errors = validate_experiments(d)
    assert errors == []


# ---------------------------------------------------------------------------
# validate_experiments — missing variants field
# ---------------------------------------------------------------------------

def test_validate_experiments_missing_field(tmp_path):
    d = tmp_path / "experiments"
    d.mkdir()
    _write(d, "broken.yaml", """
        name: no-variants
        question: test?
        metric: rate
    """)
    errors = validate_experiments(d)
    assert len(errors) == 1
    assert "Invalid experiment definition" in errors[0].message


# ---------------------------------------------------------------------------
# validate_schedules — interval-based happy path
# ---------------------------------------------------------------------------

def test_validate_schedules_interval(tmp_path):
    d = tmp_path / "schedules"
    d.mkdir()
    _write(d, "interval.yaml", """
        name: my-interval
        skill: open-url-screenshot
        enabled: true
        interval_seconds: 3600
    """)
    errors = validate_schedules(d)
    assert errors == []


# ---------------------------------------------------------------------------
# validate_schedules — time_of_day happy path
# ---------------------------------------------------------------------------

def test_validate_schedules_time_of_day(tmp_path):
    d = tmp_path / "schedules"
    d.mkdir()
    _write(d, "timed.yaml", """
        name: morning
        skill: generate-report
        enabled: false
        time_of_day: "08:30"
    """)
    errors = validate_schedules(d)
    assert errors == []


# ---------------------------------------------------------------------------
# validate_schedules — both scheduling fields (invalid)
# ---------------------------------------------------------------------------

def test_validate_schedules_both_fields(tmp_path):
    d = tmp_path / "schedules"
    d.mkdir()
    _write(d, "both.yaml", """
        name: both
        skill: generate-report
        enabled: true
        interval_seconds: 60
        time_of_day: "09:00"
    """)
    errors = validate_schedules(d)
    assert len(errors) == 1
    assert "Invalid schedule definition" in errors[0].message


# ---------------------------------------------------------------------------
# validate_schedules — neither scheduling field (invalid)
# ---------------------------------------------------------------------------

def test_validate_schedules_no_timing(tmp_path):
    d = tmp_path / "schedules"
    d.mkdir()
    _write(d, "none.yaml", """
        name: no-timing
        skill: generate-report
        enabled: true
    """)
    errors = validate_schedules(d)
    assert len(errors) == 1


# ---------------------------------------------------------------------------
# validate_all — combines errors from all directories
# ---------------------------------------------------------------------------

def test_validate_all_clean(tmp_path):
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    _write(skills_dir, "ok.yaml", """
        name: ok
        description: fine
        steps:
          - index: 1
            description: do it
            risk_level: low
    """)

    exps_dir = tmp_path / "experiments"
    exps_dir.mkdir()
    _write(exps_dir, "ok.yaml", """
        name: exp
        question: A vs B?
        variants: [a, b]
        metric: rate
    """)

    sched_dir = tmp_path / "schedules"
    sched_dir.mkdir()
    _write(sched_dir, "ok.yaml", """
        name: sched
        skill: ok
        enabled: true
        interval_seconds: 30
    """)

    errors = validate_all(
        skills_dir=skills_dir,
        experiments_dir=exps_dir,
        schedules_dir=sched_dir,
    )
    assert errors == []


def test_validate_all_accumulates_errors(tmp_path):
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    _write(skills_dir, "bad.yaml", "key: [")   # bad YAML

    exps_dir = tmp_path / "experiments"
    exps_dir.mkdir()
    _write(exps_dir, "bad.yaml", """
        name: oops
        question: test?
        metric: rate
    """)

    errors = validate_all(
        skills_dir=skills_dir,
        experiments_dir=exps_dir,
        schedules_dir=tmp_path / "no_schedules",
    )
    assert len(errors) == 2


def test_validate_all_unknown_schedule_skill(tmp_path):
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    _write(skills_dir, "known.yaml", """
        name: known-skill
        description: known
        steps:
          - index: 1
            description: do it
            risk_level: low
    """)

    exps_dir = tmp_path / "experiments"
    exps_dir.mkdir()
    _write(exps_dir, "ok.yaml", """
        name: exp
        question: A vs B?
        variants: [a, b]
        metric: rate
    """)

    sched_dir = tmp_path / "schedules"
    sched_dir.mkdir()
    _write(sched_dir, "bad.yaml", """
        name: bad-schedule
        skill: missing-skill
        enabled: true
        interval_seconds: 30
    """)

    errors = validate_all(
        skills_dir=skills_dir,
        experiments_dir=exps_dir,
        schedules_dir=sched_dir,
    )
    assert any("Unknown skill reference" in e.message for e in errors)


def test_validate_all_known_schedule_skill_passes(tmp_path):
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    _write(skills_dir, "known.yaml", """
        name: known-skill
        description: known
        steps:
          - index: 1
            description: do it
            risk_level: low
    """)

    exps_dir = tmp_path / "experiments"
    exps_dir.mkdir()
    _write(exps_dir, "ok.yaml", """
        name: exp
        question: A vs B?
        variants: [a, b]
        metric: rate
    """)

    sched_dir = tmp_path / "schedules"
    sched_dir.mkdir()
    _write(sched_dir, "good.yaml", """
        name: good-schedule
        skill: known-skill
        enabled: true
        interval_seconds: 30
    """)

    errors = validate_all(
        skills_dir=skills_dir,
        experiments_dir=exps_dir,
        schedules_dir=sched_dir,
    )
    assert errors == []


# ---------------------------------------------------------------------------
# assert_valid — no errors → does not raise
# ---------------------------------------------------------------------------

def test_assert_valid_no_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(cv_mod, "_CONFIG_DIR", tmp_path)
    (tmp_path / "skills").mkdir()
    (tmp_path / "experiments").mkdir()
    (tmp_path / "schedules").mkdir()
    assert_valid(tmp_path)   # should not raise


# ---------------------------------------------------------------------------
# assert_valid — errors → SystemExit(1)
# ---------------------------------------------------------------------------

def test_assert_valid_raises_on_errors(tmp_path, monkeypatch):
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    _write(skills_dir, "bad.yaml", "steps: []")   # missing name, steps empty

    with pytest.raises(SystemExit) as exc_info:
        assert_valid(tmp_path)

    assert exc_info.value.code == 1


# ---------------------------------------------------------------------------
# validate_all — multiple errors in one directory
# ---------------------------------------------------------------------------

def test_validate_multiple_bad_skills(tmp_path):
    d = tmp_path / "skills"
    d.mkdir()
    _write(d, "bad1.yaml", "key: [")
    _write(d, "bad2.yaml", "key: [")
    errors = validate_skills(d)
    assert len(errors) == 2


# ---------------------------------------------------------------------------
# Real configs in the repo are all valid
# ---------------------------------------------------------------------------

def test_real_configs_are_valid():
    """Integration smoke test: all checked-in YAML configs pass validation."""
    errors = validate_all()
    assert errors == [], "\n".join(str(e) for e in errors)
