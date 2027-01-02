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
    # A note that shares a word with a header, before and after it.
    (["Part", "Net of returns", "Net"], ["Part", "Net"], ["Net of returns"]),
    (["Part", "Net", "Net of returns"], ["Part", "Net"], ["Net of returns"]),
    (["Bolt", "Bolt M8"], ["Bolt M8"], ["Bolt"]),
    (["Part", "lost"], [], []),
])
def test_what_is_outside(pdf: list[str], grid: list[str], outside: list[str]) -> None:
    assert [c.text for c in text_outside_the_grid(_table(pdf, grid))] == outside


def test_it_follows_its_table_as_one_paragraph() -> None:
    table = _table(["Part", "Qty", "Net of", "returns", "logo"], ["Part", "Qty"])
    after = Cluster(id=11, label=DocItemLabel.TEXT, bbox=BoundingBox(l=0, t=200, r=9, b=210), cells=[_cell(9, "After")])
    # As the layout stage leaves a picture inside a table: beside it on the page, with the same text cell in both.
    logo = Cluster(id=7, label=DocItemLabel.PICTURE, bbox=BoundingBox(l=150, t=20, r=190, b=30), cells=[table.cluster.cells[4]])
    page = Page(page_no=1)
    page._backend = SimpleNamespace(is_valid=lambda: True)
    page.predictions = PagePredictions(layout=LayoutPrediction(clusters=[table.cluster, after, logo]))
    page.predictions.tablestructure = SimpleNamespace(table_map={4: table})
    model = CodeKeepingPageAssembleModel(options=PageAssembleOptions())
    model._match_hyperlink = lambda *_: None

    [done] = model(SimpleNamespace(timings={}), [page])

    assert isinstance(done.assembled, AssembledUnit)
    for elements in (done.assembled.elements, done.assembled.body):
        assert [(e.label, e.text) for e in elements][1:3] == [(DocItemLabel.TEXT, "Net of returns"), (DocItemLabel.TEXT, "After")]
    kept = done.assembled.elements[1]
    assert kept.id == 12 and kept.cluster.bbox.as_tuple() == (0, 100, 200, 101)
