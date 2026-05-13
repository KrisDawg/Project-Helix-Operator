"""Unit tests for the skill template system."""
import textwrap
from pathlib import Path

import pytest
import yaml

from src.skills import Skill, SkillRegistry, SkillStep, load_skill


def _write_skill(tmp_path: Path, data: dict) -> Path:
    p = tmp_path / f"{data['name']}.yaml"
    p.write_text(yaml.dump(data), encoding="utf-8")
    return p


# ---------------------------------------------------------------------------
# Skill model validation
# ---------------------------------------------------------------------------

class TestSkillModel:
    def test_valid_skill_parses(self):
        skill = Skill(
            name="test",
            description="A test skill",
            variables=["url"],
            steps=[SkillStep(index=0, description="navigate to {{url}}", risk_level="low")],
        )
        assert skill.name == "test"

    def test_empty_steps_rejected(self):
        with pytest.raises(Exception):
            Skill(name="bad", description="no steps", steps=[])

    def test_variable_substitution(self):
        skill = Skill(
            name="test",
            description="desc",
            variables=["url"],
            steps=[SkillStep(index=0, description="navigate to {{url}}", risk_level="low")],
        )
        steps = skill.instantiate({"url": "https://example.com"})
        assert steps[0]["description"] == "navigate to https://example.com"

    def test_missing_required_variable_raises(self):
        skill = Skill(
            name="test",
            description="desc",
            variables=["url"],
            steps=[SkillStep(index=0, description="navigate to {{url}}", risk_level="low")],
        )
        with pytest.raises(ValueError, match="missing required variables"):
            skill.instantiate({})

    def test_extra_variables_ignored(self):
        skill = Skill(
            name="test",
            description="desc",
            variables=["url"],
            steps=[SkillStep(index=0, description="navigate to {{url}}", risk_level="low")],
        )
        steps = skill.instantiate({"url": "https://example.com", "extra": "ignored"})
        assert "extra" not in steps[0]["description"]

    def test_unreferenced_placeholder_preserved(self):
        """A {{var}} in a step that is NOT in variables list should be left as-is."""
        skill = Skill(
            name="test",
            description="desc",
            variables=[],
            steps=[SkillStep(index=0, description="click {{unknown}}", risk_level="low")],
        )
        steps = skill.instantiate({})
        assert "{{unknown}}" in steps[0]["description"]


# ---------------------------------------------------------------------------
# SkillRegistry
# ---------------------------------------------------------------------------

class TestSkillRegistry:
    def test_loads_yaml_file(self, tmp_path, monkeypatch):
        _write_skill(tmp_path, {
            "name": "my-skill",
            "description": "desc",
            "variables": ["url"],
            "steps": [{"index": 0, "description": "navigate to {{url}}", "risk_level": "low"}],
        })
        registry = SkillRegistry(skills_dir=tmp_path)
        assert "my-skill" in registry.list()

    def test_get_unknown_raises_key_error(self, tmp_path):
        registry = SkillRegistry(skills_dir=tmp_path)
        with pytest.raises(KeyError):
            registry.get("does-not-exist")

    def test_empty_dir_returns_empty_list(self, tmp_path):
        registry = SkillRegistry(skills_dir=tmp_path)
        assert registry.list() == []

    def test_instantiate_creates_job(self, tmp_path, monkeypatch):
        import src.state_store as ss
        monkeypatch.setattr(ss, "_JOBS_DIR", tmp_path / "jobs")
        _write_skill(tmp_path, {
            "name": "snap",
            "description": "screenshot",
            "variables": ["url"],
            "steps": [{"index": 0, "description": "navigate to {{url}}", "risk_level": "low"}],
        })
        registry = SkillRegistry(skills_dir=tmp_path)
        job = registry.instantiate("snap", {"url": "https://example.com"})
        assert job.steps[0].description == "navigate to https://example.com"

    def test_malformed_yaml_skips_gracefully(self, tmp_path):
        bad = tmp_path / "broken.yaml"
        bad.write_text("not: valid: yaml: skill\nsteps:", encoding="utf-8")
        # Should not raise; emits warning and skips bad file.
        with pytest.warns(UserWarning, match="Could not load skill 'broken.yaml'"):
            registry = SkillRegistry(skills_dir=tmp_path)
        assert "broken" not in registry.list()

    def test_builtin_skills_load(self):
        """Verify all shipped YAML skills load without error."""
        registry = SkillRegistry()  # uses configs/skills/
        for name in [
            "open-url-screenshot",
            "fill-and-submit-form",
            "multi-page-scrape",
            "generate-report",
        ]:
            assert name in registry.list(), f"Built-in skill '{name}' not found"
