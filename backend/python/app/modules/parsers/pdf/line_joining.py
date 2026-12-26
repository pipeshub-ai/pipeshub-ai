"""How the lines of a PDF text block are joined when one ends in a hyphen.

Docling drops every hyphen at a line end, so that "algo-" / "rithms" reads "algorithms". A part number, a form code or a
date that wraps there loses its own hyphen: "LOT-" / "BL-77203" was stored, searched and answered as "LOTBL-77203".
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from docling.models.stages.page_assemble.page_assemble_model import (
    PageAssembleModel,
    PageAssembleOptions,
)
from docling.pipeline.standard_pdf_pipeline import StandardPdfPipeline

if TYPE_CHECKING:
    from docling.datamodel.pipeline_options import ThreadedPdfPipelineOptions


def _hyphen_belongs_to_a_code(line: str, following: str) -> bool:
    """Whether the hyphen that ends *line* is part of the token it splits: the token holds a digit and is not a word cut
    between two lowercase letters ("algo-" / "rithms3" is a word with a footnote mark)."""
    before, after = line.split(), following.split(maxsplit=1)
    if not line.endswith("-") or not before or not after or len(before[-1]) < 2:
        return False
    head, tail = before[-1], after[0]
    if head[-2].islower() and tail[0].islower():
        return False
    return any(char.isdigit() for char in head + tail)


class CodeKeepingPageAssembleModel(PageAssembleModel):
    """Docling's page assembly, keeping the hyphen of a code that wraps over a line end."""

    def sanitize_text(self, lines: list[str]) -> str:
        joined: list[str] = []
        # From the last line up, so that a code over three lines ("REF-" / "PRG-" / "60482") shows its digits to each part.
        for line in reversed(lines):
            if joined and _hyphen_belongs_to_a_code(line, joined[-1]):
                joined[-1] = line + joined[-1]
            else:
                joined.append(line)
        return super().sanitize_text(joined[::-1])


class CodeKeepingPdfPipeline(StandardPdfPipeline):
    def __init__(self, pipeline_options: ThreadedPdfPipelineOptions) -> None:
        super().__init__(pipeline_options)
        self.assemble_model = CodeKeepingPageAssembleModel(options=PageAssembleOptions())
