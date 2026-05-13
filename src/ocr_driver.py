"""OCR driver — extract text from screenshots using pytesseract + PIL.

Phase 3: accessibility-aware element targeting falls back to OCR when DOM
selectors and the a11y tree both fail. This module provides:

  - ocr_screenshot(path)      → full-page text extraction
  - find_text_bbox(path, text) → locate text and return bounding box
  - element_center(bbox)       → (x, y) screen coords for click_at()
  - ocr_page(driver)           → convenience: screenshot + OCR in one call

Tesseract must be installed separately on Windows:
  https://github.com/UB-Mannheim/tesseract/wiki
  Add the install directory to PATH, or set TESSERACT_CMD env var.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from src.schema import ActionResult, ResultCode, RiskLevel

if TYPE_CHECKING:
    from src.browser_driver import BrowserDriver

TOOL = "ocr-driver"

# Allow override for non-standard Tesseract install paths on Windows
_TESSERACT_CMD = os.getenv("TESSERACT_CMD", "")


def _get_pytesseract():
    """Lazy import so the module loads even without pytesseract installed."""
    try:
        import pytesseract
        if _TESSERACT_CMD:
            pytesseract.pytesseract.tesseract_cmd = _TESSERACT_CMD
        return pytesseract
    except ImportError as exc:
        raise ImportError(
            "pytesseract is required for OCR. Install with: pip install pytesseract\n"
            "Also install Tesseract OCR: https://github.com/UB-Mannheim/tesseract/wiki"
        ) from exc


def _open_image(path: str | Path):
    from PIL import Image  # type: ignore
    return Image.open(path)


@dataclass
class BoundingBox:
    left: int
    top: int
    width: int
    height: int

    @property
    def center(self) -> tuple[int, int]:
        return (self.left + self.width // 2, self.top + self.height // 2)

    @property
    def right(self) -> int:
        return self.left + self.width

    @property
    def bottom(self) -> int:
        return self.top + self.height


def ocr_screenshot(image_path: str | Path, lang: str = "eng") -> tuple[str, ActionResult]:
    """Extract all text from a screenshot file.

    Returns (extracted_text, ActionResult).
    """
    try:
        pytesseract = _get_pytesseract()
        img = _open_image(image_path)
        text: str = pytesseract.image_to_string(img, lang=lang)
        return text.strip(), ActionResult(
            actor="ocr-driver",
            action=f"ocr_screenshot '{image_path}'",
            tool=TOOL,
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail=f"Extracted {len(text)} characters.",
            evidence_path=str(image_path),
        )
    except Exception as exc:
        return "", ActionResult(
            actor="ocr-driver",
            action=f"ocr_screenshot '{image_path}'",
            tool=TOOL,
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.FAILURE,
            detail=f"{type(exc).__name__}: {exc}",
        )


def find_text_bbox(
    image_path: str | Path,
    search_text: str,
    lang: str = "eng",
) -> tuple[BoundingBox | None, ActionResult]:
    """Find the bounding box of *search_text* within an image.

    Returns (BoundingBox, ActionResult) — bbox is None if not found.
    Uses Tesseract's word-level dictionary output to locate the text region.
    """
    try:
        pytesseract = _get_pytesseract()

        img = _open_image(image_path)
        data = pytesseract.image_to_data(img, lang=lang, output_type=pytesseract.Output.DICT)

        texts = data.get("text", [])
        lefts = data.get("left", [])
        tops = data.get("top", [])
        widths = data.get("width", [])
        heights = data.get("height", [])

        search_lower = search_text.lower()
        match_index: int | None = None
        for idx, token in enumerate(texts):
            token_value = str(token or "").strip().lower()
            if token_value and search_lower in token_value:
                match_index = idx
                break

        if match_index is None:
            return None, ActionResult(
                actor="ocr-driver",
                action=f"find_text_bbox '{search_text}'",
                tool=TOOL,
                risk_level=RiskLevel.LOW,
                result_code=ResultCode.FAILURE,
                detail=f"Text '{search_text}' not found in image.",
                evidence_path=str(image_path),
            )

        bbox = BoundingBox(
            left=int(lefts[match_index]),
            top=int(tops[match_index]),
            width=int(widths[match_index]),
            height=int(heights[match_index]),
        )
        return bbox, ActionResult(
            actor="ocr-driver",
            action=f"find_text_bbox '{search_text}'",
            tool=TOOL,
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.SUCCESS,
            detail=f"Found '{search_text}' at {bbox.center}.",
            evidence_path=str(image_path),
        )
    except Exception as exc:
        return None, ActionResult(
            actor="ocr-driver",
            action=f"find_text_bbox '{search_text}'",
            tool=TOOL,
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.FAILURE,
            detail=f"{type(exc).__name__}: {exc}",
        )


def ocr_page(
    driver: "BrowserDriver",
    capture_name: str = "ocr_capture",
) -> tuple[str, ActionResult]:
    """Convenience: screenshot the current browser page then run OCR.

    Returns (full_text, ActionResult).
    """
    try:
        path = driver.screenshot(capture_name)
        return ocr_screenshot(path)
    except Exception as exc:
        return "", ActionResult(
            actor="ocr-driver",
            action="ocr_page",
            tool=TOOL,
            risk_level=RiskLevel.LOW,
            result_code=ResultCode.FAILURE,
            detail=f"{type(exc).__name__}: {exc}",
        )


def click_text_on_screen(
    image_path: str | Path,
    search_text: str,
    actor: str = "ocr-driver",
) -> tuple[tuple[int, int] | None, ActionResult]:
    """Locate *search_text* via OCR and return screen coords for desktop click.

    Caller is responsible for passing the coords to desktop_driver.click_at().
    Returns (center_coords, ActionResult) — coords None on failure.
    """
    bbox, result = find_text_bbox(image_path, search_text)
    if bbox is None:
        return None, result
    return bbox.center, result
