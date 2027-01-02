"""Against real servers: Drive label values, written with each file the way the Drive connectors write them, answered by
the record query on Neo4j 5.26, PostgreSQL 18 and ArangoDB 3.12 (``docs/record-query.md``, "Attributes").

The files carry ``labelInfo`` in the shape of https://developers.google.com/workspace/drive/api/reference/rest/v3/Label
(read 2027-01-02): the adapter reads it, and the file's upsert stores the values with the record (Drive is not a claim
writer). Checked here: a selection, a list selection, an integer and a date; a field of a label the file's reader may
not read is unknown, never empty; a file without the label lacks it; a key still ``building`` leaves every file unknown;
a file the asker cannot read counts nowhere; and no asker may name a Drive label key until a grant serves its audience.

  docker compose -f deployment/docker-compose/integration/docker-compose.integration.graph-db.yml \\
    up -d --wait neo4j-graph-it arango-graph-it
  cd backend/python && pytest tests/integration/graph_db/test_drive_label_values_real_backends.py -m integration

PostgreSQL: ``scripts/pg_graph_it_local.sh`` (``tests/integration/real_graph.py`` says what it needs).
"""

from __future__ import annotations

import contextlib
import copy
import datetime as dt
import logging
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    MimeTypes,
    OriginTypes,
    ProgressStatus,
)
from app.connectors.sources.google.common.drive_label_attributes import (
    attribute_kit_for,
)
from app.connectors.sources.google.common.drive_label_sync import apply_label_values
from app.models import entities
from app.models.entities import FileRecord, RecordGroupType, RecordType
from app.modules.attributes.claims import SOURCE_ATTRIBUTES, decode_map
from app.modules.retrieval.entity_permissions import EntityAccessContext
from app.modules.retrieval.record_query import attributes as attr
from app.modules.retrieval.record_query.engine import run_record_query
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_query.relative_time import TimeAnchor
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
    connect_postgres,
)
from tests.unit.connectors.attributes import drive_labels_world as world

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.connectors.core.attributes.kit import AttributeKit, DefinitionsPass
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ARANGO_DB = "drive_label_values_it"
logger = logging.getLogger("drive-label-values-it")
C = CollectionNames
NOW = int(dt.datetime(2026, 12, 20, 10, tzinfo=dt.UTC).timestamp() * 1000)
CONNECTOR = Connectors.GOOGLE_DRIVE_WORKSPACE


def _files() -> dict[str, tuple[dict[str, Any], bool]]:
    """Name -> (file payload as the kit is handed it, readable by the asker)."""
    signed, retired, plain = (copy.deepcopy(f) for f in world.FILES)
    return {"signed": (signed, True), "retired": (retired, True), "plain": (plain, True),
            "hidden": (copy.deepcopy(signed), False)}


@dataclass
class Drive:
    graph: IGraphDBProvider
    org: str
    store: str
    app: str = ""
    kit: AttributeKit | None = None
    found: DefinitionsPass | None = None
    ids: dict[str, str] = field(default_factory=dict)

    @property
    def ann(self) -> str:
        return f"{self.org}-ann"

    def key(self, label: str, field_id: str) -> str:
        return f"{self.app}/{world.ref(label, field_id)}"

    def binding(self, *, building: bool = False) -> attr.AttributeBinding:
        assert self.found is not None
        defs = {d.key: d for d in self.found.definitions}
        return attr.AttributeBinding(defs, frozenset() if building else frozenset(defs))

    def names(self, rows: list[dict[str, Any]]) -> set[str]:
        by_id = {v: k for k, v in self.ids.items()}
        return {by_id[r["record_id"]] for r in rows}


def _edge(from_id: str, from_col: str, to_id: str, to_col: str, **attrs: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"from_id": from_id, "from_collection": from_col, "to_id": to_id, "to_collection": to_col,
            "createdAtTimestamp": 1, **attrs}


def _record(d: Drive, name: str, payload: dict[str, Any], i: int) -> FileRecord:
    record = FileRecord(
        id=d.ids[name], org_id=d.org, external_record_id=f"{d.org}-{payload['id']}-{name}", record_name=f"{name}.pdf",
        origin=OriginTypes.CONNECTOR, connector_name=CONNECTOR, connector_id=d.app, version=1,
        source_created_at=NOW - 86_400_000, source_updated_at=NOW - 60_000 - i,
        weburl=f"https://drive.google.com/file/d/{name}/view", record_type=RecordType.FILE,
        record_group_type=RecordGroupType.DRIVE.value, external_record_group_id=f"{d.org}-drive",
        indexing_status=ProgressStatus.COMPLETED.value, extraction_status=ProgressStatus.COMPLETED.value,
        mime_type=MimeTypes.PDF.value, is_file=True, extension="pdf", size_in_bytes=100,
    )
    # The connectors' own step: a new file, so nothing stored to compare with.
    assert d.kit is not None and d.found is not None
    apply_label_values(record, None, d.kit.values(payload, d.found.fetched))
    return record


async def _seed(d: Drive) -> None:
    graph = d.graph
    d.app = f"{d.org}-app-drive"
    d.kit = attribute_kit_for(d.app, CONNECTOR.value)
    d.found = d.kit.definitions(world.DEFINITIONS)
    files = _files()
    d.ids = {name: f"{d.org}-{name}" for name in files}
    await graph.batch_upsert_nodes([{"id": d.app, "orgId": d.org, "name": "Drive Workspace", "type": CONNECTOR.value,
                                     "appGroup": "Google Workspace", "scope": "team", "isActive": True,
                                     "createdAtTimestamp": 1, "updatedAtTimestamp": 1}], C.APPS.value)
    await graph.batch_upsert_nodes([{"id": d.ann, "userId": d.ann, "orgId": d.org, "email": f"ann@{d.org}.test",
                                     "fullName": "Ann", "isActive": True}], C.USERS.value)
    await graph.batch_create_edges([_edge(d.ann, C.USERS.value, d.app, C.APPS.value, syncState="COMPLETED",
                                          lastSyncUpdate=1)], C.USER_APP_RELATION.value)
    records = [_record(d, name, payload, i) for i, (name, (payload, _)) in enumerate(files.items())]
    await graph.batch_upsert_records(records)
    for record in records:
        node = await graph.get_document(record.id, C.RECORDS.value)
        assert node is not None and decode_map(node, SOURCE_ATTRIBUTES) == record.source_attributes
    await graph.batch_create_edges([_edge(d.app, C.APPS.value, d.ids[m], C.RECORDS.value,
                                          relationshipType="PARENT_CHILD") for m in files], C.NODE_RELATIONS.value)
    await graph.batch_create_edges([_edge(d.ids[m], C.RECORDS.value, d.app, C.APPS.value) for m in files],
                                   C.BELONGS_TO.value)
    await graph.batch_create_edges([_edge(d.ann, C.USERS.value, d.ids[m], C.RECORDS.value, type="USER", role="READER")
                                    for m, (_, readable) in files.items() if readable], C.PERMISSION.value)


async def _cleanup(graph: IGraphDBProvider, org: str) -> None:
    if isinstance(graph, Neo4jProvider):
        await graph.client.execute_query(
            "MATCH (n) WHERE n.id STARTS WITH $org OR n.orgId STARTS WITH $org DETACH DELETE n", parameters={"org": org},
        )
        return
    aql = graph.http_client.execute_aql
    for edges in (C.IS_OF_TYPE.value, C.NODE_RELATIONS.value, C.BELONGS_TO.value, C.PERMISSION.value,
                  C.USER_APP_RELATION.value):
        await aql(f"FOR e IN {edges} FILTER CONTAINS(e._from, @org) OR CONTAINS(e._to, @org) REMOVE e IN {edges}",
                  {"org": org})
    for docs in (C.RECORDS.value, C.FILES.value, C.USERS.value, C.APPS.value):
        await aql(f"FOR d IN {docs} FILTER STARTS_WITH(d._key, @org) REMOVE d IN {docs}", {"org": org})


@pytest.fixture(params=["neo4j", "postgres", "arango"])
async def drive(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Drive]:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({CONNECTOR}))
    async with contextlib.AsyncExitStack() as stack:
        if request.param == "postgres":
            graph, _db, org = await stack.enter_async_context(connect_postgres(logger))
            d = Drive(graph, org, "postgres")
            await _seed(d)
            yield d
            return
        try:
            graph = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j"
                           else connect_arango(logger, ARANGO_DB))
        except Exception as exc:
            backend_unavailable(request.param, exc)
        disconnect = getattr(graph, "disconnect", None)
        if disconnect is not None:
            stack.push_async_callback(disconnect)
        org = f"org-dlv-{uuid.uuid4().hex[:10]}"
        d = Drive(graph, org, request.param)
        stack.push_async_callback(_cleanup, graph, org)
        await _seed(d)
        yield d


def _context(d: Drive) -> EntityAccessContext:
    return EntityAccessContext(
        org_id=d.org, user_key=d.ann, app_level_app_ids=frozenset(), record_level_app_ids=frozenset({d.app}),
        record_group_ids=frozenset(), app_names={d.app: "Drive Workspace"},
    )


async def _ask(d: Drive, where: list[dict[str, Any]], *, building: bool = False) -> Any:  # noqa: ANN401
    binding = d.binding(building=building)
    query = RecordQuery.model_validate({"where": where, "limit": 50})
    attr.bind(query, binding.definitions)
    return await run_record_query(d.graph, _context(d), query, attributes=binding, anchor=TimeAnchor(NOW), window=3,
                                  people_and_companies=True)


async def test_a_selection_matches_by_choice_over_readable_files(drive: Drive) -> None:
    d = drive
    result = await _ask(d, [{"field": d.key(world.CONTRACT, "f1"), "in": ["Signed"]}])
    # "hidden" holds the same value and is not the asker's.
    assert d.names(result.rows) == {"signed"}
    assert (result.total, result.unknown) == (1, {})


async def test_a_list_selection_matches_any_of_its_choices(drive: Drive) -> None:
    d = drive
    result = await _ask(d, [{"field": d.key(world.CONTRACT, "f2"), "in": ["EU"]}])
    assert d.names(result.rows) == {"signed", "retired"}


async def test_an_integer_range_and_a_date(drive: Drive) -> None:
    d = drive
    ranged = await _ask(d, [{"field": d.key(world.CONTRACT, "f3"), "from": 100000}])
    assert d.names(ranged.rows) == {"signed"}
    dated = await _ask(d, [{"field": d.key(world.CONTRACT, "f4"), "from": "2026-03-01", "to": "2026-03-01"}])
    assert d.names(dated.rows) == {"signed"}


async def test_a_field_its_reader_may_not_read_is_unknown_and_a_file_without_the_label_lacks_it(drive: Drive) -> None:
    d = drive
    score = d.key(world.REVIEW, "f1")
    missing = await _ask(d, [{"field": score, "missing": True}])
    # "retired" was read with the Review label and holds none; "plain" was listed by a reader who may not read it.
    assert d.names(missing.rows) == {"retired"}
    assert missing.unknown == {score: 1}
    contract = await _ask(d, [{"field": d.key(world.CONTRACT, "f1"), "missing": True}])
    assert d.names(contract.rows) == {"plain"}


async def test_while_a_key_is_building_every_file_is_unknown_and_none_is_a_miss(drive: Drive) -> None:
    d = drive
    stage = d.key(world.CONTRACT, "f1")
    result = await _ask(d, [{"field": stage, "in": ["Signed"]}], building=True)
    assert (result.total, result.rows) == (0, [])
    assert result.unknown == {stage: 3}


async def test_no_asker_may_name_a_drive_label_key_until_a_grant_serves_its_audience(drive: Drive) -> None:
    d = drive
    assert d.found is not None and d.found.definitions
    assert attr.visible(d.found.definitions, [d.app]) == {}
