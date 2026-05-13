"""Skill template system — load, validate, and instantiate reusable workflows.

A Skill is a named, parameterized step list stored as a YAML file under
configs/skills/<name>.yaml.  Variable placeholders use {{variable_name}}
syntax and are substituted at instantiation time.

Usage:
    registry = SkillRegistry()
    job = registry.instantiate("open-url-screenshot", {"url": "https://example.com"})
    execute(job, my_executor)
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml  # type: ignore
from pydantic import BaseModel, Field, model_validator

from src.planner import plan_from_steps
from src.state_store import Job

_SKILLS_DIR = Path("configs/skills")
_VAR_RE = re.compile(r"\{\{(\w+)\}\}")


# ---------------------------------------------------------------------------
# Skill schema
# ---------------------------------------------------------------------------

class SkillStep(BaseModel):
    index: int
    description: str
    risk_level: str = "low"


class Skill(BaseModel):
    name: str
    description: str
    variables: list[str] = Field(default_factory=list)   # required variable names
    steps: list[SkillStep]

    @model_validator(mode="after")
    def _steps_not_empty(self) -> "Skill":
        if not self.steps:
            raise ValueError(f"Skill '{self.name}' must define at least one step.")
        return self

    def variables_in_steps(self) -> set[str]:
        """Return all {{var}} names referenced in step descriptions."""
        found: set[str] = set()
        for step in self.steps:
            found.update(_VAR_RE.findall(step.description))
        return found

    def instantiate(self, variables: dict[str, str] | None = None) -> list[dict]:
        """Substitute variables and return a plain step-list dict ready for plan_from_steps."""
        variables = variables or {}
        missing = set(self.variables) - set(variables.keys())
        if missing:
            raise ValueError(f"Skill '{self.name}' missing required variables: {missing}")

        def _sub(text: str) -> str:
            def _replace(m: re.Match) -> str:
                key = m.group(1)
                return variables.get(key, m.group(0))
            return _VAR_RE.sub(_replace, text)

        return [
            {
                "index": s.index,
                "description": _sub(s.description),
                "risk_level": s.risk_level,
            }
            for s in self.steps
        ]


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

class SkillRegistry:
    """Loads all .yaml skill files from configs/skills/ at construction time."""

    def __init__(self, skills_dir: str | Path = _SKILLS_DIR) -> None:
        self._dir = Path(skills_dir)
        self._skills: dict[str, Skill] = {}
        self._load_all()

    def _load_all(self) -> None:
        if not self._dir.exists():
            return
        for path in self._dir.glob("*.yaml"):
            try:
                skill = _load_skill_file(path)
                self._skills[skill.name] = skill
            except Exception as exc:
                import warnings
                warnings.warn(f"Could not load skill '{path.name}': {exc}")

    def get(self, name: str) -> Skill:
        if name not in self._skills:
            available = sorted(self._skills.keys())
            raise KeyError(f"Skill '{name}' not found. Available: {available}")
        return self._skills[name]

    def list(self) -> list[str]:
        return sorted(self._skills.keys())

    def instantiate(
        self,
        name: str,
        variables: dict[str, str] | None = None,
        objective: str | None = None,
    ) -> Job:
        """Load skill, substitute variables, and return a ready-to-execute Job."""
        skill = self.get(name)
        steps = skill.instantiate(variables)
        obj = objective or f"{skill.name}: {skill.description}"
        return plan_from_steps(obj, steps)


# ---------------------------------------------------------------------------
# File loader
# ---------------------------------------------------------------------------

def _load_skill_file(path: str | Path) -> Skill:
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    return Skill.model_validate(raw)


def load_skill(name: str, skills_dir: str | Path = _SKILLS_DIR) -> Skill:
    path = Path(skills_dir) / f"{name}.yaml"
    if not path.exists():
        raise FileNotFoundError(f"Skill file not found: {path}")
    return _load_skill_file(path)
