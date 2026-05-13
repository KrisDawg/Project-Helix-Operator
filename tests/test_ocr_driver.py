"""Unit tests for src/ocr_driver.py — all pytesseract calls are mocked."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.ocr_driver import BoundingBox, click_text_on_screen, find_text_bbox, ocr_screenshot
from src.schema import ResultCode


# ---------------------------------------------------------------------------
# BoundingBox
# ---------------------------------------------------------------------------

class TestBoundingBox:
    def test_center_calculation(self):
        bbox = BoundingBox(left=10, top=20, width=100, height=50)
        assert bbox.center == (60, 45)

    def test_right_and_bottom(self):
        bbox = BoundingBox(left=0, top=0, width=200, height=100)
        assert bbox.right == 200
        assert bbox.bottom == 100


# ---------------------------------------------------------------------------
# ocr_screenshot
# ---------------------------------------------------------------------------

class TestOcrScreenshot:
    def test_success_returns_text(self, tmp_path):
        img_path = tmp_path / "cap.png"
        img_path.write_bytes(b"dummy")  # content doesn't matter — mocked

        with (
            patch("src.ocr_driver._get_pytesseract") as mock_tess,
            patch("src.ocr_driver._open_image") as mock_open,
        ):
            mock_open.return_value = MagicMock()
            mock_tess.return_value.image_to_string.return_value = "Hello World"
            text, result = ocr_screenshot(img_path)

        assert text == "Hello World"
        assert result.result_code == ResultCode.SUCCESS

    def test_failure_returns_empty_string(self, tmp_path):
        img_path = tmp_path / "cap.png"
        img_path.write_bytes(b"dummy")

        with patch("src.ocr_driver._open_image", side_effect=Exception("bad image")):
            text, result = ocr_screenshot(img_path)

        assert text == ""
        assert result.result_code == ResultCode.FAILURE


# ---------------------------------------------------------------------------
# find_text_bbox
# ---------------------------------------------------------------------------

class TestFindTextBbox:
    def _make_data_dict(self, words: list[str]):
        return {
            "text": words,
            "left": [i * 50 for i in range(len(words))],
            "top": [10 for _ in words],
            "width": [45 for _ in words],
            "height": [20 for _ in words],
        }

    def test_text_found_returns_bbox(self, tmp_path):
        img_path = tmp_path / "cap.png"
        img_path.write_bytes(b"dummy")

        with (
            patch("src.ocr_driver._get_pytesseract") as mock_tess,
            patch("src.ocr_driver._open_image") as mock_open,
        ):
            mock_open.return_value = MagicMock()
            tess = mock_tess.return_value
            tess.Output.DICT = "dict"
            tess.image_to_data.return_value = self._make_data_dict(["Hello", "World"])
            bbox, result = find_text_bbox(img_path, "Hello")

        assert bbox is not None
        assert result.result_code == ResultCode.SUCCESS
        assert bbox.center == (22, 20)  # left=0, width=45 → center x=22; top=10, height=20 → 20

    def test_text_not_found_returns_none(self, tmp_path):
        img_path = tmp_path / "cap.png"
        img_path.write_bytes(b"dummy")

        with (
            patch("src.ocr_driver._get_pytesseract") as mock_tess,
            patch("src.ocr_driver._open_image") as mock_open,
        ):
            mock_open.return_value = MagicMock()
            tess = mock_tess.return_value
            tess.Output.DICT = "dict"
            tess.image_to_data.return_value = self._make_data_dict(["Other", "Stuff"])
            bbox, result = find_text_bbox(img_path, "Missing")

        assert bbox is None
        assert result.result_code == ResultCode.FAILURE


# ---------------------------------------------------------------------------
# click_text_on_screen
# ---------------------------------------------------------------------------

class TestClickTextOnScreen:
    def test_returns_coords_on_hit(self, tmp_path):
        img_path = tmp_path / "cap.png"
        img_path.write_bytes(b"dummy")

        fake_bbox = BoundingBox(left=100, top=200, width=50, height=30)
        with patch("src.ocr_driver.find_text_bbox", return_value=(fake_bbox, MagicMock(result_code=ResultCode.SUCCESS))):
            coords, result = click_text_on_screen(img_path, "Button")

        assert coords == (125, 215)

    def test_returns_none_on_miss(self, tmp_path):
        img_path = tmp_path / "cap.png"
        img_path.write_bytes(b"dummy")

        with patch("src.ocr_driver.find_text_bbox", return_value=(None, MagicMock(result_code=ResultCode.FAILURE))):
            coords, result = click_text_on_screen(img_path, "Missing")

        assert coords is None
