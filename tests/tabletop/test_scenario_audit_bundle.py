"""Tabletop Scenario 2 — Audit export and verify.

Protocol step 3: Export logs and evidence snapshot with tamper-evident
signing.  The bundle must survive a round-trip export → verify with the
same HMAC key, and verification must fail if the log is modified.

This scenario verifies:
- export_bundle() produces a valid ZIP containing actions.jsonl + manifest.
- verify_bundle() returns True for an unmodified bundle.
- verify_bundle() returns False after log content is tampered.
- verify_bundle() returns False when a different HMAC key is used.
- The manifest contains required fields: exported_at, record_count, log_sha256, hmac_sha256.
"""
from __future__ import annotations

import json
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from src.audit import export_bundle, verify_bundle


@pytest.fixture()
def log_dir(tmp_path):
    log_file = tmp_path / "actions.jsonl"
    log_file.write_text(
        '{"timestamp":"2026-01-01T00:00:00Z","actor":"test","action":"seed","tool":"ci",'
        '"risk_level":"low","result_code":"success","detail":"test record","evidence_path":null,'
        '"metadata":{}}\n',
        encoding="utf-8",
    )
    return tmp_path


class TestExportBundle:
    def test_creates_zip_file(self, log_dir, monkeypatch, tmp_path):
        monkeypatch.setattr("src.audit._LOG_FILE", log_dir / "actions.jsonl")
        monkeypatch.setattr("src.audit._AUDIT_DIR", tmp_path / "audit")

        with patch.dict("os.environ", {"HELIX_AUDIT_SECRET": "test-key"}):
            bundle_path = export_bundle()

        assert bundle_path.exists()
        assert bundle_path.suffix == ".zip"

    def test_bundle_contains_required_files(self, log_dir, monkeypatch, tmp_path):
        monkeypatch.setattr("src.audit._LOG_FILE", log_dir / "actions.jsonl")
        monkeypatch.setattr("src.audit._AUDIT_DIR", tmp_path / "audit")

        with patch.dict("os.environ", {"HELIX_AUDIT_SECRET": "test-key"}):
            bundle_path = export_bundle()

        with zipfile.ZipFile(bundle_path) as zf:
            names = zf.namelist()
        assert "actions.jsonl" in names
        assert "manifest.json" in names

    def test_manifest_has_required_fields(self, log_dir, monkeypatch, tmp_path):
        monkeypatch.setattr("src.audit._LOG_FILE", log_dir / "actions.jsonl")
        monkeypatch.setattr("src.audit._AUDIT_DIR", tmp_path / "audit")

        with patch.dict("os.environ", {"HELIX_AUDIT_SECRET": "test-key"}):
            bundle_path = export_bundle()

        with zipfile.ZipFile(bundle_path) as zf:
            manifest = json.loads(zf.read("manifest.json"))

        for field in ("exported_at", "record_count", "log_sha256", "hmac_sha256", "algorithm"):
            assert field in manifest, f"Manifest missing field: {field}"

    def test_raises_if_no_log_file(self, tmp_path, monkeypatch):
        monkeypatch.setattr("src.audit._LOG_FILE", tmp_path / "nonexistent.jsonl")
        monkeypatch.setattr("src.audit._AUDIT_DIR", tmp_path / "audit")
        with pytest.raises(FileNotFoundError):
            export_bundle()


class TestVerifyBundle:
    def _make_bundle(self, log_dir, tmp_path, monkeypatch, secret: str = "test-key") -> Path:
        monkeypatch.setattr("src.audit._LOG_FILE", log_dir / "actions.jsonl")
        monkeypatch.setattr("src.audit._AUDIT_DIR", tmp_path / "audit")
        with patch.dict("os.environ", {"HELIX_AUDIT_SECRET": secret}):
            return export_bundle()

    def test_valid_bundle_verifies(self, log_dir, tmp_path, monkeypatch):
        bundle = self._make_bundle(log_dir, tmp_path, monkeypatch)
        with patch.dict("os.environ", {"HELIX_AUDIT_SECRET": "test-key"}):
            valid, manifest = verify_bundle(bundle)
        assert valid is True

    def test_tampered_log_fails_verification(self, log_dir, tmp_path, monkeypatch):
        bundle = self._make_bundle(log_dir, tmp_path, monkeypatch)

        # Tamper: overwrite the log content inside the ZIP
        tampered = tmp_path / "tampered.zip"
        with zipfile.ZipFile(bundle, "r") as zf_in:
            with zipfile.ZipFile(tampered, "w") as zf_out:
                for name in zf_in.namelist():
                    if name == "actions.jsonl":
                        zf_out.writestr(name, b"tampered content")
                    else:
                        zf_out.writestr(name, zf_in.read(name))

        with patch.dict("os.environ", {"HELIX_AUDIT_SECRET": "test-key"}):
            valid, manifest = verify_bundle(tampered)
        assert valid is False

    def test_wrong_key_fails_verification(self, log_dir, tmp_path, monkeypatch):
        bundle = self._make_bundle(log_dir, tmp_path, monkeypatch, secret="original-key")
        with patch.dict("os.environ", {"HELIX_AUDIT_SECRET": "different-key"}):
            valid, manifest = verify_bundle(bundle)
        assert valid is False

    def test_missing_bundle_raises(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            verify_bundle(tmp_path / "does-not-exist.zip")
