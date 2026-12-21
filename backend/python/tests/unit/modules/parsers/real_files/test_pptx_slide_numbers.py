"""A PowerPoint citation names its slide: the indexing path stamps each block's slide from
Docling's page, which is the deck's 1-based slide index (an empty slide still counts)."""

from __future__ import annotations

import io
import logging

import pytest
from pptx import Presentation
from pptx.util import Inches

from app.modules.parsers.pdf.docling_processor import DoclingProcessor
from app.modules.parsers.pptx.pptx_parser import PPTXParser, mark_slides
from app.utils.chat_helpers import get_enhanced_metadata

pytestmark = [pytest.mark.real_docling, pytest.mark.timeout(180)]

# Slide 2 is left empty: a parser that skipped it would number slide 3 as 2.
SLIDES = ["Alpha fact one", None, "Gamma fact three", "Delta fact four"]


def _deck() -> bytes:
    deck = Presentation()
    for text in SLIDES:
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        if text:
            slide.shapes.add_textbox(Inches(1), Inches(1), Inches(6), Inches(1)).text_frame.text = text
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
    doc = PPTXParser().parse_binary(_deck())
    container = mark_slides(await DoclingProcessor(logging.getLogger(__name__), None).create_blocks(doc))
    block = next(b for b in container.blocks if b.data == "Gamma fact three")
    record = {"virtual_record_id": "v1", "id": "r1", "mime_type": "application/vnd.openxmlformats-officedocument.presentationml.presentation"}
    meta = get_enhanced_metadata(record, block.model_dump(), {"extension": "pptx"})
    assert meta["slideNumber"] == 3
    assert meta["pageNum"] == [3]
