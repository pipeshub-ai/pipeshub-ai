"""A PowerPoint citation names its slide: the indexing path stamps each block's slide from
Docling's page, which is the deck's 1-based slide index (an empty slide still counts)."""

from __future__ import annotations

import io
import logging
import shutil
from typing import TYPE_CHECKING

import pytest
from pptx import Presentation
from pptx.util import Inches

from app.modules.parsers.pdf.docling_processor import DoclingProcessor
from app.modules.parsers.pptx.pptx_parser import (
    PPTXParser,
    mark_slides,
    mark_slides_of_deck,
)
from app.utils.chat_helpers import get_enhanced_metadata

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = [pytest.mark.real_docling, pytest.mark.timeout(180)]

# Slide 2 is left empty: a parser that skipped it would number slide 3 as 2.
SLIDES = ["Alpha fact one", None, "Gamma fact three", "Delta fact four"]


def _deck(slides: list[str | None] = SLIDES, hidden: frozenset[int] = frozenset()) -> bytes:
    deck = Presentation()
    for n, text in enumerate(slides, start=1):
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        if text:
            slide.shapes.add_textbox(Inches(1), Inches(1), Inches(6), Inches(1)).text_frame.text = text
        if n in hidden:
            slide._element.set("show", "0")
    buf = io.BytesIO()
    deck.save(buf)
    return buf.getvalue()


async def test_each_block_carries_the_slide_it_is_on() -> None:
    doc = PPTXParser().parse_binary(_deck())
    container = mark_slides(await DoclingProcessor(logging.getLogger(__name__), None).create_blocks(doc))
    on_slide = {b.data: b.citation_metadata.slide_number for b in container.blocks if isinstance(b.data, str)}
    expected = {text: n for n, text in enumerate(SLIDES, start=1) if text}
    assert {t: on_slide.get(t) for t in expected} == expected
    # The page stays the slide too: the preview is the deck converted to PDF, one page per slide.
    assert all(b.citation_metadata.page_number == b.citation_metadata.slide_number for b in container.blocks)


async def test_a_slide_citation_says_slide() -> None:
    # As the parsing service path does it: Docling's document as JSON, the deck known only by its origin.
    from docling_core.types.doc.document import DoclingDocument

    doc = DoclingDocument.model_validate_json(PPTXParser().parse_binary(_deck()).model_dump_json())
    container = mark_slides_of_deck(doc, await DoclingProcessor(logging.getLogger(__name__), None).create_blocks(doc))
    block = next(b for b in container.blocks if b.data == "Gamma fact three")
    record = {"virtual_record_id": "v1", "id": "r1", "mime_type": "application/vnd.openxmlformats-officedocument.presentationml.presentation"}
    meta = get_enhanced_metadata(record, block.model_dump(), {"extension": "pptx"})
    assert meta["slideNumber"] == 3
    assert meta["pageNum"] == [3]


@pytest.mark.skipif(shutil.which("soffice") is None, reason="LibreOffice is not installed on this host")
async def test_a_hidden_slide_keeps_every_slide_on_its_own_pdf_page(tmp_path: Path) -> None:
    """The preview is the deck converted to PDF and opened at page = slide. A hidden slide is still a slide to
    Docling, so the PDF must keep it too, or every later slide opens one page late."""
    import pypdfium2

    from app.utils.pdf_stream_conversion import libreoffice_to_pdf

    slides = ["Alpha one", "Bravo hidden two", None, "Delta four", "Echo five"]
    content = _deck(slides, hidden=frozenset({2}))
    container = mark_slides(
        await DoclingProcessor(logging.getLogger(__name__), None).create_blocks(PPTXParser().parse_binary(content))
    )
    on_slide = {b.data: b.citation_metadata.slide_number for b in container.blocks if isinstance(b.data, str)}
    assert on_slide == {"Alpha one": 1, "Bravo hidden two": 2, "Delta four": 4, "Echo five": 5}

    source = tmp_path / "deck.pptx"
    source.write_bytes(content)
    pdf = pypdfium2.PdfDocument(await libreoffice_to_pdf(str(source), str(tmp_path)))
    pages = [pdf[i].get_textpage().get_text_range().strip() for i in range(len(pdf))]
    assert len(pages) == len(slides)
    assert {text: pages[n - 1] for text, n in on_slide.items()} == {text: text for text in on_slide}
