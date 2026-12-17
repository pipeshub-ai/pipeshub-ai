"""A signed envelope (.p7m) reaches the handler of the file it holds, with that file's bytes."""
from __future__ import annotations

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
from tests.unit.events.test_spooled_input_parity import handle_of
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


async def test_a_large_envelope_leaves_the_held_file_in_its_spool(spool) -> None:  # noqa: F811
    """A download large enough to be spooled is still parsed from the file, on its reader's own memory estimate."""
    data = samples.make_dotx("s")
    handle = handle_of(spool, signed(data))
    ep, _logger, processor, graph = _make_event_processor()
    graph.get_document.return_value = {"_key": "rec-1", "recordType": "FILE"}
    event = _make_event_payload(extension="p7m", mime_type=_P7M, buffer=None, record_name="Minutes.docx.p7m")

    async def read(**_kw):  # noqa: ANN202
        yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id="rec-1"))
        yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id="rec-1"))

    for name in dir(Processor):
        if name.startswith("process_"):
            setattr(processor, name, MagicMock(side_effect=lambda **kw: read(**kw)))
    shape_scan.governor_started()
    try:
        with patch.object(ep, "_find_duplicate_records", AsyncMock(return_value=[])):
            events = await _drain(ep.on_event(event, spool_handle=handle))
    finally:
        shape_scan.governor_stopped()
    started = next(e for e in events if e.event == IndexingEvent.START_PARSING)
    assert (started.data.reader, started.data.spooled) == ("docx", True)
    assert processor.process_docx_document.call_args.kwargs["spool_handle"] is handle
    assert (Path(handle.path).read_bytes(), handle.size) == (data, len(data))
