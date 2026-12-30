"""Regressions found by an independent review of the chart and SmartArt reader (``chart_smartart``).

- A line break inside a SmartArt node must not glue its words together.
- Charts python-pptx has no plot class for (3-D, bar-of-pie, stock, surface) must still become text. So must one
  Docling cannot classify or tabulate, without failing the deck.
- One oversize node must not drop the rest of its diagram.
- A declared point count far past the row cap must build no rows for it.
- Entity expansion and external entities must never reach the text.
"""
from __future__ import annotations

import copy
import io
import os
import tracemalloc
from typing import Any

import pytest
from lxml import etree

pytestmark = [pytest.mark.real_docling, pytest.mark.timeout(180)]

_C = "http://schemas.openxmlformats.org/drawingml/2006/chart"
_DGM = "http://schemas.openxmlformats.org/drawingml/2006/diagram"
_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_P = "http://schemas.openxmlformats.org/presentationml/2006/main"
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def _deck() -> tuple[Any, Any]:
    from pptx import Presentation

    prs = Presentation()
    return prs, prs.slides.add_slide(prs.slide_layouts[6])


def _texts(prs) -> list[str]:
    from docling.datamodel.base_models import DocumentStream

    from app.modules.parsers.pdf import docling_processor

    out = io.BytesIO()
    prs.save(out)
    doc = docling_processor._build_converter().convert(DocumentStream(name="d.pptx", stream=io.BytesIO(out.getvalue()))).document
    return [t.text for t in doc.texts]


def _diagram(slide, data_xml: bytes) -> None:
    from pptx.opc.constants import RELATIONSHIP_TYPE as RT
    from pptx.opc.package import Part
    from pptx.opc.packuri import PackURI

    part = Part(PackURI("/ppt/diagrams/data1.xml"),
                "application/vnd.openxmlformats-officedocument.drawingml.diagramData+xml", slide.part.package, data_xml)
    rid = slide.part.relate_to(part, RT.DIAGRAM_DATA)
    slide.shapes._spTree.append(etree.fromstring(
        f'<p:graphicFrame xmlns:p="{_P}" xmlns:a="{_A}" xmlns:r="{_R}"><p:nvGraphicFramePr><p:cNvPr id="90" name="D"/>'
        f'<p:cNvGraphicFramePr/><p:nvPr/></p:nvGraphicFramePr><p:xfrm><a:off x="0" y="0"/><a:ext cx="100" cy="100"/></p:xfrm>'
        f'<a:graphic><a:graphicData uri="{_DGM}"><dgm:relIds xmlns:dgm="{_DGM}" r:dm="{rid}" r:lo="" r:qs="" r:cs=""/>'
        f'</a:graphicData></a:graphic></p:graphicFrame>'))


def _data(nodes: list[str], prolog: str = "") -> bytes:
    pts = "".join(f'<dgm:pt modelId="n{i}"><dgm:t><a:p>{n}</a:p></dgm:t></dgm:pt>' for i, n in enumerate(nodes))
    cxns = "".join(f'<dgm:cxn modelId="c{i}" srcId="doc" destId="n{i}" srcOrd="{i}"/>' for i in range(len(nodes)))
    return (prolog + f'<dgm:dataModel xmlns:dgm="{_DGM}" xmlns:a="{_A}"><dgm:ptLst><dgm:pt modelId="doc" type="doc"/>{pts}'
            f'</dgm:ptLst><dgm:cxnLst>{cxns}</dgm:cxnLst></dgm:dataModel>').encode()


def _chart(slide: Any, values: tuple[int, ...] = (3, 4)) -> Any:  # noqa: ANN401
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE

    data = CategoryChartData(number_format="0")
    data.categories = [f"c{i}" for i in range(len(values))]
    data.add_series("Ships qz3d", values)
    return slide.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, 0, 0, 3000000, 2000000, data).chart


def test_a_line_break_inside_a_smartart_node_keeps_the_words_apart() -> None:
    prs, slide = _deck()
    _diagram(slide, _data(["<a:r><a:t>Cut</a:t></a:r><a:br/><a:r><a:t>once</a:t></a:r>"]))
    assert "- Cut once" in _texts(prs)


# Plot elements python-pptx has no class for: read only through the chart XML, named by their element.
UNCLASSED = ["bar3DChart", "line3DChart", "pie3DChart", "ofPieChart", "stockChart", "surfaceChart", "surface3DChart"]


@pytest.mark.parametrize("tag", [*UNCLASSED, "area3DChart"])
def test_a_chart_python_pptx_has_no_plot_class_for_still_becomes_text(tag: str) -> None:
    prs, slide = _deck()
    chart = _chart(slide)
    plot = chart._chartSpace.chart.plotArea.xpath("./c:barChart")[0]
    plot.tag = f"{{{_C}}}{tag}"
    for grouping in plot.xpath("./c:grouping"):
        grouping.set("val", "standard")  # "clustered" is a bar grouping; python-pptx (and Docling) reject it elsewhere
    texts = "\n".join(_texts(prs))
    assert "| Category | Ships qz3d |" in texts and "| c0 | 3 |" in texts
    if tag in UNCLASSED:  # the fallback ran: no python-pptx plot, so the type is the element's name
        assert f"Chart ({tag.removesuffix('Chart')})" in texts


def test_a_chart_docling_cannot_classify_still_becomes_text_and_the_deck_converts() -> None:
    prs, slide = _deck()
    chart = _chart(slide)
    plot = chart._chartSpace.chart.plotArea.xpath("./c:barChart")[0]
    plot.tag = f"{{{_C}}}areaChart"
    for grouping in plot.xpath("./c:grouping"):
        grouping.set("val", "not-a-grouping")  # python-pptx's type inspector raises KeyError inside Docling
    slide.shapes.add_textbox(0, 0, 10, 10).text_frame.text = "AFTER qzafterchart"
    texts = "\n".join(_texts(prs))
    assert "AFTER qzafterchart" in texts
    assert "| c0 | 3 |" in texts


def test_one_oversize_smartart_node_does_not_drop_the_rest_of_the_diagram() -> None:
    prs, slide = _deck()
    _diagram(slide, _data([f"<a:r><a:t>HUGE {'y' * 25_000}</a:t></a:r>", "<a:r><a:t>After qzafter</a:t></a:r>"]))
    assert any("After qzafter" in t for t in _texts(prs))


def test_a_declared_point_count_far_past_the_cap_builds_no_rows_for_it() -> None:
    from pptx import Presentation

    from app.modules.parsers.pptx.chart_smartart import chart_text

    prs, slide = _deck()
    chart = _chart(slide)
    chart._chartSpace.xpath("//c:val//c:ptCount")[0].set("val", "500000")
    out = io.BytesIO()
    prs.save(out)
    chart = next(s for s in Presentation(io.BytesIO(out.getvalue())).slides[0].shapes if s.has_chart).chart
    tracemalloc.start()
    chart_text(chart, 1)
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert peak < 20_000_000, f"chart_text peaked at {peak} bytes for 2 cached points"


def test_entity_expansion_and_external_entities_never_reach_the_text(tmp_path) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("TOPSECRETqz")
    lol = "".join(f'<!ENTITY l{i} "{("&l%d;" % (i - 1)) * 10 if i else "lolqz"}">' for i in range(10))
    for prolog, ref in ((f"<!DOCTYPE x [{lol}]>", "&l9;"), (f'<!DOCTYPE x [<!ENTITY x SYSTEM "file://{secret}">]>', "&x;")):
        prs, slide = _deck()
        tb = slide.shapes.add_textbox(0, 0, 10, 10)
        tb.text_frame.text = "SURVIVOR qzsurv"
        _diagram(slide, _data([f"<a:r><a:t>{ref}</a:t></a:r>"], prolog))
        texts = "\n".join(_texts(prs))
        assert "SURVIVOR qzsurv" in texts
        assert "TOPSECRETqz" not in texts and "lolqzlolqz" not in texts
    assert os.path.exists(secret)


def test_a_huge_title_axis_title_or_series_name_is_cut_so_every_block_still_fits() -> None:
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE

    from app.modules.parsers.pptx.chart_smartart import (
        CHART_BLOCK_CHARS,
        MAX_CHART_LABEL_CHARS,
        chart_text,
    )

    prs, slide = _deck()
    data = CategoryChartData(number_format="0")
    data.categories = [f"c{i}" for i in range(300)]
    data.add_series("SER" + "s" * 20_000, range(300))
    data.add_series("Second", range(300))
    chart = slide.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, 0, 0, 3000000, 2000000, data).chart
    chart.has_title = True
    chart.chart_title.text_frame.text = "TITLE" + "t" * 20_000
    chart.category_axis.axis_title.text_frame.text = "CAT" + "a" * 21_000
    chart.value_axis.axis_title.text_frame.text = "VAL" + "v" * 21_000
    blocks = chart_text(chart, 1)
    row = max(len(line) for block in blocks for line in block.split("\n") if line.startswith("| c"))
    assert all(len(block) <= CHART_BLOCK_CHARS + row for block in blocks), max(map(len, blocks))
    head = blocks[0].split("\n")
    assert head[0] == f"Chart: TITLE{'t' * (MAX_CHART_LABEL_CHARS - 6)}… (column clustered)"
    cat, ser, second = head[2].strip("| ").split(" | ")
    assert cat.startswith("CAT") and "\u2026" in cat and ser.startswith("SER") and "\u2026" in ser
    assert second == "Second"
    assert len(blocks) < 300  # several rows to a block, not one block a row


def _multilevel_chart(leaves: int, duplicates: int) -> Any:  # noqa: ANN401
    """A two-level category chart whose parent level also holds *duplicates* points all at idx 0."""
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE

    prs, slide = _deck()
    data = CategoryChartData(number_format="0")
    for g in range(2):
        group = data.add_category(f"G{g}")
        for i in range(leaves // 2):
            group.add_sub_category(f"L{g}-{i}")
    data.add_series("S", range(leaves))
    chart = slide.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, 0, 0, 3000000, 2000000, data).chart
    parent = chart._chartSpace.xpath("//c:multiLvlStrCache/c:lvl")[-1]
    parent.extend(etree.fromstring(f'<c:pt xmlns:c="{_C}" idx="0"><c:v>DUP</c:v></c:pt>') for _ in range(duplicates))
    return chart


def test_duplicate_parent_level_indexes_cost_one_lookup_per_leaf_not_a_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.parsers.pptx import chart_smartart

    chart = _multilevel_chart(2_000, 200_000)
    lookups: list[int] = []
    real = chart_smartart._spanning

    def counted(starts: list[int], labels: dict[int, str], leaf: int) -> str:
        lookups.append(len(starts))
        return real(starts, labels, leaf)

    monkeypatch.setattr(chart_smartart, "_spanning", counted)
    blocks = chart_smartart.chart_text(chart, 1)
    rows = [line for block in blocks for line in block.split("\n") if line.startswith("| ")][2:]
    assert "| G1 / L1-0 | 1000 |" in rows and "| G0 / L0-1 | 1 |" in rows
    # One lookup a leaf, each among the parent level's 2 distinct starts, not its 200,002 points.
    assert (len(lookups), max(lookups)) == (2_000, 2)


@pytest.mark.parametrize("reader", ["chart_text", "diagram_lines"])
def test_running_out_of_memory_in_a_reader_fails_the_deck_instead_of_skipping_the_chart(
    reader: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.modules.parsers.pptx import chart_smartart

    def out_of_memory(*_args: object) -> None:
        raise MemoryError

    monkeypatch.setattr(chart_smartart, reader, out_of_memory)
    prs, slide = _deck()
    _chart(slide)
    _diagram(slide, _data(["<a:r><a:t>Node</a:t></a:r>"]))
    with pytest.raises(Exception, match="(?i)memory|failed"):
        _texts(prs)


def test_a_chart_with_many_long_series_is_split_into_column_groups_that_index_every_value() -> None:
    """Worst case for the header every block repeats: the longest title, axis titles and series names, 20 series. Each
    block holds the chart's lines, the category column and its own group of series, fits the block, and no value is
    lost."""
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE

    from app.modules.parsers.pptx.chart_smartart import CHART_BLOCK_CHARS, chart_text

    prs, slide = _deck()
    data = CategoryChartData(number_format="0")
    data.categories = [f"c{i:02d}" for i in range(50)]
    for s in range(20):
        data.add_series(f"SER{s:02d}" + "s" * 200, [s * 100 + i for i in range(50)])
    chart = slide.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, 0, 0, 3000000, 2000000, data).chart
    chart.has_title = True
    chart.chart_title.text_frame.text = "TITLE" + "t" * 200
    chart.category_axis.axis_title.text_frame.text = "CAT" + "a" * 200
    chart.value_axis.axis_title.text_frame.text = "VAL" + "v" * 200
    blocks = chart_text(chart, 7)
    assert blocks == chart_text(chart, 7)

    found, order = {}, []
    for block in blocks:
        assert len(block) <= CHART_BLOCK_CHARS, len(block)
        first, axis, header, separator, *rows = block.split("\n")
        assert first.startswith("Chart: TITLE") and axis.startswith("Category axis: CAT")
        cells = header.strip("| ").split(" | ")
        assert cells[0].startswith("CAT") and separator == "| " + " | ".join(["---"] * len(cells)) + " |"
        series = [int(cell[3:5]) for cell in cells[1:]]
        assert series and all(cell.startswith(f"SER{s:02d}") for s, cell in zip(series, cells[1:], strict=True))
        assert rows
        for row in rows:
            label, *values = row.strip("| ").split(" | ")
            order.append((series[0], label))
            for s, value in zip(series, values, strict=True):
                found[(s, label)] = value
    assert found == {(s, f"c{i:02d}"): str(s * 100 + i) for s in range(20) for i in range(50)}
    assert order == sorted(order)  # each group's rows in order, then the next group's
    assert len({first for first, _ in order}) > 1


def test_a_combo_of_many_plot_types_keeps_its_chart_line_short() -> None:
    import copy

    from app.modules.parsers.pptx.chart_smartart import (
        CHART_BLOCK_CHARS,
        MAX_CHART_LABEL_CHARS,
        chart_text,
    )

    prs, slide = _deck()
    chart = _chart(slide)
    chart.has_title = True
    chart.chart_title.text_frame.text = "TITLE" + "t" * 200
    plot = chart._chartSpace.chart.plotArea.xpath("./c:barChart")[0]
    for tag in UNCLASSED:
        clone = copy.deepcopy(plot)
        clone.tag = f"{{{_C}}}{tag}"
        plot.addnext(clone)
    blocks = chart_text(chart, 1)
    first = blocks[0].split("\n")[0]
    assert len(first) == 2 * MAX_CHART_LABEL_CHARS and first.endswith("…"), first
    assert all(len(block.split("\n| c")[0]) <= CHART_BLOCK_CHARS for block in blocks)


def _crafted_series(name: str, points: int, declared: int | None = None) -> str:
    pts = "".join(f'<c:pt idx="{i}"><c:v>{i}</c:v></c:pt>' for i in range(points))
    return (f'<c:ser xmlns:c="{_C}"><c:idx val="9"/><c:order val="9"/><c:tx><c:v>{name}</c:v></c:tx><c:val><c:numRef>'
            f'<c:f>S!A1</c:f><c:numCache><c:ptCount val="{declared if declared is not None else points}"/>{pts}'
            f'</c:numCache></c:numRef></c:val></c:ser>')


def test_series_with_no_values_are_skipped_and_cost_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.parsers.pptx import chart_smartart

    prs, slide = _deck()
    chart = _chart(slide)
    plot = chart._chartSpace.chart.plotArea.xpath("./c:barChart")[0]
    template = etree.fromstring(_crafted_series("EMPTYqz", 0, declared=2_000))
    after = plot.xpath("./c:ser")[-1]
    for _ in range(5_000):
        after.addnext(copy.deepcopy(template))
    read = _count_value_reads(monkeypatch, chart_smartart)
    tracemalloc.start()
    blocks = chart_smartart.chart_text(chart, 1)
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert blocks == ["Chart (column clustered)\n| Category | Ships qz3d |\n| --- | --- |\n| c0 | 3 |\n| c1 | 4 |"]
    assert read == [2_000]  # only the real series is read; no row or cell is built for the empty ones
    assert peak < 20_000_000, peak


def _count_value_reads(monkeypatch: pytest.MonkeyPatch, module: Any) -> list[int]:  # noqa: ANN401
    """The row limit of every series read, in order."""
    limits: list[int] = []
    real = module._values

    def counted(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        limits.append(kwargs["limit"])
        return real(*args, **kwargs)

    monkeypatch.setattr(module, "_values", counted)
    return limits


def test_a_huge_series_by_rows_grid_keeps_every_series_and_cuts_rows_at_the_cell_cap(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import logging

    from app.modules.parsers.pptx import chart_smartart
    from tests.support.log_capture import assert_not_logged, logged_line

    series, points = 400, 1_000
    prs, slide = _deck()
    chart = _chart(slide)
    plot = chart._chartSpace.chart.plotArea.xpath("./c:barChart")[0]
    for old in plot.xpath("./c:ser"):
        plot.remove(old)
    template = etree.fromstring(_crafted_series("GRID", points))
    anchor = plot.xpath("./c:grouping")[0]
    for s in reversed(range(series)):
        ser = copy.deepcopy(template)
        ser.find(f"{{{_C}}}tx/{{{_C}}}v").text = f"GRID{s:03d}"
        anchor.addnext(ser)
    kept = chart_smartart.MAX_CHART_CELLS // (series + 1)
    read = _count_value_reads(monkeypatch, chart_smartart)
    tracemalloc.start()
    with caplog.at_level(logging.INFO, logger=chart_smartart.__name__):
        blocks = chart_smartart.chart_text(chart, 3)
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    headers = [block.split("\n")[1] for block in blocks]
    assert {f"GRID{s:03d}" for s in range(series)} <= {c[:7] for h in headers for c in h.strip("| ").split(" | ")}
    first_group = [b for b, h in zip(blocks, headers, strict=True) if "| GRID000" in h]
    rows = [line for block in first_group for line in block.split("\n")[3:]]
    assert len(rows) == kept and rows[-1].startswith(f"| {kept} | {kept - 1} |"), rows[-1][:40]
    line = logged_line(caplog.records, logging.INFO, "pptx.chart_cells_capped")
    assert (line.slide_number, line.column_count, line.row_count, line.kept_count) == (3, series + 1, points, kept)
    assert_not_logged(caplog.records, "GRID0")
    assert read == [kept] * series  # every series read, each only up to the kept rows: 400 x 498 cells built
    assert peak < 200_000_000, peak


@pytest.mark.parametrize(
    "name",
    ["Net revenue North America segment {year}", "Net revenue for the North America segment in {year}, all sales channels combined"],
    ids=["shared-prefix", "differs-in-the-middle"],
)
def test_series_names_cut_to_fit_a_header_stay_distinct(name: str) -> None:
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE

    from app.modules.parsers.pptx.chart_smartart import chart_text

    prs, slide = _deck()
    data = CategoryChartData(number_format="0")
    data.categories = ["East", "West"]
    years = range(2017, 2025)
    for year in years:
        data.add_series(name.format(year=year), (year, year + 1))
    chart = slide.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, 0, 0, 3000000, 2000000, data).chart
    chart.has_title = True
    chart.chart_title.text_frame.text = "TITLE" + "t" * 200
    chart.category_axis.axis_title.text_frame.text = "CAT" + "a" * 200
    chart.value_axis.axis_title.text_frame.text = "VAL" + "v" * 200
    cells: dict[str, set[str]] = {}
    for block in chart_text(chart, 1):
        header, _, *rows = block.split("\n")[2:]
        names = header.strip("| ").split(" | ")[1:]
        assert len(set(names)) == len(names), names
        for row in rows:
            for cell, value in zip(names, row.strip("| ").split(" | ")[1:], strict=True):
                cells.setdefault(cell, set()).add(value)
    assert len(cells) == len(years), sorted(cells)  # one distinct header cell a series, across every group
    assert sorted(min(values) for values in cells.values()) == [str(year) for year in years]
    if name.endswith("{year}"):  # the distinguishing tail is kept
        assert sorted(cell[-4:] for cell in cells) == [str(year) for year in years]


def test_a_diagram_frame_with_a_malformed_position_is_skipped_and_the_deck_converts() -> None:
    prs, slide = _deck()
    slide.shapes.add_textbox(0, 0, 10, 10).text_frame.text = "SURVIVOR qzpos"
    _diagram(slide, _data(["<a:r><a:t>Node qzbadpos</a:t></a:r>"]))
    slide.shapes._spTree.xpath("./p:graphicFrame/p:xfrm/a:off")[-1].set("x", "bad")
    texts = "\n".join(_texts(prs))
    assert "SURVIVOR qzpos" in texts


def test_a_chart_frame_with_a_malformed_position_is_skipped_and_the_deck_converts() -> None:
    prs, slide = _deck()
    slide.shapes.add_textbox(0, 0, 10, 10).text_frame.text = "SURVIVOR qzchartpos"
    _chart(slide)
    slide.shapes._spTree.xpath("./p:graphicFrame/p:xfrm/a:off")[-1].set("x", "bad")
    texts = "\n".join(_texts(prs))
    assert "SURVIVOR qzchartpos" in texts
    assert "Ships qz3d" not in texts


def _refuse_diagram_item(monkeypatch: pytest.MonkeyPatch, error: type[BaseException]) -> None:
    from docling_core.types.doc.document import DoclingDocument

    real = DoclingDocument.add_text

    def add_text(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        if "qzbaditem" in kwargs.get("text", ""):
            raise error("refused")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(DoclingDocument, "add_text", add_text)


def test_a_diagram_item_docling_refuses_is_skipped_and_the_deck_converts(monkeypatch: pytest.MonkeyPatch) -> None:
    prs, slide = _deck()
    slide.shapes.add_textbox(0, 0, 10, 10).text_frame.text = "SURVIVOR qzitem"
    _diagram(slide, _data(["<a:r><a:t>Node qzbaditem</a:t></a:r>"]))
    _refuse_diagram_item(monkeypatch, ValueError)
    texts = "\n".join(_texts(prs))
    assert "SURVIVOR qzitem" in texts
    assert "qzbaditem" not in texts


def test_running_out_of_memory_while_adding_a_diagram_item_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    prs, slide = _deck()
    _diagram(slide, _data(["<a:r><a:t>Node qzbaditem</a:t></a:r>"]))
    _refuse_diagram_item(monkeypatch, MemoryError)
    with pytest.raises(RuntimeError) as failed:  # Docling's pipeline wraps what the backend raises
        _texts(prs)
    assert isinstance(failed.value.__cause__, MemoryError)


def test_long_multi_level_leaf_labels_stay_whole_so_rows_stay_distinct() -> None:
    from app.modules.parsers.pptx import chart_smartart

    chart = _multilevel_chart(4, 0)
    leaves, parent = chart._chartSpace.xpath("//c:multiLvlStrCache/c:lvl")
    leaf_values = leaves.xpath("./c:pt/c:v")
    leaf_values[0].text = "L" * 85 + "-East"
    leaf_values[1].text = "L" * 85 + "-West"
    plot = chart._chartSpace.chart.plotArea.xpath("./c:barChart")[0]
    labels, _ = chart_smartart._categories(None, plot, date1904=False, limit=5)
    assert labels[:2] == ["G0 / " + "L" * 85 + "-East", "G0 / " + "L" * 85 + "-West"]
    blocks = chart_smartart.chart_text(chart, 1)
    assert all(len(block) <= chart_smartart.CHART_BLOCK_CHARS for block in blocks)
    text = "\n".join(blocks)
    assert "-East" in text and "-West" in text


def test_running_out_of_memory_while_naming_the_chart_type_fails_instead_of_falling_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pptx.chart.plot import PlotTypeInspector

    from app.modules.parsers.pptx.chart_smartart import chart_text

    def out_of_memory(_plot: object) -> None:
        raise MemoryError

    prs, slide = _deck()
    chart = _chart(slide)
    monkeypatch.setattr(PlotTypeInspector, "chart_type", staticmethod(out_of_memory))
    with pytest.raises(MemoryError):
        chart_text(chart, 1)


def test_multi_level_categories_report_every_declared_leaf_and_cut_long_parent_labels() -> None:
    from app.modules.parsers.pptx import chart_smartart

    chart = _multilevel_chart(4, 0)
    leaves, parent = chart._chartSpace.xpath("//c:multiLvlStrCache/c:lvl")
    leaves.append(etree.fromstring(f'<c:pt xmlns:c="{_C}" idx="99"><c:v>LATE</c:v></c:pt>'))
    parent.xpath("./c:pt/c:v")[0].text = "P" * 10_000
    plot = chart._chartSpace.chart.plotArea.xpath("./c:barChart")[0]
    labels, total = chart_smartart._categories(None, plot, date1904=False, limit=5)
    assert total == 100  # the largest leaf index, not the row limit
    assert len(labels) == 5
    assert labels[0] == "P" * (chart_smartart.MAX_CHART_LABEL_CHARS - 1) + "\u2026 / L0-0"


def test_a_data_label_format_applies_to_the_plotted_value_not_x_values_or_bubble_sizes() -> None:
    from pptx.chart.data import BubbleChartData
    from pptx.enum.chart import XL_CHART_TYPE

    from app.modules.parsers.pptx.chart_smartart import chart_text

    prs, slide = _deck()
    data = BubbleChartData(number_format="General")
    data.add_series("S").add_data_point(0.5, 0.25, 0.75)
    chart = slide.shapes.add_chart(XL_CHART_TYPE.BUBBLE, 0, 0, 3000000, 2000000, data).chart
    plot = chart.plots[0]
    plot.has_data_labels = True
    plot.data_labels.number_format = "0%"
    plot.data_labels.number_format_is_linked = False
    rows = chart_text(chart, 1)[0].split("\n")
    assert rows[-1] == "| S | 0.5 | 25% | 0.75 |", rows


def test_a_row_longer_than_a_block_is_cut_so_the_block_keeps_its_header_and_fits() -> None:
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE

    from app.modules.parsers.pptx.chart_smartart import CHART_BLOCK_CHARS, chart_text

    prs, slide = _deck()
    data = CategoryChartData(number_format="0")
    data.categories = ["L" * 1_000 + "|" * 50, "short"]
    data.add_series("Sales", (1, 2))
    chart = slide.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, 0, 0, 3000000, 2000000, data).chart
    blocks = chart_text(chart, 1)
    assert all(len(block) <= CHART_BLOCK_CHARS for block in blocks), [len(b) for b in blocks]
    rows = [line for block in blocks for line in block.split("\n")[3:]]
    assert rows[0].startswith("| LLL") and rows[0].endswith("\u2026 | 1 |") and rows[1] == "| short | 2 |"


def _unescaped_pipes(cell: str) -> int:
    return len(cell.replace("\\|", "").split("|")) - 1


def test_header_names_stay_distinct_across_groups_and_against_unchanged_names() -> None:
    from app.modules.parsers.pptx.chart_smartart import _header_names

    first, second = "A" * 14 + "1" + "Z" * 50, "A" * 14 + "2" + "Z" * 50
    lookalike = "A" * 14 + "1" + "Z" * 4 + "\u2026#2"  # exactly what the first name's numbered cut would be
    (cells,) = _header_names(["Cat", first, second, lookalike], [[1, 2, 3]], [22])
    assert len(set(cells)) == 4 and cells[3] == lookalike and all(len(c) <= 22 for c in cells), cells
    # Cut names in different column groups that would read the same are numbered too.
    one, two = _header_names(["Cat", first, second], [[1], [2]], [22, 22])
    assert one[1] != two[1] and one[1].endswith("#2") and two[1].endswith("#3"), (one, two)


def test_a_header_cut_never_splits_an_escaped_pipe() -> None:
    from app.modules.parsers.pptx.chart_smartart import _header_names

    for name in ("R" * 30 + "|" + "T" * 6, "R" * 13 + "|" + "T" * 30, "|" * 40):
        ((_, cell),) = _header_names(["Cat", name], [[1]], [22])
        assert len(cell) <= 22 and _unescaped_pipes(cell) == 0, cell
