"""The OCR suites that run the real tools: Tesseract (apt) and OCRmyPDF (the hashed lock).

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
    if importlib.util.find_spec("ocrmypdf") is None:
        missing.append("ocrmypdf")
    return missing


@pytest.fixture(autouse=True)
def _ocr_tools() -> None:
    missing = _missing()
    if not missing:
        return
    if os.environ.get("PIPESHUB_REQUIRE_OCR_TOOLS") == "1":
        pytest.fail(f"OCR tools missing: {', '.join(missing)}")
    pytest.skip(f"OCR tools missing: {', '.join(missing)}")
