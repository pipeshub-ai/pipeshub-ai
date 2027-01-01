"""A Word file's native charts, through the real Docling converter: their values are indexed as text that shows dates as
dates and every value beside its own X value or category, and a chart without values is noted as unread."""
from __future__ import annotations

import datetime as dt
import io
import logging

import pytest

from app.models.blocks import BlocksContainer, BlockType

pytestmark = [pytest.mark.real_docling, pytest.mark.timeout(180)]

_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_WP = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_C = "http://schemas.openxmlformats.org/drawingml/2006/chart"
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def _chart_xml(kind: str, data: object) -> bytes:
    from pptx.chart.xmlwriter import ChartXmlWriter
    from pptx.enum.chart import XL_CHART_TYPE

    return ChartXmlWriter(getattr(XL_CHART_TYPE, kind), data).xml.encode()


def _word_file(chart_xml: bytes) -> bytes:
    """A document with one paragraph and one inline native chart, as Word stores it."""
    import docx
    from docx.opc.constants import CONTENT_TYPE, RELATIONSHIP_TYPE
    from docx.opc.packuri import PackURI
    from docx.opc.part import Part
    from docx.oxml import parse_xml

    document = docx.Document()
    document.add_paragraph("Before the chart.")
    part = Part(PackURI("/word/charts/chart1.xml"), CONTENT_TYPE.DML_CHART, chart_xml, document.part.package)
    rel = document.part.relate_to(part, RELATIONSHIP_TYPE.CHART)
    document.add_paragraph().add_run()._r.append(parse_xml(
        f'<w:drawing xmlns:w="{_W}" xmlns:wp="{_WP}" xmlns:a="{_A}"><wp:inline distT="0" distB="0" distL="0" distR="0">'
        '<wp:extent cx="5000000" cy="3000000"/><wp:docPr id="1" name="Chart 1"/><wp:cNvGraphicFramePr/>'
        f'<a:graphic><a:graphicData uri="{_C}"><c:chart xmlns:c="{_C}" xmlns:r="{_R}" r:id="{rel}"/></a:graphicData>'
        "</a:graphic></wp:inline></w:drawing>"
    ))
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


async def _indexed(chart_xml: bytes) -> tuple[str, bool]:
    """(the chart's indexed text, whether the record is noted)."""
    from app.modules.parsers.pdf.docling_processor import DoclingProcessor
    from app.modules.parsers.unread_pictures import note_for_unread_pictures

    processor = DoclingProcessor(logging.getLogger(__name__), None)
    doc = await processor.parse_document("report.docx", _word_file(chart_xml))
    container: BlocksContainer = await processor.create_blocks(doc)
    assert any(block.type == BlockType.IMAGE for block in container.blocks), "Docling did not see the chart"
    text = "\n".join(b.data for b in container.blocks if b.type == BlockType.TEXT and b.data.startswith("Chart"))
    return text, note_for_unread_pictures(container, doc) is not None


def _xy_xml(kind: str, series: dict[str, list[tuple[float, float]]]) -> bytes:
    from pptx.chart.data import BubbleChartData, XyChartData

    data = BubbleChartData() if kind == "BUBBLE" else XyChartData()
    for name, points in series.items():
        added = data.add_series(name)
        for x, y in points:
            added.add_data_point(x, y, *([5] if kind == "BUBBLE" else []))
    return _chart_xml(kind, data)


async def test_date_categories_are_indexed_as_dates() -> None:
    from pptx.chart.data import CategoryChartData

    data = CategoryChartData()
    data.categories = [dt.date(2024, 1, 1), dt.date(2024, 2, 1)]
    data.add_series("Sales", (4.5, 2.5))
    text, noted = await _indexed(_chart_xml("LINE", data))

    assert "| 2024-01-01 | 4.5 |" in text
    assert "| 2024-02-01 | 2.5 |" in text
    assert "45292" not in text
    assert not noted


async def test_number_categories_stay_numbers() -> None:
    from pptx.chart.data import CategoryChartData

    data = CategoryChartData()
    data.categories = [45292, 45293]
    data.add_series("Sales", (4.5, 2.5))
    text, _ = await _indexed(_chart_xml("LINE", data))

    assert "45292" in text
    assert "2024-01-01" not in text


@pytest.mark.parametrize(("kind", "rows"), [
    ("XY_SCATTER", ["| A | 1 | 3 |", "| A | 2 | 4 |", "| B | 10 | 30 |", "| B | 20 | 40 |"]),
    ("BUBBLE", ["| A | 1 | 3 | 5 |", "| A | 2 | 4 | 5 |", "| B | 10 | 30 | 5 |", "| B | 20 | 40 | 5 |"]),
])
async def test_each_series_keeps_its_own_x_values(kind: str, rows: list[str]) -> None:
    text, noted = await _indexed(_xy_xml(kind, {"A": [(1, 3), (2, 4)], "B": [(10, 30), (20, 40)]}))
    assert [row for row in rows if row not in text] == []
    assert not noted


def _sales(categories: list[str] | None = None) -> object:
    from pptx.chart.data import CategoryChartData

    data = CategoryChartData()
    data.categories = categories or ["North", "South"]
    data.add_series("Sales", (4.5, 2.5))
    return data


async def test_a_label_that_looks_like_a_number_is_kept_as_written() -> None:
    text, _ = await _indexed(_chart_xml("COLUMN_CLUSTERED", _sales(["00123", "1e3"])))
    assert "| 00123 | 4.5 |" in text
    assert "| 1e3 | 2.5 |" in text


async def test_multi_level_categories_keep_every_level() -> None:
    from pptx.chart.data import CategoryChartData

    data = CategoryChartData()
    north = data.add_category("North")
    north.add_sub_category("Q1")
    north.add_sub_category("Q2")
    data.add_series("Sales", (4.5, 2.5))
    text, noted = await _indexed(_chart_xml("COLUMN_CLUSTERED", data))
    assert "| North / Q1 | 4.5 |" in text
    assert "| North / Q2 | 2.5 |" in text
    assert not noted


async def test_the_text_names_the_chart() -> None:
    title = (
        '<c:title><c:tx><c:rich><a:bodyPr/><a:p><a:r><a:t>Sales by region</a:t></a:r></a:p></c:rich></c:tx></c:title>'
        '<c:autoTitleDeleted val="0"/>'
    ).encode()
    xml = _chart_xml("COLUMN_CLUSTERED", _sales())
    assert xml.count(b'<c:autoTitleDeleted val="0"/>') == 1
    text, _ = await _indexed(xml.replace(b'<c:autoTitleDeleted val="0"/>', title))
    assert text.startswith("Chart: Sales by region (column clustered)\n")


@pytest.mark.parametrize(("axis_hidden", "own_table"), [(False, True), (True, False)], ids=["shown", "hidden"])
async def test_a_second_plot_keeps_the_categories_it_is_drawn_against(axis_hidden: bool, own_table: bool) -> None:
    """A combined chart: a line on a secondary category axis with other labels."""
    from lxml import etree

    root = etree.fromstring(_chart_xml("COLUMN_CLUSTERED", _sales()))
    line = etree.fromstring(_chart_xml("LINE", _sales(["Mon", "Tue"])))
    area, other = (r.find(f".//{{{_C}}}plotArea") for r in (root, line))
    added = other.find(f"{{{_C}}}lineChart")
    area.find(f"{{{_C}}}barChart").addnext(added)
    for axis in [a for a in other if a.tag in (f"{{{_C}}}catAx", f"{{{_C}}}dateAx", f"{{{_C}}}valAx")]:
        area.append(axis)
        if axis.tag != f"{{{_C}}}valAx":
            axis.find(f"{{{_C}}}delete").set("val", "1" if axis_hidden else "0")
    for k, element in enumerate([*added.iter(f"{{{_C}}}axId"), *list(area)[-2].iter(f"{{{_C}}}axId", f"{{{_C}}}crossAx"),
                                 *list(area)[-1].iter(f"{{{_C}}}axId", f"{{{_C}}}crossAx")]):
        element.set("val", ["91", "92", "91", "92", "92", "91"][k])
    text, _ = await _indexed(etree.tostring(root))
    assert ("| Mon | 4.5 |" in text) is own_table
    assert ("| North | 4.5 | 4.5 |" in text) is not own_table


async def test_a_chart_without_values_is_noted() -> None:
    import re

    xml = re.sub(rb"<c:val>.*?</c:val>", b"", _chart_xml("COLUMN_CLUSTERED", _sales()), flags=re.S)
    assert await _indexed(xml) == ("", True)


async def test_a_malformed_chart_is_noted_and_the_document_is_still_read() -> None:
    assert await _indexed(b"<not-a-chart") == ("", True)
