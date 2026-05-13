"""Desktop driver — stateless pyautogui/pywinauto adapter.

Actions are kept minimal and safe:
- Window focus
- Controlled click at absolute/relative coordinates
- Keyboard input to focused window
- Screenshot

All methods return ActionResult. No action is taken without a prior policy
check by the caller.
"""
from __future__ import annotations

import sys
import traceback
from pathlib import Path

from src.schema import ActionResult, ResultCode, RiskLevel

TOOL = "desktop-driver"


def _evidence_path(label: str, evidence_dir: Path) -> Path:
    evidence_dir.mkdir(parents=True, exist_ok=True)
    return evidence_dir / f"{label}.png"


def focus_window(
    title: str,
    actor: str = "desktop-driver",
    evidence_dir: str = "logs/evidence",
) -> ActionResult:
    """Bring a window matching *title* to the foreground.

    On Windows uses pywinauto (UIA backend).
    On Linux/macOS returns a graceful FAILURE — callers should use the
    browser driver or skip focus for headless environments.
    """
    if sys.platform != "win32":
        return ActionResult(
            actor=actor,
            action=f"focus_window '{title}'",
            tool=TOOL,
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.FAILURE,
            detail="focus_window is not supported on this platform (Windows only). "
                   "Use browser_driver or skip window focus in headless environments.",
        )
    try:
        import pywinauto  # type: ignore
        app = pywinauto.Desktop(backend="uia")
        win = app.window(title_re=f".*{title}.*")
        win.set_focus()
        return ActionResult(
            actor=actor,
            action=f"focus_window '{title}'",
            tool=TOOL,
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="Window focused.",
        )
    except Exception as exc:
        return ActionResult(
            actor=actor,
            action=f"focus_window '{title}'",
            tool=TOOL,
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.FAILURE,
            detail=f"{type(exc).__name__}: {exc}",
            metadata={"traceback": traceback.format_exc()},
        )


def click_at(
    x: int,
    y: int,
    actor: str = "desktop-driver",
) -> ActionResult:
    """Click at screen coordinates (x, y)."""
    try:
        import pyautogui  # type: ignore
        pyautogui.click(x, y)
        return ActionResult(
            actor=actor,
            action=f"click_at ({x}, {y})",
            tool=TOOL,
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="Clicked.",
        )
    except Exception as exc:
        return ActionResult(
            actor=actor,
            action=f"click_at ({x}, {y})",
            tool=TOOL,
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.FAILURE,
            detail=f"{type(exc).__name__}: {exc}",
            metadata={"traceback": traceback.format_exc()},
        )


def move_mouse(
    x: int,
    y: int,
    actor: str = "desktop-driver",
) -> ActionResult:
    """Move mouse cursor to screen coordinates (x, y)."""
    try:
        import pyautogui  # type: ignore
        pyautogui.moveTo(x, y)
        return ActionResult(
            actor=actor,
            action=f"move_mouse ({x}, {y})",
            tool=TOOL,
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="Mouse moved.",
        )
    except Exception as exc:
        return ActionResult(
            actor=actor,
            action=f"move_mouse ({x}, {y})",
            tool=TOOL,
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.FAILURE,
            detail=f"{type(exc).__name__}: {exc}",
            metadata={"traceback": traceback.format_exc()},
        )


def drag_mouse(
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    duration: float = 0.2,
    actor: str = "desktop-driver",
) -> ActionResult:
    """Drag mouse from (x1, y1) to (x2, y2)."""
    try:
        import pyautogui  # type: ignore
        pyautogui.moveTo(x1, y1)
        pyautogui.dragTo(x2, y2, duration=duration, button="left")
        return ActionResult(
            actor=actor,
            action=f"drag_mouse ({x1}, {y1}) -> ({x2}, {y2})",
            tool=TOOL,
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="Mouse dragged.",
        )
    except Exception as exc:
        return ActionResult(
            actor=actor,
            action=f"drag_mouse ({x1}, {y1}) -> ({x2}, {y2})",
            tool=TOOL,
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.FAILURE,
            detail=f"{type(exc).__name__}: {exc}",
            metadata={"traceback": traceback.format_exc()},
        )


def type_text(
    text: str,
    interval: float = 0.03,
    actor: str = "desktop-driver",
) -> ActionResult:
    """Type *text* into the currently focused element."""
    try:
        import pyautogui  # type: ignore
        pyautogui.typewrite(text, interval=interval)
        return ActionResult(
            actor=actor,
            action="type_text",
            tool=TOOL,
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail=f"Typed {len(text)} characters.",
        )
    except Exception as exc:
        return ActionResult(
            actor=actor,
            action="type_text",
            tool=TOOL,
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.FAILURE,
            detail=f"{type(exc).__name__}: {exc}",
            metadata={"traceback": traceback.format_exc()},
        )


def scroll(
    amount: int,
    actor: str = "desktop-driver",
) -> ActionResult:
    """Scroll the active window. Positive values scroll up, negative down."""
    try:
        import pyautogui  # type: ignore
        pyautogui.scroll(amount)
        direction = "up" if amount > 0 else "down"
        return ActionResult(
            actor=actor,
            action=f"scroll {direction} ({amount})",
            tool=TOOL,
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail=f"Scrolled {direction} by {abs(amount)}.",
        )
    except Exception as exc:
        return ActionResult(
            actor=actor,
            action=f"scroll ({amount})",
            tool=TOOL,
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.FAILURE,
            detail=f"{type(exc).__name__}: {exc}",
            metadata={"traceback": traceback.format_exc()},
        )


def press_keys(
    sequence: str,
    actor: str = "desktop-driver",
) -> ActionResult:
    """Press a key or shortcut sequence like `enter`, `esc`, `ctrl+l`, or `alt+tab`."""
    try:
        import pyautogui  # type: ignore

        normalized = sequence.strip().lower().replace("plus", "+")
        parts = [part.strip() for part in normalized.split("+") if part.strip()]
        if not parts:
            raise ValueError("Empty key sequence")

        alias_map = {
            "return": "enter",
            "escape": "esc",
            "control": "ctrl",
            "option": "alt",
            "cmd": "command",
            "win": "win",
            "windows": "win",
        }
        keys = [alias_map.get(part, part) for part in parts]
        if len(keys) == 1:
            pyautogui.press(keys[0])
        else:
            pyautogui.hotkey(*keys)

        return ActionResult(
            actor=actor,
            action=f"press_keys '{sequence}'",
            tool=TOOL,
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail=f"Pressed {' + '.join(keys)}.",
        )
    except Exception as exc:
        return ActionResult(
            actor=actor,
            action=f"press_keys '{sequence}'",
            tool=TOOL,
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.FAILURE,
            detail=f"{type(exc).__name__}: {exc}",
            metadata={"traceback": traceback.format_exc()},
        )


def screenshot(
    name: str = "desktop_capture",
    evidence_dir: str = "logs/evidence",
    actor: str = "desktop-driver",
) -> tuple[Path | None, ActionResult]:
    """Capture a full-screen screenshot and return the file path."""
    try:
        import pyautogui  # type: ignore
        path = _evidence_path(name, Path(evidence_dir))
        pyautogui.screenshot(str(path))
        return path, ActionResult(
            actor=actor,
            action=f"screenshot '{name}'",
            tool=TOOL,
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail="Screenshot saved.",
            evidence_path=str(path),
        )
    except Exception as exc:
        return None, ActionResult(
            actor=actor,
            action=f"screenshot '{name}'",
            tool=TOOL,
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.FAILURE,
            detail=f"{type(exc).__name__}: {exc}",
            metadata={"traceback": traceback.format_exc()},
        )
