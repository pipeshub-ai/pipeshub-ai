"""A signed envelope (.p7m) reaches the handler of the file it holds, with that file's bytes."""
from __future__ import annotations

import hashlib
import io
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import ProgressStatus
from app.events.processor import Processor
from app.services.messaging.config import (
    IndexingEvent,
    PipelineEvent,
    PipelineEventData,
)
from app.services.resource_governor import shape_scan
from app.utils.user_errors import signed_file_without_content
from tests.support import new_type_samples as samples
from tests.unit.events.test_events import (
    _drain,
    _make_event_payload,
    _make_event_processor,
)
from tests.unit.events.test_events_file_types import _dispatch
from tests.unit.events.test_spooled_input_parity import handle_of, text_pdf
from tests.unit.modules.parsers.test_signed_envelope import signed
from tests.unit.services.messaging.spool_support import spool  # noqa: F401

_P7M = "application/pkcs7-mime"


@pytest.mark.parametrize(
    ("extension", "name", "content"),
    [
        ("p7m", "Minutes.docm.p7m", signed(samples.make_docm("s"))),  # as a connector names it
        ("p7m", "Minutes.docm", signed(samples.make_docm("s"))),  # as an upload is stored
        ("p7m", "Minutes.docm.p7m.p7m", signed(signed(samples.make_docm("s")))),
    ],
    ids=["connector", "upload", "signed-twice"],
)
async def test_the_held_file_is_prepared_and_read_like_any_other(extension: str, name: str, content: bytes) -> None:
    processor, routed = await _dispatch(extension, _P7M, content, name=name)
    assert routed == ["process_docx_document"]
    # The macro-enabled package inside was rewritten as a plain .docx: the usual prep step ran on the held file.
    data = processor.process_docx_document.call_args.kwargs["docx_binary"]
    assert "word/vbaProject.bin" not in zipfile.ZipFile(io.BytesIO(data)).namelist()
    assert samples.VBA_MARKER not in data


@pytest.mark.parametrize(
    "content",
    [signed(samples.make_docm("s"), detached=True), samples.make_docm("s"), b"not an envelope"],
    ids=["detached-signature", "unsigned-file-named-p7m", "other-bytes"],
)
async def test_an_envelope_that_holds_no_file_is_marked_not_supported(content: bytes) -> None:
    processor, routed = await _dispatch("p7m", _P7M, content, name="Minutes.docm.p7m")
    assert routed == []
    args = processor._mark_record.call_args
    assert args.args[1] == ProgressStatus.FILE_TYPE_NOT_SUPPORTED
    assert args.kwargs["reason"] == signed_file_without_content()


async def test_a_repository_file_named_p7m_is_not_unwrapped() -> None:
    _, routed = await _dispatch("p7m", "text/plain", signed(samples.make_docm("s")), record_type="CODE_FILE", name="Minutes.docm.p7m")
    assert "process_docx_document" not in routed


async def _index(event: dict, *, handle: object = None, record: dict | None = None) -> tuple[list, object, object, object]:
    """Run *event* through the dispatcher with stand-in readers, the duplicate check left real."""
    ep, _logger, processor, graph = _make_event_processor()
    graph.get_document.return_value = record or {"_key": "rec-1", "recordType": "FILE"}

    async def read(**_kw):  # noqa: ANN202
        yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id="rec-1"))
        yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id="rec-1"))

    for name in dir(Processor):
        if name.startswith("process_"):
            setattr(processor, name, MagicMock(side_effect=lambda **kw: read(**kw)))
    shape_scan.governor_started()
    try:
        with (
            patch.object(ep, "_find_duplicate_records", AsyncMock(return_value=[])),
            patch.object(ep, "update_record_fields", AsyncMock(return_value=True)) as written,
        ):
            events = await _drain(ep.on_event(event, spool_handle=handle) if handle is not None else ep.on_event(event))
    finally:
        shape_scan.governor_stopped()
    return events, processor, graph, written


async def test_a_large_envelope_leaves_the_held_file_in_its_spool(spool) -> None:  # noqa: F811
    """A download large enough to be spooled is still parsed from the file, on its reader's own memory estimate."""
    data = samples.make_dotx("s")
    handle = handle_of(spool, signed(data))
    event = _make_event_payload(extension="p7m", mime_type=_P7M, buffer=None, record_name="Minutes.docx.p7m")
    events, processor, _graph, _written = await _index(event, handle=handle)
    started = next(e for e in events if e.event == IndexingEvent.START_PARSING)
    assert (started.data.reader, started.data.spooled) == ("docx", True)
    assert processor.process_docx_document.call_args.kwargs["spool_handle"] is handle
    assert (Path(handle.path).read_bytes(), handle.size) == (data, len(data))


@pytest.mark.parametrize("spooled", [False, True], ids=["in-memory", "spooled"])
@pytest.mark.parametrize("name", ["Minutes.docx.p7m", "Contract.pdf.p7m"])  # a PDF is hashed first, by the page limit
async def test_the_stored_checksum_is_the_envelopes(spool, name: str, spooled: bool) -> None:  # noqa: F811
    """A source compares `md5Checksum` with the checksum of the file it sent: the held file's would read as a change
    on every sync."""
    envelope = signed(text_pdf(pages=2) if ".pdf" in name else samples.make_dotx("s"))
    event = _make_event_payload(extension="p7m", mime_type=_P7M, buffer=None if spooled else envelope, record_name=name)
    _events, _processor, _graph, written = await _index(event, handle=handle_of(spool, envelope) if spooled else None)
    stored = [call.args[1]["md5Checksum"] for call in written.call_args_list if "md5Checksum" in call.args[1]]
    assert stored == [hashlib.md5(envelope, usedforsecurity=False).hexdigest()]


async def test_a_same_bytes_skip_puts_back_the_envelopes_checksum() -> None:
    """The source's write reset the checksum, and the skip runs no parse: what goes back is the envelope's hash, not
    the hash of the held bytes the skip was handed."""
    ep, _logger, _processor, graph = _make_event_processor()
    graph.update_node_fields_if_match = AsyncMock(return_value=True)
    record = {"_key": "rec-1", "recordType": "FILE", "parsingStatus": ProgressStatus.COMPLETED.value}
    await ep._restore_indexed_fields(record, "rec-1", b"the held file", "rev-1", md5="the-envelopes")
    assert graph.update_node_fields_if_match.call_args.args[2] == {"md5Checksum": "the-envelopes"}
