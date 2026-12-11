"""The caps on one document's OCR, checked before any page is rasterised, and how they are configured."""

from __future__ import annotations

import subprocess
import sys
import time

import pytest

from app.modules.ocr.limits import OcrLimits, limits_from_env, with_memory_limit
from app.modules.ocr.preflight import preflight
from tests.support.log_capture import assert_text_free, failure_line
from tests.unit.modules.ocr.samples import image_bomb_pdf, many_images_pdf, scan_pdf


def test_a_decompression_bomb_is_refused_from_its_dictionary_in_milliseconds() -> None:
    bomb = image_bomb_pdf(50_000, 50_000)
    assert len(bomb) < 64 * 1024

    started = time.monotonic()
    checked = preflight(bomb, 300, 50.0)

    # wall-clock-ok: decoding this bomb takes tens of seconds and gigabytes; the bound shows it was never decoded
    assert time.monotonic() - started < 2.0
    assert checked.allowed == ()
    assert checked.skipped == {1: "image_too_large"}


def test_a_page_under_the_pixel_cap_is_allowed() -> None:
    checked = preflight(image_bomb_pdf(4000, 5000), 300, 50.0)

    assert (checked.allowed, checked.skipped) == ((1,), {})


@pytest.mark.parametrize(("count", "side"), [(40, 7000), (20, 7000), (2, 6000)])
def test_many_images_under_the_cap_are_refused_when_their_sum_is_over_it(count: int, side: int) -> None:
    """A page's decoded images are held together while it renders, so the cap is on their sum (each is under it)."""
    started = time.monotonic()
    checked = preflight(many_images_pdf(count, side, side), 300, 50.0)

    # wall-clock-ok: decoding these images takes gigabytes; the bound shows they were never decoded
    assert time.monotonic() - started < 2.0
    assert (checked.allowed, checked.skipped) == ((), {1: "image_too_large"})


def test_one_large_image_under_the_cap_is_still_allowed() -> None:
    assert preflight(many_images_pdf(1, 7000, 7000), 300, 50.0).allowed == (1,)


def test_pages_past_the_page_cap_are_skipped_and_named() -> None:
    checked = preflight(scan_pdf([["page"]] * 5, dpi=50), 3, 50.0)

    assert checked.page_count == 5
    assert checked.allowed == (1, 2, 3)
    assert checked.skipped == {4: "page_cap", 5: "page_cap"}


def test_only_the_candidates_count_against_the_cap() -> None:
    checked = preflight(scan_pdf([["page"]] * 5, dpi=50), 2, 50.0, candidates=[5, 2, 9])

    assert checked.allowed == (2, 5)


def test_limits_come_from_the_environment_within_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {
        "OCR_MAX_PAGES": "12", "OCR_MAX_PAGE_MPIXELS": "999999", "OCR_PAGE_TIMEOUT_SECONDS": "0",
        "OCR_MEMORY_MB": "512", "OCR_JOBS": "64", "OCR_LANGUAGES": "eng+fra",
    }.items():
        monkeypatch.setenv(name, value)

    limits = limits_from_env()

    assert (limits.max_pages, limits.max_page_mpixels, limits.page_timeout_s) == (12, 10_000.0, 1.0)
    assert (limits.memory_bytes, limits.jobs, limits.languages) == (512 * 1024 * 1024, 16, "eng+fra")


@pytest.mark.parametrize("languages", ["eng;rm -rf /", "eng fra", "--psm", "eng+../x"])
def test_a_language_setting_that_is_not_a_tesseract_list_is_ignored(monkeypatch: pytest.MonkeyPatch, languages: str) -> None:
    monkeypatch.setenv("OCR_LANGUAGES", languages)

    assert limits_from_env().languages == "eng"


def test_the_deadline_grows_with_the_pages_unless_set() -> None:
    assert OcrLimits(jobs=2).deadline_for(10) == pytest.approx(40.0)
    assert OcrLimits(document_timeout_s=5.0).deadline_for(1000) == 5.0


def test_the_memory_limit_holds_in_the_child_process() -> None:
    probe = [sys.executable, "-c", "import resource; print(resource.getrlimit(resource.RLIMIT_AS)[0])"]

    limited = subprocess.run(with_memory_limit(probe, 256 * 1024 * 1024), capture_output=True, text=True, check=True)
    hog = subprocess.run(
        with_memory_limit([sys.executable, "-c", "b = bytearray(512 * 1024 * 1024)"], 256 * 1024 * 1024),
        capture_output=True, check=False,
    )

    assert int(limited.stdout) == 256 * 1024 * 1024
    assert hog.returncode != 0
    assert with_memory_limit(probe, None) == probe


ENGINE_JOBS = [
    ("app.modules.ocr.onnxtr_backend", "onnxtr_pages", "_predictor", "page_from_document"),
    ("app.modules.ocr.rapidocr_backend", "rapidocr_pages", "_engine", "page_from_output"),
]


def _engine_job(monkeypatch: pytest.MonkeyPatch, module: str, loader: str, reader: str, read: object) -> object:
    """``module``'s job with its model and reader stood in: ``read(page_number)`` runs where the engine reads a page."""
    import importlib
    from types import SimpleNamespace

    from PIL import Image

    from app.modules.ocr.result import OcrPage

    backend = importlib.import_module(module)
    seen: list[int] = []

    def renders(pdf: bytes, pages: list[int], limits: OcrLimits, deadline_s: float, **_: object):  # noqa: ANN202
        for number in pages:
            seen.append(number)
            yield number, Image.new("L", (8, 8), 255), 200

    def engine(*_a: object, **_k: object) -> object:
        read(seen[-1])  # type: ignore[operator]
        return SimpleNamespace(pages=[None])

    monkeypatch.setattr(backend, loader, lambda *_: engine)
    monkeypatch.setattr(backend, "page_images", renders)
    monkeypatch.setattr(backend, reader, lambda _doc, number, *_a: OcrPage(number, ()))
    monkeypatch.setattr(backend, "rendered_in_test", seen, raising=False)  # the pages the renderer was asked for
    return backend


@pytest.mark.parametrize(("module", "job", "loader", "reader"), ENGINE_JOBS)
def test_an_engine_job_stops_between_pages_once_its_resident_memory_passes_the_budget(
    monkeypatch: pytest.MonkeyPatch, module: str, job: str, loader: str, reader: str
) -> None:
    """The engines read in the parse worker itself. Once the job has added more than ``OCR_MEMORY_MB`` of resident
    memory, the pages left are not read and say ``memory_limit``; the pages read are kept."""
    # The process's resident memory, as ``resident_budget`` reads it: a number the test moves. Real memory would make the test depend on the
    # host's allocator (a freed block of the size is reused and nothing grows) and on what else the process holds; the reading itself
    # is tested in tests/unit/utils/test_process_hardening.py.
    resident = [200 << 20]
    monkeypatch.setattr("app.utils.process_hardening.resident_bytes", lambda: resident[0])

    def read(number: int) -> object:
        if number == 1:
            resident[0] += 48 << 20  # page 1 takes more than the 16 MB budget
        return object()

    backend = _engine_job(monkeypatch, module, loader, reader, read)

    result = getattr(backend, job)(b"%PDF", [1, 2, 3], OcrLimits(memory_mb=16), 60.0)

    assert [p.page_number for p in result.pages] == [1]
    assert result.failed_pages == (2, 3)
    assert dict(result.unread) == {2: "memory_limit", 3: "memory_limit"}
    assert backend.rendered_in_test == [1]  # type: ignore[attr-defined]  # past the budget, no page is rendered


@pytest.mark.parametrize(("module", "job", "loader", "reader"), ENGINE_JOBS)
def test_an_engine_that_cannot_allocate_names_the_memory_limit_and_any_other_failure_is_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, module: str, job: str, loader: str, reader: str
) -> None:
    import logging

    def read(number: int) -> object:
        if number == 1:
            raise RuntimeError("[ONNXRuntimeError] : 6 : RUNTIME_EXCEPTION : std::bad_alloc")
        if number == 2:
            raise ValueError(f"a broken page {4471 * 3}")  # its text is computed: the stack shows the source, not it
        return object()

    backend = _engine_job(monkeypatch, module, loader, reader, read)

    with caplog.at_level(logging.WARNING):
        result = getattr(backend, job)(b"%PDF", [1, 2, 3], OcrLimits(), 60.0)

    assert [p.page_number for p in result.pages] == [3]
    assert dict(result.unread) == {1: "memory_limit"}
    assert result.failed_pages == (1, 2)
    fields = failure_line(caplog.records, "ocr.page_failed", "internal", logging.ERROR, "13413")
    assert_text_free(caplog.records, "13413")
    assert (fields["error_type"], fields["ocr_engine"]) == ("ValueError", job.removesuffix("_pages"))


@pytest.mark.parametrize(("module", "job", "loader", "reader"), ENGINE_JOBS)
def test_an_engine_job_never_sets_an_address_space_limit(
    monkeypatch: pytest.MonkeyPatch, module: str, job: str, loader: str, reader: str
) -> None:
    """An address-space limit stopped every page on a 16-CPU host (the engines' per-CPU reservations) and starved
    the process's other threads where no parse pool runs the job."""
    import resource

    calls: list[object] = []
    monkeypatch.setattr(resource, "setrlimit", lambda *a: calls.append(a))
    backend = _engine_job(monkeypatch, module, loader, reader, lambda _n: object())

    result = getattr(backend, job)(b"%PDF", [1, 2], OcrLimits(), 60.0)

    assert [p.page_number for p in result.pages] == [1, 2]
    assert calls == []


@pytest.mark.parametrize("depth", [4, 8, 20])
def test_a_bomb_nested_in_forms_is_refused(depth: int) -> None:
    from tests.unit.modules.ocr.samples import nested_image_pdf

    assert preflight(nested_image_pdf(depth, 30_000, 30_000), 300, 50.0).skipped == {1: "image_too_large"}


def test_a_form_that_draws_itself_passes_the_pre_flight() -> None:
    from tests.unit.modules.ocr.samples import cyclic_form_pdf

    assert preflight(cyclic_form_pdf(), 300, 50.0).allowed == (1,)


@pytest.mark.parametrize("nested", [False, True], ids=["appearance", "form-in-appearance"])
def test_images_an_annotation_draws_count_toward_the_page_cap(nested: bool) -> None:
    """The page is rendered with its annotations, so their appearance images are decoded with the page's own."""
    from tests.unit.modules.ocr.samples import annotation_images_pdf

    checked = preflight(annotation_images_pdf(40, 7000, 7000, nested=nested), 300, 50.0)

    assert (checked.allowed, checked.skipped) == ((), {1: "image_too_large"})


def test_a_page_with_a_small_annotation_image_is_allowed() -> None:
    from tests.unit.modules.ocr.samples import annotation_images_pdf

    assert preflight(annotation_images_pdf(1, 2000, 2000), 300, 50.0).allowed == (1,)
