"""What a code edge build reads of one repository on PostgreSQL (``../test_repository_reads_real_backends.py`` is the twin).

The records come from the index on the record group, through its vetted function. The symbols have no such index: their reads are held to the
right answer here, not to a cost. Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import logging

import pytest

from app.core.org_context import MissingOrgContext
from app.modules.code_graph import edge_build_trigger
from tests.integration.graph_db.repository_reads_contract import (
    BLOCKS,
    READS,
    RECORDS,
    World,
    nothing_of_a_repository_that_has_none,
    write,
)

from .pg_support import OrgBound, StandInProvider, new_org, statements

pytestmark = pytest.mark.integration


async def _stored(pg_db: object, *, files: int = 40, neighbour: int = 100) -> tuple[OrgBound, World]:
    world = World(org=new_org(), other_org=new_org(), files=files, neighbour=neighbour)
    provider = StandInProvider(logging.getLogger("repository-reads"), pg_db)
    graph = OrgBound(provider, world.org)
    await write(graph, world.records(), RECORDS)
    await write(graph, world.symbols(), BLOCKS)
    for row, collection in zip(world.foreign(), (RECORDS, BLOCKS), strict=True):
        await write(OrgBound(provider, world.other_org), [row], collection)
    return graph, world


@pytest.mark.parametrize("read", READS)
async def test_the_read_answers_for_the_repository_alone(pg_db, read: str) -> None:
    graph, world = await _stored(pg_db)
    await READS[read](graph, world)


async def test_a_repository_with_nothing_reads_as_empty(pg_db) -> None:
    await nothing_of_a_repository_that_has_none(*await _stored(pg_db, files=2, neighbour=2))


@pytest.mark.parametrize(("files", "pages"), [(995, 1), (996, 2), (2100, 3)])
async def test_a_large_repository_is_read_to_its_end_by_the_index_on_its_group(pg_db, monkeypatch, files: int, pages: int) -> None:
    """995 files and the four other records are 999 of a page's 1,000; one more file fills it, and only an empty page says it was the last."""
    graph, world = await _stored(pg_db, files=files, neighbour=50)
    with statements(monkeypatch) as sent:
        await READS["code files"](graph, world)
        await READS["changed records"](graph, world)
    # Two timestamps are asked about, each a walk of its own.
    assert dict(sent) == {"graph.get_code_file_ids": pages, "graph.get_nodes_updated_since_in_group": 2 * pages}


async def test_the_drain_check_reads_the_index_on_the_group(pg_db, monkeypatch) -> None:
    """The generic existence statement reads every record of the org when none matches, as for a repository that finished indexing."""
    graph, world = await _stored(pg_db, files=3, neighbour=50)
    with statements(monkeypatch) as sent:
        await READS["still indexing"](graph, world)
    assert dict(sent) == {"graph.records_count_by_group": 2}


async def test_a_group_id_the_index_read_refuses_is_still_answered(pg_db) -> None:
    graph, world = await _stored(pg_db, files=3, neighbour=2)
    long_group = "g" * 201
    await write(graph, [{**world.records()[0], "id": f"{world.org}-long", "recordGroupId": long_group, "updatedAtTimestamp": 10}], RECORDS)
    assert await graph.get_code_file_ids(world.org, long_group) == [f"{world.org}-long"]
    rows = await graph.get_nodes_updated_since(RECORDS, "updatedAtTimestamp", 9, {"orgId": world.org, "recordGroupId": long_group}, ["_key"])
    assert rows == [{"_key": f"{world.org}-long"}]


async def test_without_an_org_it_raises(pg_db) -> None:
    provider = StandInProvider(logging.getLogger("repository-reads"), pg_db)
    with pytest.raises(MissingOrgContext):
        await provider.get_code_file_ids("org-1", "g1")
    with pytest.raises(MissingOrgContext):
        await provider.get_nodes_updated_since(RECORDS, "updatedAtTimestamp", 1, {"orgId": "org-1", "recordGroupId": "g1"}, raise_on_error=True)
    with pytest.raises(MissingOrgContext):
        await edge_build_trigger.group_has_unfinished_records(provider, "org-1", "g1")
