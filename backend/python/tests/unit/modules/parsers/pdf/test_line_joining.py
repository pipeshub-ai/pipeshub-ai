"""A code that wraps over a line end in a PDF keeps its hyphen; a word split there is still closed up."""
import pytest
from docling.models.stages.page_assemble.page_assemble_model import PageAssembleOptions

from app.modules.parsers.pdf.line_joining import (
    CodeKeepingPageAssembleModel,
    CodeKeepingPdfPipeline,
)


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        (["Use lot LOT-", "BL-77203. Discard it."], "Use lot LOT-BL-77203. Discard it."),
        (["form HW-FORM-", "39210"], "form HW-FORM-39210"),
        (["REF-", "PRG-", "60482"], "REF-PRG-60482"),
        (["REF1-", "PRG-", "ABC"], "REF1-PRG-ABC"),
        (["A-", "B1-", "C-", "D"], "A-B1-C-D"),
        (["due 2026-", "12-25"], "due 2026-12-25"),
        (["the COVID-", "19 rules"], "the COVID-19 rules"),
        (["part ab12-", "cd"], "part ab12-cd"),
        # As Docling does it: words, with or without a footnote mark, a heading in capitals, a separator dash.
        (["the algo-", "rithms are"], "the algorithms are"),
        (["the algo-", "rithms3 are"], "the algorithms3 are"),
        (["COMMUNI-", "CATION 5"], "COMMUNICATION 5"),
        (["INTRODUC-", "TION[1] and"], "INTRODUCTION[1] and"),
        (["INTRODUC-", "TION[1, 2] and"], "INTRODUCTION[1, 2] and"),
        (["INTRODUC-", "TION(1) and"], "INTRODUCTION(1) and"),
        (["LOT-", "BL-77203[1, 2] and"], "LOT-BL-77203[1, 2] and"),
        (["INTRODUC-", "TION(1, 2) and"], "INTRODUCTION(1, 2) and"),
        (["INTRODUC-", "TION(2020) and"], "INTRODUCTION(2020) and"),
        (["INTRODUC-", "TION[1,", "2] and"], "INTRODUCTION[1, 2] and"),
        (["COMMUNI-", "[1] 2026"], "COMMUNI[1] 2026"),
        (["FORM-", "(123)"], "FORM-(123)"),
        (["CAL-", "TW(48061)"], "CAL-TW(48061)"),
        (["see [1-", "5] and"], "see [1-5] and"),
        (["INTRODUC-", "TION[1, p. 4] and"], "INTRODUCTION[1, p. 4] and"),
        (["INTRODUC-", "TION(Smith,2020) and"], "INTRODUCTION(Smith,2020) and"),
        (["INTRODUC-", "TION[1](2) and"], "INTRODUCTION[1](2) and"),
        (["INTRODUC-", "TION(1)(2) and"], "INTRODUCTION(1)(2) and"),
        (["[3]INTRODUC-", "TION and"], "[3]INTRODUCTION and"),
        (["LOT-", "BL[1]-77203"], "LOT-BL[1]-77203"),
        (["LOT-", "[3]BL-77203"], "LOT-[3]BL-77203"),
        (["LOT-", "BL[1, 2]-77203"], "LOT-BL[1, 2]-77203"),
        (["CAL-", "TW[A](48061)"], "CAL-TW[A](48061)"),
        (["TW(48061)-PRG-", "ABC"], "TW(48061)-PRG-ABC"),
        (["TW(48061)-", "PRG-ABC"], "TW(48061)-PRG-ABC"),
        (["(COVID-", "19) and"], "(COVID-19) and"),
        (["LOT-", "BL[1,", "2]-77203"], "LOT-BL[1, 2]-77203"),
        (["LOT-", "BL[1]-", "77203"], "LOT-BL[1]-77203"),
        (["INTRODUC-", "TION[1-", "5] and"], "INTRODUCTION[1-5] and"),
        (["INTRODUC-", "TION[1,", "2]"], "INTRODUCTION[1, 2]"),
        (["INTRODUC-", "TION[1,"], "INTRODUCTION[1,"),
        (["INTRODUC-", f"TION[https://a.test/{'x' * 90}/12345] and"], f"INTRODUCTION[https://a.test/{'x' * 90}/12345] and"),
        (["LOT-", f"BL[{'a long note ' * 9}4.2]-77203"], f"LOT-BL[{'a long note ' * 9}4.2]-77203"),
        # A long number in brackets that wraps itself: Docling puts a space in it, the hyphens beside it stay.
        (["CAL-", "TW(480", "61)"], "CAL-TW(480 61)"),
        (["TW(480", "61)-PRG-", "ABC"], "TW(480 61)-PRG-ABC"),
        (["INTRODUC-", "TION(20", "20) and"], "INTRODUCTION(20 20) and"),
        (["(see 48061", "1)INTRODUC-", "TION"], "(see 48061 1)INTRODUCTION"),
        (["as in [LOT-", "BL-77203]"], "as in [LOT-BL-77203]"),
        (["LOT-", "", "77203"], "LOT- 77203"),
        (["INTRODUC-", "TION² and"], "INTRODUCTION² and"),
        (["range --", "12 items"], "range -- 12 items"),
        (["from 5 -", "10 days"], "from 5 - 10 days"),
        (["-", "12 items"], "- 12 items"),
        (["plain", "lines"], "plain lines"),
        (["ends in LOT-"], "ends in LOT-"),
        ([], ""),
    ],
)
def test_lines_are_joined(lines: list[str], expected: str) -> None:
    assert CodeKeepingPageAssembleModel(PageAssembleOptions()).sanitize_text(lines) == expected


def test_the_pdf_converter_uses_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pipeline PipesHub builds assembles pages with this model, so a Docling upgrade that renames the seam fails here."""
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import ThreadedPdfPipelineOptions
    from docling.pipeline.standard_pdf_pipeline import StandardPdfPipeline

    from app.modules.parsers.pdf import docling_processor

    converter = docling_processor._build_converter((None, "hub", None))
    assert converter.format_to_options[InputFormat.PDF].pipeline_cls is CodeKeepingPdfPipeline

    def no_models(self: StandardPdfPipeline) -> None:
        self.assemble_model = object()

    monkeypatch.setattr(StandardPdfPipeline, "_init_models", no_models)
    pipeline = CodeKeepingPdfPipeline(ThreadedPdfPipelineOptions())
    assert isinstance(pipeline.assemble_model, CodeKeepingPageAssembleModel)
