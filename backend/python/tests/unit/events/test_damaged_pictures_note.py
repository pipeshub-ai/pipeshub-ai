"""A record with an inline picture that does not decode says so, on both indexing paths."""
from __future__ import annotations

import base64
import io
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from PIL import Image

from app.models.blocks import Block, BlocksContainer, BlockType, DataFormat
from app.modules.parsers.html_parser.selectolax_html_parser import SelectolaxHtmlParser
from app.modules.parsers.image_parser.image_parser import ImageParser
from app.modules.parsers.markdown.markdown_it_parser import MarkdownItParser
from app.modules.parsers.unread_pictures import damaged_pictures_note
from app.utils.user_errors import images_without_address_note, unread_pictures_note
from tests.unit.events.test_orchestrator_flow import (
    _indexing_sink,
    _make_event_processor,
    _service_parsing_client,
)
from tests.unit.events.test_processor import (
    _base_record_dict,
    _collect,
    _make_processor,
)

NOTE = unread_pictures_note()


def _png(*, cut: bool) -> str:
    """A PNG data URI; *cut* keeps its header and half of its body."""
    buffer = io.BytesIO()
    Image.effect_noise((80, 80), 60).save(buffer, format="PNG")
    content = buffer.getvalue()
    return "data:image/png;base64," + base64.b64encode(content[: len(content) // 2] if cut else content).decode()


WHOLE, CUT = _png(cut=False), _png(cut=True)


def _container(*uris: str) -> BlocksContainer:
    text = Block(index=0, type=BlockType.TEXT, format=DataFormat.TXT, data="Some text.")
    images = [
        Block(index=i, type=BlockType.IMAGE, format=DataFormat.BASE64, data={"uri": uri}) for i, uri in enumerate(uris, 1)
    ]
    return BlocksContainer(blocks=[text, *images], block_groups=[])


@pytest.mark.parametrize(("uris", "noted"), [
    ([], False), ([WHOLE], False), ([CUT], True), ([WHOLE, CUT], True), (["https://host.test/a.png"], False),
])
async def test_a_container_is_noted_when_a_picture_in_it_does_not_decode(uris: list[str], noted: bool) -> None:
    assert await damaged_pictures_note(_container(*uris)) == (NOTE if noted else None)


async def _in_process(kind: str, content: str) -> tuple[list[str], set[str]]:
    proc, logger, graph, _ = _make_processor()
    graph.get_document.return_value = _base_record_dict()
    graph.update_node = AsyncMock(return_value=True)
    proc.parsers = {"md": MarkdownItParser(), "html": SelectolaxHtmlParser(), "png": ImageParser(logger)}
    if kind == "md":
        run = proc.process_md_document("a.md", "rec-1", content.encode(), "vr-1")
    elif kind == "html":
        run = proc.process_html_document("a.html", "rec-1", 1, "upload", "org-1", content.encode(), "vr-1")
    else:
        run = proc.process_blocks("a", "rec-1", 1, "upload", "org-1", content, "vr-1")
    with (
        patch("app.events.processor.IndexingPipeline") as pipeline,
        patch("app.events.processor.enhance_tables_with_llm", new=AsyncMock()),
    ):
        pipeline.return_value = MagicMock(apply=AsyncMock())
        events = await _collect(run)
    assert [e.event for e in events] == ["parsing_complete", "indexing_complete"]
    notes = [c.args[2]["indexingNote"] for c in graph.update_node.await_args_list if "indexingNote" in c.args[2]]
    return notes, proc.fallback_noted


def _content(kind: str, uri: str) -> str:
    if kind == "md":
        return f"# Plan\n\n![dot]({uri})\n\nText."
    if kind == "html":
        return f'<html><body><p>Text.</p><img src="{uri}"></body></html>'
    return json.dumps(_container(uri).model_dump(mode="json"))


@pytest.mark.parametrize("kind", ["md", "html", "blocks"])
@pytest.mark.parametrize(("uri", "noted"), [(WHOLE, False), (CUT, True)], ids=["whole", "cut"])
async def test_the_in_process_path_notes_the_record(kind: str, uri: str, noted: bool) -> None:
    notes, fresh = await _in_process(kind, _content(kind, uri))
    assert notes == ([NOTE] if noted else [])
    assert ("rec-1" in fresh) is noted  # so the end of the run keeps the note it just wrote


async def test_the_in_process_path_keeps_the_note_the_run_already_wrote() -> None:
    notes, _ = await _in_process("md", f"# Plan\n\n![a](images/a.png)\n\n![dot]({CUT})\n\nText.")
    assert notes == [images_without_address_note()]


@pytest.mark.parametrize(("uri", "parsers_note", "expected"), [
    (WHOLE, None, None), (CUT, None, NOTE), (CUT, "Another note.", "Another note."),
], ids=["whole", "cut", "keeps-the-parsers-note"])
async def test_the_parsing_service_path_notes_the_record(
    uri: str, parsers_note: str | None, expected: str | None
) -> None:
    client = _service_parsing_client()
    client.parse.return_value.block_container = _container(uri)
    client.parse.return_value.metadata = {"indexing_note": parsers_note} if parsers_note else {}
    ep = _make_event_processor(parsing_client=client, extraction_client=MagicMock(), sink_orchestrator=_indexing_sink())
    ep._persist_parsing_completed = AsyncMock()  # type: ignore[method-assign]
    _ = [e async for e in ep._orchestrate_via_services(
        record_id="rec-1", org_id="org-1", virtual_record_id="v-1", record_name="a.html", mime_type="text/html",
        extension="html", event_type="newRecord", prev_virtual_record_id=None, file_content=b"<p>", content_rev="rev-a",
    )]
    assert ep._persist_parsing_completed.await_args.args[3] == expected
