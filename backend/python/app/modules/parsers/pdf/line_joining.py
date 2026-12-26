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
    from collections.abc import Iterator

    from docling.datamodel.pipeline_options import ThreadedPdfPipelineOptions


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


class CodeKeepingPageAssembleModel(PageAssembleModel):
    """Docling's page assembly, keeping the hyphen of a code that wraps over a line end."""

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
