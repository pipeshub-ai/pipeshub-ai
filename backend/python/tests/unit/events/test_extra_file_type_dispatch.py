"""How a record of a type only this build reads (``edition.extra_file_types``) goes through the event processor."""
from __future__ import annotations

import pytest

from app.config import file_types
from app.services.parsing.interface import UnsupportedFormatError
from tests.unit.events.test_events_file_types import _dispatch


def _note(data: bytes) -> str:
    if data != b"<note>":
        raise UnsupportedFormatError("xml", "This .xml file is not a note.")
    return "# Note"


@pytest.mark.parametrize("mime", ["application/xml", "text/plain"])
async def test_a_build_s_own_file_type_reaches_the_markdown_handler(mime: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(file_types, "EXTRA_TYPES", file_types._build_types({"xml": _note}))
    processor, routed = await _dispatch("xml", mime, b"<note>")
    assert routed == ["process_md_document"]
    assert processor.process_md_document.call_args.kwargs["md_binary"] == b"# Note"  # type: ignore[attr-defined]


async def test_a_file_a_build_s_own_type_does_not_take(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(file_types, "EXTRA_TYPES", file_types._build_types({"xml": _note}))
    processor, routed = await _dispatch("xml", "application/xml", b"<other>")
    assert routed == []
    assert processor._mark_record.await_args.kwargs["reason"] == "This .xml file is not a note."  # type: ignore[attr-defined]
    _, routed = await _dispatch("xml", "text/plain", b"<other>")
    assert routed == ["process_txt_document"]  # stored as text, so still read as text
