"""The OCR suites that run the real tools: Tesseract (apt), OCRmyPDF, OnnxTR and RapidOCR (the hashed lock) and
OnnxTR's pinned models (``python app/modules/ocr/models.py fetch``, pointed at by ``OCR_MODEL_DIR``).

They skip where the tools are missing, except under ``PIPESHUB_REQUIRE_OCR_TOOLS=1``, which the CI job that installs
them sets: there a missing tool fails the run instead of hollowing it out.
"""

from __future__ import annotations

import importlib.util
import os
import shutil

import pytest


def _missing() -> list[str]:
    missing = [] if shutil.which("tesseract") else ["tesseract"]
    missing.extend(p for p in ("ocrmypdf", "onnxtr", "rapidocr") if importlib.util.find_spec(p) is None)
    from app.modules.ocr.models import SHIPPED, ModelUnavailable, checked_path

    for model in SHIPPED:
        try:
            checked_path(model)
        except ModelUnavailable:
            missing.append(f"{model.name} in OCR_MODEL_DIR")
    return missing


@pytest.fixture(autouse=True)
def _ocr_tools() -> None:
    missing = _missing()
    if not missing:
        return
    if os.environ.get("PIPESHUB_REQUIRE_OCR_TOOLS") == "1":
        pytest.fail(f"OCR tools missing: {', '.join(missing)}")
    pytest.skip(f"OCR tools missing: {', '.join(missing)}")
