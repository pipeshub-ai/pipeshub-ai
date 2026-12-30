"""A local folder's `.sh`/`.sql` file, stored as a plain FILE before its language had a config, is read as code when it is
re-indexed (CG32 S2, S1 review F3): through ``EventProcessor.on_event``, the dispatch, the real code reader and parser,
into the graph's blocks. The next sync files it as a CODE_FILE in the repository's group (same record), and its blocks are
replaced there, not doubled.
"""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.connectors.sources.local_repo.connector import LocalRepoConnector
from app.events.processor import Processor
from app.modules.code_graph.block_projection import (
    BlockProjectionContext,
    write_code_file_blocks_to_graph,
)
from app.modules.parsers.code_parser import CodeFileParser
from app.modules.pipeline import parser_identity as pi
from tests.support.parser_identity_world import World
from tests.unit.migrations.test_code_graph_backfill_text_to_code import _walked
from tests.unit.modules.code_graph.conftest import FakeGraphProvider

SOURCES = {
    "run.sh": (b"build() {\n  echo building\n}\n\nfunction deploy {\n  build\n}\n", "bash",
               {"function:build", "function:deploy"}),
    "db/schema.sql": (b"CREATE TABLE customers (id INT);\nCREATE VIEW recent AS SELECT * FROM customers;\n", "sql",
                      {"struct:customers", "struct:recent"}),
}


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("USE_PARSING_SERVICE", raising=False)
    pi.end_run_identity()


def _world(row: dict, graph: FakeGraphProvider, projected: list[str]) -> World:
    """The stored row in an event world whose code reader is the real one, writing blocks to *graph*."""
    world = World(node={k: row[k] for k in ("recordType", "recordGroupId", "mimeType", "connectorName", "connectorId",
                                             "recordName", "origin", "externalRecordId")},
                  file_doc={"_key": "rec-1", "extension": row.get("extension")})
    world.state.update({"indexingStatus": "NOT_STARTED", "orgId": "org-1"})
    reader = world.processor
    reader.process_code_document = Processor.process_code_document.__get__(reader)
    reader.graph_provider = world.graph
    reader.config_service.get_config = AsyncMock(return_value={})
    reader._lookup_code_file_path = AsyncMock(return_value=row["externalRecordId"])
    reader._drop_code_blocks = AsyncMock()
    reader._pipeline.return_value.apply = AsyncMock()
    parser = CodeFileParser()
    reader.parsers.__getitem__.return_value.parse_to_blocks_off_loop = AsyncMock(side_effect=parser.parse_to_blocks)

    async def project(*, record_id, org_id, record_group_id, connector_id, record_name, file_path, language,
                      block_containers, **_k) -> None:
        projected.append(language)
        ctx = BlockProjectionContext(org_id=org_id, record_id=record_id, record_group_id=record_group_id,
                                     connector_id=connector_id, language=language, file_path=file_path)
        await write_code_file_blocks_to_graph(graph_provider=graph, context=ctx, block_containers=block_containers)

    reader.project_code_blocks_to_graph = project
    return world


def _named(graph: FakeGraphProvider) -> list[tuple[str, str, str]]:
    return sorted((b["qualifiedName"], b["language"], b["recordGroupId"]) for b in graph.blocks.values()
                  if (b.get("qualifiedName") or "").split(":", 1)[0] in ("function", "struct"))


@pytest.mark.asyncio
@pytest.mark.parametrize("path", sorted(SOURCES))
async def test_a_file_record_read_as_text_before_becomes_code_blocks_and_the_refile_does_not_double_them(path) -> None:
    source, language, symbols = SOURCES[path]
    row = _walked(LocalRepoConnector, [path])[0]
    # Stored before this release: a plain file in the folder's group; `.sql` was then a text type (text/plain).
    row = {**row, "mimeType": "text/plain"} if path.endswith(".sql") else row
    assert (row["recordType"], row["recordGroupId"]) == ("FILE", "folder:c-local")
    graph, projected = FakeGraphProvider(), []

    world = _world(row, graph, projected)
    await world.run(world.event(source, event_type="newRecord", mime=row["mimeType"], ext=path.rsplit(".", 1)[1],
                                name=row["recordName"], connectorName=row["connectorName"]))
    assert projected == [language], "the dispatch read it as code, with its grammar"
    world.processor.process_plain_text_document.assert_not_called()
    first = _named(graph)
    assert {q for q, *_ in first} == symbols and {(lang, g) for _, lang, g in first} == {(language, "folder:c-local")}
    total = len(graph.blocks)

    # The next sync: the same record (same external id) filed as code in the repository's group, and read again.
    refiled = {**row, "recordType": "CODE_FILE", "recordGroupId": "folder:c-local:repo-code-repository"}
    world = _world(refiled, graph, projected)
    await world.run(world.event(source, event_type="updateRecord", mime=row["mimeType"], ext=path.rsplit(".", 1)[1],
                                name=row["recordName"], connectorName=row["connectorName"]))
    assert projected == [language, language]
    assert len(graph.blocks) == total, "the record's blocks were replaced, not added beside the old ones"
    assert {(q, g) for q, _, g in _named(graph)} == {(q, refiled["recordGroupId"]) for q in symbols}
