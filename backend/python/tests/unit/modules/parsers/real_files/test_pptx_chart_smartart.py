"""A deck's chart data and SmartArt text become indexed, citable text at their slide.

Each deck is built with python-pptx and goes through the indexing path's own conversion (``_parse_document_in_worker``,
the Docling converter ``_build_converter`` makes), the blocks converter and the slide stamp. A chart becomes one text
block holding its type, title, axis titles and a table of its values as the slide shows them (number format applied,
the parent level of multi-level categories kept, X values of XY charts); its image block stays for previews. A
SmartArt diagram becomes one text block listing its nodes in tree order. Neither goes through table enrichment, so no
model rewrites a value.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import io
import logging

import pytest

from app.models.blocks import BlocksContainer, BlockType

pytestmark = [pytest.mark.real_docling, pytest.mark.timeout(180)]

_DGM = "http://schemas.openxmlformats.org/drawingml/2006/diagram"
_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_P = "http://schemas.openxmlformats.org/presentationml/2006/main"
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


# -- deck builders -----------------------------------------------------------------------------------------------------

def _inches(n: float) -> int:
    from pptx.util import Inches

    return Inches(n)


def _slide(deck: object, title: str) -> object:
    slide = deck.slides.add_slide(deck.slide_layouts[5])  # type: ignore[attr-defined]
    slide.shapes.title.text = title
    return slide


def _chart(shapes: object, kind: str, data: object, title: str | None = None) -> object:
    from pptx.enum.chart import XL_CHART_TYPE

    chart = shapes.add_chart(  # type: ignore[attr-defined]
        getattr(XL_CHART_TYPE, kind), _inches(1), _inches(1.5), _inches(6), _inches(4), data
    ).chart
    if title is not None:
        chart.has_title = True
        chart.chart_title.text_frame.text = title
    else:
        chart.has_title = False
    return chart


def _save(deck: object) -> bytes:
    out = io.BytesIO()
    deck.save(out)  # type: ignore[attr-defined]
    return out.getvalue()


def _point(model_id: str, text: str | None = None, kind: str | None = None) -> str:
    kind_attr = f' type="{kind}"' if kind else ""
    body = (
        f"<dgm:t><a:bodyPr/><a:lstStyle/><a:p><a:r><a:t>{text}</a:t></a:r></a:p></dgm:t>"
        if text is not None else "<dgm:t><a:bodyPr/><a:lstStyle/><a:p><a:endParaRPr/></a:p></dgm:t>"
    )
    return f'<dgm:pt modelId="{model_id}"{kind_attr}><dgm:prSet/><dgm:spPr/>{body}</dgm:pt>'


def _cxn(model_id: str, src: str, dest: str, order: int, kind: str | None = None) -> str:
    kind_attr = f' type="{kind}"' if kind else ""
    return f'<dgm:cxn modelId="{model_id}"{kind_attr} srcId="{src}" destId="{dest}" srcOrd="{order}" destOrd="0"/>'


def _diagram(
    deck: object, shapes: object, slide: object, points: str, connections: str = "", *,
    hidden: bool = False, data_xml: bytes | None = None, missing_part: bool = False, left: float = 1,
) -> None:
    """A SmartArt graphic frame whose data part holds *points* and *connections*, as PowerPoint writes it."""
    from lxml import etree
    from pptx.opc.constants import RELATIONSHIP_TYPE
    from pptx.opc.package import Part

    if data_xml is None:
        data_xml = (
            f'<dgm:dataModel xmlns:dgm="{_DGM}" xmlns:a="{_A}"><dgm:ptLst>{points}</dgm:ptLst>'
            f"<dgm:cxnLst>{connections}</dgm:cxnLst><dgm:bg/><dgm:whole/></dgm:dataModel>"
        ).encode()
    package = deck.part.package  # type: ignore[attr-defined]
    part = Part(
        package.next_partname("/ppt/diagrams/data%d.xml"),
        "application/vnd.openxmlformats-officedocument.drawingml.diagramData+xml",
        package,
        data_xml,
    )
    rel = "rId999" if missing_part else slide.part.relate_to(part, RELATIONSHIP_TYPE.DIAGRAM_DATA)  # type: ignore[attr-defined]
    hidden_attr = ' hidden="1"' if hidden else ""
    frame = (
        f'<p:graphicFrame xmlns:p="{_P}" xmlns:a="{_A}" xmlns:r="{_R}">'
        f'<p:nvGraphicFramePr><p:cNvPr id="{900 + len(shapes._spTree)}" name="Diagram"{hidden_attr}/>'  # type: ignore[attr-defined]
        "<p:cNvGraphicFramePr/><p:nvPr/></p:nvGraphicFramePr>"
        f'<p:xfrm><a:off x="{_inches(left)}" y="{_inches(2)}"/><a:ext cx="{_inches(4)}" cy="{_inches(3)}"/></p:xfrm>'
        f'<a:graphic><a:graphicData uri="{_DGM}"><dgm:relIds xmlns:dgm="{_DGM}" '
        f'r:dm="{rel}" r:lo="{rel}" r:qs="{rel}" r:cs="{rel}"/></a:graphicData></a:graphic></p:graphicFrame>'
    )
    shapes._spTree.append(etree.fromstring(frame))  # type: ignore[attr-defined]


def _hierarchy(deck: object, shapes: object, slide: object, prefix: str = "", **kwargs: object) -> None:
    """An org chart three levels deep. The point and connection lists are out of reading order, and carry the
    presentation and transition points PowerPoint adds (their text, if any, is not the diagram's)."""
    p = prefix
    points = "".join([
        _point("t1", "TEAM-A" + p),
        _point("v2", "VP-SALES" + p),
        _point("d0", kind="doc"),
        _point("pres1", "PRES-NOISE", kind="pres"),
        _point("t3", "TEAM-C" + p),
        _point("root", "CEO-ROOT" + p),
        _point("pt1", "TRANS-NOISE", kind="parTrans"),
        _point("st1", "TRANS-NOISE", kind="sibTrans"),
        _point("v1", "VP-OPS" + p),
        _point("t2", "TEAM-B" + p),
    ])
    connections = "".join([
        _cxn("c5", "v2", "t3", 0),
        _cxn("c3", "v1", "t2", 1),
        _cxn("c1", "root", "v1", 0),
        _cxn("c0", "d0", "root", 0),
        _cxn("c2", "v1", "t1", 0),
        _cxn("c4", "root", "v2", 1),
        _cxn("cp", "root", "pres1", 0, kind="presOf"),
    ])
    _diagram(deck, shapes, slide, points, connections, **kwargs)


HIERARCHY = "- CEO-ROOT\n  - VP-OPS\n    - TEAM-A\n    - TEAM-B\n  - VP-SALES\n    - TEAM-C"


def chart_deck() -> bytes:
    """One case per slide, in this order (slide numbers are the keys of ``CHART_TEXTS``)."""
    from pptx import Presentation
    from pptx.chart.data import BubbleChartData, CategoryChartData, XyChartData

    deck = Presentation()

    # 1 clustered column: title, both axis titles, a grouped one-decimal format
    slide = _slide(deck, "Bar slide")
    data = CategoryChartData(number_format="#,##0.0")
    data.categories = ["KARMA", "KARMB"]
    data.add_series("KSERDOSE", (1234.5, 77.25))
    data.add_series("KSERPLAC", (1, 2.5))
    chart = _chart(slide.shapes, "COLUMN_CLUSTERED", data, "Doses by arm KBARTITLE")
    chart.category_axis.axis_title.text_frame.text = "Arm"
    chart.value_axis.axis_title.text_frame.text = "Dose (mg)"

    # 2 pie whose values are stored as fractions under a percent format
    slide = _slide(deck, "Pie slide")
    data = CategoryChartData(number_format="0.0%")
    data.categories = ["KPIEA", "KPIEB"]
    data.add_series("KPIESER", (0.125, 0.875))
    _chart(slide.shapes, "PIE", data, "Share KPIETITLE")

    # 3 pie whose data labels carry their own format: the slide shows the labels'
    slide = _slide(deck, "Labelled pie slide")
    data = CategoryChartData()
    data.categories = ["KLBLA", "KLBLB"]
    data.add_series("KLBLSER", (0.125, 0.875))
    plot = _chart(slide.shapes, "PIE", data, "Labelled KLBLTITLE").plots[0]
    plot.has_data_labels = True
    plot.data_labels.number_format = "0.0 %"
    plot.data_labels.number_format_is_linked = False

    # 4 XY scatter: X values are not categories
    slide = _slide(deck, "Scatter slide")
    xy = XyChartData()
    series = xy.add_series("KSCAT")
    series.add_data_point(3.5, 7.25)
    series.add_data_point(4.5, 9.75)
    chart = _chart(slide.shapes, "XY_SCATTER", xy)
    chart.category_axis.axis_title.text_frame.text = "Dose"  # python-pptx's first value axis: the horizontal one
    chart.value_axis.axis_title.text_frame.text = "Response"

    # 5 bubble: X, Y and size
    slide = _slide(deck, "Bubble slide")
    bubbles = BubbleChartData()
    bubbles.add_series("KBUB").add_data_point(1.5, 2.5, 10)
    _chart(slide.shapes, "BUBBLE", bubbles, "Bubbles KBUBTITLE")

    # 6 multi-level categories: the parent level stays with each leaf
    slide = _slide(deck, "Multilevel slide")
    data = CategoryChartData()
    one = data.add_category("kgrpone")
    one.add_sub_category("ksubx")
    one.add_sub_category("ksuby")
    data.add_category("kgrptwo").add_sub_category("ksubz")
    data.add_series("kmlser", (5.5, 6.5, 7))
    _chart(slide.shapes, "COLUMN_CLUSTERED", data, "Levels KMLTITLE")

    # 7 combination: columns with a line drawn over them
    slide = _slide(deck, "Combo slide")
    data = CategoryChartData()
    data.categories = ["KCOMBQ1", "KCOMBQ2"]
    data.add_series("KCOMBBAR", (10, 20))
    data.add_series("KCOMBLINE", (0.5, 0.75))
    _make_combo(_chart(slide.shapes, "COLUMN_CLUSTERED", data, "Combo KCOMBTITLE"))

    # 8 line with date categories (review generator)
    slide = _slide(deck, "Line slide")
    data = CategoryChartData()
    data.categories = [dt.date(2026, 3, 1), dt.date(2026, 4, 1)]
    data.add_series("klinea", (11.25, 12.5))
    data.add_series("klineb", (21.75, 22.0))
    _chart(slide.shapes, "LINE", data, "Lines KLINETITLE")

    # 9 stacked bar, no title, three series (review generator)
    slide = _slide(deck, "Stacked slide")
    data = CategoryChartData()
    data.categories = ["kstka"]
    for name, value in (("kstk1", 1.0), ("kstk2", 2.0), ("kstk3", 3.25)):
        data.add_series(name, (value,))
    _chart(slide.shapes, "BAR_STACKED", data)

    # 10 a chart inside a group shape (review generator)
    slide = _slide(deck, "Grouped slide")
    data = CategoryChartData()
    data.categories = ["kgrpcat"]
    data.add_series("kgrpser", (8.75,))
    _chart(slide.shapes.add_group_shape().shapes, "COLUMN_CLUSTERED", data, "Grouped KGRPTITLE")
    return _save(deck)


def _make_combo(chart: object) -> None:
    """Move the chart's second series into a line plot on the same axes, as PowerPoint stores a combination chart."""
    from lxml import etree

    bar = chart._chartSpace.xpath(".//c:barChart")[0]  # type: ignore[attr-defined]
    series = bar.xpath("./c:ser")[1]
    line = etree.SubElement(bar.getparent(), f"{{{bar.nsmap['c']}}}lineChart")
    bar.addnext(line)
    etree.SubElement(line, f"{{{bar.nsmap['c']}}}grouping").set("val", "standard")
    etree.SubElement(line, f"{{{bar.nsmap['c']}}}varyColors").set("val", "0")
    line.append(series)
    for axis_id in bar.xpath("./c:axId"):
        line.append(etree.fromstring(etree.tostring(axis_id)))


CHART_TEXTS = {
    1: (
        "Chart: Doses by arm KBARTITLE (column clustered)\n"
        "Category axis: Arm. Value axis: Dose (mg).\n"
        "| Arm | KSERDOSE | KSERPLAC |\n| --- | --- | --- |\n"
        "| KARMA | 1,234.5 | 1.0 |\n| KARMB | 77.3 | 2.5 |"
    ),
    2: (
        "Chart: Share KPIETITLE (pie)\n"
        "| Category | KPIESER |\n| --- | --- |\n| KPIEA | 12.5% |\n| KPIEB | 87.5% |"
    ),
    3: (
        "Chart: Labelled KLBLTITLE (pie)\n"
        "| Category | KLBLSER |\n| --- | --- |\n| KLBLA | 12.5 % |\n| KLBLB | 87.5 % |"
    ),
    4: (
        "Chart (xy scatter)\n"
        "X axis: Dose. Y axis: Response.\n"
        "| Series | Dose | Response |\n| --- | --- | --- |\n| KSCAT | 3.5 | 7.25 |\n| KSCAT | 4.5 | 9.75 |"
    ),
    5: (
        "Chart: Bubbles KBUBTITLE (bubble)\n"
        "| Series | X | Y | Size |\n| --- | --- | --- | --- |\n| KBUB | 1.5 | 2.5 | 10 |"
    ),
    6: (
        "Chart: Levels KMLTITLE (column clustered)\n"
        "| Category | kmlser |\n| --- | --- |\n"
        "| kgrpone / ksubx | 5.5 |\n| kgrpone / ksuby | 6.5 |\n| kgrptwo / ksubz | 7 |"
    ),
    7: (
        "Chart: Combo KCOMBTITLE (column clustered + line markers)\n"
        "| Category | KCOMBBAR | KCOMBLINE |\n| --- | --- | --- |\n"
        "| KCOMBQ1 | 10 | 0.5 |\n| KCOMBQ2 | 20 | 0.75 |"
    ),
    8: (
        "Chart: Lines KLINETITLE (line)\n"
        "| Category | klinea | klineb |\n| --- | --- | --- |\n"
        "| 2026-03-01 | 11.25 | 21.75 |\n| 2026-04-01 | 12.5 | 22 |"
    ),
    9: (
        "Chart (bar stacked)\n"
        "| Category | kstk1 | kstk2 | kstk3 |\n| --- | --- | --- | --- |\n| kstka | 1 | 2 | 3.25 |"
    ),
    10: (
        "Chart: Grouped KGRPTITLE (column clustered)\n"
        "| Category | kgrpser |\n| --- | --- |\n| kgrpcat | 8.75 |"
    ),
}


def smartart_deck() -> bytes:
    """1: hierarchy; 2: process; 3: a diagram nested in a group beside a hidden one; 4: a missing data part and a
    malformed one next to a good diagram; 5: a diagram past the node cap."""
    from pptx import Presentation

    deck = Presentation()
    slide = _slide(deck, "Hierarchy slide")
    _hierarchy(deck, slide.shapes, slide)

    slide = _slide(deck, "Process slide")
    points = "".join([
        _point("d", kind="doc"), _point("s3", "STEP-THREE"), _point("s1", "STEP-ONE"),
        _point("x1", kind="sibTrans"), _point("s2", "STEP-TWO"),
    ])
    connections = _cxn("a", "d", "s2", 1) + _cxn("b", "d", "s3", 2) + _cxn("c", "d", "s1", 0)
    _diagram(deck, slide.shapes, slide, points, connections)

    slide = _slide(deck, "Nested slide")
    _hierarchy(deck, slide.shapes.add_group_shape().shapes, slide, prefix="-G", left=1)
    _diagram(deck, slide.shapes, slide, _point("h", "HIDDEN-NODE"), hidden=True, left=6)

    slide = _slide(deck, "Broken slide")
    _diagram(deck, slide.shapes, slide, "", missing_part=True, left=0.5)
    _diagram(deck, slide.shapes, slide, "", data_xml=b"<dgm:dataModel xmlns:dgm='x'><unclosed>", left=3)
    _diagram(deck, slide.shapes, slide, _point("ok", "SURVIVOR-NODE"), left=6)

    slide = _slide(deck, "Huge slide")
    _diagram(deck, slide.shapes, slide, "".join(_point(f"n{i}", f"N{i:05d}") for i in range(10_000)))
    return _save(deck)


SMARTART_TEXTS = {
    1: [HIERARCHY],
    2: ["- STEP-ONE\n- STEP-TWO\n- STEP-THREE"],
    3: [HIERARCHY.replace("ROOT", "ROOT-G").replace("OPS", "OPS-G").replace("SALES", "SALES-G")
        .replace("TEAM-A", "TEAM-A-G").replace("TEAM-B", "TEAM-B-G").replace("TEAM-C", "TEAM-C-G"),
        "- HIDDEN-NODE"],
    4: ["- SURVIVOR-NODE"],
}


# -- the indexing path -------------------------------------------------------------------------------------------------

def _blocks(content: bytes) -> BlocksContainer:
    from docling_core.types.doc.document import DoclingDocument

    from app.modules.parsers.pdf.docling_processor import _parse_document_in_worker
    from app.modules.parsers.pptx.pptx_parser import mark_slides
    from app.utils.converters.docling_doc_to_blocks import DoclingDocToBlocksConverter

    document = DoclingDocument.model_validate_json(_parse_document_in_worker("deck.pptx", content))
    return mark_slides(asyncio.run(
        DoclingDocToBlocksConverter(logger=logging.getLogger(__name__), config=None).convert(document)
    ))


def _texts_on(container: BlocksContainer, slide: int, start: str) -> list[str]:
    return [
        b.data for b in container.blocks
        if b.type == BlockType.TEXT and b.citation_metadata.slide_number == slide and str(b.data).startswith(start)
    ]


@pytest.fixture(scope="module")
def chart_blocks() -> BlocksContainer:
    return _blocks(chart_deck())


@pytest.fixture(scope="module")
def smartart_blocks() -> BlocksContainer:
    return _blocks(smartart_deck())


@pytest.mark.parametrize("slide", sorted(CHART_TEXTS))
def test_a_chart_becomes_a_text_table_with_its_type_titles_categories_series_and_shown_values(
    chart_blocks: BlocksContainer, slide: int
) -> None:
    assert _texts_on(chart_blocks, slide, "Chart") == [CHART_TEXTS[slide]]


def test_the_chart_image_block_stays_for_previews_and_the_table_follows_it(chart_blocks: BlocksContainer) -> None:
    for slide in CHART_TEXTS:
        kinds = [b.type for b in chart_blocks.blocks if b.citation_metadata.slide_number == slide]
        image = kinds.index(BlockType.IMAGE)
        assert kinds[image + 1] == BlockType.TEXT, slide
    assert not chart_blocks.block_groups  # no table group, so no table enrichment can rewrite a value


@pytest.mark.parametrize("slide", sorted(SMARTART_TEXTS))
def test_smartart_node_texts_are_added_in_tree_order_under_their_slide(
    smartart_blocks: BlocksContainer, slide: int
) -> None:
    assert _texts_on(smartart_blocks, slide, "- ") == SMARTART_TEXTS[slide]


def test_presentation_and_transition_points_carry_no_diagram_text(smartart_blocks: BlocksContainer) -> None:
    text = "\n".join(str(b.data) for b in smartart_blocks.blocks)
    assert "PRES-NOISE" not in text
    assert "TRANS-NOISE" not in text


def test_a_diagram_past_the_cap_is_cut_and_says_so_in_the_log_without_its_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from pptx import Presentation

    from app.modules.parsers.pptx.chart_smartart import MAX_DIAGRAM_NODES
    from tests.support.log_capture import assert_not_logged, logged_line

    deck = Presentation()
    slide = _slide(deck, "Huge")
    _diagram(deck, slide.shapes, slide, "".join(_point(f"n{i}", f"N{i:05d}") for i in range(10_000)))
    with caplog.at_level(logging.WARNING, logger="app.modules.parsers.pptx.chart_smartart"):
        container = _blocks(_save(deck))
    [text] = _texts_on(container, 1, "- ")
    assert text.splitlines() == [f"- N{i:05d}" for i in range(MAX_DIAGRAM_NODES)]
    logged_line(caplog.records, logging.WARNING, "pptx.diagram_text_capped")
    assert_not_logged(caplog.records, "N00000", "N09999")


def test_diagrams_past_the_document_budget_are_left_out_with_one_log_line(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    from pptx import Presentation

    from app.modules.parsers.pptx import chart_smartart
    from tests.support.log_capture import logged_line

    deck = Presentation()
    slide = _slide(deck, "Many")
    for n in range(5):
        _diagram(deck, slide.shapes, slide, _point("a", f"NODE-{n}"), left=n)
    monkeypatch.setattr(chart_smartart, "MAX_DOCUMENT_DRAWINGS", 2)
    with caplog.at_level(logging.WARNING, logger="app.modules.parsers.pptx.chart_smartart"):
        container = _blocks(_save(deck))
    assert _texts_on(container, 1, "- ") == ["- NODE-0", "- NODE-1"]
    assert logged_line(caplog.records, logging.WARNING, "drawing_text.budget_spent").drawing_count == 2
    # One picture without an image stands for those left out, so that the file can be said to be read in part.
    assert [b.citation_metadata.slide_number for b in container.blocks if b.type == BlockType.IMAGE] == [1]


@pytest.mark.parametrize(("limit", "value", "kept"), [
    ("MAX_DOCUMENT_DRAWINGS", 2, 2), ("MAX_DOCUMENT_DRAWING_ELEMENTS", 1, 1), ("MAX_DOCUMENT_DRAWING_CHARS", 1, 1),
])
def test_charts_past_the_document_budget_keep_their_picture_without_text_and_diagrams_are_counted_apart(
    limit: str, value: int, kept: int, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    from pptx import Presentation
    from pptx.chart.data import CategoryChartData

    from app.modules.parsers.pptx import chart_smartart
    from tests.support.log_capture import logged_line

    deck = Presentation()
    for n in range(4):
        slide = _slide(deck, f"Slide {n}")
        data = CategoryChartData()
        data.categories = ["KCAT"]
        data.add_series("KSER", (n,))
        _chart(slide.shapes, "COLUMN_CLUSTERED", data)
    _diagram(deck, slide.shapes, slide, _point("a", "NODE-APART"))
    monkeypatch.setattr(chart_smartart, limit, value)
    with caplog.at_level(logging.WARNING, logger="app.modules.parsers.pptx.chart_smartart"):
        container = _blocks(_save(deck))
    assert [len(_texts_on(container, n, "Chart")) for n in range(1, 5)] == [1] * kept + [0] * (4 - kept)
    pictures = [b.citation_metadata.slide_number for b in container.blocks if b.type == BlockType.IMAGE]
    assert pictures == [1, 2, 3, 4]
    assert _texts_on(container, 4, "- ") == ["- NODE-APART"]
    assert logged_line(caplog.records, logging.WARNING, "drawing_text.budget_spent").drawing_count == kept


def test_a_chart_is_read_without_doclings_table_of_its_values(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    from docling_core.types.doc.document import DoclingDocument
    from pptx import Presentation
    from pptx.chart.data import CategoryChartData
    from pptx.chart.series import _BaseCategorySeries

    from app.modules.parsers.pdf.docling_processor import _parse_document_in_worker

    def walked(_self: object) -> tuple[float, ...]:
        raise AssertionError("Docling read the values for its table")

    monkeypatch.setattr(_BaseCategorySeries, "values", property(walked))
    deck = Presentation()
    data = CategoryChartData()
    data.categories = ["KCAT-1", "KCAT-2"]
    data.add_series("KSER", (1.5, 2.5))
    _chart(_slide(deck, "One chart").shapes, "COLUMN_CLUSTERED", data)
    with caplog.at_level(logging.WARNING, logger="app.modules.parsers.pptx.chart_smartart"):
        document = DoclingDocument.model_validate_json(_parse_document_in_worker("deck.pptx", _save(deck)))
    [picture] = document.pictures
    assert picture.meta.classification.predictions and picture.meta.tabular_chart is None
    assert any("| KCAT-2 | 2.5 |" in text.text for text in document.texts)
    assert not caplog.records


def _crafted(series: int, plots: int = 1, levels: int = 0) -> object:
    """A chart whose XML is written here, as python-pptx reads it."""
    from pptx.chart.chart import Chart
    from pptx.oxml import parse_xml

    points = '<c:ptCount val="1"/><c:pt idx="0"><c:v>7</c:v></c:pt>'
    labels = "".join(f'<c:lvl><c:pt idx="0"><c:v>L{n}</c:v></c:pt></c:lvl>' for n in range(levels))
    cat = f"<c:cat><c:multiLvlStrRef><c:f>S</c:f><c:multiLvlStrCache>{labels}</c:multiLvlStrCache></c:multiLvlStrRef></c:cat>"
    one = f"{cat if levels else ''}<c:val><c:numRef><c:f>S</c:f><c:numCache>{points}</c:numCache></c:numRef></c:val>"
    drawn = "".join(f'<c:ser><c:idx val="{n}"/><c:order val="{n}"/>{one}</c:ser>' for n in range(series))
    area = "".join(f'<c:barChart><c:barDir val="col"/>{drawn}<c:axId val="{n}"/></c:barChart>' for n in range(plots))
    area += "".join(f'<c:catAx><c:axId val="{n}"/></c:catAx>' for n in range(plots))
    ns = "http://schemas.openxmlformats.org/drawingml/2006/chart"
    return Chart(parse_xml(f'<c:chartSpace xmlns:c="{ns}"><c:chart><c:plotArea>{area}</c:plotArea></c:chart></c:chartSpace>'), None)


def test_a_plot_is_looked_at_once_for_all_its_series(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.parsers.pptx import chart_smartart

    looked_at: list[str] = []
    plain = chart_smartart._xp

    def counted(element: object, expression: str) -> list[object]:
        looked_at.append(element.tag.rpartition("}")[2])  # type: ignore[attr-defined]
        return plain(element, expression)

    monkeypatch.setattr(chart_smartart, "_xp", counted)

    def looks(**shape: int) -> tuple[int, int]:
        """(at a plot or the plot area, which is as long as the chart is large; in all)."""
        looked_at.clear()
        assert chart_smartart.chart_text(_crafted(**shape), 1)
        return sum(tag in ("barChart", "plotArea") for tag in looked_at), len(looked_at)

    assert looks(series=200)[0] == looks(series=10)[0]
    assert looks(series=1, plots=400)[1] == looks(series=1, plots=chart_smartart.MAX_CHART_PLOTS)[1]


def test_the_levels_of_a_category_are_read_from_the_values_outwards_up_to_a_limit() -> None:
    from app.modules.parsers.pptx.chart_smartart import MAX_CATEGORY_LEVELS, chart_text

    [text] = chart_text(_crafted(series=1, levels=3), 1)
    assert "| L2 / L1 / L0 | 7 |" in text
    [text] = chart_text(_crafted(series=1, levels=500), 1)
    assert f"| L{MAX_CATEGORY_LEVELS - 1} / " in text and " / L0 | 7 |" in text


def test_the_whole_title_docling_adds_as_a_caption_spends_the_document_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    from pptx import Presentation
    from pptx.chart.data import CategoryChartData

    from app.modules.parsers.pptx import chart_smartart

    title = "LONGTITLE " + "x" * 4_000
    deck = Presentation()
    for n in range(3):
        data = CategoryChartData()
        data.categories = ["KCAT"]
        data.add_series("KSER", (n,))
        chart = _chart(_slide(deck, f"Slide {n}").shapes, "COLUMN_CLUSTERED", data)
        chart.has_title = True
        chart.chart_title.text_frame.text = title
    # More than the text this reader adds for the three charts, less than one whole title.
    monkeypatch.setattr(chart_smartart, "MAX_DOCUMENT_DRAWING_CHARS", 3_000)
    container = _blocks(_save(deck))
    assert [sum("x" * 4_000 in str(b.data) for b in container.blocks if b.citation_metadata.slide_number == n)
            for n in (1, 2, 3)] == [1, 0, 0]


def test_a_broken_diagram_frame_is_skipped_and_the_rest_is_kept(
    smartart_blocks: BlocksContainer, caplog: pytest.LogCaptureFixture
) -> None:
    from tests.support.log_capture import assert_not_logged

    with caplog.at_level(logging.WARNING, logger="app.modules.parsers.pptx.chart_smartart"):
        container = _blocks(smartart_deck())
    assert _texts_on(container, 4, "- ") == ["- SURVIVOR-NODE"]
    skipped = [r for r in caplog.records if r.getMessage() == "pptx.diagram_text_skipped"]
    assert len(skipped) == 2
    assert_not_logged(caplog.records, "SURVIVOR-NODE", "CEO-ROOT", "STEP-ONE")


def test_unreadable_chart_data_keeps_the_old_image_block(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from app.modules.parsers.pptx import chart_smartart
    from tests.support.log_capture import assert_not_logged

    def broken(*_args: object, **_kwargs: object) -> str:
        raise ValueError("KBARTITLE unreadable")

    monkeypatch.setattr(chart_smartart, "chart_text", broken)
    with caplog.at_level(logging.WARNING, logger="app.modules.parsers.pptx.chart_smartart"):
        container = _blocks(chart_deck())
    on_bar_slide = [(b.type, b.data if b.type == BlockType.TEXT else None)
                    for b in container.blocks if b.citation_metadata.slide_number == 1]
    assert (BlockType.IMAGE, None) in on_bar_slide
    assert (BlockType.TEXT, "Doses by arm KBARTITLE") in on_bar_slide  # Docling's caption, as before
    assert not _texts_on(container, 1, "Chart")
    assert len([r for r in caplog.records if r.getMessage() == "pptx.chart_text_skipped"]) == len(CHART_TEXTS)
    assert_not_logged(caplog.records, "KBARTITLE", "KARMA")


def test_a_malformed_chart_cache_never_fails_the_deck() -> None:
    from pptx import Presentation
    from pptx.chart.data import CategoryChartData

    deck = Presentation()
    slide = _slide(deck, "Bad cache")
    data = CategoryChartData()
    data.categories = ["KBADCAT"]
    data.add_series("KBADSER", (1.5,))
    chart = _chart(slide.shapes, "COLUMN_CLUSTERED", data, "Bad KBADTITLE")
    for point in chart._chartSpace.xpath(".//c:val//c:pt"):
        point.set("idx", "not-a-number")
    _slide(deck, "After").shapes.add_textbox(_inches(1), _inches(2), _inches(3), _inches(1)).text_frame.text = "KAFTER"
    container = _blocks(_save(deck))
    assert any(b.data == "KAFTER" for b in container.blocks)
    assert any(b.type == BlockType.IMAGE for b in container.blocks)


def test_a_hidden_chart_is_kept_like_docling_keeps_other_hidden_shapes() -> None:
    from docling_core.types.doc import ContentLayer
    from docling_core.types.doc.document import DoclingDocument
    from pptx import Presentation
    from pptx.chart.data import CategoryChartData

    from app.modules.parsers.pdf.docling_processor import _parse_document_in_worker

    deck = Presentation()
    data = CategoryChartData()
    data.categories = ["KHIDCAT"]
    data.add_series("KHIDSER", (4.5,))
    slide = _slide(deck, "Hidden chart")
    frame = slide.shapes.add_chart(
        __import__("pptx.enum.chart", fromlist=["XL_CHART_TYPE"]).XL_CHART_TYPE.COLUMN_CLUSTERED,
        _inches(1), _inches(1.5), _inches(6), _inches(4), data,
    )
    frame._element.xpath("./p:nvGraphicFramePr/p:cNvPr")[0].set("hidden", "1")
    document = DoclingDocument.model_validate_json(_parse_document_in_worker("deck.pptx", _save(deck)))
    [item] = [t for t in document.texts if t.text.startswith("Chart")]
    assert item.content_layer == ContentLayer.INVISIBLE
    assert "| KHIDCAT | 4.5 |" in item.text


# -- reaching the index and the citation --------------------------------------------------------------------------------

def test_chart_rows_and_smartart_text_reach_the_embedded_documents(
    chart_blocks: BlocksContainer, smartart_blocks: BlocksContainer
) -> None:
    from app.modules.transformers.vectorstore import _build_text_documents

    text_blocks = [b for b in (*chart_blocks.blocks, *smartart_blocks.blocks) if b.type == BlockType.TEXT]
    documents = _build_text_documents(text_blocks, "vr1", "o1", "en")
    embedded = "\n".join(d.page_content for d in documents)
    for token in ("1,234.5", "12.5%", "12.5 %", "3.5", "kgrpone / ksubx", "KCOMBLINE", "TEAM-C", "STEP-THREE"):
        assert token in embedded, token


def test_a_chart_citation_opens_its_slide(chart_blocks: BlocksContainer) -> None:
    from app.utils.chat_helpers import get_enhanced_metadata

    block = next(b for b in chart_blocks.blocks if b.data == CHART_TEXTS[7])
    record = {"virtual_record_id": "v1", "id": "r1",
              "mime_type": "application/vnd.openxmlformats-officedocument.presentationml.presentation"}
    meta = get_enhanced_metadata(record, block.model_dump(), {"extension": "pptx"})
    assert meta["slideNumber"] == 7
    assert meta["pageNum"] == [7]
    assert meta["bounding_box"]  # the chart's frame on the slide


def test_a_diagram_citation_opens_its_slide(smartart_blocks: BlocksContainer) -> None:
    from app.utils.chat_helpers import get_enhanced_metadata

    block = next(b for b in smartart_blocks.blocks if b.data == SMARTART_TEXTS[2][0])
    record = {"virtual_record_id": "v1", "id": "r1",
              "mime_type": "application/vnd.openxmlformats-officedocument.presentationml.presentation"}
    meta = get_enhanced_metadata(record, block.model_dump(), {"extension": "pptx"})
    assert meta["slideNumber"] == 2


def test_the_parser_used_outside_the_processor_reads_charts_and_diagrams_too() -> None:
    from app.modules.parsers.pptx.pptx_parser import PPTXParser

    texts = [t.text for t in PPTXParser().parse_binary(chart_deck()).texts]
    assert CHART_TEXTS[6] in texts
    texts = [t.text for t in PPTXParser().parse_binary(smartart_deck()).texts]
    assert HIERARCHY in texts


async def test_process_pptx_document_stores_every_token_at_its_slide() -> None:
    """``process_pptx_document`` with the real Docling processor, up to the blocks handed to the pipeline."""
    from unittest.mock import AsyncMock, MagicMock, patch

    from app.events.processor import Processor
    from app.modules.parsers.pdf.docling_processor import DoclingProcessor

    with patch("app.events.processor.DoclingClient"), patch("app.events.processor.DoclingProcessor"):
        proc = Processor(
            logger=logging.getLogger(__name__), config_service=AsyncMock(), indexing_pipeline=MagicMock(),
            graph_provider=AsyncMock(), parsers={}, document_extractor=MagicMock(), sink_orchestrator=MagicMock(),
        )
    proc.docling_processor = DoclingProcessor(logging.getLogger(__name__), None)
    proc.graph_provider.get_document = AsyncMock(return_value={
        "_key": "r1", "orgId": "o1", "recordName": "deck.pptx", "recordType": "FILE", "indexingStatus": "NOT_STARTED",
        "externalRecordId": "e1", "connectorId": "c1",
        "mimeType": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "createdAtTimestamp": 1, "updatedAtTimestamp": 2, "version": 1,
    })
    indexed: list[BlocksContainer] = []

    async def apply(ctx: object) -> None:
        indexed.append(ctx.record.block_containers)  # type: ignore[attr-defined]

    with patch("app.events.processor.IndexingPipeline") as pipeline:
        pipeline.return_value.apply = apply
        async for _ in proc.process_pptx_document("deck.pptx", "r1", "1", "src", "o1", chart_deck(), "vr1"):
            pass

    [container] = indexed
    for slide, text in CHART_TEXTS.items():
        assert _texts_on(container, slide, "Chart") == [text]


# -- negative control ----------------------------------------------------------------------------------------------------

def test_negative_control_docling_alone_drops_what_these_tests_look_for() -> None:
    """Docling's own PowerPoint backend (what the converter used before) reads none of the chart tables or diagram
    text, so every test above fails without the backend this change adds."""
    from docling.datamodel.base_models import DocumentStream, InputFormat
    from docling.document_converter import DocumentConverter

    def plain(content: bytes) -> str:
        converter = DocumentConverter(allowed_formats=[InputFormat.PPTX])
        doc = converter.convert(DocumentStream(name="deck.pptx", stream=io.BytesIO(content))).document
        return "\n".join(t.text for t in doc.texts)

    charts, diagrams = plain(chart_deck()), plain(smartart_deck())
    assert not any(text in charts for text in CHART_TEXTS.values())
    assert "kgrpone" not in charts and "12.5%" not in charts and "Dose (mg)" not in charts
    for token in ("CEO-ROOT", "STEP-ONE", "SURVIVOR-NODE", "N00000"):
        assert token not in diagrams


# -- the reader's own rules: layer, sibling order, caps, header in every block -------------------------------------------

def _data_model(points: str, connections: str = "") -> object:
    from lxml import etree

    return etree.fromstring(
        f'<dgm:dataModel xmlns:dgm="{_DGM}" xmlns:a="{_A}"><dgm:ptLst>{points}</dgm:ptLst>'
        f"<dgm:cxnLst>{connections}</dgm:cxnLst></dgm:dataModel>"
    )


def test_a_hidden_diagram_goes_to_the_invisible_layer_and_a_visible_one_stays_in_the_body() -> None:
    from docling_core.types.doc import ContentLayer
    from docling_core.types.doc.document import DoclingDocument

    from app.modules.parsers.pdf.docling_processor import _parse_document_in_worker

    document = DoclingDocument.model_validate_json(_parse_document_in_worker("deck.pptx", smartart_deck()))
    layers = {item.text: item.content_layer for item in document.texts if item.text.startswith("- ")}
    assert layers["- HIDDEN-NODE"] == ContentLayer.INVISIBLE
    assert layers[HIERARCHY] == ContentLayer.BODY


def test_a_diagram_on_a_hidden_slide_goes_to_the_invisible_layer() -> None:
    from docling_core.types.doc import ContentLayer
    from docling_core.types.doc.document import DoclingDocument
    from pptx import Presentation

    from app.modules.parsers.pdf.docling_processor import _parse_document_in_worker

    deck = Presentation()
    slide = _slide(deck, "Shown slide")
    _diagram(deck, slide.shapes, slide, _point("s", "SHOWN-NODE"))
    slide = _slide(deck, "Hidden slide")
    slide._element.set("show", "0")
    _diagram(deck, slide.shapes, slide, _point("h", "ON-HIDDEN-SLIDE"))
    document = DoclingDocument.model_validate_json(_parse_document_in_worker("deck.pptx", _save(deck)))
    layers = {item.text: item.content_layer for item in document.texts if item.text.startswith("- ")}
    assert layers == {"- SHOWN-NODE": ContentLayer.BODY, "- ON-HIDDEN-SLIDE": ContentLayer.INVISIBLE}


def test_siblings_follow_their_connection_order_not_their_ids() -> None:
    from app.modules.parsers.pptx.chart_smartart import diagram_lines

    points = _point("d", kind="doc") + "".join(_point(i, f"NODE-{i}") for i in ("a", "b", "c"))
    connections = _cxn("x", "d", "a", 2) + _cxn("y", "d", "c", 0) + _cxn("z", "d", "b", 1)
    lines, total, cut = diagram_lines(_data_model(points, connections))
    assert lines == ["- NODE-c", "- NODE-b", "- NODE-a"]
    assert (total, cut) == (3, 0)


def test_a_diagram_is_cut_at_its_character_cap_before_its_node_cap() -> None:
    from app.modules.parsers.pptx.chart_smartart import (
        MAX_DIAGRAM_CHARS,
        MAX_DIAGRAM_NODES,
        diagram_lines,
    )

    nodes = 300
    assert nodes < MAX_DIAGRAM_NODES
    lines, total, _ = diagram_lines(_data_model("".join(_point(f"n{i}", f"N{i:03d}" + "x" * 96) for i in range(nodes))))
    assert total == nodes
    assert 0 < len(lines) < nodes
    assert len("\n".join(lines)) <= MAX_DIAGRAM_CHARS
    assert lines[0].startswith("- N000") and lines[-1].startswith(f"- N{len(lines) - 1:03d}")


def test_an_oversize_node_is_cut_with_a_marker_and_the_next_node_kept() -> None:
    from app.modules.parsers.pptx.chart_smartart import (
        MAX_DIAGRAM_NODE_CHARS,
        diagram_lines,
    )

    lines, total, cut = diagram_lines(_data_model(_point("a", "HUGE" + "y" * 25_000) + _point("b", "AFTER-NODE")))
    assert (total, cut) == (2, 1)
    assert lines[0].endswith("…") and len(lines[0]) == len("- ") + MAX_DIAGRAM_NODE_CHARS
    assert lines[1] == "- AFTER-NODE"


def _python_pptx_chart(rows: int, series: int = 2) -> object:
    from pptx import Presentation
    from pptx.chart.data import CategoryChartData

    deck = Presentation()
    data = CategoryChartData(number_format="0.0")
    data.categories = [f"KROW{i:04d}" for i in range(rows)]
    for s in range(series):
        data.add_series(f"KSER{s}", [i + s / 10 for i in range(rows)])
    chart = _chart(_slide(deck, "Big").shapes, "COLUMN_CLUSTERED", data, "Big KBIGTITLE")
    chart.category_axis.axis_title.text_frame.text = "Row"
    return chart


def test_a_long_chart_is_cut_into_blocks_that_each_repeat_its_header() -> None:
    from app.modules.parsers.pptx.chart_smartart import CHART_BLOCK_CHARS, chart_text

    blocks = chart_text(_python_pptx_chart(200), 1)
    head = "Chart: Big KBIGTITLE (column clustered)\nCategory axis: Row.\n| Row | KSER0 | KSER1 |\n| --- | --- | --- |\n"
    assert len(blocks) > 1
    assert all(block.startswith(head) and len(block) <= CHART_BLOCK_CHARS for block in blocks)
    rows = [line for block in blocks for line in block.removeprefix(head).split("\n")]
    assert rows == [f"| KROW{i:04d} | {i:.1f} | {i + 0.1:.1f} |" for i in range(200)]


def test_each_chart_block_is_one_embedded_point_not_a_point_per_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rows are not sentences: a sentence point per row would carry no header, and a label like "Acme Inc. East"
    would split one row in two. The block point holds the header and fits the window."""
    from types import SimpleNamespace

    from app.modules.parsers.pptx.chart_smartart import chart_text
    from app.modules.transformers import vectorstore as vs

    monkeypatch.delenv("EMBED_POINT_POLICY", raising=False)
    blocks = chart_text(_python_pptx_chart(200, series=4), 1)
    assert len(blocks) > 1 and all(len(block.split()) > 100 for block in blocks[:-1])  # past the sentence-split floor
    for i, block in enumerate(blocks):
        documents = vs._build_text_documents([SimpleNamespace(id="b", index=i, data=block)], "v", "o", "en", None)
        assert [(d.page_content, d.metadata["isBlock"]) for d in documents] == [(block, True)]


def test_a_chart_past_the_row_cap_keeps_the_first_rows_and_says_so_without_its_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from app.modules.parsers.pptx.chart_smartart import MAX_CHART_ROWS, chart_text
    from tests.support.log_capture import assert_not_logged, logged_line

    with caplog.at_level(logging.WARNING, logger="app.modules.parsers.pptx.chart_smartart"):
        blocks = chart_text(_python_pptx_chart(MAX_CHART_ROWS + 1_000, series=1), 4)
    rows = [line for block in blocks for line in block.split("\n") if line.startswith("| KROW")]
    assert rows[0] == "| KROW0000 | 0.0 |"
    assert len(rows) == MAX_CHART_ROWS
    line = logged_line(caplog.records, logging.WARNING, "pptx.chart_text_capped")
    assert (line.row_count, line.kept_count, line.slide_number) == (MAX_CHART_ROWS + 1_000, MAX_CHART_ROWS, 4)
    assert_not_logged(caplog.records, "KROW", "KBIGTITLE")


async def test_with_table_enrichment_on_the_parsing_service_path_sends_no_chart_or_diagram_to_a_model() -> None:
    """The parsing service's Docling JSON, built into blocks by its client with enrichment on. The model sees
    the deck's one real table (a positive control) and nothing of its charts or diagrams."""
    from unittest.mock import AsyncMock, patch

    import httpx
    from pptx import Presentation

    from app.modules.parsers.pdf.docling_processor import _parse_document_in_worker
    from app.services.parsing.client import ParsingClient
    from app.services.parsing.interface import ParserProvider
    from app.utils.table_enrichment import simple_table_enrichment

    deck = Presentation(io.BytesIO(chart_deck()))
    table = _slide(deck, "Table slide").shapes.add_table(2, 2, _inches(1), _inches(2), _inches(4), _inches(1)).table
    for (r, c), text in {(0, 0): "Hdr qztbl", (0, 1): "Value", (1, 0): "row", (1, 1): "5"}.items():
        table.cell(r, c).text = text
    raw_document = _parse_document_in_worker("deck.pptx", _save(deck))
    body = {"success": True, "block_container": None, "raw_document": raw_document, "provider_used": "docling", "metadata": {}}
    answer = httpx.Response(200, json=body, request=httpx.Request("POST", "http://parsing/api/v1/parse"))
    sent: list[list[list[str]]] = []

    async def enrich(_llm: object, grids: list, **_kwargs: object) -> list:
        sent.extend(grids)
        return [simple_table_enrichment(grid) for grid in grids]

    client = ParsingClient(service_url="http://parsing:8092", max_retries=1)
    with (
        patch.object(client, "_post_multipart", new=AsyncMock(return_value=answer)),
        patch("app.modules.pipeline.ai_mode.indexing_allows", new=AsyncMock(return_value=True)),
        patch("app.utils.converters.docling_doc_to_blocks.indexing_llm_or_none", new=AsyncMock(return_value=object())),
        patch("app.utils.converters.docling_doc_to_blocks.enrich_tables", new=enrich),
    ):
        result = await client.parse(
            file_content=b"x", record_name="deck.pptx", provider=ParserProvider.DOCLING, skip_table_enrichment=False,
        )

    cells = [str(cell.get("text", cell) if isinstance(cell, dict) else cell) for grid in sent for row in grid for cell in row]
    assert any("Hdr qztbl" in cell for cell in cells)  # the model was asked: the spy works
    for token in ("KBARTITLE", "KARMA", "1,234.5", "KPIEA", "kgrpone", "KSCAT"):
        assert not any(token in cell for cell in cells), token
    container = result.block_container
    for slide, text in CHART_TEXTS.items():
        assert _texts_on(container, slide, "Chart") == [text]
