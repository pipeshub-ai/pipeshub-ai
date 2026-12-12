"""The caps on one document's OCR, checked before any page is rasterised, and how they are configured."""

from __future__ import annotations

import subprocess
import sys
import time

import pytest

from app.modules.ocr.limits import OcrLimits, limits_from_env, with_memory_limit
from app.modules.ocr.preflight import preflight
from tests.support.log_capture import (
    assert_event_absent,
    assert_text_free,
    failure_line,
    logged_line,
)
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


def _shared_resources_pdf(draws: list[bytes]) -> bytes:
    """Pages sharing one resource dictionary, with a 100 x 100 image whose soft mask is 40,000^2 (``/Big``) and a
    plain 100 x 100 image (``/Small``); each page's content is one of ``draws``."""
    import io
    import zlib

    import pikepdf
    from pikepdf import Dictionary, Name

    pdf = pikepdf.new()

    def image(side: int, **extra: object) -> pikepdf.Stream:
        return pdf.make_stream(zlib.compress(b"\x80" * 64), Type=Name.XObject, Subtype=Name.Image, Width=side,
                               Height=side, ColorSpace=Name.DeviceGray, BitsPerComponent=8, Filter=Name.FlateDecode,
                               **extra)

    resources = pdf.make_indirect(Dictionary(XObject=Dictionary(Big=image(100, SMask=image(40_000)), Small=image(100))))
    for draw in draws:
        pdf.pages.append(pikepdf.Page(Dictionary(Type=Name.Page, MediaBox=[0, 0, 612, 792], Resources=resources,
                                                 Contents=pdf.make_stream(draw))))
    buffer = io.BytesIO()
    pdf.save(buffer)
    return buffer.getvalue()


def test_a_shared_resource_dictionary_charges_each_image_to_the_pages_that_draw_it() -> None:
    """Two pages share their resources; only the second draws the soft-mask bomb, so only it is refused."""
    pdf = _shared_resources_pdf([b"q 612 0 0 792 0 0 cm /Small Do Q", b"q 612 0 0 792 0 0 cm /Big Do Q"])

    checked = preflight(pdf, 300, OcrLimits().max_page_mpixels)

    assert checked.allowed == (1,) and checked.skipped == {2: "image_too_large"}


def test_content_that_cannot_be_read_charges_every_shared_resource() -> None:
    """A content stream pikepdf parses only with a warning names nothing it can trust: every resource is counted, as
    before."""
    pdf = _shared_resources_pdf([b"q 612 0 0 792 0 0 cm /Small Do Q << /Big", b"q /Big Do Q"])

    assert preflight(pdf, 300, OcrLimits().max_page_mpixels).skipped == {1: "image_too_large", 2: "image_too_large"}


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
        "OCR_MEMORY_MB": "512", "OCR_JOBS": "64", "OCR_LANGUAGES": "eng+fra", "OCR_RENDER_MEMORY_MB": "8",
    }.items():
        monkeypatch.setenv(name, value)

    limits = limits_from_env()

    assert (limits.max_pages, limits.max_page_mpixels, limits.page_timeout_s) == (12, 5_000.0, 1.0)
    assert (limits.memory_bytes, limits.jobs, limits.languages) == (512 * 1024 * 1024, 16, "eng+fra")
    assert (limits.render_memory_mb, OcrLimits().render_memory_mb) == (128, 1200)


def test_a_page_pixel_cap_ocrmypdf_would_refuse_is_clamped_with_one_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """OCRmyPDF takes --skip-big up to 5,000: above it every text layer failed, with nothing logged."""
    import logging

    from app.utils import logging_fields

    monkeypatch.setattr(logging_fields, "_log_once_last", {})
    monkeypatch.setenv("OCR_MAX_PAGE_MPIXELS", "10000")
    with caplog.at_level(logging.WARNING, logger="app.modules.ocr.limits"):
        first, second = limits_from_env(), limits_from_env()

    assert first.max_page_mpixels == second.max_page_mpixels == 5_000.0
    line = logged_line(caplog.records, logging.WARNING, "ocr.limit_clamped")
    assert (line.setting, line.value) == ("OCR_MAX_PAGE_MPIXELS", 5_000.0)  # type: ignore[attr-defined]


def test_a_non_finite_page_cap_logs_no_clamp(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """``inf`` is read as the default (50 MP), so no log line may say the cap was 5,000 MP."""
    import logging

    from app.utils import logging_fields

    monkeypatch.setattr(logging_fields, "_log_once_last", {})
    monkeypatch.setenv("OCR_MAX_PAGE_MPIXELS", "inf")
    with caplog.at_level(logging.WARNING, logger="app.modules.ocr.limits"):
        limits = limits_from_env()

    assert limits.max_page_mpixels == 50.0
    assert_event_absent(caplog.records, "ocr.limit_clamped")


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


def _engine_job(
    monkeypatch: pytest.MonkeyPatch, module: str, loader: str, reader: str, read: object, refused: tuple[int, ...] = (),
) -> object:
    """``module``'s job with its model and reader stood in: ``read(page_number)`` runs where the engine reads a page,
    and the pages in ``refused`` are refused by the renderer."""
    import importlib
    from types import SimpleNamespace

    from PIL import Image

    from app.modules.ocr.render import RenderRefused
    from app.modules.ocr.result import OcrPage

    backend = importlib.import_module(module)
    seen: list[int] = []

    def renders(pdf: bytes, pages: list[int], limits: OcrLimits, deadline_s: float, **_: object):  # noqa: ANN202
        for number in pages:
            if number in refused:
                yield number, RenderRefused("image_too_large"), 0
                continue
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
def test_a_page_the_renderer_refuses_is_named_and_the_pages_after_it_are_read(
    monkeypatch: pytest.MonkeyPatch, module: str, job: str, loader: str, reader: str
) -> None:
    backend = _engine_job(monkeypatch, module, loader, reader, lambda _n: object(), refused=(2,))

    result = getattr(backend, job)(b"%PDF", [1, 2, 3], OcrLimits(), 60.0)

    assert [p.page_number for p in result.pages] == [1, 3]
    assert result.failed_pages == (2,)
    assert dict(result.unread) == {2: "image_too_large"}


def test_tesseract_names_a_page_the_renderer_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    from PIL import Image

    from app.modules.ocr import render, tesseract
    from app.modules.ocr.result import OcrPage

    def renders(pdf: bytes, pages: list[int], limits: OcrLimits, deadline_s: float, **_: object):  # noqa: ANN202
        yield 1, Image.new("L", (8, 8), 255), 200
        yield 2, render.RenderRefused("image_too_large"), 0

    monkeypatch.setattr(render, "page_images", renders)
    monkeypatch.setattr(tesseract, "tesseract_version", lambda: "5.3.0")
    monkeypatch.setattr(tesseract, "_read_page", lambda _png, number, *_a: OcrPage(number, ()))

    result = tesseract.tesseract_pages(b"%PDF", [1, 2], OcrLimits(), 60.0)

    assert [p.page_number for p in result.pages] == [1]
    assert (result.failed_pages, dict(result.unread)) == ((2,), {2: "image_too_large"})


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


# (kind, a side over a 1 MP cap, a side under it): a stencil mask decodes 1 bit a pixel, so it counts an eighth.
HIDDEN = [("smask", 1_100, 600), ("form_smask", 1_100, 600), ("annot_smask", 1_100, 600), ("mask", 3_000, 2_000),
          ("jpx", 1_100, 600), ("smask_jpx", 1_100, 600), ("jp2_box_far", 1_100, 600), ("jp2_fake_siz", 1_100, 600),
          ("annot_states", 1_100, 600), ("pattern_smask", 1_100, 600), ("type3_smask", 1_100, 600),
          ("jpx_filter_chain", 1_100, 600), ("smask_jpx_chain", 1_100, 600), ("extg_smask_group", 1_100, 600),
          ("mask_jpx", 3_000, 2_000), ("jpeg_progressive", 1_100, 600)]


@pytest.mark.parametrize(("kind", "over_side", "under_side"), HIDDEN)
def test_pixels_an_image_hides_and_the_renderer_decodes_count_toward_the_page_cap(
    kind: str, over_side: int, under_side: int,
) -> None:
    """A soft or stencil mask, or a JPEG 2000 codestream larger than its dictionary: decoded in full with the page
    (a 40,000^2 soft mask under a 100 x 100 image took 1.6 GB), so counted before it is."""
    from tests.unit.modules.ocr.samples import hidden_image_pdf

    over = preflight(hidden_image_pdf(kind, over_side), 300, 1.0)
    under = preflight(hidden_image_pdf(kind, under_side), 300, 1.0)

    assert (over.allowed, over.skipped) == ((), {1: "image_too_large"})
    assert (under.allowed, under.skipped) == ((1,), {})


@pytest.mark.parametrize("kind", ["pattern", "type3", "jpeg"])
def test_images_the_renderer_draws_bounded_do_not_refuse_the_page(kind: str) -> None:
    """A 40,000^2 image as a tiling-pattern cell (a tiled background), in a Type 3 glyph, or a JPEG larger than its
    dictionary renders within the raster cap (0.16, 0.12 and 0.04 GB measured): the page is read, not refused."""
    from tests.unit.modules.ocr.samples import hidden_image_pdf

    assert preflight(hidden_image_pdf(kind, 40_000), 300, OcrLimits().max_page_mpixels).allowed == (1,)


@pytest.mark.parametrize(("kind", "pages"), [("kids_junk_first", 2), ("kids_dup_innocent", 3)])
def test_a_page_tree_the_two_readers_number_differently_still_refuses_the_bomb_page(
    caplog: pytest.LogCaptureFixture, kind: str, pages: int,
) -> None:
    """pdfium numbers an entry that is no page, or one page listed twice; pikepdf drops them. The hidden pixels must
    not be charged to another page: when the counts differ, every page is charged the most any page hides."""
    import logging

    from tests.unit.modules.ocr.samples import hidden_image_pdf

    with caplog.at_level(logging.WARNING, logger="app.modules.ocr.preflight"):
        checked = preflight(hidden_image_pdf(kind, 40_000), 300, OcrLimits().max_page_mpixels)

    assert pages not in checked.allowed
    assert checked.skipped[pages] == "image_too_large"
    logged_line(caplog.records, logging.WARNING, "ocr.preflight_page_tree_mismatch")
    assert len(caplog.records) == 1


def test_a_page_tree_both_readers_number_alike_charges_each_page_its_own() -> None:
    from tests.unit.modules.ocr.samples import hidden_image_pdf

    one = hidden_image_pdf("smask", 40_000)
    pdf = one.replace(b"/Kids [3 0 R] /Count 1", b"/Kids [3 0 R 7 0 R] /Count 2").replace(
        b"trailer", b"7 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << >> >>\nendobj\ntrailer")

    checked = preflight(pdf, 300, OcrLimits().max_page_mpixels)

    assert (checked.allowed, checked.skipped) == ((2,), {1: "image_too_large"})


def test_an_image_reached_twice_on_a_page_counts_once() -> None:
    """A page draws a soft-masked image directly and again through a form: one decode, so one count. Counted twice,
    800^2 would pass a 1 MP cap and refuse a page that renders within it."""
    from tests.unit.modules.ocr.samples import hidden_image_pdf

    assert preflight(hidden_image_pdf("smask_twice", 800), 300, 1.0).allowed == (1,)
    assert preflight(hidden_image_pdf("smask_twice", 1_100), 300, 1.0).allowed == ()


def test_a_document_pikepdf_cannot_open_is_counted_as_such(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its hidden pixels cannot be counted (the pdfium process's memory limit still holds): the reason is kept for
    the worker to log, and the render estimate falls back to pdfium's own sizes."""
    import pikepdf

    from app.modules.ocr.preflight import HiddenPixels

    def refuse(*_a: object, **_k: object) -> None:
        raise pikepdf.PdfError("unreadable")

    monkeypatch.setattr(pikepdf, "open", refuse)
    counts = HiddenPixels(scan_pdf(dpi=50), 1)

    assert counts.problem == {"event": "ocr.preflight_hidden_unread", "error_class": "PdfError"}
    assert (counts.pixels(0), counts.decoded_bytes(0)) == (0, None)


def test_a_document_whose_pages_pikepdf_cannot_list_is_counted_as_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    """pikepdf opens the file but cannot list its pages: the cost is unknown (None), not zero, and the file is closed."""
    import pikepdf

    from app.modules.ocr.preflight import HiddenPixels

    closed: list[bool] = []

    class Opened:
        @property
        def pages(self) -> object:
            raise pikepdf.PdfError("broken page tree")

        def close(self) -> None:
            closed.append(True)

    monkeypatch.setattr(pikepdf, "open", lambda *_a, **_k: Opened())
    counts = HiddenPixels(scan_pdf(dpi=50), 1)

    assert counts.problem == {"event": "ocr.preflight_hidden_unread", "error_class": "PdfError"}
    assert counts.decoded_bytes(0) is None and closed == [True]


def test_what_kept_the_count_from_being_exact_is_logged_by_the_worker_as_a_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """The count runs in the pdfium process, which logs nothing: the pre-flight logs its reason in the worker."""
    import logging

    from app.modules.ocr import render

    class Pages:
        page_count = 1
        problem = {"event": "ocr.preflight_hidden_unread", "error_class": "PdfError"}

        def __init__(self, *_a: object) -> None: ...
        def __enter__(self) -> Pages: return self
        def __exit__(self, *_a: object) -> None: ...
        def __call__(self, _number: int) -> dict[str, object]: return {"pixels": 10}

    monkeypatch.setattr(render, "ContainedPages", Pages)
    with caplog.at_level(logging.WARNING, logger="app.modules.ocr.preflight"):
        checked = preflight(b"%PDF", 300, 50.0)

    assert checked.allowed == (1,)
    line = logged_line(caplog.records, logging.WARNING, "ocr.preflight_hidden_unread")
    assert line.error_class == "PdfError"  # type: ignore[attr-defined]


def test_a_colour_key_mask_is_no_image() -> None:
    from tests.unit.modules.ocr.samples import hidden_image_pdf

    assert preflight(hidden_image_pdf("colour_key", 0), 300, 1.0).allowed == (1,)


def test_a_soft_mask_bomb_is_refused_from_its_dictionary_without_decoding() -> None:
    """The reported file: a 100 x 100 image whose soft mask is 40,000^2 (1.6 GB decoded), at the default cap."""
    from tests.unit.modules.ocr.samples import hidden_image_pdf

    checked = preflight(hidden_image_pdf("smask", 40_000), 300, OcrLimits().max_page_mpixels)

    assert checked.skipped == {1: "image_too_large"}



@pytest.mark.parametrize(("module", "job", "loader", "reader"), ENGINE_JOBS)
def test_pages_past_the_job_deadline_say_timed_out(
    monkeypatch: pytest.MonkeyPatch, module: str, job: str, loader: str, reader: str
) -> None:
    backend = _engine_job(monkeypatch, module, loader, reader, lambda _n: object())

    result = getattr(backend, job)(b"%PDF", [1, 2], OcrLimits(), -1.0)

    assert result.pages == () and result.failed_pages == (1, 2)
    assert dict(result.unread) == {1: "timed_out", 2: "timed_out"}


def test_the_pre_flight_runs_within_the_caller_s_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.ocr import render

    seen: list[OcrLimits] = []
    real = render.ContainedPages.__init__

    def init(self: object, pdf: bytes, job: str, limits: OcrLimits) -> None:
        seen.append(limits)
        real(self, pdf, job, limits)  # type: ignore[arg-type]

    monkeypatch.setattr(render.ContainedPages, "__init__", init)

    preflight(scan_pdf([["a"]], dpi=50), 10, 50.0, None, OcrLimits(page_timeout_s=1.0))

    assert [limits.page_timeout_s for limits in seen] == [1.0]


_OPEN: list[object] = []


def _kept(pdf: object) -> object:
    """``pdf``, kept open for the test (its objects die with it), closed after it (``_close_kept``)."""
    _OPEN.append(pdf)
    return pdf


@pytest.fixture(autouse=True)
def _close_kept() -> object:
    yield
    while _OPEN:
        _OPEN.pop().close()  # type: ignore[attr-defined]


def _annotated(state: str) -> object:
    """A page whose checkbox annotation has an /On appearance drawing a soft-mask bomb and an empty /Off one."""
    import io
    import zlib

    import pikepdf
    from pikepdf import Array, Dictionary, Name

    pdf = pikepdf.new()

    def image(side: int, **extra: object) -> pikepdf.Stream:
        return pdf.make_stream(zlib.compress(b"\x80" * 64), Type=Name.XObject, Subtype=Name.Image, Width=side,
                               Height=side, ColorSpace=Name.DeviceGray, BitsPerComponent=8, Filter=Name.FlateDecode,
                               **extra)

    on = pdf.make_stream(b"q 10 0 0 10 0 0 cm /Im Do Q", Type=Name.XObject, Subtype=Name.Form, BBox=[0, 0, 10, 10],
                         Resources=Dictionary(XObject=Dictionary(Im=image(100, SMask=image(40_000)))))
    off = pdf.make_stream(b"", Type=Name.XObject, Subtype=Name.Form, BBox=[0, 0, 10, 10])
    annot = pdf.make_indirect(Dictionary(Type=Name.Annot, Subtype=Name.Widget, Rect=[0, 0, 10, 10],
                                         AS=Name(state), AP=Dictionary(N=Dictionary(On=on, Off=off))))
    pdf.pages.append(pikepdf.Page(Dictionary(Type=Name.Page, MediaBox=[0, 0, 612, 792], Annots=Array([annot]))))
    buffer = io.BytesIO()
    pdf.save(buffer)
    return _kept(pikepdf.open(io.BytesIO(buffer.getvalue()))).pages[0].obj


def test_only_the_appearance_an_annotation_shows_is_charged() -> None:
    from app.modules.ocr.preflight import page_cost

    assert page_cost(_annotated("/Off"))[0] == 0
    assert page_cost(_annotated("/On"))[0] > 0


def test_an_image_in_a_pattern_and_drawn_again_visibly_is_charged_as_drawn() -> None:
    """Reached first in a tiling-pattern cell (only what it hides counts), then drawn by an annotation: its decode
    is charged in full, as when the annotation alone draws it."""
    import io
    import zlib

    import pikepdf
    from pikepdf import Array, Dictionary, Name

    from app.modules.ocr.preflight import page_cost

    def page(with_pattern: bool) -> object:
        pdf = pikepdf.new()
        im = pdf.make_stream(zlib.compress(b"\x80" * 64), Type=Name.XObject, Subtype=Name.Image, Width=2000,
                             Height=2000, ColorSpace=Name.DeviceRGB, BitsPerComponent=8, Filter=Name.FlateDecode)
        draws = Dictionary(XObject=Dictionary(Im=im))
        resources = Dictionary()
        if with_pattern:
            cell = pdf.make_stream(b"/Im Do", Type=Name.Pattern, PatternType=1, PaintType=1, TilingType=1,
                                   BBox=[0, 0, 10, 10], XStep=10, YStep=10, Resources=draws)
            resources = Dictionary(Pattern=Dictionary(P=cell))
        look = pdf.make_stream(b"q 10 0 0 10 0 0 cm /Im Do Q", Type=Name.XObject, Subtype=Name.Form,
                               BBox=[0, 0, 10, 10], Resources=draws)
        annot = Dictionary(Type=Name.Annot, Subtype=Name.Stamp, Rect=[0, 0, 10, 10], AP=Dictionary(N=look))
        content = pdf.make_stream(b"/Pattern cs /P scn 0 0 10 10 re f" if with_pattern else b"")
        pdf.pages.append(pikepdf.Page(Dictionary(Type=Name.Page, MediaBox=[0, 0, 612, 792], Resources=resources,
                                                 Contents=content, Annots=Array([pdf.make_indirect(annot)]))))
        buffer = io.BytesIO()
        pdf.save(buffer)
        return _kept(pikepdf.open(io.BytesIO(buffer.getvalue()))).pages[0].obj

    assert page_cost(page(with_pattern=True))[1] == page_cost(page(with_pattern=False))[1] == 2000 * 2000 * 3


def test_a_stencil_mask_is_charged_its_packed_bytes_once() -> None:
    import io

    import pikepdf

    from app.modules.ocr.preflight import _decoded_bytes, _image_cost
    from tests.unit.modules.ocr.samples import hidden_image_pdf

    page = _kept(pikepdf.open(io.BytesIO(hidden_image_pdf("mask", 4096)))).pages[0].obj
    image = page.Resources.XObject.Im1

    assert _image_cost(image, visible=True)[1] - _decoded_bytes(image) == 4096 * 4096 // 8


def test_a_narrow_stencil_mask_is_charged_whole_bytes_a_row() -> None:
    """9 samples a row take 2 bytes, not 9 / 8: a 9 by 1000 stencil decodes 2000 bytes."""
    from pikepdf import Dictionary, Name

    from app.modules.ocr.preflight import _decoded_bytes

    stencil = Dictionary(Type=Name.XObject, Subtype=Name.Image, Width=9, Height=1000, ImageMask=True)

    assert _decoded_bytes(stencil) == 2000


def test_a_hex_header_cut_at_the_limit_keeps_its_even_digits() -> None:
    from app.modules.ocr.preflight import _JPX_HEAD_BYTES, _undo

    digits = b"ab" * _JPX_HEAD_BYTES + b"c>"

    assert _undo("/ASCIIHexDecode", digits) == b"\xab" * _JPX_HEAD_BYTES


def test_a_form_reached_in_a_pattern_and_then_drawn_visibly_charges_its_image_in_full() -> None:
    """A tiling-pattern cell and a stamp draw the same form: the stamp's visible draw walks it again, so its image
    costs as much as when the stamp alone draws it."""
    import io
    import zlib

    import pikepdf
    from pikepdf import Array, Dictionary, Name

    from app.modules.ocr.preflight import page_cost

    def page(with_pattern: bool) -> object:
        pdf = pikepdf.new()
        im = pdf.make_stream(zlib.compress(b"\x80" * 64), Type=Name.XObject, Subtype=Name.Image, Width=2000,
                             Height=2000, ColorSpace=Name.DeviceRGB, BitsPerComponent=8, Filter=Name.FlateDecode)
        form = pdf.make_stream(b"q 10 0 0 10 0 0 cm /Im Do Q", Type=Name.XObject, Subtype=Name.Form,
                               BBox=[0, 0, 10, 10], Resources=Dictionary(XObject=Dictionary(Im=im)))
        uses_form = Dictionary(XObject=Dictionary(Fm=form))
        resources = Dictionary()
        if with_pattern:
            cell = pdf.make_stream(b"/Fm Do", Type=Name.Pattern, PatternType=1, PaintType=1, TilingType=1,
                                   BBox=[0, 0, 10, 10], XStep=10, YStep=10, Resources=uses_form)
            resources = Dictionary(Pattern=Dictionary(P=cell))
        look = pdf.make_stream(b"/Fm Do", Type=Name.XObject, Subtype=Name.Form, BBox=[0, 0, 10, 10],
                               Resources=uses_form)
        annot = Dictionary(Type=Name.Annot, Subtype=Name.Stamp, Rect=[0, 0, 10, 10], AP=Dictionary(N=look))
        content = pdf.make_stream(b"/Pattern cs /P scn 0 0 10 10 re f" if with_pattern else b"")
        pdf.pages.append(pikepdf.Page(Dictionary(Type=Name.Page, MediaBox=[0, 0, 612, 792], Resources=resources,
                                                 Contents=content, Annots=Array([pdf.make_indirect(annot)]))))
        buffer = io.BytesIO()
        pdf.save(buffer)
        return _kept(pikepdf.open(io.BytesIO(buffer.getvalue()))).pages[0].obj

    assert page_cost(page(with_pattern=True))[1] == page_cost(page(with_pattern=False))[1] == 2000 * 2000 * 3


def test_a_hex_header_is_read_from_the_start_of_the_stream_only() -> None:
    """Only the window the header needs is looked at, however long the stream."""
    from app.modules.ocr.preflight import _JPX_HEAD_BYTES, _undo

    class Stream(bytes):
        def __getitem__(self, key: object) -> bytes:
            assert isinstance(key, slice) and key.stop <= 8 * _JPX_HEAD_BYTES, key
            return bytes.__getitem__(self, key)  # type: ignore[index]

        def split(self, *_a: object, **_k: object) -> list[bytes]:
            raise AssertionError("the whole stream was split")

    data = Stream(b"ab" * (5 * _JPX_HEAD_BYTES))

    assert _undo("/ASCIIHexDecode", data) == b"\xab" * _JPX_HEAD_BYTES


def test_a_soft_mask_group_also_drawn_visibly_by_a_stamp_charges_its_image_in_full() -> None:
    """A form is a page's soft-mask group and a stamp draws it too: its image costs as much as when the stamp alone
    draws it."""
    import io
    import zlib

    import pikepdf
    from pikepdf import Array, Dictionary, Name

    from app.modules.ocr.preflight import page_cost

    def page(with_mask: bool) -> object:
        pdf = pikepdf.new()
        im = pdf.make_stream(zlib.compress(b"\x80" * 64), Type=Name.XObject, Subtype=Name.Image, Width=2000,
                             Height=2000, ColorSpace=Name.DeviceRGB, BitsPerComponent=8, Filter=Name.FlateDecode)
        form = pdf.make_stream(b"q 10 0 0 10 0 0 cm /Im Do Q", Type=Name.XObject, Subtype=Name.Form,
                               BBox=[0, 0, 10, 10], Resources=Dictionary(XObject=Dictionary(Im=im)))
        resources = Dictionary()
        content = b""
        if with_mask:
            state = Dictionary(Type=Name.ExtGState, SMask=Dictionary(Type=Name.Mask, S=Name.Luminosity, G=form))
            resources = Dictionary(ExtGState=Dictionary(GS=state))
            content = b"/GS gs 0 0 10 10 re f"
        look = pdf.make_stream(b"/Fm Do", Type=Name.XObject, Subtype=Name.Form, BBox=[0, 0, 10, 10],
                               Resources=Dictionary(XObject=Dictionary(Fm=form)))
        annot = Dictionary(Type=Name.Annot, Subtype=Name.Stamp, Rect=[0, 0, 10, 10], AP=Dictionary(N=look))
        pdf.pages.append(pikepdf.Page(Dictionary(Type=Name.Page, MediaBox=[0, 0, 612, 792], Resources=resources,
                                                 Contents=pdf.make_stream(content),
                                                 Annots=Array([pdf.make_indirect(annot)]))))
        buffer = io.BytesIO()
        pdf.save(buffer)
        return _kept(pikepdf.open(io.BytesIO(buffer.getvalue()))).pages[0].obj

    assert page_cost(page(with_mask=True))[1] == page_cost(page(with_mask=False))[1] == 2000 * 2000 * 3


def test_an_ascii85_filter_is_undone_with_its_end_mark() -> None:
    """A PDF's ASCII85 data ends with ``~>``; the decoder takes it without that mark (``adobe=False``), so the
    mark is cut, and the data after it is not read."""
    import base64

    from app.modules.ocr.preflight import _undo

    coded = base64.a85encode(b"hello")
    assert _undo("/ASCII85Decode", coded) == b"hello"  # the control: no mark
    assert _undo("/ASCII85Decode", coded + b"~>") == b"hello"
    assert _undo("/A85", coded + b"~>trailing") == b"hello"


def test_a_thumbnail_in_a_jpegs_metadata_is_not_a_second_scan() -> None:
    import io

    from PIL import Image

    from app.modules.ocr.preflight import _buffered_jpeg

    out = io.BytesIO()
    Image.new("RGB", (64, 48), "white").save(out, format="JPEG")
    plain = out.getvalue()
    thumbnail = b"\xff\xd8" + b"\xff\xda\x00\x02" + b"\xff\xd9"  # a thumbnail's own scan, in an APP1 segment
    app1 = b"\xff\xe1" + (len(thumbnail) + 2).to_bytes(2, "big") + thumbnail
    with_thumbnail = plain[:2] + app1 + plain[2:]

    assert _buffered_jpeg(with_thumbnail) == _buffered_jpeg(plain) == (0, 0.0)


def test_a_font_and_an_unused_image_sharing_a_name_do_not_charge_the_image() -> None:
    """``/Im 12 Tf`` names a font; an image also called ``/Im`` that the page never draws is not charged (its soft
    mask included). Drawn with ``Do``, it is."""
    from pikepdf import Dictionary, Name, Pdf

    from app.modules.ocr.preflight import page_cost

    def cost(content: bytes) -> object:
        pdf = Pdf.new()
        mask = pdf.make_stream(b"\x00" * 16, Type=Name.XObject, Subtype=Name.Image, Width=4, Height=4,
                               ColorSpace=Name.DeviceGray, BitsPerComponent=8)
        image = pdf.make_stream(b"\x00" * 48, Type=Name.XObject, Subtype=Name.Image, Width=4, Height=4,
                                ColorSpace=Name.DeviceRGB, BitsPerComponent=8, SMask=mask)
        font = pdf.make_indirect(Dictionary(Type=Name.Font, Subtype=Name.Type1, BaseFont=Name.Helvetica))
        page = pdf.add_blank_page(page_size=(100, 100))
        page.Resources = Dictionary(XObject=Dictionary(Im=image), Font=Dictionary(Im=font))
        page.Contents = pdf.make_stream(content)
        return page_cost(page)

    assert cost(b"BT /Im 12 Tf (a) Tj ET") == (0, 0, 0)
    assert cost(b"q /Im Do Q") != (0, 0, 0)
