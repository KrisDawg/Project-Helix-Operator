"""Config validator — startup validation of all Helix YAML configurations.

Phase 11 of 05-Execution-Roadmap.md.

Validates every file under configs/skills/, configs/experiments/, and
configs/schedules/ before the operator starts.  A failed validation prints
a clear error report and prevents the operator from starting with broken
configs.

Usage
-----
    python -m src.config_validator            # validate all, exit 0 = ok
    python -m src.config_validator --dir configs/skills   # single directory

Programmatic
------------
    from src.config_validator import validate_all, ConfigError

    errors = validate_all()
    if errors:
        for e in errors: print(e)
        raise SystemExit(1)
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml  # type: ignore

_CONFIG_DIR = Path(os.getenv("HELIX_CONFIG_DIR", "configs"))


# ---------------------------------------------------------------------------
# Error type
# ---------------------------------------------------------------------------

@dataclass
class ConfigError:
    path: Path
    message: str

    def __str__(self) -> str:
        return f"  [{self.path.name}] {self.message}"


# ---------------------------------------------------------------------------
# Per-directory validators
# ---------------------------------------------------------------------------

def _load_yaml(path: Path) -> tuple[Any | None, ConfigError | None]:
    """Load and parse a YAML file; return (data, None) or (None, error)."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None, ConfigError(path, "YAML root must be a mapping, not a list or scalar.")
        return data, None
    except yaml.YAMLError as exc:
        return None, ConfigError(path, f"YAML parse error: {exc}")
    except OSError as exc:
        return None, ConfigError(path, f"Cannot read file: {exc}")


def validate_skills(skills_dir: Path | None = None) -> list[ConfigError]:
    """Validate all skill YAML files in *skills_dir*."""
    from src.skills import Skill  # local import to avoid circular at module level

    root = skills_dir or (_CONFIG_DIR / "skills")
    if not root.exists():
        return []
    errors: list[ConfigError] = []
    for path in sorted(root.glob("*.yaml")):
        data, load_err = _load_yaml(path)
        if load_err:
            errors.append(load_err)
            continue
        try:
            Skill.model_validate(data)
        except Exception as exc:
            errors.append(ConfigError(path, f"Invalid skill definition: {exc}"))
    return errors


def validate_experiments(experiments_dir: Path | None = None) -> list[ConfigError]:
    """Validate all experiment YAML files in *experiments_dir*."""
    from src.experiment_tracker import ExperimentDefinition  # lazy import

    root = experiments_dir or (_CONFIG_DIR / "experiments")
    if not root.exists():
        return []
    errors: list[ConfigError] = []
    for path in sorted(root.glob("*.yaml")):
        data, load_err = _load_yaml(path)
        if load_err:
            errors.append(load_err)
            continue
        try:
            ExperimentDefinition.model_validate(data)
        except Exception as exc:
            errors.append(ConfigError(path, f"Invalid experiment definition: {exc}"))
    return errors


def validate_schedules(schedules_dir: Path | None = None) -> list[ConfigError]:
    """Validate all schedule YAML files in *schedules_dir*."""
    from src.scheduler import ScheduleDefinition  # lazy import

    root = schedules_dir or (_CONFIG_DIR / "schedules")
    if not root.exists():
        return []
    errors: list[ConfigError] = []
    for path in sorted(root.glob("*.yaml")):
        data, load_err = _load_yaml(path)
        if load_err:
            errors.append(load_err)
            continue
        try:
            ScheduleDefinition.model_validate(data)
        except Exception as exc:
            errors.append(ConfigError(path, f"Invalid schedule definition: {exc}"))
    return errors


# ---------------------------------------------------------------------------
# Aggregate validator
# ---------------------------------------------------------------------------

def validate_all(
    config_dir: Path | None = None,
    skills_dir: Path | None = None,
    experiments_dir: Path | None = None,
    schedules_dir: Path | None = None,
) -> list[ConfigError]:
    """Run all validators and return a combined list of errors.

    Returns an empty list when all configs are valid.
    """
    root = config_dir or _CONFIG_DIR
    skills_root = skills_dir or root / "skills"
    schedules_root = schedules_dir or root / "schedules"

    errors: list[ConfigError] = []
    errors.extend(validate_skills(skills_root))
    errors.extend(validate_experiments(experiments_dir or root / "experiments"))
    errors.extend(validate_schedules(schedules_root))

    # Cross-check: schedule.skill must map to a known skill template name.
    skill_names: set[str] = set()
    if skills_root.exists():
        for path in sorted(skills_root.glob("*.yaml")):
            data, load_err = _load_yaml(path)
            if load_err or not isinstance(data, dict):
                continue
            name = data.get("name")
            if isinstance(name, str) and name.strip():
                skill_names.add(name.strip())

    if schedules_root.exists() and skill_names:
        from src.scheduler import ScheduleDefinition  # lazy import

        for path in sorted(schedules_root.glob("*.yaml")):
            data, load_err = _load_yaml(path)
            if load_err or not isinstance(data, dict):
                continue
            try:
                schedule = ScheduleDefinition.model_validate(data)
            except Exception:
                # Already captured in validate_schedules.
                continue
            if schedule.skill not in skill_names:
                errors.append(
                    ConfigError(
                        path,
                        "Unknown skill reference: "
                        f"'{schedule.skill}' is not defined under {skills_root}.",
                    )
                )

    return errors


def assert_valid(config_dir: Path | None = None) -> None:
    """Raise ``SystemExit(1)`` and print errors if any configs are invalid.

    Intended for use at operator startup.
    """
    errors = validate_all(config_dir)
    if not errors:
        return

    # Group by category
    cats: dict[str, list[ConfigError]] = {}
    for e in errors:
        cat = e.path.parent.name
        cats.setdefault(cat, []).append(e)

    print(f"\n[config_validator] {len(errors)} config error(s) found — operator cannot start.\n")
    for cat, errs in cats.items():
        print(f"  {cat}/")
        for err in errs:
            print(f"    {err}")
    print()
    raise SystemExit(1)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Validate Helix YAML configurations")
    parser.add_argument(
        "--dir",
        type=Path,
        default=None,
        help="Config root directory (default: configs/)",
    )
    args = parser.parse_args()

    errors = validate_all(config_dir=args.dir)
    if not errors:
        root_display = args.dir or _CONFIG_DIR
        skill_count = len(list((root_display / "skills").glob("*.yaml"))) if (root_display / "skills").exists() else 0
        exp_count   = len(list((root_display / "experiments").glob("*.yaml"))) if (root_display / "experiments").exists() else 0
        sched_count = len(list((root_display / "schedules").glob("*.yaml"))) if (root_display / "schedules").exists() else 0
        total = skill_count + exp_count + sched_count
        print(f"[config_validator] All {total} configs valid "
              f"({skill_count} skill(s), {exp_count} experiment(s), {sched_count} schedule(s)).")
        sys.exit(0)
    else:
        for e in errors:
            print(e)
        sys.exit(1)
