"""Tests for professional completion scorecard."""
from __future__ import annotations

from pathlib import Path

from src.completion_scorecard import evaluate


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_evaluate_happy_path(tmp_path: Path):
    # Core docs
    _write(
        tmp_path / ".github" / "AGENTS.md",
        "\n".join(
            [
                "Phase 15 (Request Deduplicator) is complete.",
                "python -m src.foo",
                "src/executor.py",
            ]
        ),
    )
    _write(tmp_path / "02-System-Architecture.md", "Executor layer uses executor module")
    _write(tmp_path / ".env.example", "OPENAI_API_KEY=\nHELIX_FOO=1\n")
    _write(tmp_path / "pytest.ini", "[pytest]\n")

    # Required docs
    _write(tmp_path / "07-Daily-Workflow.md", "x")
    _write(tmp_path / "08-Metrics-and-Evaluation.md", "x")
    _write(tmp_path / "docs" / "runbooks" / "incident-response.md", "x")
    _write(tmp_path / "docs" / "runbooks" / "operator-daily.md", "x")
    _write(tmp_path / ".instructions.md", "x")

    # Source files
    _write(
        tmp_path / "src" / "foo.py",
        "import os\nX=os.getenv('HELIX_FOO')\nif __name__ == '__main__':\n    print('ok')\n",
    )
    _write(tmp_path / "src" / "executor.py", "if __name__ == '__main__':\n    print('ok')\n")

    # Tests footprint (25 files for full verification score)
    for i in range(25):
        _write(tmp_path / "tests" / f"test_{i}.py", "def test_x():\n    assert True\n")

    scorecard = evaluate(tmp_path)
    assert scorecard.total_weight == 100
    assert scorecard.completion_percent >= 90.0


def test_evaluate_cli_parity_partial_when_missing_main(tmp_path: Path):
    _write(
        tmp_path / ".github" / "AGENTS.md",
        "\n".join(
            [
                "Phase 15 (Request Deduplicator) is complete.",
                "python -m src.a",
                "python -m src.b",
                "src/executor.py",
            ]
        ),
    )
    _write(tmp_path / "02-System-Architecture.md", "executor")
    _write(tmp_path / ".env.example", "OPENAI_API_KEY=\n")
    _write(tmp_path / "src" / "executor.py", "if __name__ == '__main__':\n    pass\n")
    _write(tmp_path / "src" / "a.py", "if __name__ == '__main__':\n    pass\n")
    _write(tmp_path / "src" / "b.py", "print('no main')\n")

    scorecard = evaluate(tmp_path)
    cli = next(c for c in scorecard.criteria if c.key == "cli_command_parity")
    assert 0.4 < cli.score < 0.6
