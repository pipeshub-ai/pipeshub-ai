"""The classification prompt (whose summary is stored and embedded under the shared virtual record) never names one
of several same-content copies; a record no copy can share keeps its name."""

from __future__ import annotations

import re
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config import file_types

SECRET = "Confidential reorg plan Lisbon"


@pytest.mark.parametrize("name", [f"{SECRET}.pdf", f"{SECRET}.log", f"{SECRET}.pdf.p7m", f"v1.2 {SECRET}.docx", SECRET, ""])
def test_a_shareable_record_sends_only_what_decides_its_type(name: str) -> None:
    sent = file_types.prompt_record_name(name, "5d41402a")
    assert not {w.casefold() for w in re.findall(r"\w+", SECRET)} & {w.casefold() for w in re.findall(r"\w+", sent)}, sent
    assert file_types.classifies(sent) == file_types.classifies(name), "the type, and so whether it is classified, is kept"
    assert sent == file_types.prompt_record_name(name.replace(SECRET, "zz weekly notes"), "5d41402a")


def test_a_record_no_copy_can_share_keeps_its_name() -> None:
    assert file_types.prompt_record_name(f"{SECRET}.pdf", None) == f"{SECRET}.pdf"


@pytest.mark.asyncio
async def test_twin_records_send_the_same_name_to_the_classifier() -> None:
    from app.modules.transformers.document_extraction import DocumentExtraction

    sent: list[str] = []

    async def capture(*_args: object, record_name: str = "", **_kwargs: object) -> None:
        sent.append(record_name)

    for name in (f"{SECRET}.pdf", "zz weekly notes.pdf"):
        extraction = DocumentExtraction(logger=MagicMock(), graph_provider=AsyncMock(), config_service=AsyncMock())
        extraction.process_document = capture  # type: ignore[method-assign]
        record = MagicMock(record_name=name, md5_hash="5d41402a")
        record.record_type.value = "FILE"
        await extraction.apply(MagicMock(record=record))
    assert sent == ["file.pdf", "file.pdf"]


@pytest.mark.asyncio
async def test_the_classify_stage_sends_the_same_name_for_twins() -> None:
    from app.modules.pipeline.stages.classify_io import GraphClassifyIO

    io = GraphClassifyIO.__new__(GraphClassifyIO)
    names = []
    for name in (f"{SECRET}.pdf", "zz weekly notes.pdf"):
        io._document = AsyncMock(return_value={"recordName": name, "recordType": "FILE", "md5Checksum": "5d41402a"})
        names.append(await io._record_header(MagicMock(record_ids=["r1"])))
    assert names == [("file.pdf", "FILE"), ("file.pdf", "FILE")]
    io._document = AsyncMock(return_value={"recordName": f"{SECRET}.pdf", "recordType": "FILE", "md5Checksum": None})
    assert await io._record_header(MagicMock(record_ids=["r1"])) == (f"{SECRET}.pdf", "FILE")
