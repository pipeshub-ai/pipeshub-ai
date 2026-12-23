"""A deck in a collection tells the model what the same deck attached to a chat tells it: each chart's numbers, and
which slide a text, a table or a note is on."""

from __future__ import annotations

import io
import logging
import re

import pytest
from docling_core.types.doc.document import DoclingDocument
from pptx import Presentation
from pptx.chart.data import CategoryChartData, XyChartData
from pptx.enum.chart import XL_CHART_TYPE
from pptx.util import Inches

from app.models.blocks import BlocksContainer, BlockType, GroupType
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
from app.utils.converters import docling_doc_to_blocks
from app.utils.render_budget import RenderBudget

pytestmark = [pytest.mark.real_docling, pytest.mark.timeout(180)]


def _add_chart(slide: object, kind: XL_CHART_TYPE, data: object, title: str | None = None) -> None:
    chart = slide.shapes.add_chart(kind, Inches(1), Inches(2), Inches(5), Inches(3), data).chart
    chart.has_title = title is not None
    if title:
        chart.chart_title.text_frame.text = title


def _bars(points: int) -> CategoryChartData:
    data = CategoryChartData()
    data.categories = [f"day {n}" for n in range(1, points + 1)]
    data.add_series("Units", range(1, points + 1))
    return data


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


SLIDE_3 = ("Category: Q1, Units: 14, Returns: 1", "Category: Q2, Units: 37", "Category: Q3, Units: 52, Returns: 2.5",
           "Units by quarter", "Speaker notes: the supplier leaves in June")
SLIDE_4 = ("Series: Runs, X: 1.5, Y: 20", "Series: Runs, X: 2.5, Y: 30")


async def test_the_collection_text_says_per_slide_what_the_attachment_text_says() -> None:
    attached = _by_slide(_read(presentation_to_blocks(_deck(), CAPS)))
    collection = _by_slide(_read(await _indexed(_deck())))
    assert list(collection) == list(attached) == [1, 2, 3, 4]
    for text in (attached, collection):
        assert [s for s in SLIDE_3 if s not in text[3]] == []
        assert [s for s in SLIDE_4 if s not in text[4]] == []
        assert not any(s in text[n] for n in (1, 2, 4) for s in SLIDE_3)


async def test_a_chart_is_indexed_as_a_table_under_its_title() -> None:
    container = await _indexed(_deck())
    first = container.block_groups[0]
    assert first.type is GroupType.TABLE
    assert first.data["column_headers"] == ["Category", "Units", "Returns"]
    assert first.data["table_summary"] == "Units by quarter\nChart data"
    assert first.citation_metadata.slide_number == 3
    # Nothing is left of the empty picture the chart was.
    assert not [b for b in container.blocks if b.type is BlockType.IMAGE]
    assert [b.index for b in container.blocks] == list(range(len(container.blocks)))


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

    whole = _by_slide(record_to_text(record))
    assert list(whole) == [1, 2, 3, 4]
    assert [s for s in SLIDE_3 if s not in whole[3] and s != "Units by quarter"] == []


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


async def test_a_chart_of_many_points_keeps_a_bounded_number_of_rows_and_says_so() -> None:
    deck = Presentation()
    _add_chart(deck.slides.add_slide(deck.slide_layouts[6]), XL_CHART_TYPE.LINE, _bars(800))
    container = await _indexed(_save(deck))
    assert len(container.blocks) == docling_doc_to_blocks.MAX_CHART_ROWS
    assert container.block_groups[0].data["table_summary"] == "Chart data, the first 500 of 800 rows"


async def test_a_deck_of_many_charts_stops_adding_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(docling_doc_to_blocks, "MAX_CHART_ROWS_PER_DOCUMENT", 25)
    deck = Presentation()
    for _ in range(4):
        _add_chart(deck.slides.add_slide(deck.slide_layouts[6]), XL_CHART_TYPE.LINE, _bars(10), "Trend")
    container = await _indexed(_save(deck))
    assert sum(b.type is BlockType.TABLE_ROW for b in container.blocks) == 25
    assert container.block_groups[2].data["table_summary"] == "Trend\nChart data, the first 5 of 10 rows"
    left_out = [b for b in container.blocks if b.data == "Chart series: Units (10 rows not included)"]
    assert [b.citation_metadata.slide_number for b in left_out] == [4]


async def test_a_word_chart_is_a_table_too_and_a_comment_is_not_a_speaker_note() -> None:
    """Word charts and comments reach the same converter: Docling reads both into the same places."""
    from docling.backend.utils.charts import build_chart_table
    from docling_core.types.doc.document import (
        ContentLayer,
        DocumentOrigin,
        PictureMeta,
        TabularChartMetaField,
    )
    from docling_core.types.doc.labels import DocItemLabel, GroupLabel

    for mimetype in ("application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                     "application/vnd.openxmlformats-officedocument.presentationml.presentation"):
        doc = DoclingDocument(name="report", origin=DocumentOrigin(mimetype=mimetype, binary_hash=1, filename="report"))
        # Neither the points nor the second series are named in the file.
        doc.add_picture().meta = PictureMeta(tabular_chart=TabularChartMetaField(
            chart_data=build_chart_table([], [("Units", ["14", "37"]), ("", ["1", "2"])]),
        ))
        comments = doc.add_group(label=GroupLabel.COMMENT_SECTION, content_layer=ContentLayer.NOTES)
        doc.add_text(DocItemLabel.TEXT, "please check", parent=comments, content_layer=ContentLayer.NOTES)
        blocks = (await DoclingProcessor(logging.getLogger(__name__), None).create_blocks(doc)).blocks
        assert [b.data if isinstance(b.data, str) else b.data["row_natural_language_text"] for b in blocks] == [
            "Point: 1, Units: 14, Series 2: 1", "Point: 2, Units: 37, Series 2: 2", "please check",
        ]
