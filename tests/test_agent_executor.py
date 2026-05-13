"""Tests for the agent executor bridge."""
from __future__ import annotations

from types import SimpleNamespace

from src.agent_executor import execute_step
from src.schema import ActionResult, ResultCode, RiskLevel


def _step(description: str, risk_level: str = "low"):
    return SimpleNamespace(index=0, description=description, risk_level=risk_level)


def test_press_enter_routes_to_desktop_shortcut(monkeypatch):
    captured = {}

    def fake_press_keys(sequence, actor="desktop-driver"):
        captured["sequence"] = sequence
        captured["actor"] = actor
        return ActionResult(
            actor=actor,
            action=f"press_keys '{sequence}'",
            tool="desktop-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
        )

    monkeypatch.setattr("src.agent_executor.desktop_driver.press_keys", fake_press_keys)

    result = execute_step(_step("press enter"))

    assert result.result_code == ResultCode.SUCCESS
    assert captured["sequence"] == "enter"
    assert captured["actor"] == "agent-executor"


def test_alt_tab_routes_to_desktop_shortcut(monkeypatch):
    captured = {}

    def fake_press_keys(sequence, actor="desktop-driver"):
        captured["sequence"] = sequence
        return ActionResult(
            actor=actor,
            action=f"press_keys '{sequence}'",
            tool="desktop-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
        )

    monkeypatch.setattr("src.agent_executor.desktop_driver.press_keys", fake_press_keys)

    result = execute_step(_step("press ctrl+shift+p"))

    assert result.result_code == ResultCode.SUCCESS
    assert captured["sequence"] == "ctrl+shift+p"


def test_scroll_down_routes_to_desktop_scroll(monkeypatch):
    captured = {}

    def fake_scroll(amount, actor="desktop-driver"):
        captured["amount"] = amount
        captured["actor"] = actor
        return ActionResult(
            actor=actor,
            action=f"scroll ({amount})",
            tool="desktop-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
        )

    monkeypatch.setattr("src.agent_executor.desktop_driver.scroll", fake_scroll)

    result = execute_step(_step("scroll down 2"))

    assert result.result_code == ResultCode.SUCCESS
    assert captured["amount"] == -1400
    assert captured["actor"] == "agent-executor"


def test_click_text_uses_ocr_then_click(monkeypatch):
    calls = {}

    def fake_screenshot(name="desktop_capture", evidence_dir="logs/evidence", actor="desktop-driver"):
        calls["screenshot"] = name
        return __import__("pathlib").Path("logs/evidence/fake.png"), ActionResult(
            actor=actor,
            action="screenshot",
            tool="desktop-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
            evidence_path="logs/evidence/fake.png",
        )

    def fake_click_text_on_screen(image_path, search_text, actor="ocr-driver"):
        calls["ocr_text"] = search_text
        return (120, 240), ActionResult(
            actor=actor,
            action=f"find_text_bbox '{search_text}'",
            tool="ocr-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
            evidence_path=str(image_path),
        )

    def fake_click_at(x, y, actor="desktop-driver"):
        calls["click"] = (x, y, actor)
        return ActionResult(
            actor=actor,
            action=f"click_at ({x}, {y})",
            tool="desktop-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
        )

    monkeypatch.setattr("src.agent_executor.desktop_driver.screenshot", fake_screenshot)
    monkeypatch.setattr("src.agent_executor.ocr_driver.click_text_on_screen", fake_click_text_on_screen)
    monkeypatch.setattr("src.agent_executor.desktop_driver.click_at", fake_click_at)

    result = execute_step(_step('click text "Settings"'))

    assert result.result_code == ResultCode.SUCCESS
    assert calls["screenshot"] == "agent_click_text"
    assert calls["ocr_text"] == "Settings"
    assert calls["click"] == (120, 240, "agent-executor")


def test_click_text_retries_ocr_on_retry_attempt(monkeypatch):
    calls = {"screenshots": 0, "ocr": 0, "click": 0}

    def fake_screenshot(name="desktop_capture", evidence_dir="logs/evidence", actor="desktop-driver"):
        calls["screenshots"] += 1
        from pathlib import Path
        return Path(f"logs/evidence/{name}.png"), ActionResult(
            actor=actor,
            action="screenshot",
            tool="desktop-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
            evidence_path=f"logs/evidence/{name}.png",
        )

    def fake_click_text_on_screen(image_path, search_text, actor="ocr-driver"):
        calls["ocr"] += 1
        if calls["ocr"] == 1:
            return None, ActionResult(
                actor=actor,
                action=f"find_text_bbox '{search_text}'",
                tool="ocr-driver",
                risk_level=RiskLevel.LOW,
                result_code=ResultCode.FAILURE,
                detail="not found",
                evidence_path=str(image_path),
            )
        return (40, 80), ActionResult(
            actor=actor,
            action=f"find_text_bbox '{search_text}'",
            tool="ocr-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="found",
            evidence_path=str(image_path),
        )

    def fake_click_at(x, y, actor="desktop-driver"):
        calls["click"] += 1
        return ActionResult(
            actor=actor,
            action=f"click_at ({x}, {y})",
            tool="desktop-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
        )

    monkeypatch.setattr("src.agent_executor.time.sleep", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("src.agent_executor.desktop_driver.screenshot", fake_screenshot)
    monkeypatch.setattr("src.agent_executor.ocr_driver.click_text_on_screen", fake_click_text_on_screen)
    monkeypatch.setattr("src.agent_executor.desktop_driver.click_at", fake_click_at)

    result = execute_step(_step('click text "RetryTarget"'), attempt=1)

    assert result.result_code == ResultCode.SUCCESS
    assert calls["screenshots"] == 2
    assert calls["ocr"] == 2
    assert calls["click"] == 1


def test_unhandled_step_returns_failure():
    result = execute_step(_step("organize my whole desktop"))
    assert result.result_code == ResultCode.FAILURE
    assert "does not yet know how to perform this step" in result.detail


def test_switch_window_uses_focus_window(monkeypatch):
    captured = {}

    def fake_focus_window(title, actor="desktop-driver", evidence_dir="logs/evidence"):
        captured["title"] = title
        captured["actor"] = actor
        return ActionResult(
            actor=actor,
            action=f"focus_window '{title}'",
            tool="desktop-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
        )

    monkeypatch.setattr("src.agent_executor.desktop_driver.focus_window", fake_focus_window)

    result = execute_step(_step('switch window "Chrome"'))

    assert result.result_code == ResultCode.SUCCESS
    assert captured["title"] == "Chrome"
    assert captured["actor"] == "agent-executor"


def test_switch_window_without_title_uses_alt_tab(monkeypatch):
    captured = {}

    def fake_press_keys(sequence, actor="desktop-driver"):
        captured["sequence"] = sequence
        return ActionResult(
            actor=actor,
            action=f"press_keys '{sequence}'",
            tool="desktop-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
        )

    monkeypatch.setattr("src.agent_executor.desktop_driver.press_keys", fake_press_keys)

    result = execute_step(_step("switch window"))

    assert result.result_code == ResultCode.SUCCESS
    assert captured["sequence"] == "alt+tab"


def test_scroll_to_text_scrolls_until_found(monkeypatch):
    calls = {"scroll": 0, "screenshots": 0}

    def fake_screenshot(name="desktop_capture", evidence_dir="logs/evidence", actor="desktop-driver"):
        calls["screenshots"] += 1
        from pathlib import Path
        return Path(f"logs/evidence/{name}.png"), ActionResult(
            actor=actor,
            action="screenshot",
            tool="desktop-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
            evidence_path=f"logs/evidence/{name}.png",
        )

    def fake_click_text_on_screen(image_path, search_text, actor="ocr-driver"):
        if calls["screenshots"] < 3:
            return None, ActionResult(
                actor=actor,
                action=f"find_text_bbox '{search_text}'",
                tool="ocr-driver",
                risk_level=RiskLevel.LOW,
                result_code=ResultCode.FAILURE,
                detail="not found",
                evidence_path=str(image_path),
            )
        return (88, 144), ActionResult(
            actor=actor,
            action=f"find_text_bbox '{search_text}'",
            tool="ocr-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="found",
            evidence_path=str(image_path),
        )

    def fake_scroll(amount, actor="desktop-driver"):
        calls["scroll"] += 1
        return ActionResult(
            actor=actor,
            action=f"scroll ({amount})",
            tool="desktop-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
        )

    monkeypatch.setattr("src.agent_executor.desktop_driver.screenshot", fake_screenshot)
    monkeypatch.setattr("src.agent_executor.ocr_driver.click_text_on_screen", fake_click_text_on_screen)
    monkeypatch.setattr("src.agent_executor.desktop_driver.scroll", fake_scroll)

    result = execute_step(_step('scroll to text "Downloads"'))

    assert result.result_code == ResultCode.SUCCESS
    assert calls["screenshots"] == 3
    assert calls["scroll"] == 2


def test_read_screen_returns_ocr_text(monkeypatch):
    calls = {}

    def fake_screenshot(name="desktop_capture", evidence_dir="logs/evidence", actor="desktop-driver"):
        calls["screenshot"] = name
        from pathlib import Path
        return Path(f"logs/evidence/{name}.png"), ActionResult(
            actor=actor,
            action="screenshot",
            tool="desktop-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
            evidence_path=f"logs/evidence/{name}.png",
        )

    def fake_ocr_screenshot(image_path, lang="eng"):
        calls["ocr"] = str(image_path)
        return "Inbox 3 unread messages", ActionResult(
            actor="ocr-driver",
            action=f"ocr_screenshot '{image_path}'",
            tool="ocr-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
            evidence_path=str(image_path),
        )

    monkeypatch.setattr("src.agent_executor.desktop_driver.screenshot", fake_screenshot)
    monkeypatch.setattr("src.agent_executor.ocr_driver.ocr_screenshot", fake_ocr_screenshot)

    result = execute_step(_step("read current screen"))

    assert result.result_code == ResultCode.SUCCESS
    assert calls["screenshot"] == "agent_read_screen"
    assert "Inbox 3 unread messages" in result.detail


def test_open_app_uses_windows_start_menu_flow(monkeypatch):
    calls = []

    def fake_press_keys(sequence, actor="desktop-driver"):
        calls.append(("press_keys", sequence, actor))
        return ActionResult(
            actor=actor,
            action=f"press_keys '{sequence}'",
            tool="desktop-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
        )

    def fake_type_text(text, actor="desktop-driver", interval=0.03):
        calls.append(("type_text", text, actor))
        return ActionResult(
            actor=actor,
            action="type_text",
            tool="desktop-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
        )

    monkeypatch.setattr("src.agent_executor.desktop_driver.press_keys", fake_press_keys)
    monkeypatch.setattr("src.agent_executor.desktop_driver.type_text", fake_type_text)

    result = execute_step(_step("open app Calculator"))

    assert result.result_code == ResultCode.SUCCESS
    assert calls == [
        ("press_keys", "win", "agent-executor"),
        ("type_text", "Calculator", "agent-executor"),
        ("press_keys", "enter", "agent-executor"),
    ]


def test_open_broader_objective_does_not_trigger_app_launch(monkeypatch):
    def fail_press_keys(*args, **kwargs):
        raise AssertionError("launch flow should not run")

    def fail_type_text(*args, **kwargs):
        raise AssertionError("launch flow should not run")

    monkeypatch.setattr("src.agent_executor.desktop_driver.press_keys", fail_press_keys)
    monkeypatch.setattr("src.agent_executor.desktop_driver.type_text", fail_type_text)

    result = execute_step(_step("open browser and inspect the page"))

    assert result.result_code == ResultCode.FAILURE
    assert "does not yet know how to perform this step" in result.detail


def test_click_labeled_button_uses_ocr_then_click(monkeypatch):
    calls = {}

    def fake_screenshot(name="desktop_capture", evidence_dir="logs/evidence", actor="desktop-driver"):
        calls["screenshot"] = name
        from pathlib import Path
        return Path(f"logs/evidence/{name}.png"), ActionResult(
            actor=actor,
            action="screenshot",
            tool="desktop-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
            evidence_path=f"logs/evidence/{name}.png",
        )

    def fake_click_text_on_screen(image_path, search_text, actor="ocr-driver"):
        calls["ocr_text"] = search_text
        return (70, 80), ActionResult(
            actor=actor,
            action=f"find_text_bbox '{search_text}'",
            tool="ocr-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
            evidence_path=str(image_path),
        )

    def fake_click_at(x, y, actor="desktop-driver"):
        calls["click"] = (x, y, actor)
        return ActionResult(
            actor=actor,
            action=f"click_at ({x}, {y})",
            tool="desktop-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
        )

    monkeypatch.setattr("src.agent_executor.desktop_driver.screenshot", fake_screenshot)
    monkeypatch.setattr("src.agent_executor.ocr_driver.click_text_on_screen", fake_click_text_on_screen)
    monkeypatch.setattr("src.agent_executor.desktop_driver.click_at", fake_click_at)

    result = execute_step(_step('click button labeled "Settings"'))

    assert result.result_code == ResultCode.SUCCESS
    assert calls["screenshot"] == "agent_click_labeled"
    assert calls["ocr_text"] == "Settings"
    assert calls["click"] == (70, 80, "agent-executor")


def test_type_into_labeled_field_clicks_then_types(monkeypatch):
    calls = []

    def fake_screenshot(name="desktop_capture", evidence_dir="logs/evidence", actor="desktop-driver"):
        calls.append(("screenshot", name))
        from pathlib import Path
        return Path(f"logs/evidence/{name}.png"), ActionResult(
            actor=actor,
            action="screenshot",
            tool="desktop-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
            evidence_path=f"logs/evidence/{name}.png",
        )

    def fake_click_text_on_screen(image_path, search_text, actor="ocr-driver"):
        calls.append(("ocr", search_text))
        return (30, 40), ActionResult(
            actor=actor,
            action=f"find_text_bbox '{search_text}'",
            tool="ocr-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
            evidence_path=str(image_path),
        )

    def fake_click_at(x, y, actor="desktop-driver"):
        calls.append(("click", x, y, actor))
        return ActionResult(
            actor=actor,
            action=f"click_at ({x}, {y})",
            tool="desktop-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
        )

    def fake_type_text(text, actor="desktop-driver", interval=0.03):
        calls.append(("type", text, actor))
        return ActionResult(
            actor=actor,
            action="type_text",
            tool="desktop-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
        )

    monkeypatch.setattr("src.agent_executor.desktop_driver.screenshot", fake_screenshot)
    monkeypatch.setattr("src.agent_executor.ocr_driver.click_text_on_screen", fake_click_text_on_screen)
    monkeypatch.setattr("src.agent_executor.desktop_driver.click_at", fake_click_at)
    monkeypatch.setattr("src.agent_executor.desktop_driver.type_text", fake_type_text)

    result = execute_step(_step('type "alice" into field labeled "Name"'))

    assert result.result_code == ResultCode.SUCCESS
    assert calls == [
        ("screenshot", "agent_type_labeled"),
        ("ocr", "Name"),
        ("click", 30, 40, "agent-executor"),
        ("type", "alice", "agent-executor"),
    ]


def test_click_relative_button_uses_anchor_offset(monkeypatch):
    calls = {}

    def fake_screenshot(name="desktop_capture", evidence_dir="logs/evidence", actor="desktop-driver"):
        calls["screenshot"] = name
        from pathlib import Path
        return Path(f"logs/evidence/{name}.png"), ActionResult(
            actor=actor,
            action="screenshot",
            tool="desktop-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
            evidence_path=f"logs/evidence/{name}.png",
        )

    def fake_click_text_on_screen(image_path, search_text, actor="ocr-driver"):
        calls["ocr_text"] = search_text
        return (100, 200), ActionResult(
            actor=actor,
            action=f"find_text_bbox '{search_text}'",
            tool="ocr-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
            evidence_path=str(image_path),
        )

    def fake_click_at(x, y, actor="desktop-driver"):
        calls["click"] = (x, y, actor)
        return ActionResult(
            actor=actor,
            action=f"click_at ({x}, {y})",
            tool="desktop-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
        )

    monkeypatch.setattr("src.agent_executor.desktop_driver.screenshot", fake_screenshot)
    monkeypatch.setattr("src.agent_executor.ocr_driver.click_text_on_screen", fake_click_text_on_screen)
    monkeypatch.setattr("src.agent_executor.desktop_driver.click_at", fake_click_at)

    result = execute_step(_step('click button next to "Search"'))

    assert result.result_code == ResultCode.SUCCESS
    assert calls["screenshot"] == "agent_relative_action"
    assert calls["ocr_text"] == "Search"
    assert calls["click"] == (180, 200, "agent-executor")


def test_type_into_relative_field_uses_anchor_offset(monkeypatch):
    calls = []

    def fake_screenshot(name="desktop_capture", evidence_dir="logs/evidence", actor="desktop-driver"):
        calls.append(("screenshot", name))
        from pathlib import Path
        return Path(f"logs/evidence/{name}.png"), ActionResult(
            actor=actor,
            action="screenshot",
            tool="desktop-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
            evidence_path=f"logs/evidence/{name}.png",
        )

    def fake_click_text_on_screen(image_path, search_text, actor="ocr-driver"):
        calls.append(("ocr", search_text))
        return (100, 200), ActionResult(
            actor=actor,
            action=f"find_text_bbox '{search_text}'",
            tool="ocr-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
            evidence_path=str(image_path),
        )

    def fake_click_at(x, y, actor="desktop-driver"):
        calls.append(("click", x, y, actor))
        return ActionResult(
            actor=actor,
            action=f"click_at ({x}, {y})",
            tool="desktop-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
        )

    def fake_type_text(text, actor="desktop-driver", interval=0.03):
        calls.append(("type", text, actor))
        return ActionResult(
            actor=actor,
            action="type_text",
            tool="desktop-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
        )

    monkeypatch.setattr("src.agent_executor.desktop_driver.screenshot", fake_screenshot)
    monkeypatch.setattr("src.agent_executor.ocr_driver.click_text_on_screen", fake_click_text_on_screen)
    monkeypatch.setattr("src.agent_executor.desktop_driver.click_at", fake_click_at)
    monkeypatch.setattr("src.agent_executor.desktop_driver.type_text", fake_type_text)

    result = execute_step(_step('type "bob" into field below "Email"'))

    assert result.result_code == ResultCode.SUCCESS
    assert calls == [
        ("screenshot", "agent_relative_action"),
        ("ocr", "Email"),
        ("click", 100, 240, "agent-executor"),
        ("type", "bob", "agent-executor"),
    ]


def test_summarize_screen_returns_structured_view(monkeypatch):
    calls = {}

    def fake_screenshot(name="desktop_capture", evidence_dir="logs/evidence", actor="desktop-driver"):
        calls["screenshot"] = name
        from pathlib import Path
        return Path(f"logs/evidence/{name}.png"), ActionResult(
            actor=actor,
            action="screenshot",
            tool="desktop-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
            evidence_path=f"logs/evidence/{name}.png",
        )

    def fake_ocr_screenshot(image_path, lang="eng"):
        text = """Sign In
Email
Password
Settings
Continue"""
        return text, ActionResult(
            actor="ocr-driver",
            action=f"ocr_screenshot '{image_path}'",
            tool="ocr-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
            evidence_path=str(image_path),
        )

    monkeypatch.setattr("src.agent_executor.desktop_driver.screenshot", fake_screenshot)
    monkeypatch.setattr("src.agent_executor.ocr_driver.ocr_screenshot", fake_ocr_screenshot)

    result = execute_step(_step("summarize screen"))

    assert result.result_code == ResultCode.SUCCESS
    assert calls["screenshot"] == "agent_read_screen"
    assert "Screen summary:" in result.detail
    assert "Likely fields:" in result.detail
    assert "Likely buttons/actions:" in result.detail


def test_watch_screen_streams_transient_samples(monkeypatch):
    calls = {"screenshots": 0}

    def fake_screenshot(name="desktop_capture", evidence_dir="logs/evidence", actor="desktop-driver"):
        calls["screenshots"] += 1
        from pathlib import Path
        return Path(f"logs/evidence/{name}.png"), ActionResult(
            actor=actor,
            action="screenshot",
            tool="desktop-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
            evidence_path=f"logs/evidence/{name}.png",
        )

    def fake_ocr_screenshot(image_path, lang="eng"):
        frame_no = calls["screenshots"]
        return f"Frame {frame_no} text", ActionResult(
            actor="ocr-driver",
            action=f"ocr_screenshot '{image_path}'",
            tool="ocr-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
            evidence_path=str(image_path),
        )

    monkeypatch.setattr("src.agent_executor.desktop_driver.screenshot", fake_screenshot)
    monkeypatch.setattr("src.agent_executor.ocr_driver.ocr_screenshot", fake_ocr_screenshot)
    monkeypatch.setattr("src.agent_executor.time.sleep", lambda _seconds: None)

    result = execute_step(_step("watch screen for 3 seconds"))

    assert result.result_code == ResultCode.SUCCESS
    assert calls["screenshots"] == 3
    assert "Live screen perception for 3s" in result.detail
    assert "not a video recording" in result.detail
    assert "t+0s" in result.detail
    assert "t+2s" in result.detail


def test_move_mouse_coordinates_route_to_desktop_driver(monkeypatch):
    captured = {}

    def fake_move_mouse(x, y, actor="desktop-driver"):
        captured["coords"] = (x, y, actor)
        return ActionResult(
            actor=actor,
            action=f"move_mouse ({x}, {y})",
            tool="desktop-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
        )

    monkeypatch.setattr("src.agent_executor.desktop_driver.move_mouse", fake_move_mouse)

    result = execute_step(_step("move mouse to (400, 300)"))

    assert result.result_code == ResultCode.SUCCESS
    assert captured["coords"] == (400, 300, "agent-executor")


def test_drag_coordinates_route_to_desktop_driver(monkeypatch):
    captured = {}

    def fake_drag_mouse(x1, y1, x2, y2, duration=0.2, actor="desktop-driver"):
        captured["coords"] = (x1, y1, x2, y2, actor)
        return ActionResult(
            actor=actor,
            action=f"drag_mouse ({x1}, {y1}) -> ({x2}, {y2})",
            tool="desktop-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="ok",
        )

    monkeypatch.setattr("src.agent_executor.desktop_driver.drag_mouse", fake_drag_mouse)

    result = execute_step(_step("drag from (10, 20) to (30, 40)"))

    assert result.result_code == ResultCode.SUCCESS
    assert captured["coords"] == (10, 20, 30, 40, "agent-executor")


def test_terminal_request_routes_through_safe_terminal_assistant(monkeypatch):
    captured = {}

    def fake_execute_safe(step, request):
        captured["request"] = request
        return ActionResult(
            actor="agent-executor",
            action=step.description,
            tool="terminal-assistant",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="Queue stats shown",
        )

    monkeypatch.setattr("src.agent_executor._execute_safe_terminal_request", fake_execute_safe)

    result = execute_step(_step("run in powershell: show queue status"))

    assert result.result_code == ResultCode.SUCCESS
    assert captured["request"] == "show queue status"


def test_workspace_file_write_and_read(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)

    write_result = execute_step(_step('write "hello" to file "notes/test.txt"'))
    read_result = execute_step(_step('read file "notes/test.txt"'))

    assert write_result.result_code == ResultCode.SUCCESS
    assert read_result.result_code == ResultCode.SUCCESS
    assert "hello" in read_result.detail


def test_workspace_file_append_and_replace(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    file_path = tmp_path / "notes" / "todo.txt"
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text("alpha\n", encoding="utf-8")

    append_result = execute_step(_step('append "beta\n" to file "notes/todo.txt"'))
    replace_result = execute_step(_step('replace "beta" with "gamma" in file "notes/todo.txt"'))
    read_result = execute_step(_step('read file "notes/todo.txt"'))

    assert append_result.result_code == ResultCode.SUCCESS
    assert replace_result.result_code == ResultCode.SUCCESS
    assert "gamma" in read_result.detail


def test_workspace_file_access_rejects_escape_paths(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)

    result = execute_step(_step('read file "../outside.txt"'))

    assert result.result_code == ResultCode.FAILURE
    assert "limited to relative paths inside the workspace" in result.detail