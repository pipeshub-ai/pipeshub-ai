"""A large record's spool file reaches the parser as the same content as its bytes would.

``EventProcessor.on_event`` takes the record's ``SpoolHandle`` next to the payload. The parsers that open a file
(PDF layout, Docling for DOCX and PPTX, the workbook load) are handed the handle; every other reader is handed the
file's bytes. Each case below runs the real event handler twice, once with the bytes in ``payload["buffer"]`` and once
with the handle, and compares what the reader built (for the parsers that open a file) or what it was given (for
the others, which then build the same blocks from the same bytes).
"""
from __future__ import annotations

import json
import logging
import re
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.file_types import Route
from app.events import events as events_module
from app.events.events import FILE_READING_ROUTES
from app.events.processor import Processor
from app.modules.parsers.excel.excel_parser import ExcelParser
from app.modules.parsers.pdf.docling_processor import DoclingProcessor
from app.modules.parsers.pdf.pdfplumber_opencv_processor import (
    PDFPlumberOpenCVProcessor,
)
from app.services.messaging.config import (
    IndexingEvent,
    PipelineEvent,
    PipelineEventData,
)
from app.utils import spool as sp
from tests.support.office_samples import PLAIN_BY_EXTENSION
from tests.support.pdf_samples import text_pdf
from tests.unit.events.test_events import (
    _drain,
    _make_event_payload,
    _make_event_processor,
    _pdf_inspection,
)
from tests.unit.services.messaging.spool_support import serve, spool  # noqa: F401

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

LOG = logging.getLogger("spooled-parity")
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def shape(text: str) -> str:
    """A dump of blocks with the ids (random per conversion) numbered in order of first appearance."""
    seen: dict[str, str] = {}
    return UUID.sub(lambda m: seen.setdefault(m.group(0), f"id{len(seen)}"), text)


def handle_of(spool_: sp.RecordSpool, data: bytes) -> sp.SpoolHandle:
    handle = spool_.open_handle(len(data))
    handle.write(data)
    handle.close_writer()
    return handle


def csv_bytes() -> bytes:
    return b"id,name\n" + b"".join(f"{i},row {i}\n".encode() for i in range(200))


def txt_bytes() -> bytes:
    return b"first paragraph of a text file\n\nsecond paragraph with more words\n" * 40


def html_bytes() -> bytes:
    return b"<html><body><h1>Title</h1>" + b"<p>a paragraph</p>" * 40 + b"</body></html>"


def md_bytes() -> bytes:
    return b"# Heading\n\nsome *markdown* text\n\n- item one\n- item two\n" * 20


def code_bytes() -> bytes:
    return b"def add(a, b):\n    return a + b\n\n\nclass Thing:\n    pass\n" * 10


# kind -> (extension, mime type, content factory, the processor method that reads it, reads a file)
CASES: dict[str, tuple[str, str, Any, str, bool]] = {
    "pdf": ("pdf", "application/pdf", lambda: text_pdf(pages=2), "process_pdf_with_pdf_plumber", True),
    "docx": ("docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
             PLAIN_BY_EXTENSION["docx"], "process_docx_document", True),
    "pptx": ("pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation",
             PLAIN_BY_EXTENSION["pptx"], "process_pptx_document", True),
    "xlsx": ("xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
             PLAIN_BY_EXTENSION["xlsx"], "process_excel_document", True),
    "csv": ("csv", "text/csv", csv_bytes, "process_delimited_document", False),
    "txt": ("txt", "text/plain", txt_bytes, "process_txt_document", False),
    "html": ("html", "text/html", html_bytes, "process_html_document", False),
    "md": ("md", "text/markdown", md_bytes, "process_md_document", False),
    "code": ("py", "text/x-python", code_bytes, "process_code_document", False),
}


async def build_blocks(method: str, kwargs: dict[str, Any]) -> str:
    """What the real parser of a file-reading type builds from what the event handed it."""
    handle = kwargs.get("spool_handle")
    data = next((v for v in kwargs.values() if isinstance(v, (bytes, bytearray))), None) if handle is None else None
    source = handle if handle is not None else data
    assert source is not None, "the reader was given neither a file nor bytes"
    if method == "process_pdf_with_pdf_plumber":
        processor = PDFPlumberOpenCVProcessor(LOG, MagicMock())
        pages = await processor.parse_document("a.pdf", source)
        return shape((await processor.create_blocks(pages, skip_llm_enrichment=True)).model_dump_json())
    if method in ("process_docx_document", "process_pptx_document"):
        processor = DoclingProcessor(LOG, None)
        name = "a.docx" if method == "process_docx_document" else "a.pptx"
        document = await (processor.parse_spooled(name, source) if isinstance(source, sp.SpoolHandle) else processor.parse_document(name, source))
        return shape((await processor.create_blocks(document, skip_table_enrichment=True)).model_dump_json())
    parser = ExcelParser(LOG, MagicMock())
    if isinstance(source, sp.SpoolHandle):
        parser.load_workbook_from_spool(source)
    else:
        parser.load_workbook_from_binary(source)
    sheets = list(parser.workbook.sheetnames)
    with patch("app.services.paid_calls.table_sites.call_summary_model", AsyncMock(side_effect=RuntimeError("no model in a test"))):
        blocks = await parser.create_blocks(None)
    return shape(repr(sheets) + blocks.model_dump_json())


class Run:
    """One run of ``on_event`` with every processor method replaced by a recorder (the file-reading ones also build)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.built: dict[str, str] = {}
        self.payload_json: list[str] = []

    def install(self, processor: MagicMock, payload: dict[str, Any]) -> None:
        for name in dir(Processor):
            if name.startswith("process_"):
                setattr(processor, name, MagicMock(side_effect=self.reader(name, payload)))

    def reader(self, name: str, payload: dict[str, Any]) -> Any:  # noqa: ANN401
        async def read(**kwargs: Any) -> AsyncIterator[PipelineEvent]:  # noqa: ANN401
            self.calls.append((name, kwargs))
            # What a republish would serialise, at the moment the reader runs.
            self.payload_json.append(json.dumps({k: v for k, v in payload.items() if k != "buffer"}))
            if name in {c[3] for c in CASES.values() if c[4]}:
                self.built[name] = await build_blocks(name, kwargs)
            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id="rec-1"))
            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id="rec-1"))

        return read


async def run_event(kind: str, data: bytes, *, handle: sp.SpoolHandle | None, env: dict[str, str] | None = None) -> Run:
    ext, mime, _factory, _method, _reads_file = CASES[kind]
    ep, _logger, processor, graph = _make_event_processor()
    graph.get_document.return_value = {"_key": "rec-1", "recordType": "FILE"}
    event = _make_event_payload(extension=ext, mime_type=mime, buffer=None if handle is not None else data)
    run = Run()
    run.install(processor, event["payload"])
    with (
        patch.object(ep, "_find_duplicate_records", AsyncMock(return_value=[])),
        patch.dict("os.environ", {"ENABLE_PDFPLUMBER_PROCESSOR": "true", **(env or {})}),
        _pdf_inspection(),
    ):
        events = await _drain(ep.on_event(event, spool_handle=handle) if handle is not None else ep.on_event(event))
    assert [e.event for e in events][-1] == IndexingEvent.INDEXING_COMPLETE
    return run


@pytest.mark.parametrize("kind", list(CASES))
async def test_blocks_identical(kind: str, spool) -> None:  # noqa: F811
    """S6: the same content, whether it came as bytes or as the spool file."""
    _ext, _mime, factory, method, reads_file = CASES[kind]
    data = factory()
    from_bytes = await run_event(kind, data, handle=None)
    from_file = await run_event(kind, data, handle=handle_of(spool, data))

    (name_b, kwargs_b), (name_f, kwargs_f) = from_bytes.calls[-1], from_file.calls[-1]
    assert name_b == name_f == method
    assert "spool_handle" not in kwargs_b
    if reads_file:
        # The reader opened the file itself: nothing of the content is in the call, and the blocks are the same.
        assert isinstance(kwargs_f["spool_handle"], sp.SpoolHandle)
        assert not any(isinstance(v, (bytes, bytearray)) and v for v in kwargs_f.values())
        assert from_file.built[method] == from_bytes.built[method]
        assert from_file.built[method]  # something was built
    else:
        # A reader that cannot open a file gets the bytes (read once, by the event), so its blocks are the same.
        assert "spool_handle" not in kwargs_f
        given_b = next(v for v in kwargs_b.values() if isinstance(v, (bytes, bytearray)))
        given_f = next(v for v in kwargs_f.values() if isinstance(v, (bytes, bytearray)))
        assert bytes(given_f) == bytes(given_b) == data


async def test_a_half_converted_state_is_valid(spool, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    """Some readers take the file and the others read it into bytes, in the same process, in any order."""
    plan = ["csv", "docx", "txt", "xlsx", "html"]
    for kind in plan:
        data = CASES[kind][2]()
        run = await run_event(kind, data, handle=handle_of(spool, data))
        assert run.calls[-1][0] == CASES[kind][3]
    # Un-convert two of the four file readers: they are then given bytes and still build what the file would.
    monkeypatch.setattr(events_module, "FILE_READING_ROUTES", frozenset({Route.DOCX, Route.XLSX}))
    for kind in ("pdf", "docx", "pptx", "xlsx"):
        data = CASES[kind][2]()
        run = await run_event(kind, data, handle=handle_of(spool, data))
        reference = await run_event(kind, data, handle=None)
        name, kwargs = run.calls[-1]
        assert ("spool_handle" in kwargs) == (kind in ("docx", "xlsx"))
        assert run.built[name] == reference.built[name]


def test_the_file_reading_types_are_pinned() -> None:
    """A parser that starts (or stops) reading a file changes the memory a record needs: re-measure, then change this."""
    assert FILE_READING_ROUTES == frozenset({Route.PDF, Route.DOCX, Route.PPTX, Route.XLSX})


async def test_a_large_file_is_never_in_the_payload_or_the_event(spool) -> None:  # noqa: F811
    """The payload is serialised and republished, so the handle is not in it, nor is any copy of the file."""
    data = PLAIN_BY_EXTENSION["docx"]()
    handle = handle_of(spool, data)
    ep, _logger, processor, graph = _make_event_processor()
    graph.get_document.return_value = {"_key": "rec-1", "recordType": "FILE"}
    event = _make_event_payload(
        extension="docx", mime_type=CASES["docx"][1], buffer=None,
    )
    before = json.dumps(event["payload"], sort_keys=True)
    run = Run()
    run.install(processor, event["payload"])
    with patch.object(ep, "_find_duplicate_records", AsyncMock(return_value=[])):
        await _drain(ep.on_event(event, spool_handle=handle))
    assert json.dumps(event["payload"], sort_keys=True) == before
    assert run.payload_json and all("SpoolHandle" not in text for text in run.payload_json)
    assert not any(isinstance(v, sp.SpoolHandle) for v in event.values())
    assert not any(isinstance(v, sp.SpoolHandle) for v in event["payload"].values())


async def test_below_the_threshold_no_handle_and_the_same_bytes(spool, serve) -> None:  # noqa: F811
    """G-S4: a record whose body is under the threshold is downloaded for real into bytes, reaches the parser as the
    very bytes it always did, and ``on_event`` is called exactly as it was (no handle argument)."""
    import contextlib

    from tests.unit.services.messaging.record_spool_support import build
    from tests.unit.services.messaging.spool_support import sized_handler

    size = 10 * 1024
    serve.add("/small", sized_handler(size))
    base = await serve.up()
    seen: dict[str, Any] = {}

    async def finish(data: dict, *args: object, **kwargs: object) -> AsyncIterator[PipelineEvent]:
        seen.update(args=args, kwargs=kwargs, buffer=data["payload"].get("buffer"))
        yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id="r1"))
        yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id="r1"))

    handler, payload, handles, patches = build(spool, finish)
    payload["signedUrl"] = f"{base}/small"
    patches.pop(0)  # the real download
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        async for _ in handler.process_event("newRecord", payload):
            pass
    assert handles == []
    assert seen["args"] == () and seen["kwargs"] == {}
    assert seen["buffer"] == b"x" * size


async def test_a_pushed_record_large_enough_to_spool_reaches_its_blocks_reader_as_the_bytes(spool) -> None:  # noqa: F811
    """A pushed record's revision is bound from the bytes it downloaded (``_downloaded_revision``), and its values are
    accepted only under that revision. A spooled push is not a file-reading route: the reader gets the file's bytes,
    exactly, so the revision binding holds for a large push as for a small one."""
    from app.modules.pipeline.fingerprint import content_revision

    doc = json.dumps({"blocks": [{"index": 0, "type": "text", "data": "x" * 200_000}], "block_groups": [],
                      "pushOrigin": True}).encode()
    handle = handle_of(spool, doc)
    ep, _logger, processor, graph = _make_event_processor()
    graph.get_document.return_value = {"_key": "rec-1", "recordType": "FILE"}
    seen: list[object] = []

    async def process_blocks(**kwargs: Any) -> AsyncIterator[PipelineEvent]:  # noqa: ANN401
        seen.append(kwargs["blocks_data"])
        yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id="rec-1"))
        yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id="rec-1"))

    processor.process_blocks = process_blocks
    event = _make_event_payload(extension="blocks", mime_type="application/blocks", buffer=None)
    with patch.object(ep, "_find_duplicate_records", AsyncMock(return_value=[])):
        events = await _drain(ep.on_event(event, spool_handle=handle))
    assert [e.event for e in events][-1] == IndexingEvent.INDEXING_COMPLETE
    assert len(seen) == 1 and isinstance(seen[0], bytes) and seen[0] == doc
    assert content_revision(seen[0]) == content_revision(doc)
    handle.release()
