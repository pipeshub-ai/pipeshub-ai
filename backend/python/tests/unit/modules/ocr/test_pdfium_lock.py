"""Every pdfium call of the OCR jobs, the page count and the in-process rasterizer holds the one process-wide lock.

pdfium is not thread-safe across documents either: two of these jobs on threads of one process (no parse pool) crashed
the interpreter when one opened a page while another closed its document.
"""

from __future__ import annotations

import subprocess
import threading
from typing import TYPE_CHECKING

import pypdfium2
import pypdfium2.raw as pdfium_c
import pytest
from pypdfium2.internal.bases import AutoCloseable

from app.modules.ocr import tesseract
from app.modules.ocr.detector import classify_pages
from app.modules.ocr.limits import OcrLimits
from app.modules.ocr.preflight import preflight
from app.modules.ocr.render import page_images
from app.modules.parsers.pdf import pdf_rasterizer
from app.modules.parsers.pdf.page_count import count_pages
from app.modules.parsers.pdf.pdf_inspection import extract_pages, text_layer_char_counts
from app.modules.parsers.pdf.pdfium_lock import PDFIUM_LOCK
from tests.unit.modules.ocr.samples import (
    SCAN_LINES,
    annotation_images_pdf,
    mixed_pdf,
    scan_pdf,
)

if TYPE_CHECKING:
    from collections.abc import Callable

_ENTRY_POINTS = (
    (pypdfium2.PdfDocument, "__init__"),
    (pypdfium2.PdfDocument, "__len__"),
    (pypdfium2.PdfDocument, "get_page"),
    (pypdfium2.PdfPage, "get_size"),
    (pypdfium2.PdfPage, "get_objects"),
    (pypdfium2.PdfPage, "get_textpage"),
    (pypdfium2.PdfPage, "render"),
    (AutoCloseable, "close"),
    (pdfium_c, "FPDFPage_GetAnnotCount"),
    (pdfium_c, "FPDFText_HasUnicodeMapError"),
    # A bitmap is freed by its finalizer, not through close().
    (pdfium_c, "FPDFBitmap_Destroy"),
)


def _held() -> bool:
    """Whether this thread holds the lock (an ``RLock`` has no ``locked()`` before Python 3.14)."""
    return PDFIUM_LOCK._is_owned()  # type: ignore[attr-defined]


@pytest.fixture
def pdfium_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, bool]]:
    """``(entry point, lock held)`` for each pdfium call this test's thread makes."""
    calls: list[tuple[str, bool]] = []
    me = threading.get_ident()

    def watched(name: str, original: Callable[..., object]) -> Callable[..., object]:
        def call(*args: object, **kwargs: object) -> object:
            if threading.get_ident() == me:
                calls.append((name, _held()))
            return original(*args, **kwargs)
        return call

    for owner, name in _ENTRY_POINTS:
        monkeypatch.setattr(owner, name, watched(name, getattr(owner, name)))
    return calls


@pytest.fixture
def any_thread_pdfium_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every pdfium call this process makes, on any thread: a job contained in the pdfium process makes none."""
    calls: list[str] = []

    def watched(name: str, original: Callable[..., object]) -> Callable[..., object]:
        def call(*args: object, **kwargs: object) -> object:
            calls.append(name)
            return original(*args, **kwargs)
        return call

    for owner, name in _ENTRY_POINTS:
        monkeypatch.setattr(owner, name, watched(name, getattr(owner, name)))
    return calls


def _two_page_scan() -> bytes:
    return scan_pdf([SCAN_LINES, SCAN_LINES], dpi=72)


# The OCR jobs whose pages are read in the pdfium process of their own (``render.PdfiumProcess``): pdfium is not
# called in this process at all.
CONTAINED: dict[str, Callable[[], object]] = {
    "preflight": lambda: preflight(_two_page_scan(), 10, 100.0),
    "preflight_annotations": lambda: preflight(annotation_images_pdf(2, 50, 50), 10, 100.0),
    "classify_pages": lambda: classify_pages(mixed_pdf()),
    "page_images": lambda: list(page_images(_two_page_scan(), [1, 2], OcrLimits(), 60.0)),
    "tesseract_pages": lambda: tesseract.tesseract_pages(_two_page_scan(), [1, 2], OcrLimits(), 60.0),
    "devanagari_found": lambda: tesseract.devanagari_found(
        _two_page_scan(), [1, 2], OcrLimits(), 60.0, dict.fromkeys([1, 2], [(0.1, 0.1, 0.6, 0.14)]),
    ),
}

JOBS: dict[str, Callable[[], object]] = {
    "count_pages": lambda: count_pages(_two_page_scan()),
    "text_layer_char_counts": lambda: text_layer_char_counts(mixed_pdf()),
    "extract_pages": lambda: extract_pages(_two_page_scan(), [2, 1]),
}


@pytest.mark.parametrize("job", sorted(JOBS))
def test_every_pdfium_call_of_the_job_holds_the_shared_lock(
    job: str, pdfium_calls: list[tuple[str, bool]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tesseract, "tesseract_version", lambda: "5.3.0")
    monkeypatch.setattr(tesseract, "_read_page", lambda *_args: None)
    monkeypatch.setattr(tesseract, "_hindi_problem", lambda: None)
    monkeypatch.setattr(tesseract.subprocess, "run", lambda *a, **_k: subprocess.CompletedProcess(a, 1, "", ""))

    JOBS[job]()

    assert {name for name, _ in pdfium_calls} >= {"__init__", "close"}
    assert [name for name, held in pdfium_calls if not held] == []
    assert not _held()


@pytest.mark.parametrize("job", sorted(CONTAINED))
def test_an_ocr_job_makes_no_pdfium_call_in_this_process(
    job: str, any_thread_pdfium_calls: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tesseract, "tesseract_version", lambda: "5.3.0")
    monkeypatch.setattr(tesseract, "_read_page", lambda *_args: None)
    monkeypatch.setattr(tesseract, "_hindi_problem", lambda: None)
    monkeypatch.setattr(tesseract.subprocess, "run", lambda *a, **_k: subprocess.CompletedProcess(a, 1, "", ""))

    CONTAINED[job]()

    assert any_thread_pdfium_calls == []
    assert not _held()


def test_the_caller_of_page_images_reads_each_page_without_the_lock() -> None:
    """The engine runs between pages: holding the lock there would make every other pdfium job wait on OCR."""
    held = [_held() for _number, _image, _dpi in page_images(_two_page_scan(), [1, 2], OcrLimits(), 60.0)]

    assert held == [False, False]


def test_a_page_images_left_unfinished_closes_without_a_pdfium_call_here(any_thread_pdfium_calls: list[str]) -> None:
    pages = page_images(_two_page_scan(), [1, 2], OcrLimits(), 60.0)
    next(pages)
    pages.close()

    assert any_thread_pdfium_calls == []


def test_a_page_images_closed_by_a_thread_that_holds_the_lock_does_not_deadlock() -> None:
    """The garbage collector can run the generator's cleanup on any thread, also one inside a pdfium job."""
    pages = page_images(_two_page_scan(), [1, 2], OcrLimits(), 60.0)
    next(pages)
    with PDFIUM_LOCK:
        pages.close()

    assert not _held()


def test_the_in_process_rasterizer_takes_the_same_lock() -> None:
    assert pdf_rasterizer._run_on_route("inproc", _held) is True
    assert not _held()
