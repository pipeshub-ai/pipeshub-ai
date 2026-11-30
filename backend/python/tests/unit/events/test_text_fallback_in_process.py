"""In process, a JSON or YAML file the typed parser rejects is indexed as text when its bytes are text."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.exceptions.indexing_exceptions import DocumentProcessingError
from tests.unit.events.test_empty_file_ends_empty import _graph, _processor

if TYPE_CHECKING:
    from app.events.processor import Processor


async def _run(content: bytes) -> tuple[Processor, MagicMock]:
    graph = _graph("c.json", "json", "application/json")
    proc = _processor(graph)
    proc._pipeline = MagicMock(return_value=MagicMock(apply=AsyncMock()))
    async for _ in proc.process_structured_document(
        recordName="c.json", recordId="rec-1", file_content=content, virtual_record_id="vr-1", extension="json",
    ):
        pass
    return proc, graph


@pytest.mark.asyncio
async def test_text_the_json_parser_rejects_is_indexed_as_text() -> None:
    proc, _ = await _run(b'{"a": 1 "b": 2')
    proc._pipeline.return_value.apply.assert_awaited_once()
    ctx = proc._pipeline.return_value.apply.await_args.args[0]
    blocks = ctx.record.block_containers.blocks
    assert any('"a": 1 "b": 2' in str(b.data) for b in blocks)


@pytest.mark.asyncio
async def test_bytes_that_are_not_text_still_fail_the_file() -> None:
    with pytest.raises(DocumentProcessingError):
        await _run(b"\x00\x01\x02\xff" * 64)


async def _run_html(page: bytes, parser_error: Exception | None) -> tuple[Processor, MagicMock, list[Any]]:
    graph = _graph("p.html", "html", "text/html")
    proc = _processor(graph)
    proc._pipeline = MagicMock(return_value=MagicMock(apply=AsyncMock()))
    html_parser = MagicMock()
    html_parser.parse_to_blocks = AsyncMock(side_effect=parser_error)
    html_parser.clean_html = MagicMock(side_effect=lambda h: h)
    html_parser.replace_relative_image_urls = MagicMock(side_effect=lambda h: h)
    html_parser.extract_and_replace_images = MagicMock(side_effect=lambda h: (h, []))
    proc.parsers["html"] = html_parser
    events = [e async for e in proc.process_html_document("p.html", "rec-1", 1, "src", "org-1", page, "vr-1")]
    return proc, graph, events


@pytest.mark.asyncio
async def test_html_the_reader_rejects_is_indexed_as_text_with_a_note() -> None:
    proc, graph, events = await _run_html(b"<p>stored on your computer</p>", RuntimeError("reader failed"))
    proc._pipeline.return_value.apply.assert_awaited_once()
    blocks = proc._pipeline.return_value.apply.await_args.args[0].record.block_containers.blocks
    assert any("stored on your computer" in str(b.data) for b in blocks)
    notes = [c.args[2] for c in graph.update_node.await_args_list if len(c.args) > 2 and "indexingNote" in c.args[2]]
    assert notes and "plain text" in notes[0]["indexingNote"]
    assert [e.event.value for e in events][-1] == "indexing_complete"


@pytest.mark.asyncio
async def test_a_record_that_is_gone_is_not_turned_into_text() -> None:
    from app.exceptions.indexing_exceptions import RecordDeletedError

    with pytest.raises(RecordDeletedError):
        await _run_html(b"<p>x</p>", RecordDeletedError("rec-1"))


async def _run_msg(content: bytes) -> tuple[Processor, list[Any]]:
    from unittest.mock import patch

    from app.services.parsing.interface import UnreadableFileError

    graph = _graph("404.msg", "msg", "application/vnd.ms-outlook")
    proc = _processor(graph)
    proc._pipeline = MagicMock(return_value=MagicMock(apply=AsyncMock()))
    with patch("app.events.processor.parse_pool.run_blocking", side_effect=UnreadableFileError("msg", "damaged")):
        return proc, [e async for e in proc.process_msg_document("404.msg", "rec-1", 1, "src", "org-1", content, "vr-1")]


@pytest.mark.asyncio
async def test_a_text_file_named_msg_is_indexed_as_text() -> None:
    proc, _ = await _run_msg(b"not found\n")
    blocks = proc._pipeline.return_value.apply.await_args.args[0].record.block_containers.blocks
    assert any("not found" in str(b.data) for b in blocks)


@pytest.mark.asyncio
async def test_a_binary_file_named_msg_keeps_its_reason() -> None:
    from app.services.parsing.interface import UnreadableFileError

    with pytest.raises(UnreadableFileError):
        await _run_msg(bytes(range(256)) * 4)


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["worker", "abandoned", "memory"])
async def test_in_process_html_pool_stops_are_not_read_as_text(stop: str) -> None:
    from app.modules.parsers.parse_pool import ParseAbandonedError, ParseWorkerError

    exc = {"worker": ParseWorkerError("Processing timed out", "timed_out"),
           "abandoned": ParseAbandonedError("pool shutting down"), "memory": MemoryError()}[stop]
    with pytest.raises((ParseWorkerError, ParseAbandonedError, MemoryError, DocumentProcessingError)) as caught:
        await _run_html(b"<p>readable</p>", exc)
    assert "plain text" not in str(caught.value)


@pytest.mark.asyncio
async def test_in_process_structured_worker_stop_is_not_read_as_text() -> None:
    from unittest.mock import AsyncMock, MagicMock

    from app.modules.parsers.parse_pool import ParseWorkerError

    graph = _graph("c.json", "json", "application/json")
    proc = _processor(graph)
    proc._pipeline = MagicMock(return_value=MagicMock(apply=AsyncMock()))
    proc.parsers["json"] = MagicMock(parse=AsyncMock(side_effect=ParseWorkerError("Processing timed out", "timed_out")))
    with pytest.raises(DocumentProcessingError):
        async for _ in proc.process_structured_document(
            recordName="c.json", recordId="rec-1", file_content=b'{"a": 1}', virtual_record_id="vr-1", extension="json",
        ):
            pass
    proc._pipeline.return_value.apply.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_clean_in_process_dispatch_clears_the_note_a_fallback_left() -> None:
    from app.events.events import EventProcessor  # noqa: F401
    from app.services.parsing.text_fallback import indexed_as_text_note
    from tests.unit.events.test_orchestrator_flow import _make_event_processor

    ep = _make_event_processor(parsing_client=MagicMock(), extraction_client=MagicMock(), sink_orchestrator=MagicMock())
    ep.update_record_fields = AsyncMock(return_value=True)
    await ep._clear_text_fallback_note({"_key": "r", "indexingNote": indexed_as_text_note("json")})
    assert ep.update_record_fields.await_args.args[1] == {"indexingNote": None}
    ep.update_record_fields.reset_mock()
    await ep._clear_text_fallback_note({"_key": "r", "indexingNote": "Indexed before the 500-page limit"})
    ep.update_record_fields.assert_not_awaited()


@pytest.mark.asyncio
async def test_in_process_html_fallback_decodes_in_the_parse_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.parsers import parse_pool

    seen: list[dict[str, object]] = []
    real_submit = parse_pool.submit

    async def spy(fn: Any, *args: object, **kwargs: object) -> object:  # noqa: ANN401
        seen.append(dict(kwargs))
        return await real_submit(fn, *args, **kwargs)

    monkeypatch.setattr(parse_pool, "submit", spy)
    await _run_html(b"<p>stored on your computer</p>", RuntimeError("reader failed"))
    assert seen and seen[0]["size"] == len(b"<p>stored on your computer</p>")


# ---- review threads --------------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_docling_content_refusal_in_process_falls_back_to_text() -> None:
    refusal = DocumentProcessingError("Failed to parse HTML: failure", details={"status": "failure"})
    proc, _, _ = await _run_html(b"<p>stored on your computer</p>", refusal)
    blocks = proc._pipeline.return_value.apply.await_args.args[0].record.block_containers.blocks
    assert any("stored on your computer" in str(b.data) for b in blocks)


@pytest.mark.asyncio
async def test_a_string_page_in_the_text_fallback_is_read_like_bytes() -> None:
    import base64

    png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 12).decode()
    page = f'<p>stored</p><img src="data:image/png;base64,{png}">'
    proc, _, _ = await _run_html(page, RuntimeError("reader failed"))  # type: ignore[arg-type]
    blocks = proc._pipeline.return_value.apply.await_args.args[0].record.block_containers.blocks
    assert any("stored" in str(b.data) for b in blocks)
    assert not any(png[:40] in str(b.data) for b in blocks)


@pytest.mark.asyncio
async def test_in_process_html_and_msg_attempts_are_counted_when_they_succeed() -> None:
    from app.services.parsing.text_fallback import text_fallback_stats

    before = text_fallback_stats()["parses"]
    graph = _graph("p.html", "html", "text/html")
    proc = _processor(graph)
    proc._pipeline = MagicMock(return_value=MagicMock(apply=AsyncMock()))
    html_parser = MagicMock()
    html_parser.parse_to_blocks = AsyncMock(return_value=MagicMock(blocks=[], block_groups=[]))
    html_parser.clean_html = MagicMock(side_effect=lambda h: h)
    html_parser.replace_relative_image_urls = MagicMock(side_effect=lambda h: h)
    html_parser.extract_and_replace_images = MagicMock(side_effect=lambda h: (h, []))
    proc.parsers["html"] = html_parser
    _ = [e async for e in proc.process_html_document("p.html", "rec-1", 1, "src", "org-1", b"<p>ok</p>", "vr-1")]
    after = text_fallback_stats()["parses"]
    assert after.get("html", 0) - before.get("html", 0) == 1

    from unittest.mock import patch

    with patch("app.events.processor.parse_pool.run_blocking", return_value="<p>mail</p>"):
        _ = [e async for e in proc.process_msg_document("a.msg", "rec-1", 1, "src", "org-1", b"x", "vr-1")]
    assert text_fallback_stats()["parses"].get("msg", 0) - before.get("msg", 0) == 1
