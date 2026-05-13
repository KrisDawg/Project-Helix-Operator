"""Browser driver — stateless Playwright adapter.

Each public method:
1. Runs the browser action.
2. Returns a normalized ActionResult (never raises on recoverable errors).
3. Captures a screenshot as evidence on failure.

Policy validation is the caller's responsibility (planner → policy → driver).

Phase 2 additions:
- Configurable per-action timeouts (ms).
- Fallback selector lists: click_with_fallback / fill_with_fallback try each
  selector in order, then fall back to the accessibility role tree.
- attempt parameter on actions: attempt >= 1 signals "safe alternate strategy"
  (slower timeout, broader selector tolerance).
"""
from __future__ import annotations

import os
import traceback
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

from src.schema import ActionResult, ResultCode, RiskLevel

_DEFAULT_NAV_TIMEOUT_MS = int(os.getenv("HELIX_NAV_TIMEOUT_MS", "15000"))
_DEFAULT_ACT_TIMEOUT_MS = int(os.getenv("HELIX_ACT_TIMEOUT_MS", "10000"))
# Alternate strategy uses a more generous timeout
_ALT_TIMEOUT_MULTIPLIER = 2


class BrowserDriver:
    """Thin synchronous wrapper around a Playwright Page."""

    TOOL = "browser-driver"

    def __init__(self, headless: bool = True, evidence_dir: str = "logs/evidence") -> None:
        self._headless = headless
        self._evidence_dir = Path(evidence_dir)
        self._evidence_dir.mkdir(parents=True, exist_ok=True)
        self._playwright = None
        self._browser = None
        self._page: Page | None = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        self._playwright = sync_playwright().start()
        self._browser = self._playwright.chromium.launch(headless=self._headless)
        self._page = self._browser.new_page()

    def stop(self) -> None:
        if self._browser:
            self._browser.close()
        if self._playwright:
            self._playwright.stop()
        self._page = None

    def __enter__(self) -> "BrowserDriver":
        self.start()
        return self

    def __exit__(self, *_) -> None:
        self.stop()

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------

    def navigate(self, url: str, actor: str = "browser-driver", attempt: int = 0) -> ActionResult:
        timeout = _DEFAULT_NAV_TIMEOUT_MS * (_ALT_TIMEOUT_MULTIPLIER if attempt > 0 else 1)
        return self._run(
            actor=actor,
            action=f"navigate to {url}",
            risk_level=RiskLevel.LOW,
            fn=lambda: self._page.goto(url, timeout=timeout),
        )

    def click(self, selector: str, actor: str = "browser-driver", attempt: int = 0) -> ActionResult:
        timeout = _DEFAULT_ACT_TIMEOUT_MS * (_ALT_TIMEOUT_MULTIPLIER if attempt > 0 else 1)
        return self._run(
            actor=actor,
            action=f"click '{selector}'",
            risk_level=RiskLevel.LOW,
            fn=lambda: self._page.click(selector, timeout=timeout),
        )

    def fill(self, selector: str, value: str, actor: str = "browser-driver", attempt: int = 0) -> ActionResult:
        timeout = _DEFAULT_ACT_TIMEOUT_MS * (_ALT_TIMEOUT_MULTIPLIER if attempt > 0 else 1)
        return self._run(
            actor=actor,
            action=f"fill '{selector}'",
            risk_level=RiskLevel.LOW,
            fn=lambda: self._page.fill(selector, value, timeout=timeout),
        )

    def get_text(self, selector: str, actor: str = "browser-driver", attempt: int = 0) -> tuple[str, ActionResult]:
        timeout = _DEFAULT_ACT_TIMEOUT_MS * (_ALT_TIMEOUT_MULTIPLIER if attempt > 0 else 1)
        text: list[str] = [""]

        def _fn():
            text[0] = self._page.inner_text(selector, timeout=timeout)

        result = self._run(actor=actor, action=f"get_text '{selector}'", risk_level=RiskLevel.LOW, fn=_fn)
        return text[0], result

    def click_with_fallback(
        self,
        selectors: list[str],
        actor: str = "browser-driver",
        attempt: int = 0,
    ) -> ActionResult:
        """Try each selector in order; on all failures try accessibility role fallback."""
        timeout = _DEFAULT_ACT_TIMEOUT_MS * (_ALT_TIMEOUT_MULTIPLIER if attempt > 0 else 1)
        last_err = ""
        for sel in selectors:
            try:
                self._page.click(sel, timeout=timeout)
                return ActionResult(
                    actor=actor,
                    action=f"click_with_fallback (matched '{sel}')",
                    tool=self.TOOL,
                    risk_level=RiskLevel.LOW,
                    result_code=ResultCode.SUCCESS,
                    detail=f"Clicked via selector '{sel}'.",
                )
            except Exception as exc:
                last_err = str(exc)

        # Accessibility role fallback — try any visible button/link with matching text
        for sel in selectors:
            label = sel.strip("#. ").replace("-", " ")
            try:
                self._page.get_by_role("button", name=label).first.click(timeout=timeout)
                return ActionResult(
                    actor=actor,
                    action=f"click_with_fallback (a11y fallback '{label}')",
                    tool=self.TOOL,
                    risk_level=RiskLevel.LOW,
                    result_code=ResultCode.SUCCESS,
                    detail=f"Clicked via accessibility role for '{label}'.",
                )
            except Exception:
                pass

        evidence = None
        try:
            p = self.screenshot("fallback_failure")
            evidence = str(p)
        except Exception:
            pass
        return ActionResult(
            actor=actor,
            action=f"click_with_fallback {selectors}",
            tool=self.TOOL,
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.FAILURE,
            detail=f"All selectors and a11y fallback failed. Last error: {last_err}",
            evidence_path=evidence,
        )

    def fill_with_fallback(
        self,
        selectors: list[str],
        value: str,
        actor: str = "browser-driver",
        attempt: int = 0,
    ) -> ActionResult:
        """Try each selector in order for a fill action."""
        timeout = _DEFAULT_ACT_TIMEOUT_MS * (_ALT_TIMEOUT_MULTIPLIER if attempt > 0 else 1)
        last_err = ""
        for sel in selectors:
            try:
                self._page.fill(sel, value, timeout=timeout)
                return ActionResult(
                    actor=actor,
                    action=f"fill_with_fallback (matched '{sel}')",
                    tool=self.TOOL,
                    risk_level=RiskLevel.LOW,
                    result_code=ResultCode.SUCCESS,
                    detail=f"Filled via selector '{sel}'.",
                )
            except Exception as exc:
                last_err = str(exc)

        return ActionResult(
            actor=actor,
            action=f"fill_with_fallback {selectors}",
            tool=self.TOOL,
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.FAILURE,
            detail=f"All fill selectors failed. Last error: {last_err}",
        )

    def screenshot(self, name: str = "capture") -> Path:
        path = self._evidence_dir / f"{name}.png"
        self._page.screenshot(path=str(path))
        return path

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _run(self, actor: str, action: str, risk_level: RiskLevel, fn) -> ActionResult:
        assert self._page is not None, "BrowserDriver not started — call start() or use as context manager."
        try:
            fn()
            return ActionResult(
                actor=actor,
                action=action,
                tool=self.TOOL,
                risk_level=risk_level,
                result_code=ResultCode.SUCCESS,
                detail="OK",
            )
        except Exception as exc:
            evidence = None
            try:
                p = self.screenshot(f"failure_{action[:30].replace(' ', '_')}")
                evidence = str(p)
            except Exception:
                pass
            return ActionResult(
                actor=actor,
                action=action,
                tool=self.TOOL,
                risk_level=risk_level,
                result_code=ResultCode.FAILURE,
                detail=f"{type(exc).__name__}: {exc}",
                evidence_path=evidence,
                metadata={"traceback": traceback.format_exc()},
            )
