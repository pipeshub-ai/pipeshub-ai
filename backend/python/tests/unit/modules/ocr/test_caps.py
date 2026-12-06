"""The caps on one document's OCR, checked before any page is rasterised, and how they are configured."""

from __future__ import annotations

import subprocess
import sys
import time

import pytest

from app.modules.ocr.limits import OcrLimits, limits_from_env, with_memory_limit
from app.modules.ocr.preflight import preflight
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


@pytest.mark.parametrize(("module", "job", "loader"), [
    ("app.modules.ocr.onnxtr_backend", "onnxtr_pages", "_predictor"),
    ("app.modules.ocr.rapidocr_backend", "rapidocr_pages", "_engine"),
])
def test_an_engine_job_runs_under_the_address_space_cap(
    monkeypatch: pytest.MonkeyPatch, module: str, job: str, loader: str
) -> None:
    """The engines render and read in the parse worker itself; an allocation past ``OCR_MEMORY_MB`` fails there (the
    pages are not read) instead of growing the worker until the container runs out of memory."""
    import importlib
    import resource

    backend = importlib.import_module(module)
    held: list[bytearray] = []

    def renders(pdf: bytes, pages: list[int], limits: OcrLimits, deadline_s: float, **_: object):  # noqa: ANN202
        held.append(bytearray(4 * limits.memory_bytes))  # what a page full of large images would decode to
        yield from ()

    monkeypatch.setattr(backend, loader, lambda *_: object())
    monkeypatch.setattr(backend, "page_images", renders)
    before = resource.getrlimit(resource.RLIMIT_AS)

    result = getattr(backend, job)(b"%PDF", [1, 2], OcrLimits(memory_mb=256), 60.0)

    assert (result.pages, result.failed_pages, held) == ((), (1, 2), [])
    # A page the cap stopped says why, instead of reading as merely "not read".
    assert dict(result.unread) == {1: "out_of_memory", 2: "out_of_memory"}
    assert resource.getrlimit(resource.RLIMIT_AS) == before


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
