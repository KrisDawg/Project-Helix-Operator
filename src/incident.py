"""Incident response module — implements the 5-step incident protocol.

From 04-Safety-and-Governance.md:

  1. Stop all active jobs.
  2. Revoke active tokens.
  3. Export logs and evidence snapshot.
  4. Perform root-cause analysis.
  5. Add prevention rule before restart.

This module automates steps 1 and 3.  Steps 2, 4, and 5 are human
actions; this module produces guidance output for the operator.

Usage:
    python -m src.incident declare           # stop all jobs + export bundle
    python -m src.incident status            # print jobs that are active
    python -m src.incident export-only       # only export audit bundle
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from src import telemetry
from src.audit import export_bundle
from src.schema import ActionResult, ResultCode, RiskLevel
from src.state_store import Job, JobStatus, list_jobs
from src.notifier import incident_event, notify

_INCIDENT_LOG = Path("logs") / "incidents.jsonl"


def _active_jobs() -> list[Job]:
    """Return all jobs that are currently in a non-terminal state."""
    active = []
    for job_id in list_jobs():
        try:
            job = Job.load(job_id)
            if job.status not in (JobStatus.COMPLETED, JobStatus.FAILED):
                active.append(job)
        except Exception:
            pass
    return active


def stop_all_jobs() -> list[Job]:
    """Transition all active jobs to PAUSED and checkpoint them.

    Returns the list of jobs that were stopped.
    """
    stopped = []
    for job in _active_jobs():
        job.status = JobStatus.PAUSED
        if job.current_step < len(job.steps):
            job.steps[job.current_step].status = "paused"
        job.save()

        telemetry.record(ActionResult(
            actor="incident-handler",
            action=f"stop job {job.job_id}",
            tool="incident",
            risk_level=RiskLevel.HIGH,
            result_code=ResultCode.SUCCESS,
            detail=f"Job '{job.objective}' paused by incident handler.",
        ))
        stopped.append(job)

    return stopped


def declare_incident(reason: str = "manual") -> dict:
    """Execute the automated portion of the incident protocol.

    Steps performed automatically:
      1. Stop all active jobs.
      3. Export HMAC-signed audit bundle.

    Returns a summary dict with timestamps, stopped jobs, and bundle path.
    """
    declared_at = datetime.now(timezone.utc).isoformat()

    # Step 1: Stop all jobs
    stopped = stop_all_jobs()

    # Step 3: Export audit bundle
    try:
        bundle_path = str(export_bundle())
        bundle_status = "ok"
    except FileNotFoundError:
        bundle_path = None
        bundle_status = "no action log found — nothing to export"

    summary = {
        "declared_at": declared_at,
        "reason": reason,
        "stopped_jobs": [j.job_id for j in stopped],
        "stopped_count": len(stopped),
        "audit_bundle": bundle_path,
        "bundle_status": bundle_status,
        "manual_steps_required": [
            "2. Revoke all active API keys and service account tokens.",
            "4. Perform root-cause analysis on the exported audit bundle.",
            "5. Add a prevention rule to policy_engine.py before restarting.",
        ],
    }

    # Persist incident record
    _INCIDENT_LOG.parent.mkdir(parents=True, exist_ok=True)
    with _INCIDENT_LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(summary) + "\n")

    telemetry.record(ActionResult(
        actor="incident-handler",
        action="declare incident",
        tool="incident",
        risk_level=RiskLevel.HIGH,
        result_code=ResultCode.SUCCESS,
        detail=f"Incident declared: {reason}. {len(stopped)} jobs stopped.",
        evidence_path=bundle_path,
    ))

    notify(incident_event(summary))

    return summary


def print_status() -> None:
    """Print active job status to stdout."""
    active = _active_jobs()
    if not active:
        print("No active jobs.")
        return
    print(f"Active jobs ({len(active)}):")
    for job in active:
        print(f"  {job.job_id} | {job.status.value} | step {job.current_step}/{len(job.steps)} | {job.objective}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Helix incident response tool")
    sub = parser.add_subparsers(dest="cmd")

    declare_p = sub.add_parser("declare", help="Declare incident: stop all jobs + export audit")
    declare_p.add_argument("--reason", default="manual", help="Incident reason (default: manual)")

    sub.add_parser("status", help="Print currently active jobs")
    sub.add_parser("export-only", help="Export audit bundle without stopping jobs")

    args = parser.parse_args()

    if args.cmd == "declare":
        summary = declare_incident(args.reason)
        print(json.dumps(summary, indent=2))
        print("\nManual steps required:")
        for step in summary["manual_steps_required"]:
            print(f"  {step}")

    elif args.cmd == "status":
        print_status()

    elif args.cmd == "export-only":
        try:
            path = export_bundle()
            print(f"Audit bundle written: {path}")
        except FileNotFoundError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)

    else:
        parser.print_help()
        sys.exit(1)
