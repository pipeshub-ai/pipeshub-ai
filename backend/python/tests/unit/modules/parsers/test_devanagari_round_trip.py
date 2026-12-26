"""Hindi (Devanagari) text keeps every code point through the parsers the indexer calls.

Each fixture is built in memory and run through the entry points the indexing pipeline
uses for its type (``app/events/processor.py``): Markdown, CSV, DOCX and XLSX, on the
no-model table path. The text of the blocks the indexer embeds must hold each source
string with the same code points: no dropped vowel sign, virama, nukta, anusvara,
chandrabindu, ZWJ/ZWNJ or danda, and no change of normalization form.
"""

from __future__ import annotations

import csv
import importlib
import io
import logging
import unicodedata
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest

from app.modules.parsers.csv.csv_parser import CSVParser
from app.modules.parsers.excel.excel_parser import ExcelParser
from app.modules.parsers.markdown.docling_markdown_parser import DoclingMarkdownParser
from app.modules.parsers.markdown.image_references import extract_and_replace_images
from app.modules.parsers.markdown.markdown_it_parser import MarkdownItParser
from app.modules.parsers.pdf import docling_processor
from app.modules.parsers.pdf.docling_processor import DoclingProcessor
from app.modules.parsers.text_decoding import decode_text
from tests.unit.modules.parsers.real_files.samples import (
    all_text,
    make_docx,
    make_xlsx,
    table_rows,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from app.models.blocks import BlocksContainer

SENTENCES = (
    "भारत सरकार के गृह मंत्रालय द्वारा जारी अधिसूचना।",
    "आवेदन पत्र के साथ पहचान पत्र की स्वप्रमाणित प्रति संलग्न करना अनिवार्य है।",
)
# A conjunct held half-formed by ZWJ, and one broken by ZWNJ.
ZWJ_TEXT = "क्‍ष और क्‌ष"
# U+095B is a composition exclusion: NFC or NFD turns it into U+091C U+093C, so it shows any normalization.
NUKTA_TEXT = "ज़रूरी"
HEADER = ("वस्तु", "कोड", "मात्रा", "मूल्य")
ROWS = (
    ("गेहूँ का आटा", "ATTA-10", "25", "340.00"),
    ("अरहर दाल", "DAL-TUR", "18", "145.50"),
    (ZWJ_TEXT, NUKTA_TEXT, "1", "0.50"),
)
PARAGRAPHS = (*SENTENCES, ZWJ_TEXT, NUKTA_TEXT)
ALL_STRINGS = (*PARAGRAPHS, *HEADER, *(cell for row in ROWS for cell in row))


@pytest.fixture(autouse=True, scope="module")
def _libraries_are_real() -> None:
    # The root conftest mocks packages it cannot import; a mock here would check nothing.
    for name in ("docx", "openpyxl", "markdown_it", "markdown", "docling.document_converter", "docling_core"):
        assert not isinstance(importlib.import_module(name), MagicMock), name


@pytest.fixture(autouse=True)
def _real_docling_converter() -> Iterator[None]:
    # Other files may cache a converter built while DocumentConverter was patched.
    docling_processor._get_converter.cache_clear()
    yield
    docling_processor._get_converter.cache_clear()


@pytest.fixture
def logger() -> logging.Logger:
    return logging.getLogger("devanagari-round-trip")


def _assert_kept(container: BlocksContainer, strings=ALL_STRINGS, rows: bool = True) -> None:
    text = all_text(container)
    for source in strings:
        assert source in text, f"lost or changed: {source!r} {[f'U+{ord(c):04X}' for c in source]}"
    if rows:
        found = table_rows(container)
        for cells in ROWS:
            assert any(all(c in r for c in cells) for r in found), f"row {cells!r} not kept in {found!r}"


def test_fixture_covers_the_marks() -> None:
    text = "".join(ALL_STRINGS)
    for mark in ("ा", "ि", "ी", "ू", "े", "ै", "ो",
                 "्", "ं", "ँ", "‍", "‌", "।", "ज़"):
        assert mark in text, f"U+{ord(mark):04X}"
    assert unicodedata.normalize("NFC", NUKTA_TEXT) != NUKTA_TEXT


def _markdown() -> str:
    def line(cells: tuple[str, ...]) -> str:
        return "| " + " | ".join(cells) + " |"

    table = "\n".join([line(HEADER), line(("---",) * 4), *(line(r) for r in ROWS)])
    return "# " + SENTENCES[0] + "\n\n" + "\n\n".join(PARAGRAPHS[1:]) + "\n\n" + table + "\n"


async def _markdown_blocks(parser) -> BlocksContainer:
    # As processor.process_md_document: utf-8 decode, strip, image pass, then parse_to_blocks.
    markdown = _markdown().encode("utf-8").decode("utf-8").strip()
    modified, images = extract_and_replace_images(markdown)
    assert images == []
    return await parser.parse_to_blocks(modified, name="hindi.md")


async def test_markdown_default_backend() -> None:
    _assert_kept(await _markdown_blocks(MarkdownItParser()))


async def test_markdown_docling_backend_keeps_all_but_zero_width_joiners(logger: logging.Logger) -> None:
    # The docling backend renders the table as paragraph text, so only the text is checked.
    container = await _markdown_blocks(DoclingMarkdownParser(logger=logger))
    _assert_kept(container, [s for s in ALL_STRINGS if s != ZWJ_TEXT], rows=False)


@pytest.mark.xfail(
    strict=True,
    reason="PARSER_BACKEND=docling: docling_markdown_parser.py:131/199 hands Docling HTML, and Docling's "
    "html_backend.py:5470-5471 (docling 2.142.1) deletes U+200C and U+200D",
)
async def test_markdown_docling_backend_keeps_zero_width_joiners(logger: logging.Logger) -> None:
    container = await _markdown_blocks(DoclingMarkdownParser(logger=logger))
    _assert_kept(container, [ZWJ_TEXT], rows=False)


async def _csv_blocks() -> BlocksContainer:
    # As processor.process_delimited_document on the no-model path.
    out = io.StringIO()
    csv.writer(out).writerows([HEADER, *ROWS])
    parser = CSVParser(config_service=MagicMock())
    all_rows = parser.read_raw_rows(io.StringIO(decode_text(out.getvalue().encode("utf-8"))))
    return parser.build_plain_blocks(parser.find_tables_in_csv(all_rows))


async def test_csv_keeps_devanagari() -> None:
    container = await _csv_blocks()
    _assert_kept(container, [*HEADER, *(c for row in ROWS for c in row[:3])], rows=False)
    found = table_rows(container)
    for cells in ROWS:
        assert any(all(c in r for c in cells[:3]) for r in found), f"row {cells!r} not kept in {found!r}"


async def test_docx(logger: logging.Logger) -> None:
    # As processor.process_docx_document: DoclingProcessor.parse_document, then create_blocks.
    content = make_docx(SENTENCES[0], PARAGRAPHS[1:], table=(HEADER, *ROWS))
    processor = DoclingProcessor(logger, None)
    document = await processor.parse_document("hindi.docx", content)
    _assert_kept(await processor.create_blocks(document, skip_table_enrichment=True))


async def test_xlsx(logger: logging.Logger) -> None:
    # As processor.process_excel_document on the no-model path; cells are written as text.
    content = make_xlsx({"सूची": [HEADER, *ROWS], "टिप्पणी": [("पाठ",), *((p,) for p in PARAGRAPHS)]})
    parser = ExcelParser(logger, MagicMock()).new_document_parser()
    parser.load_workbook_from_binary(content)
    _assert_kept(await parser.create_blocks_plain())
