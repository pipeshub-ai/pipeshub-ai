"""Text of a table that the table model puts in none of its cells follows the table instead of being lost."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from docling.datamodel.base_models import (
    AssembledUnit,
    Cluster,
    LayoutPrediction,
    Page,
    PagePredictions,
    Table,
)
from docling.models.stages.page_assemble.page_assemble_model import PageAssembleOptions
from docling_core.types.doc import BoundingBox, DocItemLabel, TableCell
from docling_core.types.doc.page import BoundingRectangle, TextCell

from app.modules.parsers.pdf.line_joining import (
    CodeKeepingPageAssembleModel,
    text_outside_the_grid,
)


def _cell(index: int, text: str, x: float = 0, y: float = 0) -> TextCell:
    return TextCell(
        index=index, text=text, orig=text, from_ocr=False,
        rect=BoundingRectangle.from_bounding_box(BoundingBox(l=x, t=y, r=x + 40, b=y + 10)),
    )


def _table(pdf: list[str], grid: list[str]) -> Table:
    cluster = Cluster(
        id=4, label=DocItemLabel.TABLE, bbox=BoundingBox(l=0, t=0, r=200, b=100),
        cells=[_cell(i, text, x=i * 50, y=20) for i, text in enumerate(pdf)],
    )
    return Table(
        label=DocItemLabel.TABLE, id=4, page_no=1, cluster=cluster, otsl_seq=[], num_rows=1, num_cols=len(grid),
        table_cells=[
            TableCell(text=t, start_row_offset_idx=0, end_row_offset_idx=1, start_col_offset_idx=i, end_col_offset_idx=i + 1) for i, t in enumerate(grid)
        ],
    )


@pytest.mark.parametrize(("pdf", "grid", "outside"), [
    (["Part", "Qty", "Bolt", "10"], ["Part", "Qty", "Bolt", "10"], []),
    (["Part", "Qty", "Bolt", "10", "Net of returns"], ["Part", "Qty", "Bolt", "10"], ["Net of returns"]),
    (["10", "10", "10"], ["10", "10"], ["10"]),
    (["Bolt M8", "steel"], ["Bolt M8 steel"], []),
    (["Bolt", "M8 steel"], ["Bolt M8", "steel"], []),
    (["ﬁeld", "LOT-7"], ["field", "LOT- 7"], []),
    (["Part", "|", "—"], ["Part"], []),
    (["Part", "lost"], [], []),
])
def test_what_is_outside(pdf: list[str], grid: list[str], outside: list[str]) -> None:
    assert [c.text for c in text_outside_the_grid(_table(pdf, grid))] == outside


def test_text_of_a_picture_in_the_table_stays_with_the_picture() -> None:
    """A table's cluster has a child for each text block the layout model saw in it, too: those do not count."""
    def child(label: DocItemLabel, cells: list[TextCell]) -> Cluster:
        return Cluster(id=9, label=label, bbox=BoundingBox(l=0, t=0, r=1, b=1), cells=cells)

    table = _table(["Part", "on the logo", "lost"], ["Part"])
    table.cluster.children = [
        child(DocItemLabel.PICTURE, table.cluster.cells[1:2]), child(DocItemLabel.TEXT, table.cluster.cells[2:]),
    ]
    assert [c.text for c in text_outside_the_grid(table)] == ["lost"]


def test_it_follows_its_table_as_one_paragraph() -> None:
    table = _table(["Part", "Qty", "Net of", "returns"], ["Part", "Qty"])
    after = Cluster(id=11, label=DocItemLabel.TEXT, bbox=BoundingBox(l=0, t=200, r=9, b=210), cells=[_cell(9, "After")])
    page = Page(page_no=1)
    page._backend = SimpleNamespace(is_valid=lambda: True)
    page.predictions = PagePredictions(layout=LayoutPrediction(clusters=[table.cluster, after]))
    page.predictions.tablestructure = SimpleNamespace(table_map={4: table})
    model = CodeKeepingPageAssembleModel(options=PageAssembleOptions())
    model._match_hyperlink = lambda *_: None

    [done] = model(SimpleNamespace(timings={}), [page])

    assert isinstance(done.assembled, AssembledUnit)
    for elements in (done.assembled.elements, done.assembled.body):
        assert [(e.label, e.text) for e in elements][1:] == [(DocItemLabel.TEXT, "Net of returns"), (DocItemLabel.TEXT, "After")]
    kept = done.assembled.elements[1]
    assert kept.id == 12 and kept.cluster.bbox.as_tuple() == (0, 100, 200, 101)
