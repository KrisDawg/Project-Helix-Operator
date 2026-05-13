"""Telemetry module — structured JSON action log.

Every ActionResult is appended to a newline-delimited JSON log file so the
audit trail is machine-readable and tamper-evident.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from dotenv import load_dotenv

from src.schema import ActionResult

load_dotenv()

_LOG_DIR = Path(os.getenv("HELIX_LOG_DIR", "logs"))
_LOG_FILE = _LOG_DIR / "actions.jsonl"

# Human-readable console logger
_console = logging.getLogger("helix")
if not _console.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    _console.addHandler(_handler)
    _console.setLevel(logging.INFO)


def record(result: ActionResult) -> None:
    """Append an ActionResult to the structured log and emit a console line."""
    _LOG_DIR.mkdir(parents=True, exist_ok=True)
    with _LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(result.model_dump_json() + "\n")

    level = logging.INFO if result.succeeded() else logging.WARNING
    _console.log(
        level,
        "[%s] %s | tool=%s risk=%s result=%s | %s",
        result.timestamp.isoformat(),
        result.action,
        result.tool,
        result.risk_level.value,
        result.result_code.value,
        result.detail,
    )
