"""A chat .docx read by ``docx_to_blocks``, the function the Docling worker runs, on real documents."""
from __future__ import annotations

import dataclasses
import io
from unittest.mock import patch

import pytest

from app.models.blocks import BlockType
from app.modules.parsers.chat_docling import DocumentRefused, docx_to_blocks
from app.services.chat_attachments.documents import CAPS
from tests.unit.modules.parsers.real_files.samples import make_docx

pytestmark = [pytest.mark.real_docling, pytest.mark.timeout(180)]


def _texts(container: object) -> list[str]:
    return [
        b.data if b.type == BlockType.TEXT else b.data["row_natural_language_text"]
        for b in container.blocks  # type: ignore[attr-defined]
        if b.type in (BlockType.TEXT, BlockType.TABLE_ROW)
    ]


def test_a_document_s_text_and_table_reach_the_blocks_without_an_llm_call() -> None:
    document = make_docx("Plan", ["The codename is MAGENTA-HERON."], table=[["Region", "Code"], ["North", "TANGERINE-8820"]])

    with patch("app.utils.converters.docling_doc_to_blocks.enrich_tables",
               side_effect=AssertionError("table enrichment called an LLM")), patch(
        "app.utils.converters.docling_doc_to_blocks.indexing_llm_or_none",
        side_effect=AssertionError("an LLM was asked for during an upload"),
    ):
        container = docx_to_blocks(document, CAPS)

    texts = _texts(container)
    assert any("MAGENTA-HERON" in t for t in texts)
    assert any("TANGERINE-8820" in t for t in texts if "North" in t)


def test_pictures_past_the_cap_keep_their_place_as_text() -> None:
    import docx
    from PIL import Image

    document = docx.Document()
    for i in range(3):
        picture = io.BytesIO()
        Image.new("RGB", (40, 30), (i * 60, 0, 0)).save(picture, "PNG")
        document.add_picture(io.BytesIO(picture.getvalue()))
    out = io.BytesIO()
    document.save(out)

    container = docx_to_blocks(out.getvalue(), dataclasses.replace(CAPS, max_pictures=1))

    assert sum(1 for b in container.blocks if b.type == BlockType.IMAGE) == 1
    assert sum(1 for t in _texts(container) if t.startswith("[picture")) == 2


@pytest.mark.parametrize(
    ("content", "reason"),
    [(b"not a zip", "not_document"), (b"PK\x03\x04 truncated", "not_document")],
)
def test_bytes_that_are_not_a_document_are_refused(content: bytes, reason: str) -> None:
    with pytest.raises(DocumentRefused) as refused:
        docx_to_blocks(content, CAPS)

    assert refused.value.reason == reason


def test_a_deck_named_docx_is_not_a_document() -> None:
    from tests.support.presentation_decks import text_deck

    with pytest.raises(DocumentRefused) as refused:
        docx_to_blocks(text_deck(1), CAPS)

    assert refused.value.reason == "not_document"
