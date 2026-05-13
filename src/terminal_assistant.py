"""Terminal Assistant — plain-language CLI for Helix operator commands.

Lets operators type simple requests like:
- "start the orchestrator"
- "show queue status"
- "run objective check invoices"

The assistant maps natural-language intents to existing module CLIs and
executes only allowlisted commands.

Usage:
    python -m src.terminal_assistant
"""
from __future__ import annotations

import argparse
from datetime import datetime
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass
from typing import Sequence

from src import runner as runner_mod
from src.agent_executor import execute_step as execute_agent_step
from src.callable_memory import clear_all as clear_callable_memory
from src.callable_memory import list_recent as list_recent_callable_memory
from src.callable_memory import list_pinned as list_pinned_callable_memory
from src.callable_memory import forget as forget_callable_memory
from src.callable_memory import get as get_callable_memory
from src.callable_memory import pin as pin_callable_memory
from src.callable_memory import recall as recall_callable_memory
from src.callable_memory import remember as remember_callable_memory
from src.callable_memory import rename_tag as rename_callable_memory_tag
from src.callable_memory import suggest_tags as suggest_memory_tags
from src.callable_memory import tag as tag_callable_memory
from src.callable_memory import untag as untag_callable_memory
from src.callable_memory import list_tagged as list_tagged_callable_memory
from src.callable_memory import unpin as unpin_callable_memory
from src.interaction_memory import record_interaction
from src.state_store import Step


@dataclass
class CommandPlan:
    module: str
    args: list[str]
    description: str
    requires_confirmation: bool = False

    @property
    def shell_preview(self) -> str:
        parts = [sys.executable, "-m", self.module, *self.args]
        return " ".join(shlex.quote(p) for p in parts)


class HelixTerminalAssistant:
    """Maps plain-language requests to allowlisted Helix CLI commands."""

    def __init__(self, use_copilot: bool = False, copilot_cli: str = "copilot") -> None:
        self._allowlisted_modules = {
            "src.operator",
            "src.scheduler",
            "src.watchdog",
            "src.job_queue",
            "src.rate_limiter",
            "src.circuit_breaker",
            "src.deduplicator",
            "src.metrics",
            "src.reporter",
            "src.completion_scorecard",
            "src.runner",
            "src.config_validator",
            "src.notifier",
        }
        self.use_copilot = use_copilot
        self.copilot_cli = copilot_cli
        self.agentic_mode = os.getenv("HELIX_TERMINAL_AGENTIC", "false").lower() == "true"
        self.last_copilot_error: str | None = None
        self.last_copilot_reply: str | None = None
        self.last_agentic_reply: str | None = None

    @staticmethod
    def _auto_memory_enabled() -> bool:
        return os.getenv("HELIX_INTERACTION_MEMORY_AUTO", "true").lower() == "true"

    def record_interaction_memory(self, user_text: str, assistant_text: str, source: str) -> None:
        if not self._auto_memory_enabled():
            return
        try:
            record_interaction(user_text=user_text, assistant_text=assistant_text, source=source)
        except Exception:
            # Memory extraction is best-effort and must not block operator flow.
            return

    def plan_for_input(self, user_text: str) -> CommandPlan | None:
        text = user_text.strip()
        lower = text.lower()

        if not text:
            return None

        # Operator / orchestrator
        if self._contains_any(lower, ["start", "launch", "boot"]) and self._contains_any(lower, ["orchestrator", "operator", "system"]):
            return CommandPlan("src.operator", ["start"], "Start all Helix services")
        if "no dashboard" in lower and self._contains_any(lower, ["start", "launch"]) and self._contains_any(lower, ["orchestrator", "operator"]):
            return CommandPlan("src.operator", ["start", "--no-dashboard"], "Start services without dashboard")
        if self._contains_any(lower, ["status", "health"]) and self._contains_any(lower, ["orchestrator", "operator", "system"]):
            return CommandPlan("src.operator", ["status"], "Show orchestrator status")
        if self._contains_any(lower, ["stop", "shutdown"]) and self._contains_any(lower, ["orchestrator", "operator", "system"]):
            return CommandPlan("src.operator", ["stop"], "Stop orchestrator", requires_confirmation=True)

        # Runner
        run_match = re.match(r"^(run|do|execute)\s+(objective|job)?\s*(.+)$", lower)
        if run_match and run_match.group(3).strip():
            objective = text[run_match.start(3):].strip()
            return CommandPlan("src.runner", ["run", objective], f"Run objective: {objective}")

        resume_match = re.match(r"^(resume)\s+([a-zA-Z0-9_-]+)$", lower)
        if resume_match:
            return CommandPlan("src.runner", ["resume", resume_match.group(2)], "Resume job")

        # Queue
        if self._contains_any(lower, ["queue stats", "queue status", "how many queued"]):
            return CommandPlan("src.job_queue", ["stats"], "Show queue status")
        if self._contains_any(lower, ["list queue", "show queue"]):
            return CommandPlan("src.job_queue", ["list"], "List queue entries")
        if self._contains_any(lower, ["clear queue", "empty queue"]):
            return CommandPlan("src.job_queue", ["clear"], "Clear queued entries", requires_confirmation=True)

        # Scheduler
        if self._contains_any(lower, ["list schedules", "show schedules"]):
            return CommandPlan("src.scheduler", ["list"], "List schedules")
        if self._contains_any(lower, ["start scheduler", "run scheduler"]):
            return CommandPlan("src.scheduler", ["start"], "Start scheduler daemon")

        # Watchdog
        if self._contains_any(lower, ["watchdog status", "health checks", "run checks"]):
            return CommandPlan("src.watchdog", ["status"], "Run watchdog checks")

        # Reporting / metrics / completion
        if self._contains_any(lower, ["metrics", "quality report"]):
            return CommandPlan("src.metrics", [], "Show metrics report")
        if self._contains_any(lower, ["weekly report", "generate report"]):
            return CommandPlan("src.reporter", [], "Generate weekly report")
        if self._contains_any(lower, ["completion", "scorecard", "professional completion"]):
            return CommandPlan("src.completion_scorecard", [], "Compute completion scorecard")

        # Validation / notifier
        if self._contains_any(lower, ["validate config", "validate configs", "check configs"]):
            return CommandPlan("src.operator", ["validate"], "Validate project configs")
        if self._contains_any(lower, ["notifier status", "notification status"]):
            return CommandPlan("src.notifier", ["status"], "Show notification channel status")

        if self.use_copilot:
            return self._plan_via_copilot(text)

        return None

    def execute_plan(self, plan: CommandPlan, timeout_seconds: int = 180) -> tuple[int, str, str]:
        if plan.module not in self._allowlisted_modules:
            raise ValueError(f"Module not allowlisted: {plan.module}")

        cmd = self._build_cmd(plan)

        if self._is_long_running(plan):
            pid, log_path = self._launch_background(cmd)
            return (
                0,
                (
                    f"Started in background (PID {pid}).\n"
                    f"Logs: {log_path}\n"
                    "Use 'show orchestrator status' to check health."
                ),
                "",
            )

        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()

    @staticmethod
    def _build_cmd(plan: CommandPlan) -> list[str]:
        return [sys.executable, "-m", plan.module, *plan.args]

    @staticmethod
    def _is_long_running(plan: CommandPlan) -> bool:
        first_arg = plan.args[0] if plan.args else ""
        return (
            (plan.module == "src.operator" and first_arg == "start")
            or (plan.module == "src.scheduler" and first_arg == "start")
            or (plan.module == "src.watchdog" and first_arg == "start")
            or (plan.module == "src.job_queue" and first_arg == "start")
        )

    @staticmethod
    def _launch_background(cmd: list[str]) -> tuple[int, str]:
        log_root = Path(os.getenv("HELIX_LOG_DIR", "logs")) / "assistant_runs"
        log_root.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        log_path = log_root / f"run-{stamp}.log"

        creationflags = 0
        if sys.platform == "win32":
            detached = getattr(subprocess, "DETACHED_PROCESS", 0)
            new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            creationflags = detached | new_group

        with log_path.open("a", encoding="utf-8") as log_file:
            proc = subprocess.Popen(  # noqa: S603
                cmd,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                text=True,
                creationflags=creationflags,
            )
        return proc.pid, str(log_path)

    @staticmethod
    def _contains_any(text: str, options: Sequence[str]) -> bool:
        return any(opt in text for opt in options)

    def _is_conversational_question(self, user_text: str) -> bool:
        text = user_text.strip().lower()
        return text.endswith("?") or text.startswith(("what ", "how ", "why ", "who ", "can you ", "could you ", "tell me ", "show me "))

    def _looks_like_objective(self, user_text: str) -> bool:
        text = user_text.strip().lower()
        return self._contains_any(
            text,
            ["open ", "launch ", "start ", "run ", "build ", "fix ", "search ", "navigate ", "click ", "fill ", "type ", "inspect ", "review ", "summarize ", "compare ", "install ", "research "],
        )

    @staticmethod
    def _is_screen_read_request(user_text: str) -> bool:
        text = user_text.strip().lower()
        return any(
            phrase in text
            for phrase in (
                "what's on screen",
                "what is on screen",
                "what do you see",
                "read screen",
                "read current screen",
                "summarize screen",
                "summarise screen",
                "summarize visible",
                "summarise visible",
            )
        )

    @staticmethod
    def _is_screen_watch_request(user_text: str) -> bool:
        text = user_text.strip().lower()
        return any(
            phrase in text
            for phrase in (
                "watch screen",
                "monitor screen",
                "live screen",
                "real-time screen",
                "realtime screen",
            )
        )

    @staticmethod
    def _extract_memory_write_request(user_text: str) -> str | None:
        text = user_text.strip()
        match = re.search(r"^(?:remember|memorize)\s+(?:that\s+)?(.+)$", text, re.IGNORECASE)
        if match:
            payload = match.group(1).strip().strip('"').strip("'")
            return payload if payload else None

        match = re.search(r"^save\s+(?:\"([^\"]+)\"|'([^']+)')\s+to\s+memory$", text, re.IGNORECASE)
        if match:
            return (match.group(1) or match.group(2) or "").strip()
        return None

    @staticmethod
    def _extract_memory_recall_query(user_text: str) -> str | None:
        text = user_text.strip()
        lowered = text.lower()
        if lowered in {"show memories", "show memory", "list memories", "list memory"}:
            return "*recent*"

        match = re.search(r"^(?:recall|remember)\s+(?:about\s+)?(.+)$", text, re.IGNORECASE)
        if match and not lowered.startswith("remember that"):
            query = match.group(1).strip().strip('"').strip("'")
            return query if query else None

        match = re.search(r"^what\s+do\s+you\s+remember\s+about\s+(.+)$", text, re.IGNORECASE)
        if match:
            query = match.group(1).strip().strip('"').strip("'")
            return query if query else None

        return None

    @staticmethod
    def _extract_memory_pin_request(user_text: str) -> str | None:
        text = user_text.strip()
        match = re.search(r"^(?:pin|star)\s+(?:memory\s+)?([a-zA-Z0-9_-]+)$", text, re.IGNORECASE)
        if match:
            return match.group(1)
        return None

    @staticmethod
    def _extract_memory_unpin_request(user_text: str) -> str | None:
        text = user_text.strip()
        match = re.search(r"^(?:unpin|unstar)\s+(?:memory\s+)?([a-zA-Z0-9_-]+)$", text, re.IGNORECASE)
        if match:
            return match.group(1)
        return None

    @staticmethod
    def _extract_memory_forget_request(user_text: str) -> str | None:
        text = user_text.strip()
        match = re.search(r"^(?:forget|delete|remove)\s+(?:memory\s+)?([a-zA-Z0-9_-]+)$", text, re.IGNORECASE)
        if match:
            return match.group(1)
        return None

    @staticmethod
    def _is_memory_clear_request(user_text: str) -> bool:
        lowered = user_text.strip().lower()
        return lowered in {"clear memories", "clear memory", "flush memories", "flush memory"}

    @staticmethod
    def _is_memory_list_pinned_request(user_text: str) -> bool:
        lowered = user_text.strip().lower()
        return lowered in {
            "show pinned memories",
            "show pinned memory",
            "list pinned memories",
            "list pinned memory",
            "show pins",
            "list pins",
        }

    @staticmethod
    def _extract_memory_tag_request(user_text: str) -> tuple[str, list[str]] | None:
        text = user_text.strip()
        match = re.search(
            r"^(?:tag)\s+(?:memory\s+)?([a-zA-Z0-9_-]+)\s+(?:as|with)\s+(.+)$",
            text,
            re.IGNORECASE,
        )
        if not match:
            return None
        memory_id = match.group(1)
        raw_tags = match.group(2)
        tag_items = [item.strip().strip('"').strip("'") for item in raw_tags.split(",")]
        tags = [item for item in tag_items if item]
        if not tags:
            return None
        return memory_id, tags

    @staticmethod
    def _extract_memory_tag_query(user_text: str) -> str | None:
        text = user_text.strip()
        match = re.search(
            r"^(?:show|list)\s+memories\s+tagged\s+(.+)$",
            text,
            re.IGNORECASE,
        )
        if not match:
            return None
        return match.group(1).strip().strip('"').strip("'")

    @staticmethod
    def _is_memory_tag_command(user_text: str) -> bool:
        return user_text.strip().lower().startswith("tag ")

    @staticmethod
    def _is_memory_untag_command(user_text: str) -> bool:
        return user_text.strip().lower().startswith("untag ")

    @staticmethod
    def _is_memory_rename_tag_command(user_text: str) -> bool:
        return user_text.strip().lower().startswith("rename tag ")

    @staticmethod
    def _is_memory_tag_query_command(user_text: str) -> bool:
        lowered = user_text.strip().lower()
        return lowered.startswith("show memories tagged") or lowered.startswith("list memories tagged")

    @staticmethod
    def _extract_memory_untag_request(user_text: str) -> tuple[str, list[str]] | None:
        text = user_text.strip()
        match = re.search(
            r"^(?:untag)\s+(?:memory\s+)?([a-zA-Z0-9_-]+)\s+from\s+(.+)$",
            text,
            re.IGNORECASE,
        )
        if not match:
            return None
        memory_id = match.group(1)
        raw_tags = match.group(2)
        tag_items = [item.strip().strip('"').strip("'") for item in raw_tags.split(",")]
        tags = [item for item in tag_items if item]
        if not tags:
            return None
        return memory_id, tags

    @staticmethod
    def _extract_memory_rename_tag_request(user_text: str) -> tuple[str, str] | None:
        text = user_text.strip()
        match = re.search(
            r"^(?:rename)\s+tag\s+(.+?)\s+to\s+(.+)$",
            text,
            re.IGNORECASE,
        )
        if not match:
            return None
        old_tag = match.group(1).strip().strip('"').strip("'")
        new_tag = match.group(2).strip().strip('"').strip("'")
        if not old_tag or not new_tag:
            return None
        return old_tag, new_tag

    @staticmethod
    def _extract_memory_tag_suggestion_request(user_text: str) -> str | None:
        text = user_text.strip()
        match = re.search(
            r"^(?:suggest)\s+memory\s+tags\s+for\s+(.+)$",
            text,
            re.IGNORECASE,
        )
        if not match:
            return None
        objective = match.group(1).strip().strip('"').strip("'")
        return objective if objective else None

    def _capabilities_reply(self) -> str:
        return (
            "I can help in three ways right now:\n"
            "1. Run safe Helix commands like status, reports, queue tools, and completion checks.\n"
            "2. In agentic mode, plan broader objectives and try desktop/browser actions for things like opening sites, clicking, typing, moving/dragging the mouse, screenshots, reading what is visible on screen, and interacting with labeled fields and buttons.\n"
            "3. Use safe terminal/powershell requests through the Helix allowlist and perform workspace-confined file reads/writes/edits.\n"
            "4. Use callable memory commands like remember/recall on top of automatic memory extraction.\n"
            "5. Pin, unpin, tag, untag, rename tags, forget, or clear callable memories by id.\n"
            "6. Explain what the operator can do and what the next safe step should be.\n\n"
            "Examples:\n"
            "- show queue status\n"
            "- generate weekly report\n"
            "- show professional completion\n"
            "- remember that I prefer concise summaries\n"
            "- what do you remember about summaries\n"
            "- show memories\n"
            "- pin memory abc123\n"
            "- unpin memory abc123\n"
            "- show pinned memories\n"
            "- tag memory abc123 as reliability,workflow\n"
            "- show memories tagged reliability\n"
            "- untag memory abc123 from workflow\n"
            "- rename tag reliability to stability\n"
            "- suggest memory tags for stabilize dashboard retries\n"
            "- forget memory abc123\n"
            "- clear memories\n"
            "- open https://example.com and inspect the page\n"
            "- run in powershell: show queue status\n"
            "- write \"hello\" to file \"notes/today.txt\"\n"
            "- read file \"notes/today.txt\"\n"
            "- take a screenshot of the current window\n"
            "- move mouse to (400, 300)\n"
            "- drag from (10, 20) to (300, 200)\n"
            "- click button labeled \"Settings\"\n"
            "- type \"alice\" into field labeled \"Name\"\n"
            "- click button next to \"Search\"\n"
            "- type \"bob\" into field below \"Email\"\n"
            "- switch window \"Chrome\"\n"
            "- summarize screen\n"
            "- watch screen for 5 seconds\n"
            "- scroll to text \"Downloads\"\n"
            "- click text \"Settings\"\n"
            "- what is on screen?"
        )

    @staticmethod
    def _format_job_summary(job) -> str:
        lines = [f"Job {job.job_id}: {job.objective}", f"Status: {job.status.value}"]
        for step in job.steps:
            lines.append(f"- [{step.status}] {step.description} ({step.risk_level})")
        return "\n".join(lines)

    def handle_agentic_input(self, user_text: str) -> str | None:
        self.last_agentic_reply = None

        if self._is_memory_clear_request(user_text):
            removed = clear_callable_memory()
            self.last_agentic_reply = f"Cleared callable memory log ({removed} records removed)."
            return self.last_agentic_reply

        pin_request = self._extract_memory_pin_request(user_text)
        if pin_request:
            current = get_callable_memory(pin_request)
            if current is None:
                self.last_agentic_reply = f"No callable memory found for id: {pin_request}"
                return self.last_agentic_reply
            pinned = pin_callable_memory(pin_request)
            if pinned is None:
                self.last_agentic_reply = f"Could not pin callable memory id: {pin_request}"
                return self.last_agentic_reply
            self.last_agentic_reply = f"Pinned callable memory {pinned.memory_id}: {pinned.text}"
            return self.last_agentic_reply

        unpin_request = self._extract_memory_unpin_request(user_text)
        if unpin_request:
            current = get_callable_memory(unpin_request)
            if current is None:
                self.last_agentic_reply = f"No callable memory found for id: {unpin_request}"
                return self.last_agentic_reply
            unpinned = unpin_callable_memory(unpin_request)
            if unpinned is None:
                self.last_agentic_reply = f"Could not unpin callable memory id: {unpin_request}"
                return self.last_agentic_reply
            self.last_agentic_reply = f"Unpinned callable memory {unpinned.memory_id}: {unpinned.text}"
            return self.last_agentic_reply

        if self._is_memory_list_pinned_request(user_text):
            rows = list_pinned_callable_memory(limit=8)
            if not rows:
                self.last_agentic_reply = "No pinned callable memories saved yet."
                return self.last_agentic_reply
            listing = "\n".join(f"- [{item.memory_id}] {item.text}" for item in rows)
            self.last_agentic_reply = f"Pinned callable memories:\n{listing}"
            return self.last_agentic_reply

        tag_request = self._extract_memory_tag_request(user_text)
        if tag_request:
            memory_id, tags = tag_request
            current = get_callable_memory(memory_id)
            if current is None:
                self.last_agentic_reply = f"No callable memory found for id: {memory_id}"
                return self.last_agentic_reply
            tagged = tag_callable_memory(memory_id, tags)
            if tagged is None:
                self.last_agentic_reply = f"Could not tag callable memory id: {memory_id}"
                return self.last_agentic_reply
            self.last_agentic_reply = f"Tagged callable memory {tagged.memory_id} with: {', '.join(tagged.tags)}"
            return self.last_agentic_reply
        if self._is_memory_tag_command(user_text):
            self.last_agentic_reply = (
                "Invalid tag command. Use: tag memory <id> as <tag1>, <tag2>"
            )
            return self.last_agentic_reply

        tag_query = self._extract_memory_tag_query(user_text)
        if tag_query:
            rows = list_tagged_callable_memory(tag_query, limit=8)
            if not rows:
                self.last_agentic_reply = f"No callable memories found with tag: {tag_query}"
                return self.last_agentic_reply
            listing = "\n".join(f"- [{item.memory_id}] {item.text}" for item in rows)
            self.last_agentic_reply = f"Callable memories tagged '{tag_query}':\n{listing}"
            return self.last_agentic_reply
        if self._is_memory_tag_query_command(user_text):
            self.last_agentic_reply = (
                "Invalid tag query. Use: show memories tagged <tag>"
            )
            return self.last_agentic_reply

        untag_request = self._extract_memory_untag_request(user_text)
        if untag_request:
            memory_id, tags = untag_request
            current = get_callable_memory(memory_id)
            if current is None:
                self.last_agentic_reply = f"No callable memory found for id: {memory_id}"
                return self.last_agentic_reply
            untagged = untag_callable_memory(memory_id, tags)
            if untagged is None:
                self.last_agentic_reply = f"Could not untag callable memory id: {memory_id}"
                return self.last_agentic_reply
            if untagged.tags:
                self.last_agentic_reply = f"Updated tags for callable memory {untagged.memory_id}: {', '.join(untagged.tags)}"
            else:
                self.last_agentic_reply = f"Removed all tags from callable memory {untagged.memory_id}."
            return self.last_agentic_reply
        if self._is_memory_untag_command(user_text):
            self.last_agentic_reply = (
                "Invalid untag command. Use: untag memory <id> from <tag1>, <tag2>"
            )
            return self.last_agentic_reply

        rename_tag_request = self._extract_memory_rename_tag_request(user_text)
        if rename_tag_request:
            old_tag, new_tag = rename_tag_request
            if old_tag.strip().lower() == new_tag.strip().lower():
                self.last_agentic_reply = "Invalid rename command. Old and new tags must be different."
                return self.last_agentic_reply
            changed = rename_callable_memory_tag(old_tag, new_tag)
            self.last_agentic_reply = (
                f"Renamed tag '{old_tag}' to '{new_tag}' on {changed} callable memories."
            )
            return self.last_agentic_reply
        if self._is_memory_rename_tag_command(user_text):
            self.last_agentic_reply = (
                "Invalid rename command. Use: rename tag <old> to <new>"
            )
            return self.last_agentic_reply

        tag_suggestion_request = self._extract_memory_tag_suggestion_request(user_text)
        if tag_suggestion_request:
            suggestions = suggest_memory_tags(tag_suggestion_request, limit=5)
            if not suggestions:
                self.last_agentic_reply = "No strong tag suggestions yet. Try concise keywords from the objective."
                return self.last_agentic_reply
            self.last_agentic_reply = f"Suggested memory tags: {', '.join(suggestions)}"
            return self.last_agentic_reply

        forget_request = self._extract_memory_forget_request(user_text)
        if forget_request:
            current = get_callable_memory(forget_request)
            if current is None:
                self.last_agentic_reply = f"No callable memory found for id: {forget_request}"
                return self.last_agentic_reply
            forgotten = forget_callable_memory(forget_request)
            if forgotten is None:
                self.last_agentic_reply = f"Could not forget callable memory id: {forget_request}"
                return self.last_agentic_reply
            self.last_agentic_reply = f"Forgot callable memory {forgotten.memory_id}."
            return self.last_agentic_reply

        memory_write = self._extract_memory_write_request(user_text)
        if memory_write:
            record = remember_callable_memory(memory_write, source="user")
            self.last_agentic_reply = f"Saved to callable memory ({record.memory_id}): {record.text}"
            return self.last_agentic_reply

        memory_query = self._extract_memory_recall_query(user_text)
        if memory_query:
            if memory_query == "*recent*":
                rows = list_recent_callable_memory(limit=8)
                if not rows:
                    self.last_agentic_reply = "No callable memories saved yet."
                    return self.last_agentic_reply
                listing = "\n".join(
                    f"- [{item.memory_id}] {item.text}"
                    + (
                        f" (tags: {', '.join(getattr(item, 'tags', []))})"
                        if getattr(item, "tags", [])
                        else ""
                    )
                    for item in rows
                )
                self.last_agentic_reply = f"Recent callable memories:\n{listing}"
                return self.last_agentic_reply

            hits = recall_callable_memory(memory_query, top_n=5)
            if not hits:
                self.last_agentic_reply = f"No callable memory matched: {memory_query}"
                return self.last_agentic_reply
            listing = "\n".join(f"- [{item.memory_id}] {item.text}" for item in hits)
            self.last_agentic_reply = f"Callable memory recall for '{memory_query}':\n{listing}"
            return self.last_agentic_reply

        if self._is_screen_watch_request(user_text):
            result = execute_agent_step(Step(index=0, description=user_text, risk_level="low"))
            self.last_agentic_reply = result.detail
            return self.last_agentic_reply

        if self._is_screen_read_request(user_text):
            result = execute_agent_step(Step(index=0, description="read current screen", risk_level="low"))
            self.last_agentic_reply = result.detail
            return self.last_agentic_reply

        if self._is_conversational_question(user_text):
            self.last_agentic_reply = self._capabilities_reply()
            return self.last_agentic_reply

        if not self._looks_like_objective(user_text):
            return None

        try:
            job = runner_mod.run(user_text, execute_agent_step)
        except KeyError:
            self.last_agentic_reply = "Set OPENAI_API_KEY to let the agent plan broader objectives."
            return self.last_agentic_reply
        except Exception as exc:
            self.last_agentic_reply = f"Agentic execution failed: {type(exc).__name__}: {exc}"
            return self.last_agentic_reply

        self.last_agentic_reply = self._format_job_summary(job)
        return self.last_agentic_reply

    def _plan_via_copilot(self, user_text: str) -> CommandPlan | None:
        """Ask GitHub Copilot CLI for a Helix command, then parse safely."""
        self.last_copilot_error = None
        self.last_copilot_reply = None

        instruction = (
            "Respond to the user's request as a Helix assistant. "
            "If a Helix command is appropriate, output exactly one command line in this format: python -m <module> <args>. "
            "If the request is conversational or informational, answer in plain English instead of giving a command. "
            "Allowed modules: src.operator, src.scheduler, src.watchdog, src.job_queue, "
            "src.rate_limiter, src.circuit_breaker, src.deduplicator, src.metrics, "
            "src.reporter, src.completion_scorecard, src.runner, src.config_validator, src.notifier. "
            f"Request: {user_text}"
        )

        commands = (
            [self.copilot_cli, "-p", instruction],
            ["gh", "copilot", "suggest", instruction],
        )

        for cmd in commands:
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
            except FileNotFoundError:
                continue
            except subprocess.TimeoutExpired:
                self.last_copilot_error = "Copilot request timed out."
                return None

            if proc.returncode != 0:
                self.last_copilot_error = (proc.stderr or proc.stdout or "Copilot command failed").strip()
                continue

            raw_reply = proc.stdout.strip()
            plan = self._extract_safe_plan(raw_reply)
            if plan is not None:
                return plan

            if raw_reply and not self._contains_command_like_text(raw_reply):
                self.last_copilot_error = None
                self.last_copilot_reply = raw_reply
                return None

            if raw_reply:
                self.last_copilot_error = "Copilot response did not include a safe Helix command."

        self.last_copilot_error = (
            "Copilot CLI not found. Install the standalone `copilot` CLI or make sure `gh copilot suggest` is available."
        )
        return None

    def _extract_safe_plan(self, text: str) -> CommandPlan | None:
        """Extract first safe `python -m src.*` command from Copilot text."""
        for raw_line in text.splitlines():
            line = raw_line.strip().strip("`")
            match = re.match(r"^python\s+-m\s+(src\.[\w_]+)(?:\s+(.*))?$", line)
            if not match:
                continue
            module = match.group(1)
            if module not in self._allowlisted_modules:
                continue
            arg_text = (match.group(2) or "").strip()
            args = shlex.split(arg_text) if arg_text else []
            return CommandPlan(
                module=module,
                args=args,
                description="Copilot-suggested Helix command",
            )

        self.last_copilot_error = "Copilot response did not include a safe Helix command."
        return None

    @staticmethod
    def _contains_command_like_text(text: str) -> bool:
        for raw_line in text.splitlines():
            line = raw_line.strip().strip("`")
            if re.match(r"^(python\s+-m\s+\S+|gh\s+copilot\s+suggest|copilot\s+-[a-zA-Z])", line):
                return True
        return False


def _print_help() -> None:
    print("\nHelix Terminal Assistant")
    print("Type plain requests like:")
    print("  - start the orchestrator")
    print("  - show queue status")
    print("  - run objective check unread invoices")
    print("  - generate weekly report")
    print("  - show professional completion")
    print("Commands: help, exit")
    print("Tip: use --copilot to let Copilot answer unmapped requests or suggest Helix commands.\n")
    print("Tip: use --agentic to let Helix answer questions and attempt broader desktop/browser objectives.\n")


def _run_once(assistant: HelixTerminalAssistant, user_text: str) -> int:
    plan = assistant.plan_for_input(user_text)
    if plan is None:
        if assistant.agentic_mode:
            reply = assistant.handle_agentic_input(user_text)
            if reply:
                print(reply)
                assistant.record_interaction_memory(user_text, reply, "agentic")
                return 0
        if assistant.last_copilot_reply:
            print(assistant.last_copilot_reply)
            assistant.record_interaction_memory(user_text, assistant.last_copilot_reply, "copilot-chat")
            return 0
        fallback = "I could not map that request to a safe command. Type 'help' for examples."
        print(fallback)
        assistant.record_interaction_memory(user_text, fallback, "assistant-fallback")
        if assistant.last_copilot_error:
            print(f"Copilot note: {assistant.last_copilot_error}")
        return 2

    print(f"Mapped request: {plan.description}")
    print(f"Command: {plan.shell_preview}")

    try:
        rc, out, err = assistant.execute_plan(plan)
    except subprocess.TimeoutExpired:
        print("Command timed out before completion.")
        return 124
    except KeyboardInterrupt:
        print("Execution interrupted by user.")
        return 130
    except Exception as exc:
        print(f"Failed to execute command: {exc}")
        return 1

    if rc == 0:
        print("Success.")
        if out:
            print(out)
            assistant.record_interaction_memory(user_text, out, "allowlisted-command")
        else:
            assistant.record_interaction_memory(user_text, "Success.", "allowlisted-command")
    else:
        print(f"Command failed with exit code {rc}.")
        if out:
            print(out)
        if err:
            print(err)
        assistant.record_interaction_memory(user_text, (err or out or f"Command failed with exit code {rc}."), "allowlisted-command")
    return rc


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Plain-language terminal assistant for Helix commands.",
    )
    parser.add_argument(
        "--once",
        type=str,
        default=None,
        help="Run one plain-language request and exit.",
    )
    parser.add_argument(
        "--copilot",
        action="store_true",
        help="Enable GitHub Copilot CLI fallback for unmapped requests.",
    )
    parser.add_argument(
        "--agentic",
        action="store_true",
        help="Enable broader objective handling with conversational replies and planner-driven execution.",
    )
    args = parser.parse_args(argv)

    assistant = HelixTerminalAssistant(
        use_copilot=args.copilot or os.getenv("HELIX_TERMINAL_USE_COPILOT", "false").lower() == "true"
    )
    assistant.agentic_mode = args.agentic or os.getenv("HELIX_TERMINAL_AGENTIC", "false").lower() == "true"

    if args.once:
        return _run_once(assistant, args.once)

    _print_help()

    while True:
        try:
            user_text = input("You> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nExiting Helix Terminal Assistant.")
            return 0

        if not user_text:
            continue

        lower = user_text.lower()
        if lower in {"exit", "quit", "q"}:
            print("Exiting Helix Terminal Assistant.")
            return 0
        if lower in {"help", "?"}:
            _print_help()
            continue

        plan = assistant.plan_for_input(user_text)
        if plan is None:
            if assistant.agentic_mode:
                reply = assistant.handle_agentic_input(user_text)
                if reply:
                    print(reply)
                    assistant.record_interaction_memory(user_text, reply, "agentic")
                    continue
            if assistant.last_copilot_reply:
                print(assistant.last_copilot_reply)
                assistant.record_interaction_memory(user_text, assistant.last_copilot_reply, "copilot-chat")
            else:
                fallback = "I could not map that request to a safe command. Type 'help' for examples."
                print(fallback)
                assistant.record_interaction_memory(user_text, fallback, "assistant-fallback")
                if assistant.last_copilot_error:
                    print(f"Copilot note: {assistant.last_copilot_error}")
            continue

        print(f"\nMapped request: {plan.description}")
        print(f"Command: {plan.shell_preview}")

        if plan.requires_confirmation:
            confirm = input("This action may change running state. Proceed? [y/N]: ").strip().lower()
            if confirm not in {"y", "yes"}:
                print("Canceled.")
                assistant.record_interaction_memory(user_text, "Canceled by user confirmation prompt.", "allowlisted-command")
                continue

        try:
            rc, out, err = assistant.execute_plan(plan)
        except subprocess.TimeoutExpired:
            timeout_msg = "Command timed out before completion."
            print(timeout_msg)
            assistant.record_interaction_memory(user_text, timeout_msg, "allowlisted-command")
            continue
        except KeyboardInterrupt:
            interrupted_msg = "Execution interrupted by user."
            print(interrupted_msg)
            assistant.record_interaction_memory(user_text, interrupted_msg, "allowlisted-command")
            continue
        except Exception as exc:
            failed_msg = f"Failed to execute command: {exc}"
            print(failed_msg)
            assistant.record_interaction_memory(user_text, failed_msg, "allowlisted-command")
            continue

        if rc == 0:
            print("Success.")
            if out:
                print(out)
                assistant.record_interaction_memory(user_text, out, "allowlisted-command")
            else:
                assistant.record_interaction_memory(user_text, "Success.", "allowlisted-command")
        else:
            print(f"Command failed with exit code {rc}.")
            if out:
                print(out)
            if err:
                print(err)
            assistant.record_interaction_memory(
                user_text,
                (err or out or f"Command failed with exit code {rc}."),
                "allowlisted-command",
            )


if __name__ == "__main__":
    raise SystemExit(main())
