"""A record whose OCR could not read some pages whole says which, on both paths; a later run that reads every page drops it."""
from __future__ import annotations

import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.ai_models import OCRProvider
from app.services.parsing.text_fallback import (
    INDEXING_NOTE_KEY,
    indexed_as_text_note,
    is_clearable_parse_note,
)
from app.utils.user_errors import (
    PDF_PAGE_LIMIT_NOTE,
    is_unreadable_pages_note,
    unreadable_pages_note,
)
from tests.unit.events.test_orchestrator_flow import (
    _make_event_data,
    _make_event_processor,
)

NOTE = unreadable_pages_note([19, 20, 21, 22, 23])


def test_the_note_names_the_pages_as_ranges() -> None:
    assert NOTE == "Text on pages 19–23 could not be fully read and may be missing from search and chat."
    assert unreadable_pages_note([4]) == "Text on page 4 could not be fully read and may be missing from search and chat."
    assert unreadable_pages_note([3, 1, 5, 4]).startswith("Text on pages 1, 3–5 ")
    assert is_unreadable_pages_note(NOTE)
    assert not is_unreadable_pages_note(PDF_PAGE_LIMIT_NOTE)
    assert not is_unreadable_pages_note(None)


def test_only_the_notes_a_parse_writes_are_cleared_by_one() -> None:
    assert is_clearable_parse_note(NOTE)
    assert is_clearable_parse_note(indexed_as_text_note("json"))
    assert not is_clearable_parse_note(PDF_PAGE_LIMIT_NOTE)
    assert not is_clearable_parse_note(None)


# ---- parsing-service path ------------------------------------------------------------------------------------------

async def _service_parse(unreadable: list[int] | None) -> dict:
    from app.services.parsing.providers.ocr_parser import OCRParser

    handler = MagicMock(provider=OCRProvider.VLM_OCR.value)
    result = {"pages": [{"page_number": 1, "markdown": "text"}]}
    if unreadable is not None:
        result["unreadable_pages"] = unreadable
    handler.process_document = AsyncMock(return_value=result)
    md_parser = MagicMock(parse_to_blocks=AsyncMock(return_value=None))
    return (await OCRParser(handler, md_parser).parse(b"%PDF", "a.pdf")).metadata


async def test_the_service_parser_hands_the_note_to_the_status_write() -> None:
    assert (await _service_parse([19, 20, 21, 22, 23]))[INDEXING_NOTE_KEY] == NOTE
    assert INDEXING_NOTE_KEY not in await _service_parse([])
    assert INDEXING_NOTE_KEY not in await _service_parse(None)


async def test_a_service_run_that_reads_every_page_clears_the_old_note() -> None:
    ep = _make_event_processor(parsing_client=MagicMock(), extraction_client=MagicMock(), sink_orchestrator=MagicMock())
    ep.update_record_fields = AsyncMock(return_value=True)
    await ep._persist_parsing_completed({"_key": "r", "indexingNote": NOTE}, None, None, None)
    assert ep.update_record_fields.await_args.args[1]["indexingNote"] is None
    await ep._persist_parsing_completed({"_key": "r", "indexingNote": PDF_PAGE_LIMIT_NOTE}, None, None, None)
    assert "indexingNote" not in ep.update_record_fields.await_args.args[1]


# ---- in-process path -----------------------------------------------------------------------------------------------

async def _in_process(unreadable: list[int]) -> MagicMock:
    from tests.unit.events.test_processor import (
        _base_record_dict,
        _collect,
        _make_processor,
    )

    proc, _, gp, config = _make_processor()
    gp.get_document.return_value = _base_record_dict(mimeType="application/pdf")
    gp.update_node = AsyncMock(return_value=True)
    config.get_config = AsyncMock(return_value={"ocr": [{"provider": OCRProvider.VLM_OCR.value, "configuration": {}}]})
    with patch("app.events.processor.OCRHandler") as handler_cls, patch("app.events.processor.IndexingPipeline") as pipeline:
        handler_cls.return_value.process_document = AsyncMock(return_value={
            "pages": [{"page_number": 1, "markdown": "# text"}], "unreadable_pages": unreadable,
        })
        proc.docling_processor = AsyncMock()
        proc.docling_processor.create_blocks.return_value = MagicMock(blocks=[], block_groups=[])
        pipeline.return_value = AsyncMock()
        await _collect(proc.process_pdf_document_with_ocr(
            recordName="a.pdf", recordId="rec-1", version=1, source="upload", orgId="org-1",
            pdf_binary=b"pdf", virtual_record_id="vr-1",
        ))
    return proc


async def test_the_in_process_path_writes_the_note_and_marks_it_fresh() -> None:
    proc = await _in_process([19, 20, 21, 22, 23])
    writes = [c.args[2] for c in proc.graph_provider.update_node.await_args_list if "indexingNote" in c.args[2]]
    assert writes == [{"indexingNote": NOTE}]
    assert "rec-1" in proc.fallback_noted  # so the end of the run does not clear the note it just wrote


async def test_the_in_process_path_writes_no_note_when_every_page_was_read() -> None:
    proc = await _in_process([])
    assert not [c for c in proc.graph_provider.update_node.await_args_list if "indexingNote" in c.args[2]]
    assert "rec-1" not in proc.fallback_noted


async def test_an_in_process_run_that_reads_every_page_clears_the_old_note() -> None:
    record = {
        "_key": "rec-1", "orgId": "org-1", "recordName": "a.md", "recordType": "FILE", "indexingStatus": "NOT_STARTED",
        "mimeType": "text/markdown", "connectorName": None, "origin": "UPLOAD", "externalRecordId": "e",
        "connectorId": "c", "createdAtTimestamp": 1, "updatedAtTimestamp": 1, "indexingNote": NOTE,
    }

    async def parsed(*_a, **_k):  # noqa: ANN202
        from app.events.events import IndexingEvent, PipelineEvent, PipelineEventData

        for event in (IndexingEvent.PARSING_COMPLETE, IndexingEvent.INDEXING_COMPLETE):
            yield PipelineEvent(event=event, data=PipelineEventData(record_id="rec-1"))

    processor = MagicMock(fallback_noted=set())
    processor.process_md_document = parsed
    ep = _make_event_processor(processor=processor)
    ep.graph_provider.get_document = AsyncMock(side_effect=lambda *a, **k: dict(record))
    ep.update_record_fields = AsyncMock(return_value=True)
    data = _make_event_data()
    data["payload"].update(extension="md", mimeType="text/markdown", recordName="a.md", buffer=b"# hi")
    with patch.dict(os.environ, {"USE_PARSING_SERVICE": "false"}):
        _ = [e async for e in ep.on_event(data)]
    cleared = [c.args[1] for c in ep.update_record_fields.await_args_list if c.args[1] == {"indexingNote": None}]
    assert cleared, "the old unreadable-pages note was left on a record whose pages were all read"


@pytest.mark.parametrize("note", [NOTE, indexed_as_text_note("json")])
async def test_the_end_of_an_in_process_run_clears_either_parse_note(note: str) -> None:
    ep = _make_event_processor(parsing_client=MagicMock(), extraction_client=MagicMock(), sink_orchestrator=MagicMock())
    ep.update_record_fields = AsyncMock(return_value=True)
    ep.processor.fallback_noted = set()
    ep.stale_fallback_notes["r"] = {"_key": "r", "indexingNote": note}
    await ep._finish_stale_fallback_note("r", completed=True)
    assert ep.update_record_fields.await_args.args[1] == {"indexingNote": None}
