"""``models.py engines``: the build-time check that every CPU OCR engine can run in the image."""

from __future__ import annotations

import sys
import types
from typing import TYPE_CHECKING

import pytest

from app.modules.ocr import models

if TYPE_CHECKING:
    from pathlib import Path


def _world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, tesseract: bool = True, rapid_files: bool = True) -> Path:
    onnxtr = tmp_path / "onnxtr"
    onnxtr.mkdir()
    monkeypatch.setattr(models, "checked_path", lambda model, directory=None: onnxtr / model.name)
    package = tmp_path / "rapidocr"
    (package / "models").mkdir(parents=True)
    if rapid_files:
        for name in models.RAPIDOCR_BUNDLED:
            (package / "models" / name).write_bytes(b"x")
    for name in models.ENGINE_MODULES:
        monkeypatch.setitem(sys.modules, name, types.SimpleNamespace(__file__=str(tmp_path / name / "__init__.py")))
    monkeypatch.setitem(sys.modules, "rapidocr", types.SimpleNamespace(__file__=str(package / "__init__.py")))
    monkeypatch.setattr(models.shutil, "which", lambda name: "/usr/bin/tesseract" if tesseract else None)
    return onnxtr


def test_every_engine_present_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    onnxtr = _world(tmp_path, monkeypatch)
    assert models.engine_problems(onnxtr) == []


def test_a_missing_tesseract_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    onnxtr = _world(tmp_path, monkeypatch, tesseract=False)
    assert models.engine_problems(onnxtr) == ["tesseract is not on PATH"]


def test_missing_rapidocr_models_fail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    onnxtr = _world(tmp_path, monkeypatch, rapid_files=False)
    assert models.engine_problems(onnxtr) == [f"RapidOCR model {name} is missing" for name in models.RAPIDOCR_BUNDLED]


def test_a_bad_onnxtr_model_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    onnxtr = _world(tmp_path, monkeypatch)

    def refuse(model: models.ModelFile, directory: Path | None = None) -> Path:
        raise models.ModelUnavailable(model.name)

    monkeypatch.setattr(models, "checked_path", refuse)
    assert models.engine_problems(onnxtr) == [f"OnnxTR model {m.name} is missing or altered" for m in models.SHIPPED]


def test_the_engine_modules_are_the_ones_the_chain_and_the_layer_writer_import() -> None:
    assert set(models.ENGINE_MODULES) >= {"onnxtr", "onnxruntime", "rapidocr", "ocrmypdf", "pypdfium2"}


def test_the_check_leaves_the_process_s_log_records_as_they_were(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """OCRmyPDF's import sets a log record factory for the whole process, which adds ``pageno`` to every record the
    service logs afterwards. The check imports the modules only to see that they import."""
    import logging

    onnxtr = _world(tmp_path, monkeypatch)
    source = tmp_path / "importable"
    source.mkdir()
    (source / "ocrmypdf.py").write_text(
        "import logging\n"
        "_old = logging.getLogRecordFactory()\n"
        "def _factory(*a, **k):\n"
        "    record = _old(*a, **k)\n"
        "    record.pageno = None\n"
        "    return record\n"
        "logging.setLogRecordFactory(_factory)\n"
    )
    monkeypatch.syspath_prepend(str(source))
    monkeypatch.delitem(sys.modules, "ocrmypdf")
    before = logging.getLogRecordFactory()
    monkeypatch.setattr(logging, "_logRecordFactory", before)  # put back even if the check leaks it

    assert "ocrmypdf cannot be imported" not in models.engine_problems(onnxtr)
    assert logging.getLogRecordFactory() is before
    assert not hasattr(logging.getLogger("t").makeRecord("t", logging.INFO, "f", 1, "m", (), None), "pageno")


@pytest.mark.parametrize("module", ["onnxtr", "onnxruntime", "ocrmypdf", "pypdfium2", "rapidocr"])
def test_an_engine_module_that_cannot_be_imported_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, module: str) -> None:
    onnxtr = _world(tmp_path, monkeypatch)
    monkeypatch.setitem(sys.modules, module, None)  # importing it now raises ImportError

    problems = models.engine_problems(onnxtr)

    assert f"{module} cannot be imported" in problems
