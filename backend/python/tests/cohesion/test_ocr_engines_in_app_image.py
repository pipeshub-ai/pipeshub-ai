"""The CPU OCR engines are in the app image built from ``Dockerfile`` on the published base images.

The published runtime base may predate an engine, so the app's own stages install or bake every engine: Tesseract
(the fallback) from the OS packages in ``runtime-base``, OnnxTR's pinned models fetched in ``runtime``, and RapidOCR's
models inside its hash-locked wheel. The build then runs the engines check, so an image that lacks one fails to build
instead of failing every scanned file at run time.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[4]
DOCKERFILE = REPO / "Dockerfile"
RUNTIME_LOCK = REPO / "backend" / "python" / "requirements" / "runtime.lock"


def _stages() -> dict[str, str]:
    """Each named stage's text, joined across continuation lines."""
    text = DOCKERFILE.read_text(encoding="utf-8").replace("\\\n", " ")
    stages: dict[str, str] = {}
    name = None
    for line in text.splitlines():
        found = re.match(r"\s*FROM\s+\S+(?:\s+AS\s+(\S+))?", line, re.IGNORECASE)
        if found:
            name = found.group(1) or f"stage{len(stages)}"
            stages[name] = ""
        if name is not None:
            stages[name] += line + "\n"
    return stages


def test_the_runtime_base_stage_installs_tesseract_without_ghostscript() -> None:
    stage = _stages()["runtime-base"]
    assert re.search(r"FROM \$\{RUNTIME_BASE_IMAGE\}", stage), "runtime-base must build on the published runtime base"
    installs = " ".join(re.findall(r"apt-get install[^&]*", stage))
    for package in ("tesseract-ocr", "tesseract-ocr-eng", "tesseract-ocr-osd"):
        assert re.search(rf"(?<![\w-]){package}(?![\w-])", installs), f"{package} is not installed on the published base"
    assert "! command -v gs" in stage, "OCRmyPDF never uses Ghostscript (AGPL); the stage must keep it out"


def test_the_runtime_stage_bakes_onnxtr_and_checks_every_engine_at_build() -> None:
    stage = _stages()["runtime"]
    fetch = stage.find("app/modules/ocr/models.py fetch")
    check = stage.find("app/modules/ocr/models.py engines")
    assert fetch != -1, "OnnxTR's pinned models are not baked into the image"
    assert check > fetch, "the build must check every OCR engine after the models are in place"
    assert re.search(r"ENV OCR_MODEL_DIR=/root/\.cache/pipeshub-ocr", stage)


def test_rapidocr_and_onnxtr_are_in_the_runtime_lock() -> None:
    lock = RUNTIME_LOCK.read_text(encoding="utf-8")
    for package in ("rapidocr", "onnxtr", "onnxruntime"):
        assert re.search(rf"^{package}==", lock, re.MULTILINE), f"{package} is not in the runtime lock"
