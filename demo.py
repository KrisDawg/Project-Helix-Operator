"""Demo workflow — open example.com, read the heading, screenshot, log result.

Run with:
    python demo.py

No OpenAI key required — uses plan_from_steps() with a hand-written step list.
Satisfies the Quickstart definition of done: one repeatable task with logging.
"""
from __future__ import annotations

import sys

from src.browser_driver import BrowserDriver
from src.planner import execute, plan_from_steps
from src.schema import ActionResult, ResultCode, RiskLevel
from src.state_store import JobStatus

# ---------------------------------------------------------------------------
# Map step descriptions to real browser actions
# ---------------------------------------------------------------------------

_STEPS = [
    {"index": 0, "description": "navigate to https://example.com", "risk_level": "low"},
    {"index": 1, "description": "read heading from page", "risk_level": "low"},
    {"index": 2, "description": "take screenshot of page", "risk_level": "low"},
]


def build_executor(driver: BrowserDriver):
    """Return an executor_fn that dispatches steps to the browser driver."""

    def executor_fn(step, attempt: int) -> ActionResult:
        desc = step.description

        if desc.startswith("navigate to "):
            url = desc.removeprefix("navigate to ").strip()
            return driver.navigate(url, actor="demo")

        if desc.startswith("read heading"):
            text, result = driver.get_text("h1", actor="demo")
            if result.succeeded():
                print(f"  Page heading: {text!r}")
            return result

        if desc.startswith("take screenshot"):
            path = driver.screenshot("demo_capture")
            print(f"  Screenshot saved: {path}")
            return ActionResult(
                actor="demo",
                action=desc,
                tool="browser-driver",
                risk_level=RiskLevel.LOW,
                result_code=ResultCode.SUCCESS,
                detail="Screenshot captured.",
                evidence_path=str(path),
            )

        # Unknown step — fail gracefully
        return ActionResult(
            actor="demo",
            action=desc,
            tool="browser-driver",
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.FAILURE,
            detail=f"No executor mapping for step: {desc!r}",
        )

    return executor_fn


def main() -> int:
    print("=== Helix Operator — Demo Workflow ===")
    job = plan_from_steps("Open example.com and capture heading", _STEPS)
    print(f"Job created: {job.job_id} with {len(job.steps)} steps")

    with BrowserDriver(headless=True) as driver:
        job = execute(job, build_executor(driver))

    if job.status == JobStatus.COMPLETED:
        print(f"\n✓ Job {job.job_id} completed successfully.")
        return 0
    elif job.status == JobStatus.AWAITING_APPROVAL:
        print(f"\n⏸  Job {job.job_id} paused — awaiting human approval.")
        return 2
    else:
        failed_step = next((s for s in job.steps if s.status == "failed"), None)
        msg = failed_step.detail if failed_step else "unknown"
        print(f"\n✗ Job {job.job_id} failed: {msg}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
