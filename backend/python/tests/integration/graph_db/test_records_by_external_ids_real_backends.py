"""Against real servers: ``get_records_by_connector_external_ids`` answers in
one read what ``get_record_by_external_id`` answers id by id, on Neo4j 5.26 and
ArangoDB 3.12. Work periods read a container's stored periods with it.

  docker compose -f deployment/docker-compose/integration/docker-compose.integration.graph-db.yml \\
    up -d --wait neo4j-graph-it arango-graph-it
  cd backend/python && pytest tests/integration/graph_db/test_records_by_external_ids_real_backends.py -m integration
"""

from __future__ import annotations

import logging
import unicodedata
import uuid
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors, OriginTypes
from app.models.entities import Record, RecordType
from app.services.graph_db.common.record_visibility import RecordVisibility
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ARANGO_DB = "records_by_external_ids_it"
ORG_ID = "org-records-by-external-ids-it"
logger = logging.getLogger("records-by-external-ids-it")


def _record(key: str, external_id: str, connector_id: str, *, deleted: bool = False) -> dict[str, Any]:
    doc = Record(
        id=key, org_id=ORG_ID, record_name=external_id, record_type=RecordType.ITERATION,
        external_record_id=external_id, external_revision_id=f"rev-{external_id}", version=3,
        origin=OriginTypes.CONNECTOR, connector_name=Connectors.JIRA, connector_id=connector_id,
        external_record_group_id="10000",
    ).to_arango_base_record()
    doc["id"] = key
    doc["isDeleted"] = deleted
    return doc


@pytest.fixture(params=["neo4j", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    try:
        provider = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j"
                          else connect_arango(logger, ARANGO_DB))
    except Exception as exc:  # reported as a skip or a failure by backend_unavailable
        backend_unavailable(request.param, exc)
    yield provider


@pytest.mark.parametrize("others", [0, 6, 21, 22])
async def test_names_that_differ_only_in_how_an_accent_is_stored_are_each_found(graph: Any, others: int) -> None:  # noqa: ANN401
    """With few ids and with many: ArangoDB searches a list of eight or more in another way than a shorter one."""
    run = uuid.uuid4().hex[:8]
    connector = f"gitlab-{run}"
    composed, decomposed = (unicodedata.normalize(form, "/r/-/blob/HEAD/caf\u00e9.py") for form in ("NFC", "NFD"))
    assert composed != decomposed
    names = [composed, decomposed, *(f"/r/-/blob/HEAD/{chr(97 + i)}.py" for i in range(others))]
    docs = [_record(f"n{i}-{run}", name, connector) for i, name in enumerate(names)]
    await graph.batch_upsert_nodes(docs, collection=CollectionNames.RECORDS.value)
    expected = {name: f"n{i}-{run}" for i, name in enumerate(names)}
    try:
        for asked in (sorted(names), sorted(names, reverse=True), [*names, *names]):
            found = await graph.get_records_by_connector_external_ids(connector, asked)
            assert {k: v.id for k, v in found.items()} == expected
        only = await graph.get_records_by_connector_external_ids(connector, [decomposed])
        assert {k: v.id for k, v in only.items()} == {decomposed: expected[decomposed]}
    finally:
        await graph.delete_nodes_and_edges([d["id"] for d in docs], CollectionNames.RECORDS.value)


async def test_one_read_answers_what_the_single_reads_answer(graph: Any) -> None:  # noqa: ANN401
    run = uuid.uuid4().hex[:8]
    connector, other = f"jira-{run}", f"jira-other-{run}"
    docs = [
        _record(f"r1-{run}", "jira-sprint-10000-1", connector),
        _record(f"r2-{run}", "jira-sprint-10000-2", connector),
        _record(f"r3-{run}", "jira-sprint-10000-3", connector, deleted=True),
        # Another connector's record with the same external id is not this connector's.
        _record(f"r4-{run}", "jira-sprint-10000-1", other),
    ]
    await graph.batch_upsert_nodes(docs, collection=CollectionNames.RECORDS.value)
    asked = ["jira-sprint-10000-1", "jira-sprint-10000-2", "jira-sprint-10000-3", "jira-sprint-10000-404"]
    try:
        for visibility in (RecordVisibility.LIVE, RecordVisibility.ALL):
            batch = await graph.get_records_by_connector_external_ids(connector, asked, visibility=visibility)
            single = {
                ext: record for ext in asked
                if (record := await graph.get_record_by_external_id(connector, ext, visibility=visibility)) is not None
            }
            assert {k: v.id for k, v in batch.items()} == {k: v.id for k, v in single.items()}, visibility
            assert {k: (v.external_revision_id, v.version, v.external_record_group_id) for k, v in batch.items()} == \
                {k: (v.external_revision_id, v.version, v.external_record_group_id) for k, v in single.items()}
        live = await graph.get_records_by_connector_external_ids(connector, asked)
        assert set(live) == {"jira-sprint-10000-1", "jira-sprint-10000-2"}
        assert live["jira-sprint-10000-1"].id == f"r1-{run}"
        assert await graph.get_records_by_connector_external_ids(connector, []) == {}
    finally:
        await graph.delete_nodes_and_edges([d["id"] for d in docs], CollectionNames.RECORDS.value)


async def test_two_ids_that_differ_only_in_unicode_form_are_two_records(graph: Any) -> None:  # noqa: ANN401
    """A repository can hold both ``caf\u00e9.py`` and ``cafe\u0301.py``. ArangoDB sorts the two as equal, and an ``IN`` list keeps one of
    equal values, so the other was answered as not stored and written a second time."""
    run = uuid.uuid4().hex[:8]
    connector, composed, decomposed = f"gitlab-{run}", "/p/caf\u00e9.py", "/p/cafe\u0301.py"
    docs = [_record(f"c-{run}", composed, connector), _record(f"d-{run}", decomposed, connector)]
    await graph.batch_upsert_nodes(docs, collection=CollectionNames.RECORDS.value)
    try:
        for asked in ([composed, decomposed], [decomposed, composed]):
            found = await graph.get_records_by_connector_external_ids(connector, asked)
            assert {k: v.id for k, v in found.items()} == {composed: f"c-{run}", decomposed: f"d-{run}"}
    finally:
        await graph.delete_nodes_and_edges([d["id"] for d in docs], CollectionNames.RECORDS.value)
