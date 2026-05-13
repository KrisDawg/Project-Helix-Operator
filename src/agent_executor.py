"""Agent executor — heuristic bridge from planner steps to desktop/browser actions.

This module is intentionally small and conservative: it recognizes a narrow
set of actionable step descriptions and converts them into deterministic tool
calls against the existing desktop and browser drivers.
"""
from __future__ import annotations

import re
from pathlib import Path
import time

from src import desktop_driver
from src import ocr_driver
from src.schema import ActionResult, ResultCode, RiskLevel
from src.state_store import Step

_RETRY_STABILIZE_DELAY_SECS = 0.2
_OCR_RECHECKS_ON_RETRY = 2


def _failure(step: Step, detail: str) -> ActionResult:
    return ActionResult(
        actor="agent-executor",
        action=step.description,
        tool="agent-executor",
        risk_level=RiskLevel(step.risk_level),
        result_code=ResultCode.FAILURE,
        detail=detail,
    )


def _extract_url(text: str) -> str | None:
    match = re.search(r"https?://[^\s)\]]+", text)
    return match.group(0) if match else None


def _extract_quoted(text: str) -> str | None:
    match = re.search(r'"([^"]+)"', text)
    if match:
        return match.group(1)
    match = re.search(r"'([^']+)'", text)
    if match:
        return match.group(1)
    return None


def _extract_coordinates(text: str) -> tuple[int, int] | None:
    match = re.search(r"\((\d+)\s*,\s*(\d+)\)", text)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def _extract_drag_coordinates(text: str) -> tuple[int, int, int, int] | None:
    match = re.search(
        r"\((\d+)\s*,\s*(\d+)\)\s*(?:to|->)\s*\((\d+)\s*,\s*(\d+)\)",
        text,
        re.IGNORECASE,
    )
    if not match:
        return None
    return (
        int(match.group(1)),
        int(match.group(2)),
        int(match.group(3)),
        int(match.group(4)),
    )


def _extract_key_sequence(text: str) -> str | None:
    lowered = text.lower()
    if any(keyword in lowered for keyword in ("alt+tab", "ctrl+l", "ctrl+shift+p", "ctrl+p", "ctrl+s")):
        match = re.search(r"(alt\+tab|ctrl\+shift\+p|ctrl\+l|ctrl\+p|ctrl\+s)", lowered)
        return match.group(1) if match else None

    match = re.search(
        r"(?:press|hit|send|type)\s+(enter|escape|esc|tab|return|backspace|delete|space|up|down|left|right)",
        lowered,
    )
    if match:
        return match.group(1)

    match = re.search(
        r"(?:press|hit|send)\s+((?:ctrl|alt|shift|cmd|command|win|windows)(?:\s*[+\-]\s*(?:ctrl|alt|shift|cmd|command|win|windows|[a-z0-9]+))+)",
        lowered,
    )
    if match:
        return re.sub(r"\s*[-]\s*", "+", match.group(1).replace(" ", ""))

    return None


def _extract_scroll_amount(text: str) -> int | None:
    lowered = text.lower()
    match = re.search(r"scroll\s+(up|down)(?:\s+(\d+))?", lowered)
    if not match:
        match = re.search(r"(?:page\s+)?(?:up|down)\s+(\d+)", lowered)
        if not match:
            return None
        count = int(match.group(1))
        direction = -1 if "down" in lowered else 1
        return direction * count * 700

    direction = 1 if match.group(1) == "up" else -1
    count = int(match.group(2) or "1")
    return direction * count * 700


def _extract_text_target(text: str) -> str | None:
    quoted = _extract_quoted(text)
    if quoted:
        return quoted
    match = re.search(r"(?:scroll to text|find text|click text|search for)\s+(.+)$", text, re.IGNORECASE)
    if match:
        return match.group(1).strip().strip('"').strip("'")
    return None


def _extract_labeled_click_target(text: str) -> str | None:
    match = re.search(
        r"(?:click|press|tap)\s+(?:the\s+)?(?:button|link|item|control)?\s*labeled\s+(?:\"([^\"]+)\"|'([^']+)')",
        text,
        re.IGNORECASE,
    )
    if not match:
        return None
    return match.group(1) or match.group(2)


def _extract_labeled_text_entry(text: str) -> tuple[str, str] | None:
    match = re.search(
        r"(?:type|enter|fill)\s+(?:text\s+)?(?:\"([^\"]+)\"|'([^']+)')\s+(?:into|in|on)\s+(?:the\s+)?(?:field|textbox|input)\s*labeled\s+(?:\"([^\"]+)\"|'([^']+)')",
        text,
        re.IGNORECASE,
    )
    if not match:
        return None

    value = match.group(1) or match.group(2)
    label = match.group(3) or match.group(4)
    if not value or not label:
        return None
    return value, label


def _extract_relative_relation(text: str) -> tuple[str, str] | None:
    match = re.search(
        r"(?:click|press|tap)\s+(?:the\s+)?(?:button|link|item|control|icon)?\s*((?:next to|beside|to the right of|to the left of|above|below))\s+(.+)$",
        text,
        re.IGNORECASE,
    )
    if match:
        return match.group(1).lower(), match.group(2).strip().strip('"').strip("'")

    match = re.search(
        r"(?:type|enter|fill)\s+(?:text\s+)?(?:\"([^\"]+)\"|'([^']+)')\s+(?:into|in|on)\s+(?:the\s+)?(?:field|textbox|input)\s*((?:next to|beside|to the right of|to the left of|above|below))\s+(.+)$",
        text,
        re.IGNORECASE,
    )
    if match:
        value = match.group(1) or match.group(2)
        relation = match.group(3).lower()
        anchor = match.group(4).strip().strip('"').strip("'")
        if value and anchor:
            return f"{relation}|{value}", anchor

    return None


def _relative_click_offset(relation: str) -> tuple[int, int]:
    offsets = {
        "next to": (80, 0),
        "beside": (80, 0),
        "to the right of": (80, 0),
        "to the left of": (-80, 0),
        "above": (0, -40),
        "below": (0, 40),
    }
    return offsets.get(relation, (80, 0))


def _ocr_click_with_stabilization(
    *,
    step: Step,
    search_text: str,
    screenshot_name: str,
    attempt: int,
) -> ActionResult:
    """Attempt OCR-based click with retry-aware stabilization passes."""
    checks = 1 if attempt <= 0 else max(1, _OCR_RECHECKS_ON_RETRY)
    last_result: ActionResult | None = None

    for index in range(checks):
        if index > 0:
            time.sleep(_RETRY_STABILIZE_DELAY_SECS)

        path, screenshot_result = desktop_driver.screenshot(
            name=f"{screenshot_name}_{index}" if checks > 1 else screenshot_name,
            actor="agent-executor",
        )
        if path is None:
            return screenshot_result

        coords, ocr_result = ocr_driver.click_text_on_screen(path, search_text, actor="agent-executor")
        if coords is not None:
            return desktop_driver.click_at(coords[0], coords[1], actor="agent-executor")

        last_result = ocr_result

    if last_result is not None:
        return last_result
    return _failure(step, f"Could not locate text '{search_text}' for click action.")


def _is_summary_screen_request(text: str) -> bool:
    lowered = text.lower()
    return any(
        token in lowered
        for token in (
            "summarize",
            "summarise",
            "what do you see",
            "what's on screen",
            "what is on screen",
        )
    )

def _is_watch_screen_request(text: str) -> bool:
    lowered = text.lower()
    return any(
        token in lowered
        for token in (
            "watch screen",
            "monitor screen",
            "live screen",
            "real-time screen",
            "realtime screen",
        )
    )

def _extract_watch_duration_seconds(text: str, default_seconds: int = 5) -> int:
    match = re.search(r"for\s+(\d+)\s*(?:seconds|second|sec|s)", text, re.IGNORECASE)
    if not match:
        return default_seconds
    duration = int(match.group(1))
    return max(1, min(30, duration))


def _extract_terminal_request(text: str) -> str | None:
    match = re.search(
        r"^(?:run|execute)\s+(?:in\s+)?(?:terminal|powershell)\s*[:\-]\s*(.+)$",
        text.strip(),
        re.IGNORECASE,
    )
    if match:
        return match.group(1).strip()

    match = re.search(r"^(?:terminal|powershell)\s*[:\-]\s*(.+)$", text.strip(), re.IGNORECASE)
    if match:
        return match.group(1).strip()

    return None


def _resolve_workspace_path(raw_path: str) -> Path | None:
    candidate = raw_path.strip().strip('"').strip("'")
    if not candidate:
        return None

    path = Path(candidate)
    if path.is_absolute():
        return None

    workspace = Path.cwd().resolve()
    resolved = (workspace / path).resolve()
    try:
        resolved.relative_to(workspace)
    except ValueError:
        return None
    return resolved


def _extract_read_file_request(text: str) -> str | None:
    match = re.search(r"^(?:read|show)\s+file\s+(?:\"([^\"]+)\"|'([^']+)')", text.strip(), re.IGNORECASE)
    if not match:
        return None
    return match.group(1) or match.group(2)


def _extract_write_file_request(text: str) -> tuple[str, str] | None:
    match = re.search(
        r"^write\s+(?:\"([^\"]*)\"|'([^']*)')\s+to\s+file\s+(?:\"([^\"]+)\"|'([^']+)')",
        text.strip(),
        re.IGNORECASE,
    )
    if not match:
        return None
    content = match.group(1) if match.group(1) is not None else match.group(2) or ""
    path = match.group(3) or match.group(4)
    if not path:
        return None
    return path, content


def _extract_append_file_request(text: str) -> tuple[str, str] | None:
    match = re.search(
        r"^append\s+(?:\"([^\"]*)\"|'([^']*)')\s+to\s+file\s+(?:\"([^\"]+)\"|'([^']+)')",
        text.strip(),
        re.IGNORECASE,
    )
    if not match:
        return None
    content = match.group(1) if match.group(1) is not None else match.group(2) or ""
    path = match.group(3) or match.group(4)
    if not path:
        return None
    return path, content


def _extract_replace_file_request(text: str) -> tuple[str, str, str] | None:
    match = re.search(
        r"^replace\s+(?:\"([^\"]*)\"|'([^']*)')\s+with\s+(?:\"([^\"]*)\"|'([^']*)')\s+in\s+file\s+(?:\"([^\"]+)\"|'([^']+)')",
        text.strip(),
        re.IGNORECASE,
    )
    if not match:
        return None

    old_text = match.group(1) if match.group(1) is not None else match.group(2) or ""
    new_text = match.group(3) if match.group(3) is not None else match.group(4) or ""
    path = match.group(5) or match.group(6)
    if not path:
        return None
    return path, old_text, new_text


def _execute_safe_terminal_request(step: Step, request: str) -> ActionResult:
    try:
        from src.terminal_assistant import HelixTerminalAssistant

        assistant = HelixTerminalAssistant(use_copilot=False)
        plan = assistant.plan_for_input(request)
        if plan is None:
            return _failure(
                step,
                "Only safe allowlisted Helix terminal commands are supported in agentic mode.",
            )

        code, stdout, stderr = assistant.execute_plan(plan)
        if code != 0:
            return _failure(step, (stderr or stdout or "Terminal command failed").strip())

        detail = stdout.strip() if stdout else f"Executed safe terminal command: {plan.module} {' '.join(plan.args)}"
        return ActionResult(
            actor="agent-executor",
            action=step.description,
            tool="terminal-assistant",
            risk_level=RiskLevel(step.risk_level),
            result_code=ResultCode.SUCCESS,
            detail=detail,
        )
    except Exception as exc:
        return _failure(step, f"Safe terminal execution failed: {type(exc).__name__}: {exc}")


def _summarize_visible_text(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return "Screen summary:\n- No visible text detected."

    unique_lines: list[str] = []
    seen: set[str] = set()
    for line in lines:
        key = line.lower()
        if key in seen:
            continue
        seen.add(key)
        unique_lines.append(line)

    headings: list[str] = []
    fields: list[str] = []
    actions: list[str] = []

    field_tokens = ("email", "username", "password", "name", "search", "phone", "address", "code")
    action_tokens = ("save", "submit", "continue", "next", "back", "cancel", "ok", "search", "settings", "sign in", "login")

    for line in unique_lines[:40]:
        lowered = line.lower()
        word_count = len(line.split())

        if any(token in lowered for token in field_tokens):
            fields.append(line)
        if any(token in lowered for token in action_tokens):
            actions.append(line)

        looks_heading = (
            word_count <= 6
            and not any(ch in line for ch in "@:/\\")
            and (line.isupper() or line.istitle())
        )
        if looks_heading:
            headings.append(line)

    def _top(items: list[str], limit: int = 5) -> str:
        picked = items[:limit]
        return ", ".join(picked) if picked else "none"

    sample_text = " | ".join(unique_lines[:6])
    return (
        "Screen summary:\n"
        f"- Likely headings: {_top(headings)}\n"
        f"- Likely fields: {_top(fields)}\n"
        f"- Likely buttons/actions: {_top(actions)}\n"
        f"- Sample visible text: {sample_text}"
    )

def _screen_watch_observation(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return "No visible text"
    joined = " | ".join(lines[:3])
    return joined[:220]


def _extract_app_name(text: str) -> str | None:
    quoted = _extract_quoted(text)
    if quoted:
        return quoted

    match = re.search(
        r"^(?:open|launch|start)(?:\s+(?:app|application))?\s+(.+)$",
        text.strip(),
        re.IGNORECASE,
    )
    if match:
        candidate = match.group(1).strip().strip('"').strip("'")
        if candidate and _looks_like_app_target(candidate):
            return candidate
    return None


def _looks_like_app_target(candidate: str) -> bool:
    lowered = candidate.lower()
    if not lowered or len(lowered) > 60:
        return False
    if "http" in lowered:
        return False

    forbidden_words = {
        "and",
        "then",
        "inspect",
        "review",
        "search",
        "click",
        "type",
        "fill",
        "read",
        "summarize",
        "summarise",
        "screen",
        "page",
        "text",
        "website",
        "url",
    }
    tokens = lowered.split()
    return not any(token in forbidden_words for token in tokens)


def execute_step(step: Step, attempt: int = 0) -> ActionResult:
    """Execute a planner step with browser/desktop heuristics."""
    description = step.description.strip()
    lowered = description.lower()

    read_path_raw = _extract_read_file_request(description)
    if read_path_raw:
        resolved = _resolve_workspace_path(read_path_raw)
        if resolved is None:
            return _failure(step, "File access is limited to relative paths inside the workspace.")
        if not resolved.exists() or not resolved.is_file():
            return _failure(step, f"File not found: {read_path_raw}")
        try:
            content = resolved.read_text(encoding="utf-8")
            snippet = content[:4000]
            detail = f"Read file {read_path_raw}:\n{snippet}"
            if len(content) > 4000:
                detail += "\n... (truncated)"
            return ActionResult(
                actor="agent-executor",
                action=description,
                tool="workspace-file",
                risk_level=RiskLevel(step.risk_level),
                result_code=ResultCode.SUCCESS,
                detail=detail,
                evidence_path=str(resolved),
            )
        except Exception as exc:
            return _failure(step, f"File read failed: {type(exc).__name__}: {exc}")

    write_request = _extract_write_file_request(description)
    if write_request:
        write_path_raw, content = write_request
        resolved = _resolve_workspace_path(write_path_raw)
        if resolved is None:
            return _failure(step, "File access is limited to relative paths inside the workspace.")
        try:
            resolved.parent.mkdir(parents=True, exist_ok=True)
            resolved.write_text(content, encoding="utf-8")
            return ActionResult(
                actor="agent-executor",
                action=description,
                tool="workspace-file",
                risk_level=RiskLevel(step.risk_level),
                result_code=ResultCode.SUCCESS,
                detail=f"Wrote {len(content)} characters to {write_path_raw}.",
                evidence_path=str(resolved),
            )
        except Exception as exc:
            return _failure(step, f"File write failed: {type(exc).__name__}: {exc}")

    append_request = _extract_append_file_request(description)
    if append_request:
        append_path_raw, content = append_request
        resolved = _resolve_workspace_path(append_path_raw)
        if resolved is None:
            return _failure(step, "File access is limited to relative paths inside the workspace.")
        try:
            resolved.parent.mkdir(parents=True, exist_ok=True)
            with resolved.open("a", encoding="utf-8") as file:
                file.write(content)
            return ActionResult(
                actor="agent-executor",
                action=description,
                tool="workspace-file",
                risk_level=RiskLevel(step.risk_level),
                result_code=ResultCode.SUCCESS,
                detail=f"Appended {len(content)} characters to {append_path_raw}.",
                evidence_path=str(resolved),
            )
        except Exception as exc:
            return _failure(step, f"File append failed: {type(exc).__name__}: {exc}")

    replace_request = _extract_replace_file_request(description)
    if replace_request:
        replace_path_raw, old_text, new_text = replace_request
        resolved = _resolve_workspace_path(replace_path_raw)
        if resolved is None:
            return _failure(step, "File access is limited to relative paths inside the workspace.")
        if not resolved.exists() or not resolved.is_file():
            return _failure(step, f"File not found: {replace_path_raw}")
        try:
            content = resolved.read_text(encoding="utf-8")
            if old_text not in content:
                return _failure(step, "Target text not found for replacement.")
            updated = content.replace(old_text, new_text)
            resolved.write_text(updated, encoding="utf-8")
            return ActionResult(
                actor="agent-executor",
                action=description,
                tool="workspace-file",
                risk_level=RiskLevel(step.risk_level),
                result_code=ResultCode.SUCCESS,
                detail=f"Replaced text in {replace_path_raw}.",
                evidence_path=str(resolved),
            )
        except Exception as exc:
            return _failure(step, f"File replace failed: {type(exc).__name__}: {exc}")

    terminal_request = _extract_terminal_request(description)
    if terminal_request:
        return _execute_safe_terminal_request(step, terminal_request)

    url = _extract_url(description)
    if url and any(keyword in lowered for keyword in ("open", "navigate", "go to", "visit", "browse")):
        try:
            from src.browser_driver import BrowserDriver
            with BrowserDriver(headless=False) as browser:
                return browser.navigate(url, actor="agent-executor", attempt=attempt)
        except Exception as exc:
            return _failure(step, f"Browser navigation failed: {type(exc).__name__}: {exc}")

    if any(keyword in lowered for keyword in ("open app", "launch app", "start app", "open application", "launch application", "start application")) or (
        lowered.startswith(("open ", "launch ", "start ")) and url is None
    ):
        app_name = _extract_app_name(description)
        if app_name:
            try:
                result = desktop_driver.press_keys("win", actor="agent-executor")
                if result.result_code == ResultCode.FAILURE:
                    return result
                result = desktop_driver.type_text(app_name, actor="agent-executor")
                if result.result_code == ResultCode.FAILURE:
                    return result
                return desktop_driver.press_keys("enter", actor="agent-executor")
            except Exception as exc:
                return _failure(step, f"App launch failed: {type(exc).__name__}: {exc}")

    if _is_watch_screen_request(description):
        duration_seconds = _extract_watch_duration_seconds(description)
        observations: list[str] = []
        evidence_path: str | None = None

        try:
            for index in range(duration_seconds):
                path, screenshot_result = desktop_driver.screenshot(
                    name=f"agent_watch_screen_{index}",
                    actor="agent-executor",
                )
                if path is None:
                    return screenshot_result
                evidence_path = str(path)

                text, ocr_result = ocr_driver.ocr_screenshot(path)
                if ocr_result.result_code == ResultCode.FAILURE:
                    observations.append(f"t+{index}s OCR failed: {ocr_result.detail}")
                else:
                    observations.append(f"t+{index}s {_screen_watch_observation(text)}")

                try:
                    Path(path).unlink(missing_ok=True)
                except Exception:
                    pass

                if index < duration_seconds - 1:
                    time.sleep(1)

            detail = (
                f"Live screen perception for {duration_seconds}s ({len(observations)} samples). "
                "Frames are transient and deleted after OCR (not a video recording).\n"
                + "\n".join(f"- {item}" for item in observations)
            )
            return ActionResult(
                actor="agent-executor",
                action=description,
                tool="ocr-driver",
                risk_level=RiskLevel(step.risk_level),
                result_code=ResultCode.SUCCESS,
                detail=detail,
                evidence_path=evidence_path,
            )
        except Exception as exc:
            return _failure(step, f"Live screen watch failed: {type(exc).__name__}: {exc}")

    if any(keyword in lowered for keyword in (
        "read screen",
        "read current screen",
        "what's on screen",
        "what is on screen",
        "what do you see",
        "summarize screen",
        "summarise screen",
        "summarize visible",
        "summarise visible",
    )):
        try:
            path, screenshot_result = desktop_driver.screenshot(name="agent_read_screen", actor="agent-executor")
            if path is None:
                return screenshot_result

            text, ocr_result = ocr_driver.ocr_screenshot(path)
            visible_text = text.strip()
            if _is_summary_screen_request(description):
                detail = _summarize_visible_text(visible_text)
            else:
                detail = f"Visible text:\n{visible_text}" if visible_text else "No visible text detected."
            if ocr_result.result_code == ResultCode.FAILURE:
                detail = f"{detail}\nOCR note: {ocr_result.detail}"

            return ActionResult(
                actor="agent-executor",
                action=description,
                tool="ocr-driver",
                risk_level=RiskLevel(step.risk_level),
                result_code=ResultCode.SUCCESS,
                detail=detail,
                evidence_path=str(path),
            )
        except Exception as exc:
            return _failure(step, f"Screen read failed: {type(exc).__name__}: {exc}")

    if "screenshot" in lowered:
        try:
            path = desktop_driver.screenshot(actor="agent-executor")
            return ActionResult(
                actor="agent-executor",
                action=description,
                tool="desktop-driver",
                risk_level=RiskLevel(step.risk_level),
                result_code=ResultCode.SUCCESS,
                detail=f"Captured screenshot at {path}",
                evidence_path=str(path),
            )
        except Exception as exc:
            return _failure(step, f"Screenshot failed: {type(exc).__name__}: {exc}")

    drag_coords = _extract_drag_coordinates(description)
    if drag_coords and "drag" in lowered:
        return desktop_driver.drag_mouse(*drag_coords, actor="agent-executor")

    coords = _extract_coordinates(description)
    if coords and any(keyword in lowered for keyword in ("move mouse", "move cursor", "hover")):
        return desktop_driver.move_mouse(coords[0], coords[1], actor="agent-executor")

    if lowered.startswith(("focus window", "bring window", "activate window")):
        title = _extract_quoted(description) or description.split(maxsplit=2)[-1]
        return desktop_driver.focus_window(title, actor="agent-executor")

    if lowered.startswith(("switch window", "switch to window", "change window")):
        title = _extract_quoted(description)
        if title:
            return desktop_driver.focus_window(title, actor="agent-executor")
        return desktop_driver.press_keys("alt+tab", actor="agent-executor")

    scroll_amount = _extract_scroll_amount(description)
    if scroll_amount:
        return desktop_driver.scroll(scroll_amount, actor="agent-executor")

    labeled_click_target = _extract_labeled_click_target(description)
    if labeled_click_target:
        try:
            return _ocr_click_with_stabilization(
                step=step,
                search_text=labeled_click_target,
                screenshot_name="agent_click_labeled",
                attempt=attempt,
            )
        except Exception as exc:
            return _failure(step, f"Labeled click failed: {type(exc).__name__}: {exc}")

    labeled_text_entry = _extract_labeled_text_entry(description)
    if labeled_text_entry:
        text_value, label_target = labeled_text_entry
        try:
            path, screenshot_result = desktop_driver.screenshot(name="agent_type_labeled", actor="agent-executor")
            if path is None:
                return screenshot_result

            coords, ocr_result = ocr_driver.click_text_on_screen(path, label_target, actor="agent-executor")
            if coords is None:
                return ocr_result

            click_result = desktop_driver.click_at(coords[0], coords[1], actor="agent-executor")
            if click_result.result_code == ResultCode.FAILURE:
                return click_result
            return desktop_driver.type_text(text_value, actor="agent-executor")
        except Exception as exc:
            return _failure(step, f"Labeled text entry failed: {type(exc).__name__}: {exc}")

    relative_target = _extract_relative_relation(description)
    if relative_target:
        relation_or_value, anchor_target = relative_target
        try:
            path, screenshot_result = desktop_driver.screenshot(name="agent_relative_action", actor="agent-executor")
            if path is None:
                return screenshot_result

            coords, ocr_result = ocr_driver.click_text_on_screen(path, anchor_target, actor="agent-executor")
            if coords is None:
                return ocr_result

            relation = relation_or_value
            text_value = None
            if "|" in relation_or_value:
                relation, text_value = relation_or_value.split("|", 1)

            delta_x, delta_y = _relative_click_offset(relation)
            click_x = coords[0] + delta_x
            click_y = coords[1] + delta_y
            click_result = desktop_driver.click_at(click_x, click_y, actor="agent-executor")
            if click_result.result_code == ResultCode.FAILURE:
                return click_result

            if text_value is not None:
                return desktop_driver.type_text(text_value, actor="agent-executor")

            return click_result
        except Exception as exc:
            return _failure(step, f"Relative action failed: {type(exc).__name__}: {exc}")

    if "scroll to text" in lowered or "find text" in lowered:
        text_target = _extract_text_target(description)
        if text_target:
            try:
                for attempt_index in range(5):
                    path, screenshot_result = desktop_driver.screenshot(
                        name=f"agent_scroll_to_text_{attempt_index}",
                        actor="agent-executor",
                    )
                    if path is None:
                        return screenshot_result
                    coords, ocr_result = ocr_driver.click_text_on_screen(path, text_target, actor="agent-executor")
                    if coords is not None:
                        return ActionResult(
                            actor="agent-executor",
                            action=description,
                            tool="ocr-driver",
                            risk_level=RiskLevel(step.risk_level),
                            result_code=ResultCode.SUCCESS,
                            detail=f"Located '{text_target}' at {coords}.",
                            evidence_path=str(path),
                        )
                    if attempt_index < 4:
                        desktop_driver.scroll(-900, actor="agent-executor")
                return ocr_result
            except Exception as exc:
                return _failure(step, f"OCR scroll failed: {type(exc).__name__}: {exc}")

    key_sequence = _extract_key_sequence(description)
    if key_sequence:
        return desktop_driver.press_keys(key_sequence, actor="agent-executor")

    coords = _extract_coordinates(description)
    if coords and "click" in lowered:
        return desktop_driver.click_at(coords[0], coords[1], actor="agent-executor")

    if "click text" in lowered:
        text_target = _extract_quoted(description)
        if text_target:
            try:
                return _ocr_click_with_stabilization(
                    step=step,
                    search_text=text_target,
                    screenshot_name="agent_click_text",
                    attempt=attempt,
                )
            except Exception as exc:
                return _failure(step, f"OCR click failed: {type(exc).__name__}: {exc}")

    if "click" in lowered:
        selector = _extract_quoted(description)
        if selector:
            try:
                from src.browser_driver import BrowserDriver
                with BrowserDriver(headless=False) as browser:
                    return browser.click(selector, actor="agent-executor", attempt=attempt)
            except Exception as exc:
                return _failure(step, f"Browser click failed: {type(exc).__name__}: {exc}")

    if any(keyword in lowered for keyword in ("type text", "type ", "write text", "enter text")):
        text = _extract_quoted(description)
        if text:
            return desktop_driver.type_text(text, actor="agent-executor")

    if any(keyword in lowered for keyword in ("fill", "enter", "search")):
        selector = _extract_quoted(description)
        if selector and "http" not in selector.lower():
            text = selector
            try:
                from src.browser_driver import BrowserDriver
                with BrowserDriver(headless=False) as browser:
                    return browser.fill(selector, text, actor="agent-executor", attempt=attempt)
            except Exception as exc:
                return _failure(step, f"Browser fill failed: {type(exc).__name__}: {exc}")

    return _failure(
        step,
        "Agent executor does not yet know how to perform this step. "
        "Ask for a clearer action such as 'open https://...' or 'focus window "
        "Chrome'.",
    )