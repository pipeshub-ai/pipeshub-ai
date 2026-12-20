"""Pages whose text is drawn as outlines inside a text-layer PDF are read with OCR, one page at a time."""
from __future__ import annotations

import io
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from reportlab.pdfgen import canvas

from app.modules.parsers.pdf import page_ocr
from app.modules.parsers.pdf.pdf_inspection import (
    DrawnContent,
    extract_pages,
    textless_pages,
)
from app.modules.parsers.pdf.pdfplumber_opencv_processor import (
    PDFPlumberOpenCVProcessor,
)
from tests.support.platform_event_capture import event_calls

OCR_MARKDOWN = "| Nature of business | Contributions receivable |\n| --- | --- |\n| Total | 32,903,605 |"
TEXT_LINE = "The quarterly report describes revenue, costs and the outlook for the coming year in detail."


def _draw_outlined_text(c: canvas.Canvas, x: float, y: float, glyphs: int = 12) -> None:
    """Glyph-like closed bezier outlines, 30 per glyph: what text converted to curves looks like."""
    for g in range(glyphs):
        for k in range(30):
            ox, oy = x + g * 14 + (k % 6) * 1.5, y + (k // 6) * 1.5
            p = c.beginPath()
            p.moveTo(ox, oy)
            p.curveTo(ox + 4, oy + 3, ox + 6, oy + 1, ox + 7, oy - 2)
            p.curveTo(ox + 5, oy - 5, ox + 2, oy - 4, ox, oy)
            c.drawPath(p, stroke=1, fill=0)


def _text_page(c: canvas.Canvas, lines: int = 12) -> None:
    for i in range(lines):
        c.drawString(72, 760 - i * 16, TEXT_LINE)
    c.showPage()


def make_pdf(pages: list[str], glyphs: int = 12) -> bytes:
    """Pages of 'text' (ordinary), 'outlined' (text as paths, a short footer) or 'blank'."""
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(612, 792))
    for kind in pages:
        if kind == "text":
            _text_page(c)
        elif kind == "outlined":
            c.drawString(72, 40, "Schedule footer, page 93")
            _draw_outlined_text(c, 72, 600, glyphs)
            c.showPage()
        else:
            c.showPage()
    c.save()
    return buf.getvalue()


@pytest.fixture
def pdf() -> bytes:
    return make_pdf(["text", "outlined", "text"])


def test_detector_picks_only_the_outlined_page(pdf: bytes) -> None:
    scan = textless_pages(pdf, 25)
    assert (scan.selected, scan.over_cap, scan.uninspectable, scan.counted) == ([2], [], [], True)


def test_detector_ignores_text_blank_and_ruled_pages() -> None:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(612, 792))
    for i in range(20):  # a ruled form with a short caption: a few lines, no heavy drawing
        c.line(72, 700 - i * 10, 500, 700 - i * 10)
    c.drawString(72, 40, "Form 7")
    c.showPage()
    c.showPage()  # blank
    _text_page(c)
    c.save()
    scan = textless_pages(buf.getvalue(), 25)
    assert (scan.selected, scan.over_cap) == ([], [])


def test_cap_keeps_the_pages_with_most_drawn_content_in_page_order() -> None:
    pdf = make_pdf(["outlined", "text", "outlined", "outlined"])
    scan = textless_pages(pdf, 2)
    assert len(scan.selected) + len(scan.over_cap) == 3
    assert scan.selected == sorted(scan.selected) and len(scan.selected) == 2
    assert not set(scan.selected) & set(scan.over_cap)


def test_extract_pages_keeps_requested_pages_in_order(pdf: bytes) -> None:
    import pypdfium2

    sub = pypdfium2.PdfDocument(extract_pages(pdf, [3, 2]))
    assert len(sub) == 2
    sub.close()


def _stub_handler(markdown: str = OCR_MARKDOWN) -> MagicMock:
    handler = MagicMock()

    async def process(content: bytes) -> dict:
        import pypdfium2

        n = len(pypdfium2.PdfDocument(content))
        return {"pages": [{"page_number": i + 1, "markdown": markdown} for i in range(n)]}

    handler.process_document = AsyncMock(side_effect=process)
    return handler


async def _parse(pdf: bytes) -> tuple[PDFPlumberOpenCVProcessor, list]:
    proc = PDFPlumberOpenCVProcessor(logger=logging.getLogger("t"), config=MagicMock())
    return proc, await proc.parse_document("x.pdf", pdf)


async def _read(pdf: bytes, config: object | None = None) -> tuple:
    """The page-OCR parse of *pdf*: the processor and what ``parse_document_with_page_ocr`` returned."""
    proc = PDFPlumberOpenCVProcessor(logger=logging.getLogger("t"), config=config or MagicMock())
    return proc, await proc.parse_document_with_page_ocr("x.pdf", pdf)


async def _texts(proc: PDFPlumberOpenCVProcessor, parsed, page: int) -> list[str]:
    container = await proc.create_blocks(parsed, skip_llm_enrichment=True)
    return [b.data for b in container.blocks if b.citation_metadata and b.citation_metadata.page_number == page]


@pytest.mark.asyncio
async def test_outlined_page_is_indexed_through_ocr(pdf: bytes) -> None:
    proc, parsed = await _parse(pdf)
    # Without the step the page holds no figure text at all (the bug).
    assert not any("32,903,605" in t for t in await _texts(proc, parsed, 2))
    handler = _stub_handler()
    with patch.object(page_ocr, "_vlm_ocr_handler", AsyncMock(return_value=handler)):
        read = await proc.parse_document_with_page_ocr("x.pdf", pdf)
    assert (read.ocr_pages, read.unread_pages, read.detection_failed) == ([2], [], False)
    assert any("32,903,605" in str(t) for t in await _texts(proc, read.pages, 2))
    handler.process_document.assert_awaited_once()


@pytest.mark.asyncio
async def test_text_pages_are_untouched_and_blocks_identical(pdf: bytes) -> None:
    proc, parsed = await _parse(pdf)
    before = await proc.create_blocks(parsed, skip_llm_enrichment=True)
    with patch.object(page_ocr, "_vlm_ocr_handler", AsyncMock(return_value=_stub_handler())):
        read = await proc.parse_document_with_page_ocr("x.pdf", pdf)
    after = await proc.create_blocks(read.pages, skip_llm_enrichment=True)

    def page_of(b: object) -> int:
        return b.citation_metadata.page_number

    for page in (1, 3):
        old = [b.model_dump(exclude={"id"}) for b in before.blocks if page_of(b) == page]
        new = [b.model_dump(exclude={"id"}) for b in after.blocks if page_of(b) == page]
        assert old and old == new
    # Block indices stay a running count and page order is kept.
    assert [b.index for b in after.blocks] == list(range(len(after.blocks)))
    assert [page_of(b) for b in after.blocks] == sorted(page_of(b) for b in after.blocks)


@pytest.mark.asyncio
async def test_text_only_document_makes_no_ocr_call() -> None:
    pdf = make_pdf(["text", "text"])
    factory = AsyncMock(return_value=_stub_handler())
    with patch.object(page_ocr, "_vlm_ocr_handler", factory):
        _, read = await _read(pdf)
    assert (read.ocr_pages, read.unread_pages, read.detection_failed) == ([], [], False)
    factory.assert_not_awaited()


@pytest.mark.asyncio
async def test_cap_is_respected_and_logged(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    pdf = make_pdf(["outlined"] * 4 + ["text"])
    monkeypatch.setenv(page_ocr.PAGE_OCR_MAX_PAGES_ENV, "2")
    handler = _stub_handler()
    with patch.object(page_ocr, "_vlm_ocr_handler", AsyncMock(return_value=handler)), caplog.at_level(logging.INFO):
        _, read = await _read(pdf)
    assert len(read.ocr_pages) == 2
    # The two pages the cap left out are named, so the record can say which pages were not read.
    assert len(read.unread_pages) == 2 and not set(read.unread_pages) & set(read.ocr_pages)
    import pypdfium2

    sent = handler.process_document.await_args.args[0]
    assert len(pypdfium2.PdfDocument(sent)) == 2
    assert any("cap" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_summary_line_logs_counts_not_page_lists(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    # A large textless PDF leaves every over-cap page unread: the summary line carries counts, never the page lists.
    pdf = make_pdf(["outlined"] * 4 + ["text"])
    monkeypatch.setenv(page_ocr.PAGE_OCR_MAX_PAGES_ENV, "2")
    with patch.object(page_ocr, "_vlm_ocr_handler", AsyncMock(return_value=_stub_handler())), caplog.at_level(logging.INFO):
        await _read(pdf)
    (line,) = [r for r in caplog.records if r.getMessage().startswith("Page OCR: read")]
    assert not hasattr(line, "ocr_pages") and not hasattr(line, "unread_pages")
    assert (line.ocr_page_count, line.textless_page_count, line.unread_page_count) == (2, 4, 2)
    fields = {k: v for k, v in vars(line).items() if k.endswith("_count")}
    assert all(isinstance(v, int) for v in fields.values())


@pytest.mark.asyncio
async def test_cap_zero_turns_the_step_off(monkeypatch: pytest.MonkeyPatch, pdf: bytes) -> None:
    monkeypatch.setenv(page_ocr.PAGE_OCR_MAX_PAGES_ENV, "0")
    factory = AsyncMock()
    from app.modules.parsers import parse_pool

    real_submit = parse_pool.submit
    labels: list[object] = []

    async def submit(*args: object, **kwargs: object) -> object:
        labels.append(kwargs.get("label"))
        return await real_submit(*args, **kwargs)

    with patch.object(page_ocr, "_vlm_ocr_handler", factory), patch.object(page_ocr.parse_pool, "submit", side_effect=submit):
        _, read = await _read(pdf)
    assert "page-ocr-detect" not in labels
    assert (read.ocr_pages, read.unread_pages) == ([], [])
    factory.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_provider_changes_nothing_and_logs_once(pdf: bytes, caplog: pytest.LogCaptureFixture) -> None:
    proc, parsed = await _parse(pdf)
    before = await proc.create_blocks(parsed, skip_llm_enrichment=True)
    config = MagicMock()
    config.get_config = AsyncMock(return_value={"ocr": [], "llm": []})
    with caplog.at_level(logging.INFO):
        _, read = await _read(pdf, config)
    assert (read.ocr_pages, read.unread_pages) == ([], [2])
    after = await proc.create_blocks(read.pages, skip_llm_enrichment=True)
    assert [b.data for b in before.blocks] == [b.data for b in after.blocks]
    assert sum("no VLM OCR provider" in r.getMessage() for r in caplog.records) == 1


@pytest.mark.asyncio
async def test_ocr_failure_keeps_the_pages(pdf: bytes) -> None:
    handler = MagicMock()
    handler.process_document = AsyncMock(side_effect=RuntimeError("model down"))
    with patch.object(page_ocr, "_vlm_ocr_handler", AsyncMock(return_value=handler)):
        _, read = await _read(pdf)
    assert (read.ocr_pages, read.unread_pages) == ([], [2])


@pytest.mark.asyncio
async def test_processor_route_indexes_the_outlined_page(pdf: bytes) -> None:
    """process_pdf_with_pdf_plumber hands the page's OCR text to indexing."""
    from tests.unit.events.test_processor_deep import _make_processor

    proc = _make_processor()
    proc.graph_provider.get_document = AsyncMock(return_value={"_key": "r1"})
    captured = SimpleNamespace()
    proc._convert_record = lambda r: captured
    proc._create_transform_context = MagicMock(return_value=MagicMock())
    with patch.object(page_ocr, "_vlm_ocr_handler", AsyncMock(return_value=_stub_handler())), \
         patch("app.events.processor.get_llm_for_role", AsyncMock(side_effect=RuntimeError("none"))), \
         patch("app.events.processor.IndexingPipeline") as pipeline:
        pipeline.return_value.apply = AsyncMock()
        async for _ in proc.process_pdf_with_pdf_plumber("x.pdf", "r1", pdf, "vr1"):
            pass
    texts = [str(b.data) for b in captured.block_containers.blocks]
    assert any("32,903,605" in t for t in texts)


def _chart_pdf() -> bytes:
    """A text document whose page 2 is a picture of a chart with its labels drawn as outlines."""
    from PIL import Image
    from reportlab.lib.utils import ImageReader

    picture = Image.new("RGB", (200, 120), (30, 90, 200))
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(612, 792))
    _text_page(c)
    c.drawImage(ImageReader(picture), 72, 500, width=300, height=180)
    _draw_outlined_text(c, 72, 400)
    c.showPage()
    _text_page(c)
    c.save()
    return buf.getvalue()


@pytest.mark.asyncio
async def test_pictures_on_an_ocr_page_stay_and_text_is_replaced() -> None:
    from app.models.blocks import BlockType

    pdf = _chart_pdf()
    proc, parsed = await _parse(pdf)
    before = await proc.create_blocks(parsed, skip_llm_enrichment=True)
    images_before = [b for b in before.blocks if b.type == BlockType.IMAGE and b.citation_metadata.page_number == 2]
    assert images_before, "the fixture must hold a picture on page 2"
    with patch.object(page_ocr, "_vlm_ocr_handler", AsyncMock(return_value=_stub_handler())):
        read = await proc.parse_document_with_page_ocr("x.pdf", pdf)
    assert read.ocr_pages == [2]
    after = await proc.create_blocks(read.pages, skip_llm_enrichment=True)
    page2 = [b for b in after.blocks if b.citation_metadata.page_number == 2]
    assert len([b for b in page2 if b.type == BlockType.IMAGE]) == len(images_before)
    assert any("32,903,605" in str(b.data) for b in page2 if b.type != BlockType.IMAGE)


def test_ocr_text_takes_the_place_of_the_first_replaced_region() -> None:
    from app.modules.parsers.pdf.opencv_layout_analyzer import (
        LayoutRegion,
        LayoutRegionType,
    )

    def region(kind: LayoutRegionType, text: str) -> LayoutRegion:
        return LayoutRegion(type=kind, bbox=(0, 0, 1, 1), text=text)

    img, tbl = LayoutRegionType.IMAGE, LayoutRegionType.TABLE
    txt = LayoutRegionType.TEXT
    old = [region(img, "i1"), region(txt, "a"), region(img, "i2"), region(tbl, "t"), region(txt, "b")]
    new = [region(txt, "OCR1"), region(txt, "OCR2")]
    assert [r.text for r in page_ocr._with_ocr_text(old, new)] == ["i1", "OCR1", "OCR2", "i2"]
    only_pictures = [region(img, "i1"), region(img, "i2")]
    assert [r.text for r in page_ocr._with_ocr_text(only_pictures, new)] == ["i1", "i2", "OCR1", "OCR2"]


def _fake_page(chars_drawn: int = 0, image_share: float = 0.0) -> DrawnContent:

    images = ((0.0, 0.0, 100 * image_share, 100.0),) if image_share else ()
    return DrawnContent(paths=chars_drawn, images=images, width=100.0, height=100.0)


def test_score_boundaries() -> None:
    from app.modules.parsers.pdf import pdf_inspection as pi

    score = pi.textless_page_score
    # Characters: the ceiling is exclusive.
    assert score(_fake_page(500), pi.TEXTLESS_PAGE_MAX_CHARS - 1) > 0
    assert score(_fake_page(500), pi.TEXTLESS_PAGE_MAX_CHARS) == 0
    assert score(_fake_page(0, 1.0), pi.TEXTLESS_PAGE_MAX_CHARS) == 0
    # Drawn objects: more than the floor.
    assert score(_fake_page(pi.TEXTLESS_PAGE_MIN_DRAWN), 10) == 0
    assert score(_fake_page(pi.TEXTLESS_PAGE_MIN_DRAWN + 1), 10) == pi.TEXTLESS_PAGE_MIN_DRAWN + 1
    # Image share: at the threshold counts, just under does not.
    assert score(_fake_page(0, 0.75), 10) > 0
    assert score(_fake_page(0, 0.74), 10) == 0
    assert score(_fake_page(0, 0.5), 10) == 0
    # A mostly-image page the share rule alone selects, however much it draws below the floor.
    assert score(_fake_page(5, 0.9), 0) > 0


def test_cap_keeps_the_highest_scoring_pages() -> None:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(612, 792))
    for glyphs in (8, 14, 10):  # page 2 draws the most, then page 3, then page 1
        c.drawString(72, 40, "Schedule footer")
        _draw_outlined_text(c, 72, 600, glyphs)
        c.showPage()
    c.save()
    one = textless_pages(buf.getvalue(), 1)
    assert (one.selected, one.over_cap) == ([2], [1, 3])
    two = textless_pages(buf.getvalue(), 2)
    assert (two.selected, two.over_cap) == ([2, 3], [1])


def test_a_text_page_with_a_full_page_picture_is_not_selected() -> None:
    from PIL import Image
    from reportlab.lib.utils import ImageReader

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(612, 792))
    c.drawImage(ImageReader(Image.new("RGB", (50, 50), (200, 200, 200))), 0, 0, width=612, height=792)
    for i in range(12):
        c.drawString(72, 760 - i * 16, TEXT_LINE)
    c.showPage()
    c.save()
    scan = textless_pages(buf.getvalue(), 25)
    assert (scan.selected, scan.over_cap) == ([], [])


def test_a_mostly_image_page_with_a_short_caption_is_selected() -> None:
    from PIL import Image
    from reportlab.lib.utils import ImageReader

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(612, 792))
    c.drawImage(ImageReader(Image.new("RGB", (50, 50), (200, 200, 200))), 0, 0, width=612, height=792)
    c.drawString(72, 40, "Fig 1")
    c.showPage()
    c.save()
    scan = textless_pages(buf.getvalue(), 25)
    assert (scan.selected, scan.over_cap) == ([1], [])


def test_overlapping_images_count_their_shared_area_once() -> None:
    from app.modules.parsers.pdf import pdf_inspection as pi

    half = (0.0, 0.0, 50.0, 100.0)
    twice = pi.DrawnContent(paths=0, images=(half, half), width=100.0, height=100.0)
    assert pi.textless_page_score(twice, 10) == 0
    # Images are clipped to the page: one bleeding past every edge covers the page once.
    bleed = (-50.0, -50.0, 150.0, 150.0)
    page = pi.DrawnContent(paths=0, images=(bleed, bleed), width=100.0, height=100.0)
    assert pi.textless_page_score(page, 10) == 1000
    assert pi.textless_page_score(_fake_page(0, 1.0), 10) == 1000


def _ocr_pages(paragraphs_of: list[list[str]]) -> list:
    from app.modules.parsers.pdf.layout_pages import ParsedPageData

    pages = []
    for n, paragraphs in enumerate(paragraphs_of, start=1):
        page = ParsedPageData(page_number=n, width=612.0, height=792.0, regions=[])
        page.regions = page_ocr.regions_from_markdown("\n\n".join(paragraphs), page)
        pages.append(page)
    return pages


def test_ocr_paragraphs_are_not_taken_for_margin_furniture() -> None:
    from app.modules.parsers.pdf.pdfplumber_opencv_processor import running_noise

    # Lone numbers at the start, middle and end of each page, and a short line on every page.
    pages = _ocr_pages([["2024", "Schedule of grants", str(125 + n * 7), "Totals by region", "48"] for n in range(6)])
    assert running_noise(pages) == set()
    # The OCR text keeps the page's box for citations.
    assert all(r.bbox == (0.0, 0.0, 612.0, 792.0) for p in pages for r in p.regions)


def test_printed_page_numbers_read_by_ocr_still_drop() -> None:
    from app.modules.parsers.pdf.pdfplumber_opencv_processor import running_noise

    pages = _ocr_pages([["Schedule of grants", f"Page {n + 10}"] for n in range(1, 5)])
    assert running_noise(pages) == {id(p.regions[-1]) for p in pages}


def test_parsed_page_numbers_in_the_margin_still_drop() -> None:
    from app.modules.parsers.pdf.layout_pages import ParsedPageData
    from app.modules.parsers.pdf.opencv_layout_analyzer import (
        LayoutRegion,
        LayoutRegionType,
    )
    from app.modules.parsers.pdf.pdfplumber_opencv_processor import running_noise

    footer = LayoutRegion(type=LayoutRegionType.TEXT, bbox=(50, 760, 300, 772), text="7")
    body = LayoutRegion(type=LayoutRegionType.TEXT, bbox=(50, 300, 300, 320), text="Revenue rose.")
    page = ParsedPageData(page_number=1, width=612.0, height=792.0, regions=[body, footer])
    assert running_noise([page]) == {id(footer)}


@pytest.mark.asyncio
async def test_unreadable_ai_settings_are_raised_for_a_retry(pdf: bytes) -> None:
    from app.exceptions.indexing_exceptions import AISettingsUnavailableError

    config = MagicMock()
    config.get_config = AsyncMock(side_effect=ConnectionError("store down"))
    with pytest.raises(AISettingsUnavailableError):
        await _read(pdf, config)
    handler = MagicMock()
    handler.process_document = AsyncMock(side_effect=AISettingsUnavailableError("store down"))
    with patch.object(page_ocr, "_vlm_ocr_handler", AsyncMock(return_value=handler)), \
         pytest.raises(AISettingsUnavailableError):
        await _read(pdf)


@pytest.mark.asyncio
async def test_no_multimodal_model_keeps_the_pages(pdf: bytes) -> None:
    from app.exceptions.indexing_exceptions import MultimodalModelNotConfiguredError

    handler = MagicMock()
    handler.process_document = AsyncMock(side_effect=MultimodalModelNotConfiguredError("none"))
    with patch.object(page_ocr, "_vlm_ocr_handler", AsyncMock(return_value=handler)):
        _, read = await _read(pdf)
    assert (read.ocr_pages, read.unread_pages) == ([], [2])


def _with_mediabox(content: bytes, x0: float, y0: float, x1: float, y1: float) -> bytes:
    """*content* with its one page's MediaBox moved to (x0, y0, x1, y1), rewritten by pdfium."""
    import re

    import pypdfium2

    moved = re.sub(rb"/MediaBox \[[^\]]*\]", f"/MediaBox [ {x0} {y0} {x1} {y1} ]".encode(), content)
    document = pypdfium2.PdfDocument(moved)
    out = io.BytesIO()
    document.save(out)
    document.close()
    return out.getvalue()


def _picture_page(origin: tuple[float, float], size: tuple[float, float], rotate: int = 0) -> bytes:
    """One page of *size* at *origin* covered by a picture, with a short caption."""
    from PIL import Image
    from reportlab.lib.utils import ImageReader

    buf = io.BytesIO()
    width, height = size
    c = canvas.Canvas(buf, pagesize=(origin[0] + width, origin[1] + height))
    c.setPageRotation(rotate)
    c.drawImage(ImageReader(Image.new("RGB", (50, 50), (200, 200, 200))), origin[0], origin[1], width=width, height=height)
    c.drawString(origin[0] + 20, origin[1] + 20, "Fig 1")
    c.showPage()
    c.save()
    return _with_mediabox(buf.getvalue(), origin[0], origin[1], origin[0] + width, origin[1] + height)


@pytest.mark.parametrize(
    ("origin", "rotate"), [((0, 0), 0), ((50, 0), 0), ((50, 40), 0), ((50, 40), 90), ((30, 60), 270)]
)
def test_a_full_page_picture_covers_the_page_whatever_the_mediabox_origin(origin, rotate) -> None:
    import pdfplumber

    from app.modules.parsers.pdf import pdf_inspection as pi

    content = _picture_page(origin, (300.0, 500.0), rotate)
    with pdfplumber.open(io.BytesIO(content)) as doc:
        assert pi.image_share(pi.drawn_content(doc.pages[0])) == pytest.approx(1.0, abs=0.002)
    assert textless_pages(content, 25).selected == [1]


def test_drawn_content_counts_what_pdfplumber_would_build(pdf: bytes) -> None:
    import pdfplumber

    from app.modules.parsers.pdf import pdf_inspection as pi

    for content in (pdf, _chart_pdf()):
        with pdfplumber.open(io.BytesIO(content)) as doc:
            for page in doc.pages:
                drawn = pi.drawn_content(page)
                assert drawn.paths == len(page.curves) + len(page.rects) + len(page.lines)
                assert len(drawn.images) == len(page.images)
                assert (drawn.width, drawn.height) == (float(page.width), float(page.height))


def test_page_selection_builds_no_layout_objects(pdf: bytes, monkeypatch: pytest.MonkeyPatch) -> None:
    """An outlined page holds hundreds of thousands of paths; building an object for each stalls the worker."""
    from pdfplumber.page import Page

    def refuse(self: Page) -> None:
        raise AssertionError("page selection must not build layout objects")

    for name in ("objects", "curves", "rects", "lines", "images", "layout"):
        monkeypatch.setattr(Page, name, property(refuse))
    assert textless_pages(pdf, 25).selected == [2]
    assert textless_pages(_chart_pdf(), 25).selected == [2]


def _admission_timeout() -> Exception:
    from app.services.messaging.consumer_concurrency import ParseAdmissionTimeout

    return ParseAdmissionTimeout("parsing", 30.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["page-ocr-detect", "page-ocr-extract"], ids=["detect", "extract"])
@pytest.mark.parametrize("make_error", ["abandoned", "admission"])
async def test_a_parse_that_was_not_admitted_is_raised_for_a_requeue(pdf: bytes, label: str, make_error: str) -> None:
    """Both parse calls run before parsing is reported complete: a page left empty would be indexed for good."""
    from app.modules.parsers import parse_pool

    error = parse_pool.ParseAbandonedError("gone") if make_error == "abandoned" else _admission_timeout()
    real_submit = parse_pool.submit

    async def submit(*args: object, **kwargs: object) -> object:
        if kwargs.get("label") == label:
            raise error
        return await real_submit(*args, **kwargs)

    with patch.object(page_ocr.parse_pool, "submit", side_effect=submit), \
         patch.object(page_ocr, "_vlm_ocr_handler", AsyncMock(return_value=_stub_handler())), \
         pytest.raises(type(error)):
        await _read(pdf)


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["page-ocr-detect", "page-ocr-extract"])
async def test_an_admission_timeout_leaves_the_processor_unwrapped(pdf: bytes, label: str) -> None:
    """The consumer hands a record back only for a bare RequeueWithoutAttempt; a DocumentProcessingError is final."""
    from app.modules.parsers import parse_pool
    from app.services.messaging.consumer_concurrency import ParseAdmissionTimeout
    from tests.unit.events.test_processor_deep import _make_processor

    proc = _make_processor()
    proc.graph_provider.get_document = AsyncMock(return_value={"_key": "r1"})
    real_submit = parse_pool.submit
    labels: list[object] = []

    async def submit(*args: object, **kwargs: object) -> object:
        labels.append(kwargs.get("label"))
        if kwargs.get("label") == label:
            raise _admission_timeout()
        return await real_submit(*args, **kwargs)

    with patch.object(page_ocr.parse_pool, "submit", side_effect=submit), \
         patch.object(page_ocr, "_vlm_ocr_handler", AsyncMock(return_value=_stub_handler())), \
         pytest.raises(ParseAdmissionTimeout) as raised:
        async for _ in proc.process_pdf_with_pdf_plumber("x.pdf", "r1", pdf, "vr1"):
            pass
    assert type(raised.value) is ParseAdmissionTimeout
    assert labels[-1] == label


LOCAL_VISION = {
    "provider": "openAICompatible", "isMultimodal": True, "isDefault": True, "locality": "local",
    "configuration": {"model": "gemma", "endpoint": "http://10.0.0.5:8080/v1"},
}


@pytest.mark.parametrize(("mode", "sent"), [("cpu", False), ("gpu_small", False), ("cloud", True), (None, True)])
async def test_private_modes_never_send_textless_pages_to_a_vision_model(
    pdf: bytes, mode: str | None, sent: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """In a Private mode the OCR route read these pages with its own provider before this step ran; this step
    sends nothing, even to a local multimodal model."""
    from app.core.org_context import for_org
    from tests.unit.modules.pipeline.ai_mode_support import FakeAiConfig, use_gate

    config = FakeAiConfig(mode)
    config.document = {**(config.document or {}), "llm": [LOCAL_VISION], "ocr": []}
    use_gate(config)
    handler = _stub_handler()
    built = MagicMock(return_value=handler)
    with patch.object(page_ocr, "OCRHandler", built), for_org("org-1", job="test"), caplog.at_level(logging.INFO):
        _, parsed = await _read(pdf, config)
    replaced = parsed.ocr_pages
    assert (built.call_count, handler.process_document.await_count) == ((1, 1) if sent else (0, 0))
    assert replaced == ([2] if sent else [])
    # Not read is said, never dropped: a parse that did not go through the OCR route keeps the page named.
    assert parsed.unread_pages == ([] if sent else [2])
    if not sent:
        assert any(r.getMessage() == "page_ocr.skipped" and getattr(r, "reason", "") == "ai_mode" for r in caplog.records)


async def test_an_undecidable_mode_sends_nothing(pdf: bytes) -> None:
    from app.ai_mode.errors import AiModeNotUnderstoodError
    from app.core.org_context import for_org
    from tests.unit.modules.pipeline.ai_mode_support import FakeAiConfig, use_gate

    config = FakeAiConfig("a-mode-from-the-future")
    config.document = {**(config.document or {}), "llm": [LOCAL_VISION], "ocr": []}
    use_gate(config)
    built = MagicMock(return_value=_stub_handler())
    with patch.object(page_ocr, "OCRHandler", built), for_org("org-1", job="test"), \
            pytest.raises(AiModeNotUnderstoodError):
        await _read(pdf, config)  # the admin's to fix, never a partial parse
    built.assert_not_called()


async def test_a_private_parse_after_the_ocr_route_names_no_page_unread(pdf: bytes) -> None:
    """Indexing ran the generic OCR route on the file first: it decided every page, so a short page it layered is not
    named unread again here."""
    from app.core.org_context import for_org
    from tests.unit.modules.pipeline.ai_mode_support import FakeAiConfig, use_gate

    config = FakeAiConfig("cpu")
    config.document = {**(config.document or {}), "llm": [LOCAL_VISION], "ocr": []}
    use_gate(config)
    proc = PDFPlumberOpenCVProcessor(logger=logging.getLogger("t"), config=config)
    with for_org("org-1", job="test"):
        parsed = await proc.parse_document_with_page_ocr("x.pdf", pdf, private_ocr_done=True)

    assert (parsed.ocr_pages, parsed.unread_pages) == ([], [])



async def test_a_page_with_two_causes_is_counted_once_under_the_first_in_the_priority_order() -> None:
    """``_UNREAD_CAUSES`` is the order of precedence: over_cap, unreadable, refused, no_model, error, uninspectable, whichever cause is noted first.
    ``apply`` notes over_cap, then uninspectable, then the handler's unreadable and refused pages, so a page that has the second of those and an
    earlier-ranked cause later (page 4: uninspectable, then unreadable) is what tells a ranking from "the first cause noted wins".
    Page 1 is over the cap and refused, page 2 unreadable and refused, page 3 refused alone, page 4 uninspectable and unreadable."""
    from app.modules.parsers.pdf.pdf_inspection import TextlessScan

    pages = [SimpleNamespace(page_number=n, regions=[]) for n in (1, 2, 3, 4)]
    handler = SimpleNamespace(process_document=AsyncMock(return_value={"pages": [], "unreadable_pages": [2, 4], "refused_pages": [1, 2, 3]}))
    plan = page_ocr.PageOcrPlan(
        scan=TextlessScan(selected=[1, 2, 3, 4], over_cap=[1], uninspectable=[4]), handler=handler, logger=logging.getLogger("t"),  # type: ignore[arg-type]
    )
    counted: list[str] = []
    with (
        patch.object(page_ocr.parse_pool, "submit", AsyncMock(return_value=b"subset")),
        event_calls("document.page.left_unread", "reason", to=counted.append),
    ):
        parsed = await plan.apply(b"%PDF", pages)  # type: ignore[arg-type]

    assert sorted(counted) == ["over_cap", "refused", "unreadable", "unreadable"]
    assert parsed.unread_pages == [1, 2, 3, 4]


@pytest.mark.asyncio
async def test_an_ocr_service_outage_is_raised_for_a_retry_not_indexed_as_unread(pdf: bytes) -> None:
    from app.modules.ocr.provider import OcrBackendError

    handler = MagicMock()
    handler.process_document = AsyncMock(side_effect=OcrBackendError("Azure Document Intelligence did not answer in time"))
    with patch.object(page_ocr, "_vlm_ocr_handler", AsyncMock(return_value=handler)), pytest.raises(OcrBackendError):
        await _read(pdf)


@pytest.mark.asyncio
async def test_an_ocr_provider_saved_without_its_credentials_refuses_the_record(pdf: bytes) -> None:
    from app.modules.parsers.pdf.ocr_resolution import OcrProviderMisconfiguredError

    with patch.object(page_ocr, "_vlm_ocr_handler", AsyncMock(side_effect=OcrProviderMisconfiguredError("set both"))), \
            pytest.raises(OcrProviderMisconfiguredError):
        await _read(pdf)


@pytest.mark.asyncio
async def test_a_mode_that_turned_private_after_the_plan_sends_nothing(pdf: bytes) -> None:
    from types import SimpleNamespace

    handler = _stub_handler()
    modes = [SimpleNamespace(private=False), SimpleNamespace(private=True)]
    with patch.object(page_ocr, "_vlm_ocr_handler", AsyncMock(return_value=handler)), \
            patch.object(page_ocr, "indexing_mode", AsyncMock(side_effect=modes)):
        _, read = await _read(pdf)
    assert handler.process_document.await_count == 0
    assert (read.ocr_pages, read.unread_pages) == ([], [2])


def _failure_lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage() == "page_ocr.all_pages_failed"]


@pytest.mark.asyncio
async def test_a_mode_that_turned_private_after_the_plan_is_no_ocr_failure(pdf: bytes, caplog: pytest.LogCaptureFixture) -> None:
    """Nothing was sent, so nothing failed: the pages are named unread and no failure line (an alert) is written."""
    handler = _stub_handler()
    modes = [SimpleNamespace(private=False), SimpleNamespace(private=True)]
    caplog.set_level(logging.INFO)
    with patch.object(page_ocr, "_vlm_ocr_handler", AsyncMock(return_value=handler)), \
            patch.object(page_ocr, "indexing_mode", AsyncMock(side_effect=modes)):
        _, read = await _read(pdf)
    assert read.unread_pages == [2]
    assert _failure_lines(caplog) == []


@pytest.mark.asyncio
async def test_an_ocr_endpoint_a_private_workspace_may_not_use_is_no_ocr_failure(
    pdf: bytes, caplog: pytest.LogCaptureFixture,
) -> None:
    """The provider's own check (the mode turned private after this step read it) sent nothing either."""
    from app.modules.ocr.provider import OcrEndpointNotLocalError

    handler = MagicMock()
    handler.process_document = AsyncMock(side_effect=OcrEndpointNotLocalError())
    caplog.set_level(logging.INFO)
    with patch.object(page_ocr, "_vlm_ocr_handler", AsyncMock(return_value=handler)):
        _, read = await _read(pdf)
    assert read.unread_pages == [2]
    assert _failure_lines(caplog) == []


@pytest.mark.asyncio
async def test_a_batch_the_ocr_provider_refuses_whole_refuses_the_record_with_its_reason(pdf: bytes) -> None:
    """More selected pages than the provider reads: the refusal and its reason reach the record, as for a scan."""
    from app.exceptions.indexing_exceptions import OcrRefusedError
    from app.utils.user_errors import FILE_TOO_LARGE, to_user_reason

    handler = MagicMock()
    handler.process_document = AsyncMock(side_effect=OcrRefusedError("too many pages", user_reason=FILE_TOO_LARGE))
    with patch.object(page_ocr, "_vlm_ocr_handler", AsyncMock(return_value=handler)), \
            pytest.raises(OcrRefusedError) as refused:
        await _read(pdf)
    assert to_user_reason(refused.value) == FILE_TOO_LARGE
