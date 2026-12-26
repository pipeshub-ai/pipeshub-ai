"""The OCR suites that run the real tools: Tesseract (apt), OCRmyPDF, OnnxTR and RapidOCR (the hashed lock) and
OnnxTR's pinned models (``python app/modules/ocr/models.py fetch``, pointed at by ``OCR_MODEL_DIR``).

They skip where the tools are missing, except under ``PIPESHUB_REQUIRE_OCR_TOOLS=1``, which the CI job that installs
them sets: there a missing tool fails the run instead of hollowing it out.
"""

from __future__ import annotations

import os

import pytest

from app.modules.ocr.models import engine_problems, model_dir


def _missing() -> list[str]:
    """The build-time check's list: Tesseract, every engine module importable, the pinned and bundled models."""
    return engine_problems(model_dir())


@pytest.fixture(autouse=True)
def _ocr_tools() -> None:
    missing = _missing()
    if not missing:
        return
    if os.environ.get("PIPESHUB_REQUIRE_OCR_TOOLS") == "1":
        pytest.fail(f"OCR tools missing: {', '.join(missing)}")
    pytest.skip(f"OCR tools missing: {', '.join(missing)}")
