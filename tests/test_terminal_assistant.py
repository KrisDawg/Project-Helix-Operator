"""Tests for plain-language terminal assistant."""
from __future__ import annotations

from unittest.mock import MagicMock, patch
from types import SimpleNamespace
import re

import pytest

from src.terminal_assistant import HelixTerminalAssistant, CommandPlan
import src.terminal_assistant as ta
from src.schema import ActionResult, ResultCode, RiskLevel
from src.callable_memory import list_recent as list_recent_callable_memory


def test_maps_start_orchestrator_request():
    assistant = HelixTerminalAssistant()
    plan = assistant.plan_for_input("please start the orchestrator")
    assert plan is not None
    assert plan.module == "src.operator"
    assert plan.args == ["start"]


def test_maps_completion_request():
    assistant = HelixTerminalAssistant()
    plan = assistant.plan_for_input("show professional completion")
    assert plan is not None
    assert plan.module == "src.completion_scorecard"


def test_maps_run_objective_request():
    assistant = HelixTerminalAssistant()
    plan = assistant.plan_for_input("run objective check unread invoices")
    assert plan is not None
    assert plan.module == "src.runner"
    assert plan.args[0] == "run"
    assert "check unread invoices" in plan.args[1]


def test_unknown_request_returns_none():
    assistant = HelixTerminalAssistant()
    assert assistant.plan_for_input("tell me a joke") is None


def test_unknown_request_uses_copilot_when_enabled():
    assistant = HelixTerminalAssistant(use_copilot=True)
    with patch("subprocess.run") as run_mock:
        fake = MagicMock()
        fake.returncode = 0
        fake.stdout = "python -m src.operator status\n"
        fake.stderr = ""
        run_mock.return_value = fake
        plan = assistant.plan_for_input("what is going on")

    assert plan is not None
    assert plan.module == "src.operator"
    assert plan.args == ["status"]


def test_copilot_request_uses_current_cli_syntax():
    assistant = HelixTerminalAssistant(use_copilot=True)
    with patch("subprocess.run") as run_mock:
        fake = MagicMock()
        fake.returncode = 0
        fake.stdout = "python -m src.operator status\n"
        fake.stderr = ""
        run_mock.return_value = fake
        assistant.plan_for_input("status")

    called_args = run_mock.call_args.args[0]
    assert called_args[:2] == ["copilot", "-p"]


def test_copilot_falls_back_to_gh_extension_when_binary_missing():
    assistant = HelixTerminalAssistant(use_copilot=True)

    missing = FileNotFoundError()
    fake = MagicMock()
    fake.returncode = 0
    fake.stdout = "python -m src.job_queue stats\n"
    fake.stderr = ""

    with patch("subprocess.run", side_effect=[missing, fake]) as run_mock:
        plan = assistant.plan_for_input("what are you able to do")

    assert plan is not None
    assert plan.module == "src.job_queue"
    assert plan.args == ["stats"]
    assert run_mock.call_args_list[0].args[0][:2] == ["copilot", "-p"]
    assert run_mock.call_args_list[1].args[0][:3] == ["gh", "copilot", "suggest"]


def test_copilot_can_return_chatty_reply_when_no_safe_command_exists():
    assistant = HelixTerminalAssistant(use_copilot=True)
    with patch("subprocess.run") as run_mock:
        fake = MagicMock()
        fake.returncode = 0
        fake.stdout = "I can help you with Helix commands, reports, and orchestrator status."
        fake.stderr = ""
        run_mock.return_value = fake
        plan = assistant.plan_for_input("what can you do for me")

    assert plan is None
    assert assistant.last_copilot_reply == "I can help you with Helix commands, reports, and orchestrator status."
    assert assistant.last_copilot_error is None


def test_copilot_response_ignores_non_allowlisted_command():
    assistant = HelixTerminalAssistant(use_copilot=True)
    with patch("subprocess.run") as run_mock:
        fake = MagicMock()
        fake.returncode = 0
        fake.stdout = "python -m os.system rm -rf /\n"
        fake.stderr = ""
        run_mock.return_value = fake
        plan = assistant.plan_for_input("dangerous")

    assert plan is None
    assert assistant.last_copilot_error is not None


def test_agentic_mode_answers_questions_with_capabilities():
    assistant = HelixTerminalAssistant()
    assistant.agentic_mode = True

    reply = assistant.handle_agentic_input("what all can you say?")

    assert reply is not None
    assert "I can help in three ways" in reply
    assert assistant.last_agentic_reply == reply


def test_agentic_mode_reads_screen_questions(monkeypatch):
    assistant = HelixTerminalAssistant()
    assistant.agentic_mode = True

    fake_result = ActionResult(
        actor="agent-executor",
        action="read current screen",
        tool="ocr-driver",
        risk_level=RiskLevel.LOW,
        result_code=ResultCode.SUCCESS,
        detail="Visible text:\nInbox 3 unread messages",
        evidence_path="logs/evidence/agent_read_screen.png",
    )
    monkeypatch.setattr(ta, "execute_agent_step", lambda step: fake_result)

    reply = assistant.handle_agentic_input("what's on screen?")

    assert reply == "Visible text:\nInbox 3 unread messages"
    assert assistant.last_agentic_reply == reply


def test_agentic_mode_watches_screen_requests(monkeypatch):
    assistant = HelixTerminalAssistant()
    assistant.agentic_mode = True

    fake_result = ActionResult(
        actor="agent-executor",
        action="watch screen for 3 seconds",
        tool="ocr-driver",
        risk_level=RiskLevel.LOW,
        result_code=ResultCode.SUCCESS,
        detail="Live screen perception for 3s (3 samples).",
        evidence_path="logs/evidence/agent_watch_screen_2.png",
    )
    monkeypatch.setattr(ta, "execute_agent_step", lambda step: fake_result)

    reply = assistant.handle_agentic_input("watch screen for 3 seconds")

    assert reply == "Live screen perception for 3s (3 samples)."
    assert assistant.last_agentic_reply == reply


def test_agentic_mode_monitors_screen_requests(monkeypatch):
    assistant = HelixTerminalAssistant()
    assistant.agentic_mode = True

    fake_result = ActionResult(
        actor="agent-executor",
        action="monitor screen for 2 seconds",
        tool="ocr-driver",
        risk_level=RiskLevel.LOW,
        result_code=ResultCode.SUCCESS,
        detail="Live screen perception for 2s (2 samples).",
    )
    monkeypatch.setattr(ta, "execute_agent_step", lambda step: fake_result)

    reply = assistant.handle_agentic_input("monitor screen for 2 seconds")

    assert reply == "Live screen perception for 2s (2 samples)."


def test_agentic_mode_routes_objectives_to_runner(monkeypatch):
    assistant = HelixTerminalAssistant()
    assistant.agentic_mode = True

    fake_job = SimpleNamespace(
        job_id="abc123",
        objective="open example.com",
        status=SimpleNamespace(value="completed"),
        steps=[SimpleNamespace(status="done", description="navigate to https://example.com", risk_level="low")],
    )
    monkeypatch.setattr(ta.runner_mod, "run", lambda objective, executor_fn: fake_job)

    reply = assistant.handle_agentic_input("open example.com")

    assert reply is not None
    assert "Job abc123" in reply
    assert "navigate to https://example.com" in reply


def test_agentic_mode_manages_callable_memory(monkeypatch, tmp_path):
    monkeypatch.setenv("HELIX_LOG_DIR", str(tmp_path))

    assistant = HelixTerminalAssistant()
    assistant.agentic_mode = True

    saved_reply = assistant.handle_agentic_input("remember that I like tea")
    assert saved_reply is not None

    match = re.search(r"\(([^)]+)\)", saved_reply)
    assert match is not None
    memory_id = match.group(1)

    pinned_reply = assistant.handle_agentic_input(f"pin memory {memory_id}")
    assert pinned_reply == f"Pinned callable memory {memory_id}: I like tea"

    recent = list_recent_callable_memory(limit=5)
    assert recent and recent[0].memory_id == memory_id and recent[0].pinned is True

    forgotten_reply = assistant.handle_agentic_input(f"forget memory {memory_id}")
    assert forgotten_reply == f"Forgot callable memory {memory_id}."

    clear_reply = assistant.handle_agentic_input("clear memories")
    assert clear_reply is not None
    assert clear_reply.startswith("Cleared callable memory log (")
    assert clear_reply.endswith("records removed).")
    assert list_recent_callable_memory(limit=5) == []


def test_agentic_mode_lists_and_unpins_callable_memory(monkeypatch, tmp_path):
    monkeypatch.setenv("HELIX_LOG_DIR", str(tmp_path))

    assistant = HelixTerminalAssistant()
    assistant.agentic_mode = True

    saved_reply = assistant.handle_agentic_input("remember that my top priority is reliability")
    assert saved_reply is not None

    match = re.search(r"\(([^)]+)\)", saved_reply)
    assert match is not None
    memory_id = match.group(1)

    assistant.handle_agentic_input(f"pin memory {memory_id}")

    pinned_reply = assistant.handle_agentic_input("show pinned memories")
    assert pinned_reply is not None
    assert pinned_reply.startswith("Pinned callable memories:\n")
    assert memory_id in pinned_reply

    unpin_reply = assistant.handle_agentic_input(f"unpin memory {memory_id}")
    assert unpin_reply == f"Unpinned callable memory {memory_id}: my top priority is reliability"

    pinned_after = assistant.handle_agentic_input("show pinned memories")
    assert pinned_after == "No pinned callable memories saved yet."


def test_agentic_mode_tags_and_queries_callable_memory(monkeypatch, tmp_path):
    monkeypatch.setenv("HELIX_LOG_DIR", str(tmp_path))

    assistant = HelixTerminalAssistant()
    assistant.agentic_mode = True

    saved_reply = assistant.handle_agentic_input("remember that validate retries before replanning")
    assert saved_reply is not None

    match = re.search(r"\(([^)]+)\)", saved_reply)
    assert match is not None
    memory_id = match.group(1)

    tag_reply = assistant.handle_agentic_input(f"tag memory {memory_id} as reliability, planning")
    assert tag_reply == f"Tagged callable memory {memory_id} with: planning, reliability"

    tagged_reply = assistant.handle_agentic_input("show memories tagged reliability")
    assert tagged_reply is not None
    assert tagged_reply.startswith("Callable memories tagged 'reliability':\n")
    assert memory_id in tagged_reply


def test_agentic_mode_untags_and_renames_callable_memory_tags(monkeypatch, tmp_path):
    monkeypatch.setenv("HELIX_LOG_DIR", str(tmp_path))

    assistant = HelixTerminalAssistant()
    assistant.agentic_mode = True

    saved_reply = assistant.handle_agentic_input("remember that keep fallback retries documented")
    assert saved_reply is not None

    match = re.search(r"\(([^)]+)\)", saved_reply)
    assert match is not None
    memory_id = match.group(1)

    assistant.handle_agentic_input(f"tag memory {memory_id} as reliability, workflow")

    untag_reply = assistant.handle_agentic_input(f"untag memory {memory_id} from workflow")
    assert untag_reply == f"Updated tags for callable memory {memory_id}: reliability"

    rename_reply = assistant.handle_agentic_input("rename tag reliability to stability")
    assert rename_reply == "Renamed tag 'reliability' to 'stability' on 1 callable memories."

    tagged_reply = assistant.handle_agentic_input("show memories tagged stability")
    assert tagged_reply is not None
    assert tagged_reply.startswith("Callable memories tagged 'stability':\n")
    assert memory_id in tagged_reply


def test_agentic_mode_rejects_malformed_tag_commands(monkeypatch, tmp_path):
    monkeypatch.setenv("HELIX_LOG_DIR", str(tmp_path))

    assistant = HelixTerminalAssistant()
    assistant.agentic_mode = True

    bad_tag = assistant.handle_agentic_input("tag memory abc123")
    assert bad_tag == "Invalid tag command. Use: tag memory <id> as <tag1>, <tag2>"

    bad_query = assistant.handle_agentic_input("show memories tagged")
    assert bad_query == "Invalid tag query. Use: show memories tagged <tag>"

    bad_untag = assistant.handle_agentic_input("untag memory abc123")
    assert bad_untag == "Invalid untag command. Use: untag memory <id> from <tag1>, <tag2>"

    bad_rename = assistant.handle_agentic_input("rename tag reliability")
    assert bad_rename == "Invalid rename command. Use: rename tag <old> to <new>"


def test_agentic_mode_rejects_rename_tag_to_same_value(monkeypatch, tmp_path):
    monkeypatch.setenv("HELIX_LOG_DIR", str(tmp_path))

    assistant = HelixTerminalAssistant()
    assistant.agentic_mode = True

    reply = assistant.handle_agentic_input("rename tag reliability to reliability")
    assert reply == "Invalid rename command. Old and new tags must be different."


def test_agentic_mode_suggests_memory_tags(monkeypatch):
    assistant = HelixTerminalAssistant()
    assistant.agentic_mode = True

    monkeypatch.setattr(ta, "suggest_memory_tags", lambda objective, limit: ["reliability", "dashboard"])

    reply = assistant.handle_agentic_input("suggest memory tags for stabilize dashboard retries")
    assert reply == "Suggested memory tags: reliability, dashboard"


def test_execute_plan_invokes_subprocess():
    assistant = HelixTerminalAssistant()
    plan = CommandPlan(module="src.metrics", args=[], description="metrics")

    fake = MagicMock()
    fake.returncode = 0
    fake.stdout = "ok"
    fake.stderr = ""

    with patch("subprocess.run", return_value=fake) as run_mock:
        code, out, err = assistant.execute_plan(plan)

    run_mock.assert_called_once()
    assert code == 0
    assert out == "ok"
    assert err == ""


def test_execute_plan_long_running_uses_background_launch():
    assistant = HelixTerminalAssistant()
    plan = CommandPlan(module="src.operator", args=["start"], description="start")

    with patch.object(assistant, "_launch_background", return_value=(12345, "logs/assistant_runs/run.log")) as bg:
        code, out, err = assistant.execute_plan(plan)

    bg.assert_called_once()
    assert code == 0
    assert "Started in background" in out
    assert "PID 12345" in out
    assert err == ""


def test_execute_plan_rejects_non_allowlisted_module():
    assistant = HelixTerminalAssistant()
    plan = CommandPlan(module="src.unknown", args=[], description="bad")
    with pytest.raises(ValueError, match="not allowlisted"):
        assistant.execute_plan(plan)


def test_main_once_uses_single_run_path(monkeypatch):
    called = {}

    def fake_run_once(_assistant, user_text):
        called["text"] = user_text
        return 0

    monkeypatch.setattr(ta, "_run_once", fake_run_once)
    rc = ta.main(["--once", "show queue status"])
    assert rc == 0
    assert called["text"] == "show queue status"


def test_run_once_records_agentic_interaction_memory(monkeypatch):
    assistant = HelixTerminalAssistant()
    assistant.agentic_mode = True

    fake_result = ActionResult(
        actor="agent-executor",
        action="read current screen",
        tool="ocr-driver",
        risk_level=RiskLevel.LOW,
        result_code=ResultCode.SUCCESS,
        detail="Visible text:\nInbox",
    )
    memory_calls = {}

    monkeypatch.setattr(ta, "execute_agent_step", lambda step: fake_result)

    def fake_record(user_text, assistant_text, source):
        memory_calls["user"] = user_text
        memory_calls["assistant"] = assistant_text
        memory_calls["source"] = source

    monkeypatch.setattr(assistant, "record_interaction_memory", fake_record)

    rc = ta._run_once(assistant, "what's on screen?")

    assert rc == 0
    assert memory_calls["user"] == "what's on screen?"
    assert memory_calls["assistant"] == "Visible text:\nInbox"
    assert memory_calls["source"] == "agentic"


def test_agentic_mode_callable_memory_remember(monkeypatch):
    assistant = HelixTerminalAssistant()
    assistant.agentic_mode = True

    class DummyRecord:
        memory_id = "abc123"
        text = "i prefer concise summaries"

    monkeypatch.setattr(ta, "remember_callable_memory", lambda text, source: DummyRecord())

    reply = assistant.handle_agentic_input("remember that i prefer concise summaries")

    assert reply is not None
    assert "Saved to callable memory" in reply
    assert "concise summaries" in reply


def test_agentic_mode_callable_memory_recall(monkeypatch):
    assistant = HelixTerminalAssistant()
    assistant.agentic_mode = True

    class DummyRecord:
        def __init__(self, memory_id, text):
            self.memory_id = memory_id
            self.text = text

    monkeypatch.setattr(
        ta,
        "recall_callable_memory",
        lambda query, top_n: [DummyRecord("m1", "i prefer concise summaries")],
    )

    reply = assistant.handle_agentic_input("what do you remember about summaries")

    assert reply is not None
    assert "Callable memory recall" in reply
    assert "concise summaries" in reply


def test_agentic_mode_callable_memory_list_recent(monkeypatch):
    assistant = HelixTerminalAssistant()
    assistant.agentic_mode = True

    class DummyRecord:
        def __init__(self, memory_id, text):
            self.memory_id = memory_id
            self.text = text

    monkeypatch.setattr(
        ta,
        "list_recent_callable_memory",
        lambda limit: [DummyRecord("m1", "first"), DummyRecord("m2", "second")],
    )

    reply = assistant.handle_agentic_input("show memories")

    assert reply is not None
    assert "Recent callable memories" in reply
    assert "first" in reply and "second" in reply
