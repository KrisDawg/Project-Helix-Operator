"""Immutable audit export — HMAC-SHA256 signed ZIP bundle.

Phase 4: Governance Hardening (04-Safety-and-Governance.md)

Incident protocol step 3 requires a tamper-evident log export.  This module
produces a self-contained ZIP archive containing the full action log and a
manifest signed with HMAC-SHA256.  The recipient can verify the bundle has
not been altered since export.

Usage:
    python -m src.audit export                  # write bundle to logs/audit/
    python -m src.audit verify <bundle.zip>     # verify a previous bundle
    python -m src.audit export --out path.zip   # custom output path

Environment:
    HELIX_AUDIT_SECRET   HMAC signing key (required for export; defaults to
                         a per-process random key with a warning if not set)
    HELIX_LOG_DIR        directory that contains actions.jsonl (default: logs/)
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

_LOG_DIR = Path(os.getenv("HELIX_LOG_DIR", "logs"))
_AUDIT_DIR = _LOG_DIR / "audit"
_LOG_FILE = _LOG_DIR / "actions.jsonl"
_MANIFEST_NAME = "manifest.json"
_LOG_ENTRY_NAME = "actions.jsonl"


def _signing_key() -> bytes:
    raw = os.getenv("HELIX_AUDIT_SECRET", "")
    if not raw:
        import warnings
        warnings.warn(
            "HELIX_AUDIT_SECRET is not set. The bundle will use a per-process random "
            "key and cannot be verified later. Set HELIX_AUDIT_SECRET in .env.",
            stacklevel=3,
        )
        raw = os.urandom(32).hex()
    return raw.encode()


def _hmac_sign(content: bytes, key: bytes) -> str:
    return hmac.new(key, content, hashlib.sha256).hexdigest()


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def export_bundle(output_path: str | Path | None = None) -> Path:
    """Export logs/actions.jsonl into a signed ZIP bundle.

    Returns the path to the written bundle.  The bundle contains:
    - actions.jsonl   — verbatim copy of the action log
    - manifest.json   — timestamp, record count, sha256 of log, hmac signature
    """
    _AUDIT_DIR.mkdir(parents=True, exist_ok=True)

    if not _LOG_FILE.exists():
        raise FileNotFoundError(
            f"Action log not found at {_LOG_FILE}. "
            "Run at least one job before exporting."
        )

    log_content = _LOG_FILE.read_bytes()
    record_count = sum(1 for line in log_content.splitlines() if line.strip())
    log_sha256 = _sha256(log_content)

    key = _signing_key()
    signature = _hmac_sign(log_content, key)

    manifest = {
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "log_file": str(_LOG_FILE),
        "record_count": record_count,
        "log_sha256": log_sha256,
        "hmac_sha256": signature,
        "algorithm": "HMAC-SHA256",
    }

    if output_path is None:
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        output_path = _AUDIT_DIR / f"audit-{ts}.zip"

    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(_LOG_ENTRY_NAME, log_content)
        zf.writestr(_MANIFEST_NAME, json.dumps(manifest, indent=2))

    return output_path


def verify_bundle(bundle_path: str | Path) -> tuple[bool, dict]:
    """Verify the integrity of a previously exported audit bundle.

    Returns (is_valid, manifest).  Raises FileNotFoundError if bundle missing.
    Sets is_valid=False (never raises) on any tamper or key mismatch.
    """
    bundle_path = Path(bundle_path)
    if not bundle_path.exists():
        raise FileNotFoundError(f"Bundle not found: {bundle_path}")

    with zipfile.ZipFile(bundle_path, "r") as zf:
        names = zf.namelist()
        if _LOG_ENTRY_NAME not in names or _MANIFEST_NAME not in names:
            return False, {"error": "Bundle missing required files."}

        log_content = zf.read(_LOG_ENTRY_NAME)
        manifest = json.loads(zf.read(_MANIFEST_NAME))

    # Verify sha256
    computed_sha = _sha256(log_content)
    if computed_sha != manifest.get("log_sha256"):
        manifest["verification_error"] = "SHA-256 mismatch — log content was altered."
        return False, manifest

    # Verify HMAC
    key = _signing_key()
    expected_hmac = _hmac_sign(log_content, key)
    stored_hmac = manifest.get("hmac_sha256", "")
    if not hmac.compare_digest(expected_hmac, stored_hmac):
        manifest["verification_error"] = (
            "HMAC signature mismatch — log may have been tampered with, "
            "or HELIX_AUDIT_SECRET differs from the key used during export."
        )
        return False, manifest

    return True, manifest


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Helix audit bundle tool")
    sub = parser.add_subparsers(dest="cmd")

    export_p = sub.add_parser("export", help="Export signed audit bundle")
    export_p.add_argument(
        "--out", default=None, help="Output path (default: logs/audit/audit-<ts>.zip)"
    )

    verify_p = sub.add_parser("verify", help="Verify a previously exported bundle")
    verify_p.add_argument("bundle", help="Path to audit bundle .zip")

    args = parser.parse_args()

    if args.cmd == "export":
        try:
            path = export_bundle(args.out)
            print(f"Audit bundle written: {path}")
        except FileNotFoundError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)

    elif args.cmd == "verify":
        try:
            valid, manifest = verify_bundle(args.bundle)
            status = "VALID" if valid else "INVALID"
            print(f"Bundle: {args.bundle}")
            print(f"Status: {status}")
            print(json.dumps(manifest, indent=2))
            sys.exit(0 if valid else 1)
        except FileNotFoundError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)

    else:
        parser.print_help()
        sys.exit(1)
