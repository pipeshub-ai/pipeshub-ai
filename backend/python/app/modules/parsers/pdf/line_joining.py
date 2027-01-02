"""How the lines of a PDF text block are joined when one ends in a hyphen.

Docling drops every hyphen at a line end, so that "algo-" / "rithms" reads "algorithms". A part number, a form code or a
date that wraps there loses its own hyphen: "LOT-" / "BL-77203" was stored, searched and answered as "LOTBL-77203".

The same page assembly keeps the text of a table that Docling's table model puts in none of its cells. The library drops
such text with only a log line; here it follows the table as a paragraph of its own.
"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from typing import TYPE_CHECKING

from docling.datamodel.base_models import Cluster, Page, Table, TextElement
from docling.models.stages.page_assemble.page_assemble_model import (
    PageAssembleModel,
    PageAssembleOptions,
)
from docling.pipeline.standard_pdf_pipeline import StandardPdfPipeline
from docling_core.types.doc import BoundingBox, DocItemLabel

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from docling.datamodel.document import ConversionResult
    from docling.datamodel.pipeline_options import ThreadedPdfPipelineOptions
    from docling_core.types.doc.page import TextCell


# A citation or footnote ("TION[1, p. 4]", "TION(Smith,2020)"), over a line end too, or cut by the end of the block: what is in the
# brackets says nothing about the word being a code. Round brackets only after something ("FORM-" / "(123)" is a code), and never a
# long number ("TW(48061)"), also one that wraps ("TW(480" / "61)").
_LONG_NUMBER = r"(?:\d\n?){5}"
_MARK = re.compile(
    rf"\[(?!{_LONG_NUMBER})(?:[^\[\]]*\]|[^\[\]]{{0,80}}\Z)"
    rf"|(?<=[\w\])])\((?!{_LONG_NUMBER})(?:[^()]*\)|[^()]{{0,80}}\Z)"
)
# What is printed without a space, a line end after a hyphen or inside a long number in brackets included.
_TOKEN = re.compile(rf"(?:[(\[](?={_LONG_NUMBER})\d+(?:\n\d+)*|\S|(?<=-)\n)+")
_WRAP = re.compile(r"([\w\])])-\n(?=(\S))")
# The number of a list item right before a word ("1)INTRODUC-").
_LIST_NUMBER = re.compile(r"^\(?\d{1,4}[a-z]?[\])]")


def _hyphens_of_codes(text: str, start: int = 0) -> Iterator[int]:
    """Where in *text* (lines with ``\\n`` between them) a hyphen at a line end is part of the code it splits: the token holds a
    digit, and is not cut between two lowercase letters ("algo-" / "rithms3" is a word with a footnote mark).

    A word in capitals with a bare footnote digit ("COMMUNI-" / "CATION5") looks like a code and keeps its hyphen, as printed:
    a stray hyphen in a word reads better than a part number that does not exist."""
    for mark in _MARK.finditer(text):
        yield from _hyphens_of_codes(mark[0][1:], start + mark.start() + 1)
    # A mark counts as letters of its token, so that its digits do not and what follows it still does.
    for token in _TOKEN.finditer(_MARK.sub(lambda mark: "X" * len(mark[0]), text)):
        if any(char.isdecimal() for char in _LIST_NUMBER.sub("", token[0])):
            for wrap in _WRAP.finditer(token[0]):
                if not (wrap[1].islower() and wrap[2].islower()):
                    yield start + token.start() + wrap.start() + 1


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", unicodedata.normalize("NFKC", text).casefold())


def text_outside_the_grid(table: Table, elsewhere: Iterable[int] = ()) -> list[TextCell]:
    """The PDF text of *table* that is in none of its cells. Empty for a table without a structure, whose text is kept
    another way. ``elsewhere``: the cells that other parts of the page hold too, such as a picture in the table.

    A text whose every word is still among the table's words takes them, the longest first. Then one that has only some of
    them left was split or cut by the table model, and is in the table; one that has none left is outside."""
    if not table.table_cells:
        return []
    placed = Counter(word for cell in table.table_cells for word in _words(cell.text))
    held = set(elsewhere)
    texts = [(cell, words) for cell in table.cluster.cells if cell.index not in held and (words := Counter(_words(cell.text)))]
    unplaced = []
    for cell, words in sorted(texts, key=lambda text: -text[1].total()):
        if words <= placed:
            placed -= words
        else:
            unplaced.append((cell, words))
    outside = set()
    for cell, words in unplaced:
        if not words & placed:
            outside.add(cell.index)
        placed -= words
    return [cell for cell, _ in texts if cell.index in outside]


class CodeKeepingPageAssembleModel(PageAssembleModel):
    """Docling's page assembly, keeping the hyphen of a code that wraps over a line end and all text of a table."""

    def __call__(self, conv_res: ConversionResult, page_batch: Iterable[Page]) -> Iterable[Page]:
        for page in super().__call__(conv_res, page_batch):
            self._keep_text_outside_grids(page)
            yield page

    def _keep_text_outside_grids(self, page: Page) -> None:
        if page.assembled is None or page.predictions.layout is None:
            return
        next_id = 1 + max((c.id for top in page.predictions.layout.clusters for c in (top, *top.children)), default=0)
        for table in [e for e in page.assembled.elements if isinstance(e, Table)]:
            cells = text_outside_the_grid(table, (
                cell.index for other in page.predictions.layout.clusters if other.id != table.id for cell in other.cells
            ))
            if not cells:
                continue
            # Placed at the lower edge of its table: at its own place, inside the table, the reading order puts it anywhere.
            box = table.cluster.bbox
            element = TextElement(
                label=DocItemLabel.TEXT, id=next_id, page_no=page.page_no,
                text=self.sanitize_text([cell.text.strip() for cell in cells]),
                cluster=Cluster(
                    id=next_id, label=DocItemLabel.TEXT, cells=cells,
                    bbox=BoundingBox(l=box.l, r=box.r, t=box.b, b=box.b + 1, coord_origin=box.coord_origin),
                ),
            )
            next_id += 1
            for elements in (page.assembled.elements, page.assembled.body):
                elements.insert(next(i for i, e in enumerate(elements) if e is table) + 1, element)

    def sanitize_text(self, lines: list[str]) -> str:
        kept = set(_hyphens_of_codes("\n".join(lines)))
        joined: list[str] = []
        end, wraps = -1, False
        for line in lines:
            if wraps:
                joined[-1] += line
            else:
                joined.append(line)
            end += len(line) + 1
            wraps = end - 1 in kept
        return super().sanitize_text(joined)


class CodeKeepingPdfPipeline(StandardPdfPipeline):
    def __init__(self, pipeline_options: ThreadedPdfPipelineOptions) -> None:
        super().__init__(pipeline_options)
        self.assemble_model = CodeKeepingPageAssembleModel(options=PageAssembleOptions())
