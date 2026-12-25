"""The Qdrant record index against a real server: counts equal the record query's own evaluator on the demo fixture,
and no record is counted for a viewer who cannot read it.

The rows are the demo fixture's records as the demo connector builds them (``demo.records.build_record``), turned into
record query rows the way the graph returns them; "graph count" is what ``record_query.evaluate`` (the graph path's
evaluator) decides over those rows. A run against a synced graph is the next step (it needs the graph test databases).

  docker run -d --name f1-qdrant-it -p 16433:6333 qdrant/qdrant:v1.20.0
  cd backend/python && RECORD_INDEX_QDRANT_URL=http://localhost:16433 pytest tests/integration/record_index -m integration

Run it on the version the compose files ship (1.15.5, no per-index ``enable_hnsw``) as well as on 1.20.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from typing import Any

import pytest

from app.connectors.sources.demo.fixture_loader import load_fixture, split_threads
from app.connectors.sources.demo.records import (
    SYSTEM_TO_CONNECTOR,
    People,
    build_record,
)
from app.models.entities import DealRecord, OriginTypes, TicketRecord
from app.modules.record_index.document import build_document
from app.modules.retrieval.record_query.evaluate import evaluate_all
from app.modules.retrieval.record_query.model import FieldCondition, RecordQuery
from app.services.permissions.scope_fields import (
    SCOPE_FIELDS_VERSION,
    ScopeFields,
    current_scope_generation,
)
from app.services.vector_db.filters import ScopeFilter
from app.services.vector_db.record_index import (
    AllOf,
    DateRange,
    IndexCondition,
    KeywordIn,
    NoneOf,
    NumberRange,
    RecordIndexQuery,
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

URL = os.environ.get("RECORD_INDEX_QDRANT_URL", "")
ORG = "org-f1-it"


def _rows() -> list[dict[str, Any]]:
    fx = load_fixture(volume=True)  # the full test company, so counts and facets are compared over hundreds of records
    people = People({p["id"]: p for p in fx["people"]})
    containers = {c["id"]: c for c in fx["containers"]}
    singles, _ = split_threads(fx)
    rows = []
    for rec in singles:
        container = containers[rec["container"]]
        common = {
            "id": f"rec-{rec['id']}", "org_id": ORG, "record_name": rec["title"], "external_record_id": rec["id"],
            "external_revision_id": "1", "external_record_group_id": container["id"], "record_group_id": container["id"],
            "version": 1, "origin": OriginTypes.CONNECTOR, "connector_name": SYSTEM_TO_CONNECTOR[container["system"]],
            "connector_id": f"demo-{container['system']}", "mime_type": "text/markdown", "weburl": None,
            "source_created_at": _ms(rec["created"]), "source_updated_at": _ms(rec.get("updated") or rec["created"]),
            "created_at": 0, "updated_at": 0,
        }
        try:
            record = build_record(rec, container, people, common)
        except (ValueError, KeyError):
            continue
        rows.append(_row(record))
    return rows


def _ms(value: object) -> int | None:
    from app.modules.record_index.document import epoch_ms

    return epoch_ms(str(value)) if value is not None else None


def _row(record: Any) -> dict[str, Any]:  # noqa: ANN401
    row: dict[str, Any] = {
        "_key": record.id, "recordType": record.record_type.value, "connectorName": record.connector_name.value,
        "connectorId": record.connector_id, "recordGroupId": record.record_group_id, "version": record.version,
        "createdAt": record.source_created_at, "updatedAt": record.source_updated_at, "ticket": None, "deal": None,
    }
    if isinstance(record, TicketRecord):
        t = record.to_arango_record()
        row["ticket"] = {"status": t["status"], "sourceStatus": t["sourceStatus"], "priority": t["priority"],
                         "resolvedAt": t["resolvedAtTimestamp"], "dueAt": t["dueDateTimestamp"]}
    if isinstance(record, DealRecord):
        row["deal"] = {"amount": record.amount, "closeDate": record.close_date, "isWon": record.is_won,
                       "isClosed": record.is_closed}
    return row


def _access(row: dict[str, Any]) -> dict[str, Any]:
    return {"connectorIds": [row["connectorId"]], "recordGroupIds": [row["recordGroupId"]], "rootRecordGroupIds": [],
            **ScopeFields.container().to_payload()}


def _to_index(cond: FieldCondition) -> IndexCondition:
    """The index condition a planner compiles a field condition to."""
    if cond.in_ is not None:
        return KeywordIn(cond.field, tuple(v.upper() for v in cond.in_))
    if cond.field in ("created", "updated", "resolved", "due", "close_date"):
        low, high = cond.bounds_ms()
        return DateRange(cond.field, low, high)
    return NumberRange(cond.field, float(cond.from_) if cond.from_ is not None else None,
                       float(cond.to) if cond.to is not None else None)


QUESTIONS: list[list[dict[str, Any]]] = [
    [],
    [{"field": "record_type", "in": ["TICKET"]}],
    [{"field": "status", "in": ["DONE", "CLOSED", "RESOLVED"]}],
    [{"field": "priority", "in": ["HIGH", "HIGHEST"]}, {"field": "created", "from": "2026-01-01", "to": "2026-03-31"}],
    [{"field": "source", "in": ["JIRA", "LINEAR"]}, {"field": "updated", "from": "2026-02-01"}],
    [{"field": "deal_outcome", "in": ["WON"]}],
    [{"field": "amount", "from": 50000}],
    [{"field": "deal_outcome", "in": ["OPEN", "LOST"]}, {"field": "amount", "from": 10000}],
    [{"field": "resolution_days", "from": 0, "to": 7}],
]


def _graph_count(rows: list[dict[str, Any]], where: list[dict[str, Any]], groups: set[str] | None) -> int:
    conditions = RecordQuery.model_validate({"where": where}).where
    return sum(1 for r in rows if (groups is None or r["recordGroupId"] in groups)
               and evaluate_all(conditions, r).value is True)


@pytest.fixture(scope="module")
def index_and_rows() -> Any:  # noqa: ANN401
    if not URL:
        pytest.skip("RECORD_INDEX_QDRANT_URL is not set (a throwaway Qdrant server)")
    from qdrant_client import AsyncQdrantClient

    from app.services.vector_db.qdrant.qdrant import QdrantService
    from app.services.vector_db.qdrant.record_index import QdrantRecordIndex

    class _Service:
        def __init__(self) -> None:
            self.client = AsyncQdrantClient(url=URL, timeout=60)

        def get_service_client(self) -> AsyncQdrantClient:
            return self.client

        async def server_version(self) -> str | None:
            return await QdrantService.server_version(self)  # type: ignore[arg-type]

        async def collection_exists(self, name: str) -> bool:
            return await self.client.collection_exists(name)

    rows = _rows()
    assert len(rows) > 300, len(rows)
    collection = f"record_index_it_{uuid.uuid4().hex[:8]}"
    loop = asyncio.new_event_loop()
    service = _Service()
    index = QdrantRecordIndex(service, collection)  # type: ignore[arg-type]

    async def load() -> None:
        await index.ensure_collection()
        docs = [build_document(r, org_id=ORG, record_version=r["version"], access=_access(r)) for r in rows]
        for i in range(0, len(docs), 200):
            outcome = await index.upsert(docs[i:i + 200], fence=1)
            assert outcome.completed, outcome.status

    loop.run_until_complete(load())
    yield index, rows, loop
    loop.run_until_complete(service.client.delete_collection(collection))
    loop.run_until_complete(service.client.close())
    loop.close()


def _scope(rows: list[dict[str, Any]], groups: set[str]) -> ScopeFilter:
    return ScopeFilter(current=frozenset(r["connectorId"] for r in rows), readable_groups=frozenset(groups),
                       version=SCOPE_FIELDS_VERSION, generation=current_scope_generation())


@pytest.mark.parametrize("where", QUESTIONS, ids=[f"q{i}" for i in range(len(QUESTIONS))])
def test_index_counts_equal_the_graph_evaluator_for_everyone_and_for_one_container(where: list[dict[str, Any]],
                                                                                  index_and_rows: Any) -> None:  # noqa: ANN401
    index, rows, loop = index_and_rows
    every_group = {r["recordGroupId"] for r in rows}
    one_group = {max(every_group, key=lambda g: sum(r["recordGroupId"] == g for r in rows))}
    cond = AllOf(tuple(_to_index(c) for c in RecordQuery.model_validate({"where": where}).where)) if where else None
    for groups in (every_group, one_group):
        got = loop.run_until_complete(index.count(RecordIndexQuery(ORG, _scope(rows, groups), cond)))
        assert got == _graph_count(rows, where, groups), (where, len(groups))


def test_a_viewer_who_reads_nothing_counts_nothing(index_and_rows: Any) -> None:  # noqa: ANN401
    index, rows, loop = index_and_rows
    assert loop.run_until_complete(index.count(RecordIndexQuery(ORG, _scope(rows, set())))) == 0
    assert loop.run_until_complete(index.count(RecordIndexQuery(ORG, ScopeFilter(generation=-1)))) == 0
    assert loop.run_until_complete(index.count(RecordIndexQuery("another-org", _scope(rows, {r["recordGroupId"] for r in rows})))) == 0


def test_exact_facets_equal_the_graph_and_not_excludes_records_without_the_field(index_and_rows: Any) -> None:  # noqa: ANN401
    index, rows, loop = index_and_rows
    groups = {r["recordGroupId"] for r in rows}
    scope = _scope(rows, groups)
    facets = loop.run_until_complete(index.facet(RecordIndexQuery(ORG, scope), "priority", ["HIGH", "LOW", "MEDIUM"]))
    for f in facets:
        assert f.count == _graph_count(rows, [{"field": "priority", "in": [f.value]}], groups)
    not_high = loop.run_until_complete(index.count(RecordIndexQuery(ORG, scope, NoneOf((KeywordIn("priority", ("HIGH",)),)))))
    assert not_high == len(rows) - _graph_count(rows, [{"field": "priority", "in": ["HIGH"]}], groups)


def test_versions_read_back_per_record(index_and_rows: Any) -> None:  # noqa: ANN401
    index, rows, loop = index_and_rows
    ids = [r["_key"] for r in rows[:5]] + ["no-such-record"]
    assert loop.run_until_complete(index.versions(ORG, ids)) == {r["_key"]: r["version"] for r in rows[:5]}


def test_filter_links_are_built_only_on_access_fields(index_and_rows: Any) -> None:  # noqa: ANN401
    from app.services.vector_db.qdrant.record_index import (
        HNSW_FLAG_MIN_SERVER,
        PAYLOAD_INDEXES,
    )

    index, _, loop = index_and_rows
    root = loop.run_until_complete(index._request("GET", "/"))  # read apart from the code under test
    takes_flag = tuple(int(p) for p in str(root["version"]).split(".")[:2]) >= HNSW_FLAG_MIN_SERVER
    info = loop.run_until_complete(index._request("GET", f"/collections/{index._collection}"))
    schema = info["result"]["payload_schema"]
    # an older server rejects the flag, so it gets none and builds links on every field
    assert {name: schema[name]["params"].get("enable_hnsw") for name, _, _ in PAYLOAD_INDEXES} == {
        name: (hnsw if takes_flag else None) for name, _, hnsw in PAYLOAD_INDEXES}
    assert all(schema[name]["params"].get("on_disk") for name, _, _ in PAYLOAD_INDEXES)


def test_the_org_field_is_a_plain_keyword_index(index_and_rows: Any) -> None:  # noqa: ANN401
    index, _, loop = index_and_rows
    info = loop.run_until_complete(index._request("GET", f"/collections/{index._collection}"))
    org = info["result"]["payload_schema"]["orgId"]
    assert org["data_type"] == "keyword"
    assert set(org["params"]) <= {"type", "on_disk", "enable_hnsw"}, "no co-location hint: one org or many filter alike"


def test_a_deferring_scope_counts_no_record_its_stamps_do_not_decide(index_and_rows: Any) -> None:  # noqa: ANN401
    """The search path's scope carries ``defer``; given to this index, it must not count a ``legacy`` stamp or a
    connector outside ``current``, since no other permission arm runs here."""
    from dataclasses import replace

    index, rows, loop = index_and_rows
    org = f"{ORG}-defer"
    base = rows[0]
    group = base["recordGroupId"]
    legacy = {**base, "_key": "defer-legacy"}
    outside = {**base, "_key": "defer-outside", "connectorId": "connector-not-current"}
    readable = {**base, "_key": "defer-readable"}
    docs = [
        build_document(legacy, org_id=org, record_version=1, access={**_access(legacy), **ScopeFields.legacy().to_payload()}),
        build_document(outside, org_id=org, record_version=1, access=_access(outside)),
        build_document(readable, org_id=org, record_version=1, access=_access(readable)),
    ]
    assert loop.run_until_complete(index.upsert(docs, fence=1)).completed
    try:
        scope = ScopeFilter(current=frozenset({base["connectorId"]}), readable_groups=frozenset({group}),
                            version=SCOPE_FIELDS_VERSION, generation=current_scope_generation())
        assert loop.run_until_complete(index.count(RecordIndexQuery(org, replace(scope, defer=True)))) == 1
        assert loop.run_until_complete(index.count(RecordIndexQuery(org, ScopeFilter(generation=-1, defer=True)))) == 0
    finally:
        assert loop.run_until_complete(index.delete_org(org)).completed
