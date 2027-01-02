"""A file over the code size limit from a non-repository source (Drive, a local folder, an upload) is read as text, as a
.sql dump was before .sql had a grammar; it is not refused as too large. Real ``process_code_document`` and
``CodeFileParser``, in-process pipeline (the service path plans with the same ``plan_code_file`` and runs TEXT in process)."""
from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from app.events.processor import Processor
from app.modules.parsers.code_parser import CodeFileParser
from app.modules.pipeline import parser_identity as pi
from tests.support.parser_identity_world import World

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

BIG_SQL = b"".join(b"INSERT INTO t VALUES (%d, 'row');\n" % i for i in range(200_000))  # ~6.6 MB, > the 5 MB code limit


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("USE_PARSING_SERVICE", raising=False)
    pi.end_run_identity()


def _world(connector: str, outcome: dict) -> World:
    world = World(node={"recordType": "FILE", "recordGroupId": "drive-group", "mimeType": "text/plain", "connectorName": connector,
                        "connectorId": "conn-1", "recordName": "dump.sql", "origin": "CONNECTOR", "externalRecordId": "ext-1"},
                  file_doc={"_key": "rec-1", "extension": "sql"})
    world.state.update({"indexingStatus": "NOT_STARTED", "orgId": "org-1"})
    reader = world.processor
    reader.process_code_document = Processor.process_code_document.__get__(reader)
    reader.graph_provider = world.graph
    reader.config_service.get_config = AsyncMock(return_value={})
    reader._lookup_code_file_path = AsyncMock(return_value="dump.sql")
    reader._drop_code_blocks = AsyncMock()
    reader._pipeline.return_value.apply = AsyncMock()
    reader.parsers.__getitem__.return_value.parse_to_blocks_off_loop = AsyncMock(side_effect=CodeFileParser().parse_to_blocks)

    async def skip(_name, _rid, _size, cause, reason, **_k) -> AsyncIterator[None]:
        outcome["skip"] = (cause, reason)
        if False:
            yield None
    reader._skip_code_file = skip
    return world


@pytest.mark.asyncio
@pytest.mark.parametrize("connector", ["GOOGLE_DRIVE", "LOCAL_FS"])
async def test_a_large_sql_file_from_a_non_repository_source_is_read_as_text(connector: str) -> None:
    outcome: dict = {}
    world = _world(connector, outcome)
    await world.run(world.event(BIG_SQL, event_type="newRecord", mime="text/plain", ext="sql", name="dump.sql",
                                connectorName=connector))
    assert "skip" not in outcome, f"skipped: {outcome.get('skip')}"
    assert world.processor.process_plain_text_document.called


@pytest.mark.asyncio
async def test_a_parsed_upload_grown_past_the_limit_loses_its_old_symbols() -> None:
    """The text it is now read as has no symbols: the last version's code blocks must not stay in the graph."""
    outcome: dict = {}
    world = _world("GOOGLE_DRIVE", outcome)
    await world.run(world.event(BIG_SQL, event_type="updateRecord", mime="text/plain", ext="sql", name="dump.sql",
                                connectorName="GOOGLE_DRIVE"))
    assert world.processor.process_plain_text_document.called
    world.processor._drop_code_blocks.assert_awaited_once_with("rec-1")
