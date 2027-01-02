"""On Neo4j, ArangoDB and PostgreSQL: a Google Drive file names no author. Drive's File resource has no creator field and
ownership can be transferred, so an older build that wrote the single owner as AUTHORED_BY could name the wrong person.
A file that build stored keeps that edge until it is synced again: its query row does not read it, and the next sync
through the current writer removes it.

Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD, PG_CORE_URL (a backend the job names that is
unreachable fails the test).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    OriginTypes,
    ProgressStatus,
)
from app.connectors.core.base.data_processor.record_people import link_record_people
from app.connectors.sources.google.common.drive_people import (
    drive_file_people,
    set_drive_people,
)
from app.models.entities import FileRecord, RecordType, SourcePerson
from app.modules.retrieval.entity_permissions import AdmittedIds
from app.modules.retrieval.record_query.pushdown import Pushdown
from tests.integration.graph_db.test_chat_channel_fields_real_backends import store_on

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

logger = logging.getLogger("drive-author-it")
C = CollectionNames
AUTHORED_BY, OWNED_BY = "AUTHORED_BY", "OWNED_BY"


# Here and not taken from the file above: a file's PostgreSQL cases are found by its own fixture (scripts/pg_shared_graph_files.py).
@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Any, str, str, dict]]:
    async with store_on(request.param, monkeypatch) as made:
        yield made


def _file(org: str, run: str, name: str, connector: Connectors) -> FileRecord:
    return FileRecord(id=f"{run}-{name}", org_id=org, record_name=f"{name}.pdf", record_type=RecordType.FILE,
                      external_record_id=f"ext-{name}", version=1, origin=OriginTypes.CONNECTOR, connector_name=connector,
                      connector_id=f"{run}-app", indexing_status=ProgressStatus.COMPLETED.value, is_file=True,
                      extension="pdf")


def _owner(run: str) -> SourcePerson:
    return SourcePerson(source_id="perm-ann", email=f"{run}-ann@example.test", display_name="Ann")


async def _as_an_older_build_stored(graph: Any, made: dict, record: FileRecord, run: str) -> None:  # noqa: ANN401
    """The file with its single owner written as owner and as author."""
    record.owners, record.authored_by = [_owner(run)], _owner(run)
    await graph.batch_upsert_records([record])
    made.setdefault(C.RECORDS.value, set()).add(record.id)
    assert await link_record_people(record, graph, logger) == 2


async def _roles_in_row(graph: Any, org: str, record_id: str) -> list[str]:  # noqa: ANN401
    rows = await graph.get_record_query_rows(org, admitted=AdmittedIds.for_system_job(org, [record_id]), pushdown=Pushdown())
    return sorted(p["role"] for p in rows[0].get("people") or [])


async def _stored_roles(graph: Any, record_id: str) -> list[str]:  # noqa: ANN401
    edges = await graph.get_edges_from_node(f"{C.RECORDS.value}/{record_id}", C.ENTITY_RELATIONS.value, raise_on_error=True)
    return sorted(str(e.get("edgeType")) for e in edges if e.get("edgeType") in (AUTHORED_BY, OWNED_BY))


@pytest.mark.parametrize("connector", [Connectors.GOOGLE_DRIVE, Connectors.GOOGLE_DRIVE_WORKSPACE])
async def test_an_author_edge_an_older_build_left_on_a_drive_file_is_not_in_its_row(
    store: tuple[Any, str, str, dict], connector: Connectors,
) -> None:
    graph, org, run, made = store
    record = _file(org, run, "plan", connector)
    await _as_an_older_build_stored(graph, made, record, run)
    assert await _stored_roles(graph, record.id) == [AUTHORED_BY, OWNED_BY]

    assert await _roles_in_row(graph, org, record.id) == [OWNED_BY]


async def test_another_sources_author_edge_is_in_its_row(store: tuple[Any, str, str, dict]) -> None:
    graph, org, run, made = store
    record = _file(org, run, "box-plan", Connectors.BOX)
    await _as_an_older_build_stored(graph, made, record, run)

    assert await _roles_in_row(graph, org, record.id) == [AUTHORED_BY, OWNED_BY]


async def test_the_next_drive_sync_removes_the_author_edge_and_keeps_the_owner(store: tuple[Any, str, str, dict]) -> None:
    graph, org, run, made = store
    record = _file(org, run, "resynced", Connectors.GOOGLE_DRIVE)
    await _as_an_older_build_stored(graph, made, record, run)

    again = _file(org, run, "resynced", Connectors.GOOGLE_DRIVE)
    owner = {"displayName": "Ann", "emailAddress": f"{run}-ann@example.test", "permissionId": "perm-ann"}
    set_drive_people(again, drive_file_people({"id": "ext-resynced", "owners": [owner]}))
    await graph.batch_upsert_records([again])
    await link_record_people(again, graph, logger)

    assert await _stored_roles(graph, record.id) == [OWNED_BY]
