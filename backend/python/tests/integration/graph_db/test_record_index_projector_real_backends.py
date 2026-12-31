"""The record-index projector against a real Neo4j, ArangoDB and PostgreSQL, with the reference index writer.

- A round of the service loop, run in a fresh context as its detached task is, projects every record of the org and writes
  its resolved values back: each org's work runs bound to that org, which PostgreSQL needs to read or write any row.
- The core fields the projector reads (the record node and its type node, by key), for a record of every type with a type
  node and for a file, which has none: the values its type node holds, and the record query's.

Environment: NEO4J_IT_URI/NEO4J_IT_PASSWORD, ARANGO_IT_URL/ARANGO_IT_PASSWORD, PG_CORE_URL (scripts/prepare_pg_test_db.sh).
"""

from __future__ import annotations

import asyncio
import contextvars
import uuid
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import Connectors, OriginTypes
from app.models.entities import (
    DealRecord,
    FileRecord,
    ProjectRecord,
    PullRequestRecord,
    RecordType,
    TicketRecord,
)
from app.models.work_state import StateCategory
from app.modules.record_index import projector as projector_module
from app.modules.record_index.catalog import ScopedDefinitions
from app.modules.record_index.document import CORE_FIELDS
from app.modules.record_index.memory_writer import InMemoryIndexWriter
from app.modules.record_index.projection import core_row, type_row_of
from app.modules.record_index.projector import RecordIndexProjector, project_all_orgs
from app.modules.record_index.projector_state import InMemoryProjectorState
from app.modules.retrieval.entity_permissions import AdmittedIds
from app.modules.retrieval.record_query.evaluate import field_value, reads_pull_request
from app.modules.retrieval.record_query.pushdown import Pushdown
from app.services.vector_db.record_index import WriterCapabilities
from tests.integration.graph_db.test_claim_writes_real_backends import store_with_claims
from tests.integration.real_graph import org_document

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.modules.attributes.definition import AttributeDefinition

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]


@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Any, str]]:
    monkeypatch.setattr(projector_module, "RECORD_INDEX_V2_WRITE", True)
    async with store_with_claims(request.param, monkeypatch) as (provider, org), org_document(provider, org):
        yield provider, org


class _Writer(InMemoryIndexWriter):
    def capabilities(self) -> WriterCapabilities:
        return WriterCapabilities(serves_readers=True)


class _NoCatalog:
    async def load_by_scope(self, org_id: str) -> ScopedDefinitions:
        return ScopedDefinitions({})

    async def load_scopes(self, org_id: str, scopes: object) -> list[AttributeDefinition]:
        return []


def _ticket(org: str, key: str, **kw: Any) -> TicketRecord:  # noqa: ANN401
    return TicketRecord(
        id=key, org_id=org, record_name="Issue", external_record_id=f"ext-{key}", version=1,
        origin=OriginTypes.CONNECTOR, connector_name=Connectors.JIRA, connector_id=f"conn-{org}",
        record_type=RecordType.TICKET, indexing_status="COMPLETED", record_group_id=f"grp-{org}",
        source_created_at=1_766_000_000_000, source_updated_at=1_766_100_000_000, **kw,
    )


_FIELDS = {"priority": "HIGH", "status": "IN_PROGRESS", "labels": ["core", "infra"], "components": ["api"],
           "fix_versions": ["1.2"], "due_date": 1_767_000_000_000, "milestone": "M1"}


async def test_a_round_of_the_loop_in_a_fresh_context_projects_the_org_and_writes_rv(graph) -> None:
    provider, org = graph
    keys = sorted(str(uuid.uuid4()) for _ in range(5))
    await provider.batch_upsert_records([_ticket(org, k, **_FIELDS) for k in keys])
    writer = _Writer()
    projector = RecordIndexProjector(provider, writer, InMemoryProjectorState(), _NoCatalog(), store="memory")

    async def orgs() -> list[str]:
        return [org]

    async def connectors(org_id: str) -> list[str]:
        return [f"conn-{org_id}"]

    for _ in range(2):  # the full pass, then the feed
        await asyncio.create_task(project_all_orgs(projector, org_ids=orgs, connector_ids=connectors, store="memory"),
                                  context=contextvars.Context())
    docs = await writer.read(org, keys)
    assert set(docs) == set(keys)
    for doc in docs.values():
        assert doc["tombstone"] is False and doc["textIndexed"] is True and doc["recordGroupId"] == f"grp-{org}"
        assert "priority=HIGH" in doc["attr_kw"] and "labels=CORE" in doc["attr_kw"], doc["attr_kw"]
    rv = await provider.read_resolved_values(org, keys)
    assert set(rv) == set(keys) and all(r["rvFence"] == docs[k]["fence"] for k, r in rv.items())


def _base(org: str, key: str) -> dict[str, Any]:
    return {"id": key, "org_id": org, "record_name": "n", "external_record_id": f"ext-{key}", "version": 1,
            "origin": OriginTypes.CONNECTOR, "connector_name": Connectors.JIRA, "connector_id": f"conn-{org}",
            "indexing_status": "COMPLETED", "record_group_id": f"grp-{org}",
            "source_created_at": 1_766_000_000_000, "source_updated_at": 1_766_100_000_000}


#: One record of every type with a type node: (builder, the core fields only its type node gives). The expected values are checked beside the record query's, so a type the projector stops mapping, or a field it
#: stops reading, fails even when the record query does the same.
_TYPED: dict[str, tuple[Any, dict[str, Any]]] = {
    "ticket": (lambda b: TicketRecord(**b, record_type=RecordType.TICKET, priority="HIGH", status="DONE", labels=["a"],
                                      components=["api"], fix_versions=["1.2"], due_date=1_767_000_000_000,
                                      resolved_at=1_766_500_000_000, milestone="M1", story_points=5),
               {"status": "DONE", "priority": "HIGH", "labels": ["a"], "component": ["api"], "release": ["1.2"],
                "milestone": "M1", "points": 5, "due": 1_767_000_000_000, "resolved": 1_766_500_000_000}),
    "case": (lambda b: TicketRecord(**b, record_type=RecordType.CASE, priority="LOW", status="OPEN"),
             {"status": "OPEN", "priority": "LOW"}),
    "task": (lambda b: TicketRecord(**b, record_type=RecordType.TASK, status="IN_PROGRESS"),
             {"status": "IN_PROGRESS"}),
    "project": (lambda b: ProjectRecord(**b, record_type=RecordType.PROJECT, status="ACTIVE", health="ON_TRACK",
                                        progress=0.5, start_date=1_766_000_000_000, target_date=1_768_000_000_000),
                {"project_status": "ACTIVE", "health": "ON_TRACK", "progress": 0.5, "start_date": 1_766_000_000_000,
                 "target_date": 1_768_000_000_000}),
    "release": (lambda b: ProjectRecord(**b, record_type=RecordType.RELEASE, status="RELEASED"),
                {"project_status": "RELEASED"}),
    "pull_request": (lambda b: PullRequestRecord(**b, record_type=RecordType.PULL_REQUEST, status="MERGED",
                                                 state_category=StateCategory.DONE),
                     {"state_category": "done"}),
    "deal": (lambda b: DealRecord(**b, record_type=RecordType.DEAL, amount=1000.0, close_date="2026-12-01",
                                  is_won=True, is_closed=True),
             {"amount": 1000, "close_date": 1_796_083_200_000, "deal_outcome": "WON"}),
    "file": (lambda b: FileRecord(**b, record_type=RecordType.FILE, is_file=True, extension="pdf", size_in_bytes=2048,
                                  mime_type="application/pdf"),
             {"extension": "pdf", "size_bytes": 2048, "mime_type": "application/pdf"}),
}


@pytest.mark.parametrize("kind", sorted(_TYPED))
async def test_the_core_fields_the_projector_reads_are_those_of_the_record_query(graph, kind: str) -> None:
    provider, org = graph
    build, expected = _TYPED[kind]
    key = str(uuid.uuid4())
    await provider.batch_upsert_records([build(_base(org, key))])
    node = (await provider.get_nodes_by_field_in("records", "_key", [key], raise_on_error=True))[0]
    of_type = type_row_of(node.get("recordType"))
    assert of_type is not None, node.get("recordType")
    type_nodes = await provider.get_nodes_by_field_in(of_type[0], "_key", [key], raise_on_error=True) if of_type else []
    ours = core_row(node, type_nodes[0] if type_nodes else None)
    for name, value in expected.items():
        assert field_value(ours, name) == value, name
    theirs = (await provider.get_record_query_rows(
        org, admitted=AdmittedIds.for_system_job(org, [key]), pushdown=Pushdown(),
    ))[0]
    for f in CORE_FIELDS:
        if reads_pull_request(theirs, f.name):
            continue  # answered from the graph only, never from the index (docs/record-query.md, "Pull requests")
        assert field_value(ours, f.name) == field_value(theirs, f.name), f.name
