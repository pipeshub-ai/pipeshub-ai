"""The classification prompt (whose summary is stored and embedded under the shared virtual record) never names one
of several same-content copies; a record no copy can share keeps its name."""

from __future__ import annotations

import re
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config import file_types

SECRET = "Confidential reorg plan Lisbon"
# Names with a dot and no file extension (pages, issues, Docs titles, mail subjects); each can carry an md5.
DOTTED = [f"Release 2.4 {SECRET}", f"St. {SECRET}", f"Lisbon Corp. {SECRET}", f"Re: v1.2 {SECRET}",
          f"{SECRET} 12.03.2025", f"{SECRET}.final", SECRET,
          # Signed envelopes whose inner name has a dot and no file type: only the envelope's type is kept.
          f"Delibera n. 5 {SECRET}.p7m", f"St. {SECRET} contract.p7m", f"Release 2.4 {SECRET}.p7m",
          f"a.{SECRET}.p7m.p7m"]


def _type_only(name: str) -> str:
    return "file.p7m" if name.endswith(".p7m") else "file"


def _leaks(sent: str) -> set[str]:
    return {w.casefold() for w in re.findall(r"\w+", SECRET)} & {w.casefold() for w in re.findall(r"\w+", sent)}


@pytest.mark.parametrize("name", [f"{SECRET}.pdf", f"{SECRET}.log", f"{SECRET}.pdf.p7m", f"{SECRET}.log.p7m",
                                  f"v1.2 {SECRET}.docx", "", *DOTTED])
def test_a_shareable_record_sends_only_what_decides_its_type(name: str) -> None:
    sent = file_types.prompt_record_name(name, "5d41402a")
    assert not _leaks(sent), sent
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


def test_a_signed_log_stays_a_log() -> None:
    """A .log inside a signed envelope is still a .log: not classified, whatever the shared name says."""
    assert file_types.type_name("server.log.p7m") == "file.log.p7m"
    assert file_types.classifies("file.log.p7m") is False


@pytest.mark.asyncio
@pytest.mark.parametrize("name", DOTTED)
async def test_dotted_names_send_only_a_known_type_on_every_path(name: str) -> None:
    from app.modules.pipeline.stages.classify_io import GraphClassifyIO
    from app.modules.transformers.document_extraction import DocumentExtraction

    sent: list[str] = []

    async def capture(*_args: object, record_name: str = "", **_kwargs: object) -> None:
        sent.append(record_name)

    extraction = DocumentExtraction(logger=MagicMock(), graph_provider=AsyncMock(), config_service=AsyncMock())
    extraction.process_document = capture  # type: ignore[method-assign]
    record = MagicMock(record_name=name, md5_hash="5d41402a")
    record.record_type.value = "WEBPAGE"
    await extraction.apply(MagicMock(record=record))
    io = GraphClassifyIO.__new__(GraphClassifyIO)
    io._document = AsyncMock(return_value={"recordName": name, "recordType": "WEBPAGE", "md5Checksum": "5d41402a"})
    staged, _ = await io._record_header(MagicMock(record_ids=["r1"]))
    entity_names = [await _entity_prompt_name(name, "5d41402a", local=local) for local in (False, True)]
    assert [*sent, staged, *entity_names] == [_type_only(name)] * 4, (sent, staged, entity_names)


async def _entity_prompt_name(name: str, md5: str | None, *, local: bool) -> str:
    """The record name the entity extractor's prompt gets, through the extraction service (a client) or in process."""
    from unittest.mock import patch

    from app.modules.named_entities import stage

    seen: list[str] = []

    class Client:
        async def extract_entities(self, **kwargs: object) -> None:
            seen.append(str(kwargs["record_name"]))

    async def extract(_self: object, request: object) -> None:
        seen.append(request.record_name)  # type: ignore[attr-defined]

    config = MagicMock()
    config.budgets.model_copy.return_value = config.budgets
    config.budgets.model_dump.return_value = {}
    record = MagicMock(record_name=name, md5_hash=md5, org_id="org-1", id="rec-1")
    record.block_containers.blocks = [MagicMock()]
    with patch.object(stage, "load_named_entity_config", AsyncMock(return_value=config)), \
            patch.object(stage, "indexing_llm_or_none", AsyncMock(return_value=(None, None, "", "", frozenset()))), \
            patch.object(stage.NamedEntityExtractor, "extract", extract), \
            patch.object(stage, "NamedEntityRequest", lambda **kwargs: MagicMock(**kwargs)):
        await stage.extract_named_entities(MagicMock(record=record), config_service=AsyncMock(),
                                           client=None if local else Client(), enabled=True)
    return seen[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("local", [False, True], ids=["service", "in-process"])
async def test_twin_records_send_the_same_name_to_the_entity_extractor(local: bool) -> None:
    """The named-entity prompt names the record too; a record copies can share sends only its type, on both paths."""
    seen = [await _entity_prompt_name(name, md5, local=local)
            for name, md5 in ((f"{SECRET}.pdf", "5d41402a"), ("zz weekly notes.pdf", "5d41402a"),
                              (f"Re: v1.2 {SECRET}", "5d41402a"), (f"{SECRET}.pdf", None))]
    assert seen == ["file.pdf", "file.pdf", "file", f"{SECRET}.pdf"]
