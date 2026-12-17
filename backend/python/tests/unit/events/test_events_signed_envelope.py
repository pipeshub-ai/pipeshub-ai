"""A signed envelope (.p7m) reaches the handler of the file it holds, with that file's bytes."""
from __future__ import annotations

import io
import zipfile

import pytest

from app.config.constants.arangodb import ProgressStatus
from app.utils.user_errors import signed_file_without_content
from tests.support import new_type_samples as samples
from tests.unit.events.test_events_file_types import _dispatch
from tests.unit.modules.parsers.test_signed_envelope import signed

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
