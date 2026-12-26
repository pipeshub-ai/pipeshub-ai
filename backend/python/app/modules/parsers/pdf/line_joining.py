"""How the lines of a PDF text block are joined when one ends in a hyphen.

Docling drops every hyphen at a line end, so that "algo-" / "rithms" reads "algorithms". A part number, a form code or a
date that wraps there loses its own hyphen: "LOT-" / "BL-77203" was stored, searched and answered as "LOTBL-77203".
"""
from __future__ import annotations

import re
from typing import TYPE_CHECKING

from docling.models.stages.page_assemble.page_assemble_model import (
    PageAssembleModel,
    PageAssembleOptions,
)
from docling.pipeline.standard_pdf_pipeline import StandardPdfPipeline

if TYPE_CHECKING:
    from docling.datamodel.pipeline_options import ThreadedPdfPipelineOptions


# A citation or footnote ("TION[1, p. 4]", "TION(Smith,2020)"), to its closing bracket or to a line end that cuts it: what is in the
# brackets says nothing about the word being a code. Round brackets only after something ("FORM-" / "(123)" is a code), and never a
# long number ("TW(48061)").
_MARK = re.compile(r"\[(?!\d{5})[^\[\]]*(?:\]|(?<!-)$)|(?<=[\w\])])\((?!\d{5})[^()]*(?:\)|(?<!-)$)")
# A list number, or the end of a citation the line before began, right before a word ("1)INTRODUC-", "2]INTRODUC-").
_NUMBER_BEFORE = re.compile(r"^\(?\d{1,4}[a-z]?[\])]")


def _hyphen_belongs_to_a_code(line: str, following: str) -> bool:
    """Whether the hyphen that ends *line* is part of the token it splits: the token holds a digit and is not a word cut
    between two lowercase letters ("algo-" / "rithms3" is a word with a footnote mark).

    A word in capitals with a bare footnote digit ("COMMUNI-" / "CATION5") looks like a code and keeps its hyphen, as printed:
    a stray hyphen in a word reads better than a part number that does not exist."""
    # A placeholder, so that the word after a citation does not move up to the hyphen.
    before, after = (_MARK.sub("*", text).split() for text in (line, following))
    if not line.endswith("-") or not before or not after or len(before[-1]) < 2:
        return False
    head, tail = before[-1], after[0]
    if not head[-2].isalnum() or (head[-2].islower() and tail[0].islower()):
        return False
    return any(char.isdecimal() for char in _NUMBER_BEFORE.sub("", head) + tail)


class CodeKeepingPageAssembleModel(PageAssembleModel):
    """Docling's page assembly, keeping the hyphen of a code that wraps over a line end."""

    def sanitize_text(self, lines: list[str]) -> str:
        # Up, then down, so that a digit in any part of a code over several lines shows to the others
        # ("REF-" / "PRG-" / "60482", and "REF1-" / "PRG-" / "ABC").
        up: list[str] = []
        for line in reversed(lines):
            if up and _hyphen_belongs_to_a_code(line, up[-1]):
                up[-1] = line + up[-1]
            else:
                up.append(line)
        joined: list[str] = []
        for line in reversed(up):
            if joined and _hyphen_belongs_to_a_code(joined[-1], line):
                joined[-1] += line
            else:
                joined.append(line)
        return super().sanitize_text(joined)


class CodeKeepingPdfPipeline(StandardPdfPipeline):
    def __init__(self, pipeline_options: ThreadedPdfPipelineOptions) -> None:
        super().__init__(pipeline_options)
        self.assemble_model = CodeKeepingPageAssembleModel(options=PageAssembleOptions())
