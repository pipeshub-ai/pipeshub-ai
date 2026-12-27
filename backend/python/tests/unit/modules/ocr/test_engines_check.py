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
    monkeypatch.setattr(models, "hindi_problem", lambda: None)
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


def test_tesseract_without_its_pinned_hindi_model_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    onnxtr = _world(tmp_path, monkeypatch)
    missing = "Tesseract's Hindi model (tesseract-ocr-hin) is missing or altered"
    monkeypatch.setattr(models, "hindi_problem", lambda: missing)

    assert models.engine_problems(onnxtr) == [missing]


def test_the_hindi_model_is_read_from_tesseract_s_folder_and_checked_by_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib
    import subprocess

    listing = f'List of available languages in "{tmp_path}/" (2):\neng\nhin\n'
    monkeypatch.setattr(models.shutil, "which", lambda name: "/usr/bin/tesseract")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, listing, ""))
    assert models.tessdata_dir() == tmp_path
    assert models.hindi_problem() == "Tesseract's Hindi model (tesseract-ocr-hin) is missing or altered"

    (tmp_path / "hin.traineddata").write_bytes(b"another hin")
    assert models.hindi_problem() is not None

    pinned = models.ModelFile("hin.traineddata", models.TESSERACT_HINDI.url, hashlib.sha256(b"another hin").hexdigest())
    monkeypatch.setattr(models, "TESSERACT_HINDI", pinned)
    assert models.hindi_problem() is None


def test_the_model_folder_is_checked_with_the_environment_tesseract_reads_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A TESSDATA_PREFIX of the service's would move the folder checked but not the one the reads use (they run with
    ``tesseract_env``): the check runs with the same environment."""
    import subprocess

    from app.modules.ocr import tesseract

    envs: list[object] = []

    def run(*a: object, **k: object) -> subprocess.CompletedProcess:
        envs.append(k.get("env"))
        return subprocess.CompletedProcess(a, 0, f'List of available languages in "{tmp_path}/" (1):\nhin\n', "")

    monkeypatch.setenv("TESSDATA_PREFIX", "/somewhere/else")
    monkeypatch.setattr(models.shutil, "which", lambda name: "/usr/bin/tesseract")
    monkeypatch.setattr(subprocess, "run", run)
    models.tessdata_dir()

    assert envs == [models.tesseract_env()] and "TESSDATA_PREFIX" not in models.tesseract_env()
    assert tesseract.tesseract_env is models.tesseract_env


def test_the_pinned_hindi_model_is_tessdata_fast_4_1_0() -> None:
    """The file Debian's tesseract-ocr-hin 1:4.1.0-2 installs, and the one at the pinned URL."""
    assert models.TESSERACT_HINDI.sha256 == "4c73ffc59d497c186b19d1e90f5d721d678ea6b2e277b719bee4e2af12271825"
    assert models.TESSERACT_HINDI.url.startswith("https://github.com/tesseract-ocr/tessdata_fast/raw/4.1.0/")


def test_the_hindi_read_refuses_to_run_without_its_pinned_model(monkeypatch) -> None:
    """Tesseract installed but its Hindi model missing or altered: the Hindi read fails as an unavailable engine
    (the chain then keeps OnnxTR's read), it never reads Hindi with another model."""
    from app.modules.ocr import tesseract
    from app.modules.ocr.limits import OcrLimits
    from app.modules.ocr.provider import OcrBackendError

    monkeypatch.setattr(tesseract, "tesseract_version", lambda: "5.3.0")
    monkeypatch.setattr(tesseract, "_hindi_problem", lambda: "Tesseract's Hindi model is missing or altered")
    monkeypatch.setattr(tesseract, "tesseract_pages", lambda *a, **k: pytest.fail("read without the model"))

    with pytest.raises(OcrBackendError, match="Hindi model"):
        tesseract.devanagari_pages(b"%PDF", [1], OcrLimits(), 30.0)


def test_the_hindi_read_uses_the_hindi_and_english_models_together(monkeypatch) -> None:
    """English words of a bilingual line need the English model beside the Hindi one (``hin`` alone reads "PAN" as
    Devanagari garbage)."""
    from app.modules.ocr import tesseract
    from app.modules.ocr.limits import OcrLimits

    seen: list[str] = []
    monkeypatch.setattr(tesseract, "tesseract_version", lambda: "5.3.0")
    monkeypatch.setattr(tesseract, "_hindi_problem", lambda: None)
    monkeypatch.setattr(tesseract, "tesseract_pages", lambda pdf, pages, limits, deadline: seen.append(limits.languages))

    tesseract.devanagari_pages(b"%PDF", [1], OcrLimits(), 30.0)

    assert seen == ["hin+eng"]


def _tsv(words: list[tuple[str, int, float]]) -> str:
    """Tesseract TSV with one word per row: its text, top row and confidence."""
    head = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"
    return "\n".join([head, *(f"5\t1\t1\t1\t1\t{i}\t10\t{top}\t40\t20\t{conf}\t{text}" for i, (text, top, conf) in enumerate(words))])


def test_the_check_finds_devanagari_only_where_tesseract_read_enough_of_it_surely() -> None:
    from app.modules.ocr.tesseract import pages_with_devanagari

    spans = [(0, 50, 1), (60, 110, 2), (120, 170, 3), (180, 230, 4), (240, 290, 5)]
    tsv = _tsv([
        ("भारत", 10, 92.0), ("सरकार", 10, 90.0),                      # page 1: a Hindi line
        ("Pump", 70, 95.0), ("station", 70, 93.0), ("है", 70, 82.0),   # page 2: English, a stray sure "है" (one letter)
        ("भारत", 130, 75.0), ("सरकार", 130, 35.0),                     # page 3: Devanagari read unsurely
        ("नाम", 190, 85.0), ("/", 190, 90.0), ("Name:", 190, 91.0), ("रमेश", 190, 84.0), ("कुमार", 190, 80.0),
        ("Quarterly", 250, 90.0), ("pump", 250, 90.0), ("सरकार", 250, 90.0),  # page 5: one sure Hindi word
    ])

    assert pages_with_devanagari(tsv, spans) == [1, 4, 5]


@pytest.mark.parametrize("failure", ["timeout", "error", "not-tsv"])
def test_a_check_that_cannot_finish_sends_every_page_to_the_hindi_read(failure: str, monkeypatch) -> None:
    """Unknown is not "no Devanagari": the Hindi read then decides, so a Hindi page is never left unread for it."""
    import subprocess

    from app.modules.ocr import tesseract
    from app.modules.ocr.limits import OcrLimits
    from tests.unit.modules.ocr.samples import text_pdf_with

    def run(*args: object, **kwargs: object) -> object:
        if failure == "timeout":
            raise subprocess.TimeoutExpired("tesseract", 1.0)
        if failure == "not-tsv":  # exit 0, but not what was asked for: not "no Devanagari" either
            return subprocess.CompletedProcess(args, 0, "Warning: Invalid resolution 0 dpi\n", "")
        return subprocess.CompletedProcess(args, 1, "", "")

    monkeypatch.setattr(tesseract, "tesseract_version", lambda: "5.3.0")
    monkeypatch.setattr(tesseract, "_hindi_problem", lambda: None)
    monkeypatch.setattr(tesseract.subprocess, "run", run)
    pdf = text_pdf_with(["one line", "another line"] * 2)

    check = tesseract.devanagari_found(pdf, [1], OcrLimits(), 30.0, {1: [(0.1, 0.1, 0.5, 0.13)]})

    assert check == tesseract.DevanagariCheck([1], [1], "timeout:1" if failure == "timeout" else "tesseract_failed:1")


def test_a_long_scan_is_checked_in_batches_of_pages(monkeypatch) -> None:
    """One Tesseract run per CHECK_BATCH_PAGES pages: a 40-page scan never builds one tall image."""
    from app.modules.ocr import tesseract
    from app.modules.ocr.limits import OcrLimits
    from tests.unit.modules.ocr.samples import text_pdf_with

    heights: list[int] = []

    def run(command: list[str], **kwargs: object) -> object:
        import subprocess

        from PIL import Image

        heights.append(Image.open(next(c for c in command if c.endswith(".png"))).height)
        return subprocess.CompletedProcess(command, 0, _tsv([]), "")

    monkeypatch.setattr(tesseract, "tesseract_version", lambda: "5.3.0")
    monkeypatch.setattr(tesseract, "_hindi_problem", lambda: None)
    monkeypatch.setattr(tesseract.subprocess, "run", run)
    import pypdfium2

    one = pypdfium2.PdfDocument(text_pdf_with(["a line of text"] * 3))
    document = pypdfium2.PdfDocument.new()
    for _ in range(40):
        document.import_pages(one)
    import io

    buffer = io.BytesIO()
    document.save(buffer)
    boxes = [(0.1, 0.1, 0.6, 0.12), (0.1, 0.2, 0.6, 0.22), (0.1, 0.3, 0.6, 0.32), (0.1, 0.4, 0.6, 0.42)]

    check = tesseract.devanagari_found(buffer.getvalue(), list(range(1, 41)), OcrLimits(), 60.0,
                                       dict.fromkeys(range(1, 41), boxes))

    assert check == tesseract.DevanagariCheck([], [], None)
    assert len(heights) == 3 and max(heights) < 4000


def _patched_check(monkeypatch, calls: list[object]) -> object:
    from app.modules.ocr import tesseract

    monkeypatch.setattr(tesseract, "tesseract_version", lambda: "5.3.0")
    monkeypatch.setattr(tesseract, "_hindi_problem", lambda: None)
    monkeypatch.setattr(tesseract.subprocess, "run", lambda *a, **k: calls.append(a) or pytest.fail("Tesseract ran"))
    return tesseract


def test_pages_the_check_has_no_time_left_for_are_sent_on(monkeypatch) -> None:
    from app.modules.ocr.limits import OcrLimits
    from tests.unit.modules.ocr.samples import text_pdf_with

    calls: list[object] = []
    tesseract = _patched_check(monkeypatch, calls)

    check = tesseract.devanagari_found(text_pdf_with(["a line"] * 3), [1], OcrLimits(), 0.0, {1: [(0.1, 0.1, 0.5, 0.13)]})

    assert check == tesseract.DevanagariCheck([1], [1], "deadline:1") and calls == []


def test_an_expired_budget_does_not_start_the_pdfium_process(monkeypatch) -> None:
    from app.modules.ocr import tesseract
    from app.modules.ocr.limits import OcrLimits

    monkeypatch.setattr(tesseract, "tesseract_version", lambda: "5.0")
    monkeypatch.setattr(tesseract, "_hindi_problem", lambda: None)

    def refuse(*_a: object, **_k: object) -> None:
        raise AssertionError("pdfium was started with no time left")

    monkeypatch.setattr(tesseract, "ContainedPages", refuse)

    check = tesseract.devanagari_found(b"%PDF", [1, 2], OcrLimits(), 0.0, {1: [(0.1, 0.1, 0.5, 0.13)]})

    assert check == tesseract.DevanagariCheck([1], [1], "deadline:1")


def test_a_huge_rotated_page_is_sent_on_without_rendering_it_whole(monkeypatch) -> None:
    """A 14,400 pt page turned 270 degrees with a 15 pt line: rendering it whole at the line's scale took 1.2 GB.
    Under the page pixel cap the line would be too small to read, so the page goes on unchecked."""
    import io

    import pypdfium2

    from app.modules.ocr.limits import OcrLimits

    document = pypdfium2.PdfDocument.new()
    page = document.new_page(14400, 14400)
    page.set_rotation(270)
    buffer = io.BytesIO()
    document.save(buffer)
    calls: list[object] = []
    tesseract = _patched_check(monkeypatch, calls)
    replies = _pdfium_replies(monkeypatch)

    check = tesseract.devanagari_found(buffer.getvalue(), [1], OcrLimits(), 60.0, {1: [(0.4, 0.5, 0.6, 0.501)]})

    assert check == tesseract.DevanagariCheck([1], [1], "page_too_large:1") and calls == []
    assert replies[-1] == ({"too_small": True}, None)  # the pdfium process rendered nothing


def _pdfium_replies(monkeypatch) -> list[tuple[dict[str, object], bytes | None]]:
    """Every reply of the pdfium process, as the worker receives it."""
    from app.modules.ocr import render

    replies: list[tuple[dict[str, object], bytes | None]] = []
    original = render.PdfiumProcess.receive

    def receive(self: render.PdfiumProcess, **_: object) -> tuple[dict[str, object], bytes | None]:
        reply = original(self)
        replies.append(reply)
        return reply

    monkeypatch.setattr(render.PdfiumProcess, "receive", receive)
    return replies


def test_the_check_stops_cropping_at_the_deadline_and_sends_the_rest_on(monkeypatch) -> None:
    """The deadline is read before each page's crops, not once per batch: no page is cropped past it, and with the
    time gone Tesseract is not started (``_patched_check`` fails the test if it is); every page of the batch goes on
    to the Hindi read unchecked."""
    from types import SimpleNamespace

    from PIL import Image

    from app.modules.ocr import render
    from app.modules.ocr.limits import OcrLimits
    from tests.unit.modules.ocr.samples import text_pdf_with

    tesseract = _patched_check(monkeypatch, [])
    ticks = iter(range(0, 10_000, 10))
    monkeypatch.setattr(tesseract, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    cropped: list[int] = []
    monkeypatch.setattr(render.ContainedPages, "crops",
                        lambda self, number, boxes, **_: cropped.append(number) or [Image.new("L", (100, 36), 255)])
    pdf = text_pdf_with(["a line"] * 3)
    import io

    import pypdfium2

    one = pypdfium2.PdfDocument(pdf)
    document = pypdfium2.PdfDocument.new()
    for _ in range(3):
        document.import_pages(one)
    buffer = io.BytesIO()
    document.save(buffer)

    check = tesseract.devanagari_found(buffer.getvalue(), [1, 2, 3], OcrLimits(), 25.0,
                                       dict.fromkeys([1, 2, 3], [(0.1, 0.1, 0.5, 0.13)]))

    assert cropped == [1]
    assert sorted(check.unchecked) == [1, 2, 3] and check.reason == "deadline:3"


def test_a_sheet_that_cannot_be_written_sends_the_pages_on_unchecked(monkeypatch) -> None:
    """A full disk while the crops are saved: the pages go to the Hindi read unchecked, and OnnxTR's read stands."""
    from PIL import Image

    from app.modules.ocr import render
    from app.modules.ocr.limits import OcrLimits
    from tests.unit.modules.ocr.samples import text_pdf_with

    calls: list[object] = []
    tesseract = _patched_check(monkeypatch, calls)
    monkeypatch.setattr(render.ContainedPages, "crops", lambda *_a, **_k: [Image.new("L", (100, 36), 255)])
    monkeypatch.setattr(Image.Image, "save", lambda *_a, **_k: (_ for _ in ()).throw(OSError(28, "No space left")))

    check = tesseract.devanagari_found(text_pdf_with(["a line"]), [1], OcrLimits(), 60.0, {1: [(0.1, 0.1, 0.5, 0.13)]})

    assert check == tesseract.DevanagariCheck([1], [1], "tesseract_failed:1") and calls == []


def test_a_page_s_crop_refusal_stands_when_tesseract_then_times_out(monkeypatch) -> None:
    """Page 1 is refused its crops for memory and Tesseract times out on page 2: each page keeps its own reason."""
    import io
    import subprocess

    import pypdfium2
    from PIL import Image

    from app.modules.ocr import render
    from app.modules.ocr.limits import OcrLimits
    from tests.unit.modules.ocr.samples import text_pdf_with

    tesseract = _patched_check(monkeypatch, [])
    monkeypatch.setattr(render.ContainedPages, "crops",
                        lambda self, number, boxes, **_: "memory_limit" if number == 1 else [Image.new("L", (100, 36))])
    monkeypatch.setattr(tesseract.subprocess, "run",
                        lambda *a, **k: (_ for _ in ()).throw(subprocess.TimeoutExpired("tesseract", 1.0)))
    one = pypdfium2.PdfDocument(text_pdf_with(["a line"]))
    document = pypdfium2.PdfDocument.new()
    document.import_pages(one)
    document.import_pages(one)
    buffer = io.BytesIO()
    document.save(buffer)

    check = tesseract.devanagari_found(buffer.getvalue(), [1, 2], OcrLimits(), 60.0,
                                       dict.fromkeys([1, 2], [(0.1, 0.1, 0.5, 0.13)]))

    assert check == tesseract.DevanagariCheck([1, 2], [1, 2], "memory_limit:1,timeout:1")


def test_a_failed_hindi_model_probe_is_tried_again(monkeypatch) -> None:
    from app.modules.ocr import models, tesseract

    answers = iter(["tesseract cannot list its languages", None])
    monkeypatch.setattr(models, "hindi_problem", lambda: next(answers))
    monkeypatch.setattr(tesseract, "_hindi_found", [])

    assert tesseract._hindi_problem() == "tesseract cannot list its languages"
    assert tesseract._hindi_problem() is None
    assert tesseract._hindi_problem() is None  # found once: kept

