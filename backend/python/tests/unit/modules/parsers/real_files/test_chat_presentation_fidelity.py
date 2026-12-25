"""The chat reader keeps everything indexing keeps of a deck, and indexing's own output stays as it was.

Chat reads a deck with python-pptx (``chat_presentation``); indexing reads it with Docling. Two readers of one format
can drift, so the deck here holds what real decks are made of (a chart, SmartArt, nested groups, a hidden slide, a
slide with no title), and every piece of text Docling's blocks carry must be in the chat blocks too. If Docling starts
reading something the chat reader does not, the first test fails and names it. Indexing reads chart data and SmartArt
text with ``chart_smartart`` (its blocks below); the chat reader reads them itself.
"""
from __future__ import annotations

import asyncio
import logging
import re

import pytest

from app.models.blocks import BlockType
from app.modules.parsers.pptx.chat_presentation import presentation_to_blocks
from app.services.chat_attachments.presentations import CAPS
from tests.support import presentation_decks as decks

pytestmark = [pytest.mark.real_docling, pytest.mark.timeout(180)]


def _indexing_blocks(content: bytes) -> list[tuple[str, int | None, str]]:
    """What indexing's PowerPoint path stores for *content*: Docling's conversion, then its blocks converter (table
    enrichment is an LLM call, so it is off here; it adds summaries, not text from the deck)."""
    from docling_core.types.doc.document import DoclingDocument

    from app.modules.parsers.pdf.docling_processor import _parse_document_in_worker
    from app.utils.converters.docling_doc_to_blocks import DoclingDocToBlocksConverter

    document = DoclingDocument.model_validate_json(_parse_document_in_worker("deck.pptx", content))
    container = asyncio.run(
        DoclingDocToBlocksConverter(logger=logging.getLogger(__name__), config=None).convert(
            document, skip_table_enrichment=True,
        )
    )
    out = []
    for block in container.blocks:
        page = block.citation_metadata.page_number if block.citation_metadata else None
        if block.type == BlockType.TABLE_ROW:
            out.append((block.type.value, page, block.data["row_natural_language_text"]))
        elif block.type == BlockType.IMAGE:
            out.append((block.type.value, page, ""))
        else:
            out.append((block.type.value, page, str(block.data)))
    return out


def _words(text: str) -> set[str]:
    return set(re.findall(r"[A-Za-z0-9][\w.-]*", text)) - {"Column_1", "Column_2", "Column_3"}


def test_the_chat_blocks_hold_every_word_of_the_indexing_blocks() -> None:
    deck = decks.fidelity_deck()
    chat = presentation_to_blocks(deck, CAPS)
    chat_words = set().union(*(
        _words(b.data if b.type == BlockType.TEXT else b.data.get("row_natural_language_text", ""))
        for b in chat.blocks if b.type in (BlockType.TEXT, BlockType.TABLE_ROW)
    ))

    for kind, page, text in _indexing_blocks(deck):
        missing = _words(text) - chat_words - CHART_TYPE_WORDS
        assert not missing, f"indexing keeps {sorted(missing)} ({kind} on slide {page}); the chat reader does not"

    for sentinel in (*decks.CHART_SENTINELS, *decks.SMARTART_SENTINELS):
        assert sentinel in chat_words


# Indexing names a chart's type ("Chart: <title> (column clustered)"); the chat reader does not. Declared word by word,
# so any other word indexing gains still fails the test above.
CHART_TYPE_WORDS = frozenset({"column", "clustered"})


def test_the_chat_blocks_hold_as_many_pictures_as_the_indexing_blocks() -> None:
    deck = decks.fidelity_deck()
    chat_images = [b.citation_metadata.page_number for b in presentation_to_blocks(deck, CAPS).blocks
                   if b.type == BlockType.IMAGE]
    indexing_images = [page for kind, page, _ in _indexing_blocks(deck) if kind == "image"]

    # Indexing also stores a chart as an empty image; the chat reader stores its data as a table instead.
    assert chat_images == [2]
    assert indexing_images == [2, 3]


def test_indexing_reads_the_deck_as_it_did_before_chat_could() -> None:
    """A golden copy of indexing's blocks for the deck: chat's slide labels must stay out of them (the slide is
    on each block). The chart's table follows its image, and the diagram's nodes come last on their slide."""
    assert _indexing_blocks(decks.fidelity_deck()) == [
        ("text", 1, "Quarterly review TITLE-ONE"),
        ("text", 1, "Revenue grew BULLET-A"),
        ("text", 1, "Costs fell BULLET-B"),
        ("text", 1, f"Speaker notes: Mention the {decks.NOTE_SENTINEL} to the board"),
        ("text", 2, "Numbers TITLE-TWO"),
        ("table_row", 2, "Column_1: CELL-R0C0, Column_2: CELL-R0C1"),
        ("table_row", 2, "Column_1: CELL-R1C0, Column_2: CELL-R1C1"),
        ("image", 2, ""),
        ("text", 3, "Chart TITLE-THREE"),
        ("text", 3, "CHART-TITLE-Sales"),
        ("image", 3, ""),
        ("text", 3, "Chart: CHART-TITLE-Sales (column clustered)\n| Category | SERIES-Sales | SERIES-Costs |\n"
                    "| --- | --- | --- |\n| CAT-East | 1.5 | 0.5 |\n| CAT-West | 2.5 | 0.7 |"),
        ("text", 4, "Group TITLE-FOUR"),
        ("text", 4, "GROUPED-TEXT-1"),
        ("text", 4, "NESTED-GROUP-TEXT"),
        ("text", 5, "SmartArt TITLE-FIVE"),
        ("text", 5, "- SMART-STEP-1\n- SMART-STEP-2"),
        ("text", 6, "Hidden TITLE-SIX"),
        ("text", 6, "HIDDEN-SLIDE-TEXT"),
        ("text", 7, "UNTITLED-SLIDE-TEXT"),
    ]
