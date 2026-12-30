"""A Word file with a picture Docling could not read says so on its record, on both indexing paths."""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from docling_core.types.doc.base import Size
from docling_core.types.doc.document import DoclingDocument, DocumentOrigin, ImageRef
from docling_core.types.doc.labels import DocItemLabel

from app.modules.parsers.pdf.docling_processor import DoclingProcessor
from app.services.parsing.client import ParsingClient
from app.services.parsing.interface import ParserProvider
from app.services.parsing.text_fallback import (
    INDEXING_NOTE_KEY,
    is_clearable_parse_note,
)
from app.utils.user_errors import unread_pictures_note
from tests.unit.events.test_processor import (
    _base_record_dict,
    _collect,
    _make_processor,
)

NOTE = unread_pictures_note()
WORD_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
DECK_MIME = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
PIXEL = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="


def _document(mimetype: str, *, pictures: list[bool]) -> DoclingDocument:
    """A document as Docling hands it over: one paragraph, and a picture per entry, with its image or without."""
    doc = DoclingDocument(name="file", origin=DocumentOrigin(mimetype=mimetype, binary_hash=1, filename="file"))
    doc.add_text(label=DocItemLabel.TEXT, text="Some text.")
    for readable in pictures:
        image = ImageRef(mimetype="image/png", dpi=72, size=Size(width=1, height=1), uri=PIXEL) if readable else None
        doc.add_picture(image=image)
    return doc


def _docling() -> DoclingProcessor:
    return DoclingProcessor(logging.getLogger(__name__), None)


def test_a_later_parse_may_clear_the_note() -> None:
    assert is_clearable_parse_note(NOTE)


@pytest.mark.parametrize(("pictures", "noted"), [([], False), ([True], False), ([False], True), ([True, False], True)])
async def test_the_in_process_path_notes_the_record(pictures: list[bool], noted: bool) -> None:
    proc, _, graph, _ = _make_processor()
    graph.get_document.return_value = _base_record_dict(mimeType=WORD_MIME)
    graph.update_node = AsyncMock(return_value=True)
    proc.docling_processor = MagicMock(
        parse_document=AsyncMock(return_value=_document(WORD_MIME, pictures=pictures)),
        create_blocks=_docling().create_blocks,
    )
    with patch("app.events.processor.IndexingPipeline") as pipeline:
        pipeline.return_value = MagicMock(apply=AsyncMock())
        events = await _collect(proc.process_docx_document("a.docx", "rec-1", 1, "upload", "org-1", b"docx", "vr-1"))

    assert [e.event for e in events] == ["parsing_complete", "indexing_complete"]
    notes = [c.args[2]["indexingNote"] for c in graph.update_node.await_args_list if "indexingNote" in c.args[2]]
    assert notes == ([NOTE] if noted else [])
    assert ("rec-1" in proc.fallback_noted) is noted  # so the end of the run keeps the note it just wrote


@pytest.mark.parametrize(("mimetype", "pictures", "noted"), [
    (WORD_MIME, [True, False], True),
    (WORD_MIME, [True], False),
    # A deck's chart is a picture without an image too, and its text is indexed beside it.
    (DECK_MIME, [False], False),
])
async def test_the_parsing_service_path_hands_over_the_note(mimetype: str, pictures: list[bool], noted: bool) -> None:
    body = {
        "success": True, "block_container": None, "provider_used": "docling", "metadata": {"record_name": "file"},
        "raw_document": _document(mimetype, pictures=pictures).model_dump_json(),
    }
    answer = httpx.Response(200, json=body, request=httpx.Request("POST", "http://parsing/api/v1/parse"))
    client = ParsingClient(service_url="http://parsing:8092", max_retries=1)
    with (
        patch.object(client, "_post_multipart", new=AsyncMock(return_value=answer)),
        patch.object(client, "_get_docling_processor", return_value=_docling()),
    ):
        result = await client.parse(file_content=b"x", record_name="file", provider=ParserProvider.DOCLING)

    assert result.metadata.get(INDEXING_NOTE_KEY) == (NOTE if noted else None)
    assert result.metadata["record_name"] == "file"
