"""Professional completion scorecard for Project Helix Operator.

This module provides an auditable, weighted completion score based on
repository evidence rather than subjective estimation.

CLI:
    python -m src.completion_scorecard
    python -m src.completion_scorecard --json
"""
from __future__ import annotations

import argparse
import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass
class CriterionResult:
    key: str
    weight: int
    score: float
    detail: str

    @property
    def weighted_points(self) -> float:
        return self.weight * self.score


@dataclass
class Scorecard:
    criteria: list[CriterionResult]

    @property
    def total_weight(self) -> int:
        return sum(c.weight for c in self.criteria)

    @property
    def weighted_points(self) -> float:
        return sum(c.weighted_points for c in self.criteria)

    @property
    def completion_percent(self) -> float:
        if self.total_weight == 0:
            return 0.0
        return (self.weighted_points / self.total_weight) * 100.0


def _read_text(path: Path) -> str:
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8", errors="ignore")


def _extract_python_modules_from_agents(agents_text: str) -> list[str]:
    return sorted(set(re.findall(r"python -m (src\.[\w_]+)", agents_text)))


def _module_has_main(module_file: Path) -> bool:
    text = _read_text(module_file)
    return (
        'if __name__ == "__main__"' in text
        or "if __name__ == '__main__'" in text
    )


def _declared_env_vars(env_example_text: str) -> set[str]:
    declared = set(re.findall(r"^(HELIX_[A-Z0-9_]+)=", env_example_text, flags=re.M))
    declared.add("OPENAI_API_KEY")
    return declared


def _used_env_vars(src_dir: Path) -> set[str]:
    used: set[str] = set()
    for py_file in src_dir.glob("*.py"):
        text = _read_text(py_file)
        used |= set(re.findall(r"os\.getenv\(\s*['\"](HELIX_[A-Z0-9_]+|OPENAI_API_KEY)", text))
    return used


def evaluate(repo_root: Path) -> Scorecard:
    agents = _read_text(repo_root / ".github" / "AGENTS.md")
    system_arch = _read_text(repo_root / "02-System-Architecture.md")
    env_example = _read_text(repo_root / ".env.example")

    src_dir = repo_root / "src"
    tests_dir = repo_root / "tests"

    # 1) Roadmap completion signal
    phase_complete = "Phase 15 (Request Deduplicator) is complete" in agents
    criteria: list[CriterionResult] = [
        CriterionResult(
            key="phase_roadmap_completion",
            weight=20,
            score=1.0 if phase_complete else 0.0,
            detail="Phase 15 completion marker present in .github/AGENTS.md"
            if phase_complete
            else "Phase completion marker missing in .github/AGENTS.md",
        )
    ]

    # 2) Architecture consistency (executor layer present in code + docs)
    executor_file_exists = (src_dir / "executor.py").exists()
    agents_mentions_executor = "src/executor.py" in agents
    system_arch_mentions_executor = "executor" in system_arch.lower()
    architecture_checks = [executor_file_exists, agents_mentions_executor, system_arch_mentions_executor]
    architecture_score = sum(1 for ok in architecture_checks if ok) / len(architecture_checks)
    criteria.append(
        CriterionResult(
            key="architecture_consistency",
            weight=20,
            score=architecture_score,
            detail=(
                f"executor file={executor_file_exists}, agents ref={agents_mentions_executor}, "
                f"architecture doc ref={system_arch_mentions_executor}"
            ),
        )
    )

    # 3) Command parity in AGENTS (python -m src.* command targets exist + have __main__)
    modules = _extract_python_modules_from_agents(agents)
    if modules:
        implemented = 0
        for module in modules:
            module_file = repo_root / (module.replace(".", "/") + ".py")
            if module_file.exists() and _module_has_main(module_file):
                implemented += 1
        command_parity_score = implemented / len(modules)
        command_detail = f"{implemented}/{len(modules)} documented python -m modules have CLI main blocks"
    else:
        command_parity_score = 0.0
        command_detail = "No python -m src.* commands found in .github/AGENTS.md"

    criteria.append(
        CriterionResult(
            key="cli_command_parity",
            weight=15,
            score=command_parity_score,
            detail=command_detail,
        )
    )

    # 4) Config hygiene (declared env vars match usage)
    declared = _declared_env_vars(env_example)
    used = _used_env_vars(src_dir)
    only_declared = declared - used
    only_used = used - declared
    if not declared and not used:
        config_score = 0.0
    else:
        union = len(declared | used)
        mismatches = len(only_declared) + len(only_used)
        config_score = max(0.0, 1.0 - (mismatches / max(1, union)))

    criteria.append(
        CriterionResult(
            key="config_hygiene",
            weight=15,
            score=config_score,
            detail=(
                f"unused declared={len(only_declared)}, undeclared used={len(only_used)}"
            ),
        )
    )

    # 5) Verification maturity (test footprint + pytest config hardening)
    test_file_count = len(list(tests_dir.glob("test_*.py"))) if tests_dir.exists() else 0
    pytest_ini_exists = (repo_root / "pytest.ini").exists()
    # Full score at >= 25 test files + pytest.ini present
    count_score = min(1.0, test_file_count / 25.0)
    verify_score = (count_score * 0.8) + (0.2 if pytest_ini_exists else 0.0)
    criteria.append(
        CriterionResult(
            key="verification_maturity",
            weight=15,
            score=verify_score,
            detail=f"test files={test_file_count}, pytest.ini={pytest_ini_exists}",
        )
    )

    # 6) Operational docs readiness
    required_docs = [
        repo_root / "07-Daily-Workflow.md",
        repo_root / "08-Metrics-and-Evaluation.md",
        repo_root / "docs" / "runbooks" / "incident-response.md",
        repo_root / "docs" / "runbooks" / "operator-daily.md",
        repo_root / ".instructions.md",
    ]
    docs_present = sum(1 for d in required_docs if d.exists())
    docs_score = docs_present / len(required_docs)
    criteria.append(
        CriterionResult(
            key="operational_readiness_docs",
            weight=15,
            score=docs_score,
            detail=f"{docs_present}/{len(required_docs)} required operation docs present",
        )
    )

    return Scorecard(criteria=criteria)


def format_text(scorecard: Scorecard) -> str:
    lines = [
        "=" * 64,
        "Project Helix Operator — Professional Completion Scorecard",
        "=" * 64,
    ]
    for c in scorecard.criteria:
        lines.append(
            f"- {c.key}: {c.score * 100:.1f}% of weight {c.weight} "
            f"(points={c.weighted_points:.2f})"
        )
        lines.append(f"  {c.detail}")
    lines.append("-" * 64)
    lines.append(f"Total weighted points: {scorecard.weighted_points:.2f} / {scorecard.total_weight}")
    lines.append(f"Professional completion: {scorecard.completion_percent:.2f}%")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Compute professional completion scorecard.")
    parser.add_argument("--json", action="store_true", help="Print scorecard as JSON")
    parser.add_argument("--root", default=".", help="Repository root path")
    args = parser.parse_args()

    scorecard = evaluate(Path(args.root).resolve())
    if args.json:
        payload = {
            "criteria": [
                {
                    **asdict(c),
                    "weighted_points": c.weighted_points,
                }
                for c in scorecard.criteria
            ],
            "total_weight": scorecard.total_weight,
            "weighted_points": scorecard.weighted_points,
            "completion_percent": scorecard.completion_percent,
        }
        print(json.dumps(payload, indent=2))
    else:
        print(format_text(scorecard))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
