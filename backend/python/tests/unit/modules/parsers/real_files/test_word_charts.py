"""A Word file's native charts, through the real Docling converter: dates are indexed as dates, and an XY chart whose
series have their own X values is noted as unread, never indexed with a value beside another series' X."""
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
    return text, note_for_unread_pictures(container) is not None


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


@pytest.mark.parametrize("kind", ["XY_SCATTER", "BUBBLE"])
async def test_series_with_their_own_x_values_are_noted_not_mispaired(kind: str) -> None:
    text, noted = await _indexed(_xy_xml(kind, {"A": [(1, 3), (2, 4)], "B": [(10, 30), (20, 40)]}))
    assert text == ""
    assert noted


async def test_series_sharing_their_x_values_are_indexed() -> None:
    text, noted = await _indexed(_xy_xml("XY_SCATTER", {"A": [(1.5, 3.5), (2.5, 4.5)], "B": [(1.5, 30.5), (2.5, 40.5)]}))
    assert "| 1.5 | 3.5 | 30.5 |" in text
    assert "| 2.5 | 4.5 | 40.5 |" in text
    assert not noted


def test_a_malformed_chart_part_is_left_as_it_is() -> None:
    import docx

    from app.modules.parsers.word_charts import prepare_charts

    package = docx.Document(io.BytesIO(_word_file(b"<not-a-chart"))).part.package
    prepare_charts(package)
    assert [part.blob for part in package.iter_parts() if str(part.partname).startswith("/word/charts/")] == [b"<not-a-chart"]
