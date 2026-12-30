"""A deck in a collection tells the model what the same deck attached to a chat tells it: each chart's numbers, and
which slide a text, a table or a note is on."""

from __future__ import annotations

import io
import logging
import re
from typing import TYPE_CHECKING

import pytest
from docling_core.types.doc.document import DoclingDocument
from pptx import Presentation
from pptx.chart.data import CategoryChartData, XyChartData
from pptx.enum.chart import XL_CHART_TYPE
from pptx.util import Inches

from app.models.blocks import CitationMetadata
from app.modules.parsers.pdf.docling_processor import (
    DoclingProcessor,
    _parse_document_in_worker,
)
from app.modules.parsers.pptx.chat_presentation import presentation_to_blocks
from app.modules.parsers.pptx.pptx_parser import mark_slides_of_deck
from app.services.chat_attachments.presentations import CAPS
from app.utils.chat_helpers import (
    build_message_content_array,
    get_enhanced_metadata,
    record_to_message_content,
    record_to_text,
)
from app.utils.render_budget import RenderBudget

if TYPE_CHECKING:
    from app.models.blocks import BlocksContainer

pytestmark = [pytest.mark.real_docling, pytest.mark.timeout(180)]


def _add_chart(slide: object, kind: XL_CHART_TYPE, data: object, title: str | None = None) -> None:
    chart = slide.shapes.add_chart(kind, Inches(1), Inches(2), Inches(5), Inches(3), data).chart
    chart.has_title = title is not None
    if title:
        chart.chart_title.text_frame.text = title


def _save(deck: object) -> bytes:
    out = io.BytesIO()
    deck.save(out)
    return out.getvalue()


def _deck() -> bytes:
    deck = Presentation()
    slides = [deck.slides.add_slide(deck.slide_layouts[5]) for _ in range(4)]
    for slide, title in zip(slides, ("Opening", "Team", "Results", "Outlook"), strict=True):
        slide.shapes.title.text = title
    data = CategoryChartData()
    data.categories = ["Q1", "Q2", "Q3"]
    data.add_series("Units", (14, 37, 52))
    data.add_series("Returns", (1, None, 2.5))
    _add_chart(slides[2], XL_CHART_TYPE.COLUMN_CLUSTERED, data, "Units by quarter")
    slides[2].notes_slide.notes_text_frame.text = "the supplier leaves in June"
    points = XyChartData()
    runs = points.add_series("Runs")
    runs.add_data_point(1.5, 20)
    runs.add_data_point(2.5, 30)
    _add_chart(slides[3], XL_CHART_TYPE.XY_SCATTER, points)
    return _save(deck)


async def _indexed(content: bytes) -> BlocksContainer:
    # As both indexing paths do it: Docling's document as JSON, then blocks.
    doc = DoclingDocument.model_validate_json(_parse_document_in_worker("deck.pptx", content))
    return mark_slides_of_deck(doc, await DoclingProcessor(logging.getLogger(__name__), None).create_blocks(doc))


def _record(container: BlocksContainer) -> dict:
    return {"id": "r1", "virtual_record_id": "v1", "frontend_url": "https://app.example.com",
            "context_metadata": "Name: deck", "block_containers": container.model_dump(mode="json")}


def _read(container: BlocksContainer, **kwargs: object) -> str:
    content, _ = record_to_message_content(_record(container), **kwargs)
    return "".join(part["text"] for part in content if part["type"] == "text")


def _by_slide(text: str) -> dict[int, str]:
    parts = re.split(r"Slide (\d+):", text)
    return {int(number): body for number, body in zip(parts[1::2], parts[2::2], strict=True)}


NOTES = "Speaker notes: the supplier leaves in June"
# The attachment writes a chart as table rows, the collection as one text with a table in it.
ATTACHED = {3: ("Units by quarter", "Category: Q1, Units: 14, Returns: 1", "Category: Q3, Units: 52, Returns: 2.5", NOTES),
            4: ("Series: Runs, X: 1.5, Y: 20", "Series: Runs, X: 2.5, Y: 30")}
COLLECTION = {3: ("Units by quarter", "| Category | Units | Returns |", "| Q1 | 14 | 1", "| Q3 | 52 | 2.5 |", NOTES),
              4: ("| 1.5 | 20 |", "| 2.5 | 30 |")}


def _on_their_slide(slides: dict[int, str], expected: dict[int, tuple[str, ...]]) -> None:
    assert list(slides) == [1, 2, 3, 4]
    for number, texts in expected.items():
        for text in texts:
            assert [n for n, body in slides.items() if text in body] == [number], text


async def test_the_collection_text_says_per_slide_what_the_attachment_text_says() -> None:
    _on_their_slide(_by_slide(_read(presentation_to_blocks(_deck(), CAPS))), ATTACHED)
    _on_their_slide(_by_slide(_read(await _indexed(_deck()))), COLLECTION)


async def test_search_results_and_the_content_endpoint_name_the_slide() -> None:
    record = _record(await _indexed(_deck()))
    hits = [
        {"virtual_record_id": "v1", "block_index": b["index"], "block_type": "text", "content": b["data"],
         "metadata": get_enhanced_metadata(record, b, {})}
        for b in record["block_containers"]["blocks"] if b["type"] == "text"
    ]
    records, _ = build_message_content_array(hits, {"v1": record})
    found = _by_slide("".join(part["text"] for part in records[0]))
    assert "Speaker notes: the supplier leaves in June" in found[3]
    assert "Outlook" in found[4]

    _on_their_slide(_by_slide(record_to_text(record)), COLLECTION)


async def test_a_deck_read_in_parts_names_the_slide_in_each_part_and_stays_in_its_budget() -> None:
    deck = Presentation()
    for n in range(1, 41):
        slide = deck.slides.add_slide(deck.slide_layouts[5])
        slide.shapes.title.text = f"Title {n}"
        slide.notes_slide.notes_text_frame.text = f"note of slide {n}"
    container = await _indexed(_save(deck))
    start, seen = 0, {}
    for _ in range(60):
        budget = RenderBudget(max_chars=900, max_blocks=None)
        text = _read(container, start_block=start, budget=budget)
        assert len(text) <= 900
        for number, body in _by_slide(text).items():
            seen[number] = seen.get(number, "") + body
        start = budget.outcome("r1").stopped_at_block
        if start is None:
            break
    assert start is None
    assert all(f"Title {n}\n" in seen[n] and f"note of slide {n}\n" in seen[n] for n in range(1, 41))


async def test_a_short_first_block_keeps_its_slide_line_in_a_small_budget() -> None:
    deck = Presentation()
    deck.slides.add_slide(deck.slide_layouts[5]).shapes.title.text = "Go"
    container = await _indexed(_save(deck))

    def read(chars: int) -> str:
        return _read(container, budget=RenderBudget(max_chars=chars, max_blocks=None))

    fits = next(chars for chars in range(1, 1000) if "Go" in read(chars))
    assert "Slide 1:" in read(fits + 2 * len("Slide 1:\n"))


async def test_a_clipped_first_table_leaves_out_its_slide_line_rather_than_pass_its_budget() -> None:
    deck, chart = Presentation(), CategoryChartData()
    chart.categories = ["Q1"]
    chart.add_series("U", (1,))
    _add_chart(deck.slides.add_slide(deck.slide_layouts[6]), XL_CHART_TYPE.COLUMN_CLUSTERED, chart)
    container = presentation_to_blocks(_save(deck), CAPS)
    row = next(b for b in container.blocks if b.type == "table_row")

    def lengths(slide: int | None) -> dict[int, int]:
        row.citation_metadata = CitationMetadata(slide_number=slide)
        return {chars: len(_read(container, start_block=row.index, budget=RenderBudget(max_chars=chars, max_blocks=None)))
                for chars in range(600)}

    plain, named = lengths(None), lengths(1)
    assert plain != named
    assert [c for c in plain if plain[c] <= c < named[c]] == []


async def test_a_comment_is_not_a_speaker_note() -> None:
    from docling_core.types.doc.document import ContentLayer, DocumentOrigin
    from docling_core.types.doc.labels import DocItemLabel, GroupLabel

    for mimetype in ("application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                     "application/vnd.openxmlformats-officedocument.presentationml.presentation"):
        doc = DoclingDocument(name="report", origin=DocumentOrigin(mimetype=mimetype, binary_hash=1, filename="report"))
        comments = doc.add_group(label=GroupLabel.COMMENT_SECTION, content_layer=ContentLayer.NOTES)
        doc.add_text(DocItemLabel.TEXT, "please check", parent=comments, content_layer=ContentLayer.NOTES)
        blocks = (await DoclingProcessor(logging.getLogger(__name__), None).create_blocks(doc)).blocks
        assert [b.data for b in blocks] == ["please check"]
