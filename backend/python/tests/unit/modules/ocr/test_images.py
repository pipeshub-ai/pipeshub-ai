"""Pictures read by the local OCR route in a Private AI mode (``ocr.images``), and how a record of one ends."""

from __future__ import annotations

import asyncio
import io
import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pypdfium2
import pytest
from PIL import Image

from app.events.events import EventProcessor
from app.modules.ocr import images
from app.modules.ocr.limits import OcrLimits
from app.modules.ocr.result import OcrIdentity, OcrResult, estimated_page
from app.utils.user_errors import (
    IMAGE_HAS_NO_TEXT,
    IMAGE_TEXT_NOT_READ,
    image_too_large_to_read,
)
from tests.support.log_capture import logged_line
from tests.unit.modules.ocr.fakes import FakeConfig, models, resolver
from tests.unit.modules.parsers.real_files.file_matrix import (
    image_png_text,
    image_tiff_multipage,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

pytestmark = pytest.mark.timeout(120)

LOG = logging.getLogger("test.ocr.images")
IDENTITY = OcrIdentity.of("cpu_local", "fake", "1")


async def _in_process(fn: Any, *args: Any, label: str, size: int) -> Any:  # noqa: ANN401
    return fn(*args)


@pytest.fixture(autouse=True)
def _no_worker() -> Any:  # noqa: ANN401
    with patch.object(images, "_in_worker", new=_in_process):
        yield


class FakeProvider:
    def __init__(self, texts: dict[int, str] | None = None, fail: Sequence[int] = ()) -> None:
        self.texts = texts or {}
        self.fail = set(fail)
        self.pdfs: list[bytes] = []
        self.asked: list[list[int]] = []
        self.active = self.peak = 0
        # Holds every read until set (``test_pictures_wait_for_the_ocr_slots``); ``entered``: a read has started.
        self.gate: asyncio.Event | None = None
        self.entered = asyncio.Event()

    @property
    def identity(self) -> OcrIdentity:
        return IDENTITY

    async def recognize(self, pdf: bytes, page_numbers: Sequence[int], *, timeout_s: float, script: str | None = None) -> OcrResult:
        self.pdfs.append(pdf)
        self.asked.append(list(page_numbers))
        self.active += 1
        self.peak = max(self.peak, self.active)
        self.entered.set()
        if self.gate is not None:
            await self.gate.wait()
        self.active -= 1
        pages = tuple(estimated_page(n, [self.texts.get(n, "")]) for n in page_numbers if n not in self.fail)
        return OcrResult(IDENTITY, pages, tuple(n for n in page_numbers if n in self.fail))


def _page_count(pdf: bytes) -> int:
    document = pypdfium2.PdfDocument(pdf)
    try:
        return len(document)
    finally:
        document.close()


def _png(width: int, height: int) -> bytes:
    out = io.BytesIO()
    Image.new("L", (width, height), 255).save(out, format="PNG")
    return out.getvalue()


async def test_a_picture_is_read_as_one_page_by_the_provider() -> None:
    provider = FakeProvider({1: "INVOICE 4471 TOTAL 1200 EUR"})

    read = await images.read_image(image_png_text(), provider, OcrLimits(), LOG)

    assert provider.asked == [[1]]
    assert _page_count(provider.pdfs[0]) == 1
    assert read.text == "INVOICE 4471 TOTAL 1200 EUR"
    assert read.skipped == {}


async def test_every_frame_of_a_multi_page_tiff_is_a_page() -> None:
    provider = FakeProvider({1: "first page", 2: "second page"})

    read = await images.read_image(image_tiff_multipage(), provider, OcrLimits(), LOG)

    assert provider.asked == [[1, 2]]
    assert _page_count(provider.pdfs[0]) == 2
    assert read.texts == ("first page", "second page")


async def test_an_animated_gif_is_read_by_its_first_frame() -> None:
    provider = FakeProvider({1: "first frame"})
    out = io.BytesIO()
    frames = [Image.new("RGB", (64, 64), colour) for colour in ("white", "black", "white")]
    frames[0].save(out, format="GIF", save_all=True, append_images=frames[1:], duration=100)

    read = await images.read_image(out.getvalue(), provider, OcrLimits(), LOG)

    assert provider.asked == [[1]]
    assert _page_count(provider.pdfs[0]) == 1
    assert read.texts == ("first frame",)
    assert read.skipped == {}


async def test_a_frame_over_the_pixel_cap_is_not_decoded_or_read() -> None:
    provider = FakeProvider()
    limits = OcrLimits(max_page_mpixels=1.0)

    with patch.object(Image.Image, "convert", side_effect=AssertionError("decoded")):
        read = await images.read_image(_png(2000, 1000), provider, limits, LOG)

    assert provider.asked == []
    assert read.skipped == {1: "image_too_large"}


async def test_frames_past_the_page_cap_are_not_read() -> None:
    provider = FakeProvider({1: "first page"})

    read = await images.read_image(image_tiff_multipage(), provider, OcrLimits(max_pages=1), LOG)

    assert provider.asked == [[1]]
    assert read.skipped == {2: "page_cap"}
    assert read.text == "first page"


async def test_a_page_the_provider_could_not_read_is_listed_with_its_reason() -> None:
    read = await images.read_image(image_tiff_multipage(), FakeProvider({1: "first"}, fail=[2]), OcrLimits(), LOG)

    assert read.skipped == {2: "not_read"}


async def test_pictures_wait_for_the_ocr_slots() -> None:
    provider = FakeProvider({1: "x"})
    provider.gate = asyncio.Event()
    limits = OcrLimits(max_concurrent=1)

    async def release() -> None:
        await provider.entered.wait()  # one read holds the slot; the others get every turn of the loop to start
        for _ in range(50):
            await asyncio.sleep(0)
        provider.gate.set()  # type: ignore[union-attr]

    await asyncio.gather(release(), *(images.read_image(image_png_text(), provider, limits, LOG) for _ in range(3)))

    assert provider.peak == 1 and len(provider.asked) == 3


async def test_bytes_that_are_not_a_picture_are_refused() -> None:
    with pytest.raises(images.UnreadableImageError):
        await images.read_image(b"not a picture at all", FakeProvider(), OcrLimits(), LOG)


# ----------------------------------------------------------------------------- which pictures take the route


def _event_processor(mode: str) -> EventProcessor:
    config = FakeConfig(models(mode))
    ep = EventProcessor.__new__(EventProcessor)
    ep.logger = LOG
    ep.config_service = config  # type: ignore[assignment]
    ep.ai_mode_resolver = resolver(config)
    return ep


@pytest.mark.parametrize("image_type", ["png", "jpeg", "jpg", "webp", "tiff", "gif", "bmp"])
async def test_a_private_mode_reads_pictures_with_its_local_provider(image_type: str) -> None:
    from app.modules.ocr.cpu_chain import CpuOcrProvider

    route = await _event_processor("cpu")._image_ocr("org-1", "r1", image_type)

    assert route is not None
    provider, limits = route
    assert isinstance(provider, CpuOcrProvider)
    assert isinstance(limits, OcrLimits)


def test_the_picture_types_come_from_the_file_type_registry() -> None:
    assert images.OCR_IMAGE_TYPES == {"png", "jpg", "jpeg", "webp", "gif", "bmp", "tiff", "tif"}


@pytest.mark.parametrize(("mode", "image_type"), [("cloud", "png"), (None, "png"), ("cpu", "svg"), ("cpu", "heic")])
async def test_cloud_and_other_picture_types_keep_today_s_route(mode: str | None, image_type: str) -> None:
    assert await _event_processor(mode)._image_ocr("org-1", "r1", image_type) is None  # type: ignore[arg-type]


# ----------------------------------------------------------------------------- how the record ends


async def _record_after(
    content: bytes, provider: FakeProvider, ext: str = "png", limits: OcrLimits | None = None,
    record_fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from tests.unit.modules.parsers.real_files.file_matrix_run import run

    async def image_ocr(self: EventProcessor, org_id: str, record_id: str, image_type: object) -> object:
        return provider, limits or OcrLimits()

    with patch.object(EventProcessor, "_image_ocr", image_ocr):
        return await run(ext, f"image/{ext}", content, record_fields=record_fields)


async def _with_parsing_service(local: bool) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """A picture indexed with the parsing service on; ``local`` says whether the org's mode reads it locally."""
    from tests.unit.modules.parsers.real_files.file_matrix_run import run

    sent: list[dict[str, Any]] = []
    provider = FakeProvider({1: "INVOICE 4471 TOTAL 1200 EUR"})

    async def image_ocr(self: EventProcessor, org_id: str, record_id: str, image_type: object) -> object:
        return (provider, OcrLimits()) if local else None

    async def services(self: EventProcessor, **kw: Any) -> AsyncIterator[object]:  # noqa: ANN401
        sent.append(kw)
        return
        yield

    real_init = EventProcessor.__init__

    def with_parsing_client(self: EventProcessor, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        real_init(self, *args, **kwargs)
        self.parsing_client = MagicMock(circuit_open=False)

    with patch.object(EventProcessor, "_image_ocr", image_ocr), \
         patch.object(EventProcessor, "__init__", with_parsing_client), \
         patch.object(EventProcessor, "_use_service_pipeline", lambda self: True), \
         patch.object(EventProcessor, "_orchestrate_via_services", services):
        out = await run("png", "image/png", image_png_text())
    return out, sent


async def test_a_private_picture_is_read_by_local_ocr_with_the_parsing_service_on() -> None:
    out, sent = await _with_parsing_service(local=True)

    assert sent == []
    assert out["status"] == "COMPLETED"
    assert "INVOICE 4471" in out["text"]


async def test_a_cloud_picture_still_goes_to_the_parsing_service() -> None:
    _out, sent = await _with_parsing_service(local=False)

    assert len(sent) == 1


async def test_a_picture_with_text_is_indexed_as_its_text() -> None:
    out = await _record_after(image_png_text(), FakeProvider({1: "INVOICE 4471 TOTAL 1200 EUR"}))

    assert out["status"] == "COMPLETED"
    assert "INVOICE 4471" in out["text"]


@pytest.mark.parametrize("fail", [[], [2]], ids=["read-whole", "partly-again"])
async def test_a_partly_read_note_goes_once_the_picture_is_read_whole(fail: list[int]) -> None:
    """A note left by an earlier read with a page unread: a read of every page drops it, a partial one writes its own."""
    from app.utils.user_errors import image_partly_read

    old = image_partly_read(1, 2, ["image_too_large"], 50.0)

    out = await _record_after(image_tiff_multipage(), FakeProvider({1: "first page", 2: "second page"}, fail=fail),
                              record_fields={"indexingNote": old})

    assert out["status"] == "COMPLETED"
    assert out["record"].get("indexingNote") == (image_partly_read(1, 2, ["unread"], 50.0) if fail else None)


async def test_a_partly_read_note_that_could_not_be_rewritten_stays() -> None:
    """A partial read again whose note write fails keeps the note already stored, not a clean record."""
    from app.utils.user_errors import image_partly_read

    old = image_partly_read(1, 2, ["image_too_large"], 50.0)

    def write_fails(*_a: object, **_k: object) -> str:
        raise RuntimeError("note store down")

    with patch("app.events.processor.image_partly_read", write_fails):
        out = await _record_after(image_tiff_multipage(), FakeProvider({1: "first page", 2: "second page"}, fail=[2]),
                                  record_fields={"indexingNote": old})

    assert out["status"] == "COMPLETED"
    assert out["record"].get("indexingNote") == old


async def test_a_picture_with_no_text_ends_empty_with_its_note() -> None:
    out = await _record_after(_png(300, 200), FakeProvider())

    assert out["status"] == "EMPTY"
    assert out["reason"] == IMAGE_HAS_NO_TEXT


async def test_a_picture_over_the_cap_ends_empty_saying_it_is_too_large() -> None:
    out = await _record_after(_png(2000, 1000), FakeProvider(), limits=OcrLimits(max_page_mpixels=1.0))

    assert out["status"] == "EMPTY"
    assert out["reason"] == image_too_large_to_read(1.0)


async def test_a_picture_the_engines_could_not_read_says_so() -> None:
    out = await _record_after(image_png_text(), FakeProvider(fail=[1]))

    assert out["status"] == "EMPTY"
    assert out["reason"] == IMAGE_TEXT_NOT_READ


async def test_a_partly_read_tiff_is_indexed_with_a_note_saying_why() -> None:
    out = await _record_after(image_tiff_multipage(), FakeProvider({1: "first page"}, fail=[2]), ext="png")

    assert out["status"] == "COMPLETED"
    assert out["record"]["indexingNote"] == "Read the text of 1 of 2 pages of this image; the others were unreadable."


async def test_a_damaged_picture_fails_with_its_reason() -> None:
    from app.services.parsing.interface import damaged_file_reason

    out = await _record_after(b"\x89PNG\r\n\x1a\n broken", FakeProvider())

    assert out["status"] == "FAILED"
    assert out["reason"] == damaged_file_reason("png")


# ----------------------------------------------------------------------------- hostile and awkward pictures


def _first_page(pdf: bytes) -> tuple[tuple[float, float], Image.Image]:
    document = pypdfium2.PdfDocument(pdf)
    try:
        page = document[0]
        return page.get_size(), page.render(scale=0.25).to_pil().convert("L")
    finally:
        document.close()


def _animated(frames: int, side: int, fmt: str = "WEBP") -> bytes:
    first, other = Image.new("RGB", (side, side), "white"), Image.new("RGB", (side, side), (250, 250, 250))
    out = io.BytesIO()
    extra = {"lossless": True} if fmt == "WEBP" else {}
    first.save(out, format=fmt, save_all=True, append_images=[other if i % 2 else first for i in range(1, frames)],
               duration=100, **extra)
    return out.getvalue()


@pytest.mark.parametrize(("fmt", "side", "budget"), [("WEBP", 7000, 50.0), ("PNG", 1000, 1.5), ("TIFF", 1000, 1.5)])
def test_a_many_frame_picture_stops_decoding_at_the_pixel_budget(fmt: str, side: int, budget: float) -> None:
    """A decompression bomb: a 1.5 KB WebP of 30 frames of 7000 x 7000 (each under the 50-megapixel cap, 1.5 gigapixels
    together) decodes only the frame that fits the whole picture's budget; the rest are not decoded, read or held.
    APNG and TIFF the same way, at a smaller size."""
    content = _animated(30, side, fmt)
    decoded = []
    real = images._ocr_ready

    def counted(picture: Any, max_ocr_mpixels: float) -> Any:  # noqa: ANN401
        decoded.append(picture.tell())
        return real(picture, max_ocr_mpixels)

    with patch.object(images, "_ocr_ready", counted):
        pdf, kept, skipped, count = images.frames_as_pdf(content, 300, budget)

    assert count == 30
    assert kept == [1] and decoded == [0]
    assert skipped == dict.fromkeys(range(2, 31), "pixel_budget")
    assert _page_count(pdf) == 1


async def test_a_picture_cut_at_the_pixel_budget_is_indexed_with_a_note() -> None:
    out = await _record_after(
        _animated(30, 1000), FakeProvider({1: "first frame text"}), ext="webp", limits=OcrLimits(max_page_mpixels=1.5),
    )

    assert out["status"] == "COMPLETED"
    assert out["record"]["indexingNote"] == (
        "Read the text of 1 of 30 pages of this image; the others were over the pixel limit for one picture "
        "(1.5 megapixels)."
    )


def test_a_transparent_picture_is_read_on_white() -> None:
    from PIL import ImageDraw

    for mode, background, ink in (("RGBA", (0, 0, 0, 0), (0, 0, 0, 255)), ("LA", (0, 0), (0, 255))):
        picture = Image.new(mode, (900, 200), background)
        ImageDraw.Draw(picture).text((20, 60), "INVOICE 4471", fill=ink, font_size=48)
        out = io.BytesIO()
        picture.save(out, format="PNG")
        pdf, *_ = images.frames_as_pdf(out.getvalue(), 300, 50.0)
        _size, page = _first_page(pdf)
        lo, hi = page.getextrema()
        assert sum(page.getdata()) / (page.width * page.height) > 200, mode  # white background
        assert lo < 128 < hi, mode  # dark text on it


@pytest.mark.parametrize("orientation", [6, 8, 3])
def test_a_picture_is_turned_upright_by_its_exif_orientation(orientation: int) -> None:
    upright = Image.new("RGB", (900, 200), "white")
    rotate = {6: Image.Transpose.ROTATE_90, 8: Image.Transpose.ROTATE_270, 3: Image.Transpose.ROTATE_180}[orientation]
    exif = Image.Exif()
    exif[0x0112] = orientation
    out = io.BytesIO()
    upright.transpose(rotate).save(out, format="JPEG", exif=exif.tobytes())

    pdf, *_ = images.frames_as_pdf(out.getvalue(), 300, 50.0)

    (width, height), _page = _first_page(pdf)
    assert width > height


def test_a_sixteen_bit_grey_picture_keeps_its_contrast() -> None:
    from PIL import ImageDraw

    picture = Image.new("I;16", (900, 200), 60000)
    ImageDraw.Draw(picture).text((20, 60), "INVOICE 4471", fill=20000, font_size=48)
    out = io.BytesIO()
    picture.save(out, format="PNG")

    pdf, *_ = images.frames_as_pdf(out.getvalue(), 300, 50.0)

    lo, hi = _first_page(pdf)[1].getextrema()
    assert hi - lo > 64


async def test_a_picture_too_wide_for_a_page_ends_empty_with_a_permanent_reason() -> None:
    from app.utils.user_errors import IMAGE_TOO_WIDE

    out = io.BytesIO()
    Image.new("L", (70_000, 40), 255).save(out, format="PNG")
    provider = FakeProvider({1: "x"})

    record = await _record_after(out.getvalue(), provider)

    assert (record["status"], record["reason"]) == ("EMPTY", IMAGE_TOO_WIDE)
    assert provider.asked == []


async def test_a_decompression_bomb_is_not_decoded_and_ends_too_large() -> None:
    out = io.BytesIO()
    Image.new("1", (20_000, 20_000), 1).save(out, format="PNG")  # 400 megapixels, a few hundred kilobytes
    provider = FakeProvider({1: "x"})

    record = await _record_after(out.getvalue(), provider)

    assert (record["status"], record["reason"]) == ("EMPTY", image_too_large_to_read(50.0))
    assert provider.asked == []


def test_the_bomb_check_is_what_refuses_it() -> None:
    out = io.BytesIO()
    Image.new("1", (20_000, 20_000), 1).save(out, format="PNG")

    with patch.object(images, "_ocr_ready", side_effect=AssertionError("decoded")):
        # the library's bomb check refuses it at open, and is caught
        assert images.frames_as_pdf(out.getvalue(), 300, 50.0) == (None, [], {1: "image_too_large"}, 1)
        # with that check off, the frame cap still refuses it from the header, not decoded
        with patch.object(Image, "MAX_IMAGE_PIXELS", None):
            assert images.frames_as_pdf(out.getvalue(), 300, 50.0) == (None, [], {1: "image_too_large"}, 1)


async def test_a_picture_is_converted_inside_an_ocr_slot() -> None:
    """The conversion decodes the frames, so it waits for a slot like the reading does."""
    order: list[str] = []
    real = images._document_slot

    def slot(limits: OcrLimits) -> Any:  # noqa: ANN401
        order.append("slot")
        return real(limits)

    async def worker(fn: Any, *args: Any, label: str, size: int) -> Any:  # noqa: ANN401
        order.append("convert")
        return fn(*args)

    with patch.object(images, "_document_slot", slot), patch.object(images, "_in_worker", new=worker):
        await images.read_image(image_png_text(), FakeProvider({1: "x"}), OcrLimits(), LOG)

    assert order == ["slot", "convert"]


def _budget_spent_after(frames: int) -> Any:  # noqa: ANN401
    """A ``resident_budget`` whose check turns true once ``frames`` checks have passed; records the size asked for."""
    asked: list[object] = []

    def budget(extra: object) -> Any:  # noqa: ANN401
        asked.append(extra)
        checks = iter(range(10**6))
        return lambda: next(checks) >= frames

    budget.asked = asked  # type: ignore[attr-defined]
    return budget


def test_frames_past_the_ocr_memory_budget_are_not_decoded() -> None:
    """The budget is resident growth checked between frames (``OCR_MEMORY_MB``), never an address-space limit."""
    budget = _budget_spent_after(1)
    decoded: list[int] = []
    real = images._ocr_ready

    def counted(picture: Any, max_ocr_mpixels: float) -> Any:  # noqa: ANN401
        decoded.append(picture.tell())
        return real(picture, max_ocr_mpixels)

    with patch("app.utils.process_hardening.resident_budget", budget), patch.object(images, "_ocr_ready", counted):
        pdf, kept, skipped, count = images.frames_as_pdf(_animated(4, 200), 300, 50.0, 9.0, 3 * 2**30)

    assert budget.asked == [3 * 2**30]  # type: ignore[attr-defined]
    assert (kept, decoded, count) == ([1], [0], 4)
    assert skipped == dict.fromkeys(range(2, 5), "memory_limit")
    assert _page_count(pdf) == 1


@pytest.mark.parametrize("error", [MemoryError(), RuntimeError("std::bad_alloc")], ids=["memory-error", "native"])
def test_a_frame_whose_allocation_fails_is_over_the_memory_limit_not_damaged(error: Exception) -> None:
    with patch.object(images, "_ocr_ready", side_effect=error):
        assert images.frames_as_pdf(_png(300, 200), 300, 50.0)[1:] == ([], {1: "memory_limit"}, 1)
    with patch.object(Image, "open", side_effect=MemoryError()):
        assert images.frames_as_pdf(_png(300, 200), 300, 50.0)[1:] == ([], {1: "memory_limit"}, 1)


def test_no_address_space_limit_is_set_while_converting() -> None:
    import resource

    seen: list[tuple[int, int]] = []
    real = images._ocr_ready

    def during(picture: Any, max_ocr_mpixels: float) -> Any:  # noqa: ANN401
        seen.append(resource.getrlimit(resource.RLIMIT_AS))
        return real(picture, max_ocr_mpixels)

    before = resource.getrlimit(resource.RLIMIT_AS)
    with patch.object(images, "_ocr_ready", during), \
         patch("app.utils.process_hardening.resident_budget", lambda _extra: lambda: False):
        images.frames_as_pdf(_png(300, 200), 300, 50.0, 9.0, 1)
    assert seen == [before]


def test_a_tiff_page_larger_than_the_one_before_it_is_checked_after_it_is_found() -> None:
    """Pages of a TIFF can differ in size: the budget is checked against the page itself once its header is read,
    not only against the size of the page before it."""
    small, large = Image.new("L", (500, 500), 255), Image.new("L", (1100, 1100), 255)
    out = io.BytesIO()
    small.save(out, format="TIFF", save_all=True, append_images=[large, small])

    pdf, kept, skipped, count = images.frames_as_pdf(out.getvalue(), 300, 1.3)

    assert (kept, skipped, count) == ([1], {2: "pixel_budget", 3: "pixel_budget"}, 3)


@pytest.mark.parametrize("fmt", ["PNG", "WEBP"])
def test_an_animated_picture_whose_frames_are_over_the_cap_decodes_none_of_them(fmt: str) -> None:
    """Its frames share one canvas: the first frame over the cap means every frame is, and seeking on would decode each
    frame to composite the next (12 frames of 10000 x 10000 took 16 s and a gigabyte this way)."""
    from PIL import PngImagePlugin, WebPImagePlugin

    plugin = PngImagePlugin.PngImageFile if fmt == "PNG" else WebPImagePlugin.WebPImageFile
    content = _animated(6, 400, fmt)
    seeks: list[int] = []
    real = plugin._seek

    def counted(self: Any, frame: int, *a: Any, **k: Any) -> Any:  # noqa: ANN401
        seeks.append(frame)
        return real(self, frame, *a, **k)

    with patch.object(plugin, "_seek", counted):
        pdf, kept, skipped, count = images.frames_as_pdf(content, 300, 0.1)

    assert (pdf, kept, count) == (None, [], 6)
    assert skipped == dict.fromkeys(range(1, 7), "image_too_large")
    assert [f for f in seeks if f > 0] == []


def test_a_tiff_page_over_the_cap_does_not_stop_the_smaller_pages_after_it() -> None:
    small, large = Image.new("L", (300, 300), 255), Image.new("L", (1200, 1200), 255)
    out = io.BytesIO()
    small.save(out, format="TIFF", save_all=True, append_images=[large, small])

    _pdf, kept, skipped, count = images.frames_as_pdf(out.getvalue(), 300, 1.0)

    assert (kept, skipped, count) == ([1, 3], {2: "image_too_large"}, 3)


def test_each_frame_is_scaled_to_the_ocr_raster_size() -> None:
    """The memory a conversion holds is the kept frames at this size, not at their own."""
    out = io.BytesIO()
    Image.new("RGB", (3000, 3000), "white").save(out, format="PNG")

    pdf, *_ = images.frames_as_pdf(out.getvalue(), 300, 50.0, 1.0)

    (width, height), _page = _first_page(pdf)
    # 1,000 x 1,000 pixels at the frame resolution (300 dpi) is 240 points a side; the unscaled frame is 720
    assert (round(width), round(height)) == (240, 240)


async def test_a_picture_over_the_memory_budget_ends_empty_saying_so() -> None:
    from app.utils.user_errors import IMAGE_TOO_LARGE_FOR_MEMORY

    provider = FakeProvider({1: "x"})
    with patch("app.utils.process_hardening.resident_budget", _budget_spent_after(0)):
        out = await _record_after(_png(400, 300), provider)

    assert (out["status"], out["reason"]) == ("EMPTY", IMAGE_TOO_LARGE_FOR_MEMORY)
    assert provider.asked == []


async def test_a_picture_stopped_by_its_page_limit_names_the_page_limit() -> None:
    """A two-page TIFF read up to one page, whose first page has no text: the page limit stopped it, not its size."""
    from app.utils.user_errors import image_over_its_caps

    out = await _record_after(image_tiff_multipage(), FakeProvider(), limits=OcrLimits(max_pages=1))

    assert out["status"] == "EMPTY"
    assert out["reason"] == image_over_its_caps({"page_cap"}, 50.0, 1)
    assert "limit is 1" in out["reason"] and "megapixels" not in out["reason"]


async def test_a_picture_on_a_container_that_holds_no_ocr_job_is_refused_and_makes_no_slots(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """The picture is refused before its engine loads, and no slot count is fixed: once the limit is raised, two
    documents are read at once. Its frames were never counted, so the log names no frame count."""
    from app.modules.ocr import pipeline

    fits = [0]
    monkeypatch.setattr(pipeline, "ocr_concurrency", lambda _setting: fits[0])
    provider = FakeProvider({1: "x"})

    with caplog.at_level(logging.INFO, logger=LOG.name):
        text = await images.read_image(image_png_text(), provider, OcrLimits(), LOG)

    assert (provider.asked, text.skipped) == ([], {1: "memory_limit"})
    line = logged_line(caplog.records, logging.INFO, "ocr.image")
    assert (line.refused, hasattr(line, "frames")) == ("memory_limit", False)  # type: ignore[attr-defined]
    fits[0] = 2
    async with asyncio.timeout(5):
        async with pipeline._ocr_slot(2) as first, pipeline._ocr_slot(2) as second:
            assert first and second


async def test_a_picture_beside_a_document_holding_its_memory_promise_is_not_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """1.5 GiB free, two slots: a document was admitted and promised the 1 GiB its engine does not hold yet. A
    picture's engine is the same: it is admitted as a document is, so it is refused, not read beside it."""
    import contextvars

    from app.modules.ocr import pipeline
    from tests.unit.modules.ocr.test_pipeline import _memory

    monkeypatch.setattr(pipeline, "ADMISSION_WAIT_S", 0.05)
    _memory(monkeypatch, [1536 << 20])
    admitted, picture_done = asyncio.Event(), asyncio.Event()

    async def document() -> bool:
        async with pipeline._document_slot(OcrLimits(max_concurrent=2)) as slot:
            ok = await slot.admit()
            admitted.set()
            await picture_done.wait()
        return ok

    holder = asyncio.get_running_loop().create_task(document(), context=contextvars.Context())
    await admitted.wait()
    provider = FakeProvider({1: "x"})
    try:
        read = await images.read_image(image_png_text(), provider, OcrLimits(max_concurrent=2), LOG)
    finally:
        picture_done.set()

    assert await holder
    assert (provider.asked, read.skipped) == ([], {1: "memory_limit"})
