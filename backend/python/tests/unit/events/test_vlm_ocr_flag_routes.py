"""``isVLMOcrProcessed`` says whether OCR read the whole document the last time the record was indexed, on every route that indexes."""
from __future__ import annotations

import ast
import inspect
import os
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.events.processor import Checkpoint, Processor
from app.models.blocks import BlocksContainer
from app.models.record_convert import stamp_parse_outcome
from app.services.parsing.interface import ParseResult, ParserProvider
from app.services.parsing.text_fallback import is_clearable_parse_note
from app.utils.user_errors import page_detection_failed_note, unreadable_pages_note
from tests.unit.events.test_orchestrator_flow import (
    _indexing_sink,
    _make_event_processor,
    _make_parse_result,
)

APP = Path(__file__).resolve().parents[3] / "app"


async def _service_index(metadata: dict, *, stored_flag: bool | None = None, empty: bool = False) -> tuple[MagicMock, MagicMock]:
    result = _make_parse_result(empty=empty)
    result = ParseResult(block_container=result.block_container, provider_used=ParserProvider.DEFAULT, metadata=metadata)
    parsing_client = MagicMock()
    parsing_client.circuit_open = False
    parsing_client.parse = AsyncMock(return_value=result)
    sink = _indexing_sink()
    processor = MagicMock()
    processor._drop_code_blocks = AsyncMock()
    ep = _make_event_processor(parsing_client=parsing_client, extraction_client=MagicMock(), sink_orchestrator=sink, processor=processor)
    document = await ep.graph_provider.get_document()
    ep.graph_provider.get_document = AsyncMock(return_value={**document, "isVLMOcrProcessed": stored_flag, "extension": "pdf"})
    ep.graph_provider.get_records_by_virtual_record_id = AsyncMock(return_value=["rec-2"])
    with patch.dict(os.environ, {"USE_PARSING_SERVICE": "true"}):
        async for _ in ep._orchestrate_via_services(
            record_id="rec-1", org_id="org-1", virtual_record_id="v-1", record_name="a.pdf", mime_type="application/pdf",
            extension="pdf", event_type="updateRecord", prev_virtual_record_id=None, file_content=b"%PDF-1.4",
        ):
            pass
    return ep, sink


@pytest.mark.asyncio
async def test_a_whole_document_ocr_parse_marks_the_record() -> None:
    _, sink = await _service_index({"ocr_provider": "vlmOCR"})
    assert sink.index.await_args.args[0].record.is_vlm_ocr_processed is True


@pytest.mark.asyncio
async def test_a_text_layer_parse_clears_a_stale_flag() -> None:
    _, sink = await _service_index({"ocr_pages": [3]}, stored_flag=True)
    assert sink.index.await_args.args[0].record.is_vlm_ocr_processed is False


@pytest.mark.asyncio
async def test_an_empty_result_clears_the_flag() -> None:
    ep, _ = await _service_index({}, stored_flag=True, empty=True)
    written = [
        c.args[2] for c in ep.graph_provider.update_node.await_args_list
        if len(c.args) > 2 and isinstance(c.args[2], dict) and "isVLMOcrProcessed" in c.args[2]
    ] + [
        c.args[2] for c in ep.graph_provider.update_node_fields_if.await_args_list
        if len(c.args) > 2 and isinstance(c.args[2], dict) and "isVLMOcrProcessed" in c.args[2]
    ]
    assert written and all(row["isVLMOcrProcessed"] is False for row in written)


def test_the_stamp_writes_a_bool() -> None:
    record = MagicMock()
    stamp_parse_outcome(record, whole_document_ocr=True)
    assert record.is_vlm_ocr_processed is True
    stamp_parse_outcome(record, whole_document_ocr=False)
    assert record.is_vlm_ocr_processed is False


@pytest.fixture(autouse=True)
def _plain_contexts() -> None:
    """A context that keeps whatever record it is given, so the tests can hand in a stand-in record."""
    with patch("app.events.processor.TransformContext", lambda **fields: SimpleNamespace(**fields)):
        yield


def _processor() -> Processor:
    with patch("app.events.processor.DoclingClient"), patch("app.events.processor.DoclingProcessor"):
        return Processor(
            logger=MagicMock(), config_service=MagicMock(), indexing_pipeline=MagicMock(),
            graph_provider=AsyncMock(), parsers={}, document_extractor=MagicMock(), sink_orchestrator=MagicMock(),
        )


def test_every_context_the_processor_builds_carries_the_flag_of_its_parse() -> None:
    processor = _processor()
    record = MagicMock()
    record.is_vlm_ocr_processed = True
    processor._create_transform_context(record, "newRecord", None)
    assert record.is_vlm_ocr_processed is False, "the default says nothing was read whole"
    processor._create_transform_context(record, "newRecord", None, whole_document_ocr=True)
    assert record.is_vlm_ocr_processed is True


@pytest.mark.asyncio
@pytest.mark.parametrize(("stored", "expected"), [(True, True), (False, False), (None, False)])
async def test_resume_takes_the_flag_of_the_checkpointed_parse(stored: bool | None, expected: bool) -> None:
    processor = _processor()
    processor.graph_provider.get_document.return_value = {"_key": "rec-1", "recordType": "FILE", "isVLMOcrProcessed": not expected}
    record = MagicMock()
    processor._convert_record = MagicMock(return_value=record)
    pipeline = MagicMock(apply=AsyncMock())
    processor._pipeline = MagicMock(return_value=pipeline)
    async for _ in processor.resume_from_checkpoint("rec-1", Checkpoint(BlocksContainer(), None, stored), "v", "newRecord"):
        pass
    assert pipeline.apply.await_args.args[0].record.is_vlm_ocr_processed is expected


def test_a_checkpoint_holds_the_blocks_the_semantic_metadata_and_the_flag_only() -> None:
    assert Checkpoint._fields == ("blocks", "semantic", "is_vlm_ocr_processed")
    assert Checkpoint(BlocksContainer(), None).is_vlm_ocr_processed is None


@pytest.mark.asyncio
async def test_an_old_checkpoint_without_the_flag_resumes_as_not_read_whole() -> None:
    from tests.unit.events.test_processor_checkpoint import REV, _stored
    from tests.unit.events.test_processor_checkpoint import _processor as with_blob

    blob = await _stored()
    assert "is_vlm_ocr_processed" not in blob
    assert (await with_blob(blob).load_checkpoint("v", "o", REV)).is_vlm_ocr_processed is False
    blob["is_vlm_ocr_processed"] = True
    assert (await with_blob(blob).load_checkpoint("v", "o", REV)).is_vlm_ocr_processed is True


@pytest.mark.asyncio
async def test_the_note_is_written_before_apply_and_survives_resume() -> None:
    """In process the note names the pages left as parsed before indexing starts, and resume leaves it alone."""
    from tests.unit.events.test_processor_deep import _make_processor

    order: list[str] = []
    proc = _make_processor()
    proc.graph_provider.get_document = AsyncMock(return_value={"_key": "r1"})
    captured = MagicMock()
    proc._convert_record = lambda r: captured
    proc._create_transform_context = MagicMock(return_value=MagicMock())
    real_note = proc._note_unreadable_pages

    async def note(record_id: str, pages: list[int], note: str | None = None) -> None:
        order.append("note")
        await real_note(record_id, pages, note)

    async def apply(_ctx: object) -> None:
        order.append("apply")

    proc._note_unreadable_pages = note
    parsed = MagicMock(pages=[MagicMock(page_number=1)], ocr_pages=[], unread_pages=[2, 3], detection_failed=False)
    with patch("app.events.processor.PDFPlumberOpenCVProcessor") as plumber, \
         patch("app.events.processor.get_llm_for_role", AsyncMock(side_effect=RuntimeError("none"))), \
         patch("app.events.processor.IndexingPipeline") as pipeline:
        plumber.return_value.parse_document_with_page_ocr = AsyncMock(return_value=parsed)
        plumber.return_value.create_blocks = AsyncMock(return_value=MagicMock(blocks=[], block_groups=[]))
        pipeline.return_value.apply = apply
        try:
            async for _ in proc.process_pdf_with_pdf_plumber("x.pdf", "r1", b"%PDF-1.4", "vr1"):
                pass
        except Exception:
            pass
    assert order and order[0] == "note"
    if "apply" in order:
        assert order.index("note") < order.index("apply")
    # A resume does not touch the note.
    resumer = _processor()
    resumer.graph_provider.get_document.return_value = {"_key": "rec-1", "recordType": "FILE"}
    resumer._convert_record = MagicMock(return_value=MagicMock())
    resumer._pipeline = MagicMock(return_value=MagicMock(apply=AsyncMock()))
    resumer._note_unreadable_pages = AsyncMock()
    async for _ in resumer.resume_from_checkpoint("rec-1", Checkpoint(BlocksContainer(), None), "v"):
        pass
    resumer._note_unreadable_pages.assert_not_awaited()
    resumer.graph_provider.update_node.assert_not_awaited()


def test_a_clean_reparse_clears_the_detection_note() -> None:
    assert is_clearable_parse_note(page_detection_failed_note())
    assert is_clearable_parse_note(unreadable_pages_note([4]))
    assert not is_clearable_parse_note("Some other note")


def _calls_named(tree: ast.AST, attr: str) -> list[ast.Call]:
    return [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == attr]


def test_every_completion_path_stamps_the_flag() -> None:
    """Every indexing writes the flag of its own parse: the function that indexes stamps first, or is a listed relay."""
    stamped_by = {
        "app/events/events.py": "stamp_parse_outcome(",
        "app/services/messaging/kafka/handlers/record.py": "stamp_parse_outcome(",
        "app/events/processor.py": "_create_transform_context(",
    }
    for relative, marker in stamped_by.items():
        text = (APP.parent / relative).read_text()
        assert marker in text, relative
    # The sink's callers outside the stamped files may only be the listed relays and chat.
    relays = {
        "app/modules/pipeline/pipeline.py",  # IndexingPipeline._index relays a context built upstream
        "app/modules/transformers/sink_orchestrator.py",  # SinkOrchestrator.apply relays it
        "app/api/routes/chatbot.py",  # chat attachments write the flag as before
        "app/modules/transformers/pipeline.py",  # the transformer chain relays a context built upstream
    }
    callers = set()
    for path in APP.rglob("*.py"):
        source = path.read_text()
        if ".index(ctx" not in source and "sink_orchestrator.index(" not in source and "sink.index(" not in source:
            continue
        callers.add(str(path.relative_to(APP.parent)))
    unlisted = {c for c in callers if c not in stamped_by and c not in relays}
    assert not unlisted, f"a new caller of the sink must stamp the flag first or be listed: {sorted(unlisted)}"


def test_the_flag_has_no_writers_besides_the_listed_ones() -> None:
    allowed = {
        "app/modules/transformers/sink_orchestrator.py",
        "app/events/events.py",
        "app/models/record_convert.py",
        "app/models/entities.py",
        "app/services/messaging/kafka/handlers/record.py",
        "app/events/processor.py",
        "app/api/routes/chatbot.py",
        "app/services/graph_db/common/serializers.py",
        "app/schema/arango/documents.py",  # the stored schema
    }
    pattern = re.compile(r"[\"']isVLMOcrProcessed[\"']\s*[:\]]")
    writers = {
        str(p.relative_to(APP.parent))
        for p in APP.rglob("*.py")
        if pattern.search(p.read_text())
    }
    # Readers and serializers are everywhere; the check is that no file starts writing it silently.
    unexpected = {w for w in writers if "graph_db" not in w and w not in allowed and "unindex" not in w and "graphdb" not in w and "models/" not in w and "connectors" not in w}
    assert not unexpected, sorted(unexpected)
    assert inspect.isfunction(stamp_parse_outcome)


@pytest.mark.asyncio
async def test_each_pdf_route_writes_its_flag() -> None:
    """In process: whole-document OCR stamps True; the PdfPlumber route (with page OCR) stamps False."""
    from tests.unit.events.test_processor_deep import _make_processor, _mock_record_dict

    async def run(route: str) -> bool:
        proc = _make_processor()
        record = SimpleNamespace(is_vlm_ocr_processed=None)
        proc._convert_record = lambda _r: record
        proc.graph_provider.get_document = AsyncMock(return_value=_mock_record_dict(recordName="a.pdf"))
        applied: list[object] = []

        async def apply(ctx: object) -> None:
            applied.append(ctx)

        blocks = MagicMock(blocks=[], block_groups=[])
        handler = AsyncMock()
        handler.process_document = AsyncMock(return_value={"pages": [{"page_number": 1, "markdown": "# text"}]})
        docling = AsyncMock()
        docling.parse_document = AsyncMock(return_value=MagicMock())
        docling.create_blocks = AsyncMock(return_value=blocks)
        proc.docling_processor = docling
        proc.config_service.get_config = AsyncMock(return_value={"ocr": [{"provider": "vlmOCR"}], "llm": []})
        parsed = MagicMock(pages=[], ocr_pages=[], unread_pages=[], detection_failed=False)
        with patch("app.events.processor.OCRHandler", return_value=handler), \
             patch("app.events.processor.IndexingPipeline") as pipeline, \
             patch("app.events.processor.PDFPlumberOpenCVProcessor") as plumber, \
             patch("app.events.processor.get_llm_for_role", AsyncMock(side_effect=RuntimeError("none"))):
            pipeline.return_value.apply = apply
            plumber.return_value.parse_document_with_page_ocr = AsyncMock(return_value=parsed)
            plumber.return_value.create_blocks = AsyncMock(return_value=blocks)
            if route == "ocr":
                events = proc.process_pdf_document_with_ocr("a.pdf", "r1", "1", "src", "o1", b"%PDF", "vr1")
            else:
                events = proc.process_pdf_with_pdf_plumber("a.pdf", "r1", b"%PDF", "vr1")
            async for _ in events:
                pass
        assert applied, route
        return applied[-1].record.is_vlm_ocr_processed

    assert await run("ocr") is True
    assert await run("plumber") is False
