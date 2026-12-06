"""Against real servers: ``get_permitted_entity_records`` checks permissions
inside the query on Neo4j 5.26 and ArangoDB 3.12, and both backends agree on
one fixture (KG-11, KG-37, KG-38).

The fixture links one topic to:
  - 70 newest records the user cannot read (more than the old 60-row probe);
  - older readable records, one per grant: app-level connector, direct user
    permission, user -> group -> record, and user -> record group inherited
    by the record;
  - records shared with "anyone" (active or not) and a record with no grant,
    which stay hidden: "anyone" shares grant no access in any check (#3691).

The graph is in the hierarchy the access check reads: the user passes the gate
of both Apps, the app-level record is a collection record of its App, the
inherited record hangs under the granted record group, and every other record
hangs under a record group the user holds nothing on.

A second topic links one record no grant reaches: its record group inherits
from the gated record-level App and the record from the group.

  docker compose -f deployment/docker-compose/integration/docker-compose.integration.graph-db.yml \\
    up -d --wait neo4j-graph-it arango-graph-it
  cd backend/python && NEO4J_IT_URI=bolt://localhost:17687 ARANGO_IT_URL=http://localhost:18529 \\
    pytest tests/integration/graph_db/test_permitted_entity_records_real_backends.py -m integration
"""
from __future__ import annotations

import asyncio
import logging
import os
import uuid
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    OriginTypes,
    ProgressStatus,
)
from app.models.entities import Record, RecordGroupType, RecordType
from app.modules.retrieval.entity_permissions import (
    EntityAccessContext,
    list_accessible_entity_records,
    search_entities_for_user,
)
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.support import it_backends

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.common.utils import PermittedEntityRows

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

NEO4J_PASSWORD = os.environ.get("NEO4J_IT_PASSWORD", "ensure-it-pass")
ARANGO_PASSWORD = os.environ.get("ARANGO_IT_PASSWORD", "ensure-it-pass")
ARANGO_DB = "entity_graph_it"
# The connector ids are App keys, so each run takes its own: the stores are shared.
_RUN = uuid.uuid4().hex[:8]
RECORD_LEVEL = f"conf-it-{_RUN}"
APP_LEVEL = f"kb-it-{_RUN}"
NOISE = 70
# Newest first among the readable records.
READABLE = ("app", "direct", "group", "inherited")
HIDDEN = ("anyone", "anyone-off", "denied")
CANDIDATES = NOISE + len(READABLE) + len(HIDDEN)  # the topic's records

logger = logging.getLogger("permitted-entity-records-it")


def _keys(org_id: str) -> dict[str, Any]:
    return {
        "topic": f"{org_id}-topic",
        # Mentioned by a readable and a denied record / by the denied record only.
        "named_seen": f"{org_id}-ne-seen",
        "named_hidden": f"{org_id}-ne-hidden",
        "user": f"{org_id}-user",
        "group": f"{org_id}-group",
        "rg": f"{org_id}-rg",
        "closed": f"{org_id}-closed",
        "gate_topic": f"{org_id}-gate-topic",
        "open": f"{org_id}-open",
        "gated": f"{org_id}-gated",
        "records": {name: f"{org_id}-{name}" for name in (*READABLE, *HIDDEN)},
        "noise": [f"{org_id}-noise{i}" for i in range(NOISE)],
    }


def _parents(keys: dict[str, Any]) -> dict[str, tuple[str, str]]:
    """The node each record hangs under, belongs to and inherits from, as
    ``(collection, key)``."""
    r = keys["records"]
    closed = (CollectionNames.RECORD_GROUPS.value, keys["closed"])
    parents = dict.fromkeys((*r.values(), *keys["noise"]), closed)
    parents[r["app"]] = (CollectionNames.APPS.value, APP_LEVEL)
    parents[r["inherited"]] = (CollectionNames.RECORD_GROUPS.value, keys["rg"])
    return parents


def _timestamps(keys: dict[str, Any]) -> dict[str, int]:
    stamps = {key: 100_000 + i for i, key in enumerate(keys["noise"])}
    for i, name in enumerate((*READABLE, *HIDDEN)):
        stamps[keys["records"][name]] = 10_000 - i * 100
    return stamps


def _connector(keys: dict[str, Any], record_key: str) -> str:
    return APP_LEVEL if record_key == keys["records"]["app"] else RECORD_LEVEL


async def _open_neo4j(monkeypatch: pytest.MonkeyPatch) -> Neo4jProvider:
    neo4j_uri = it_backends.endpoint("NEO4J_IT_URI")
    monkeypatch.setenv("NEO4J_URI", neo4j_uri)
    monkeypatch.setenv("NEO4J_USERNAME", "neo4j")
    monkeypatch.setenv("NEO4J_PASSWORD", NEO4J_PASSWORD)
    monkeypatch.setenv("NEO4J_DATABASE", "neo4j")
    provider = Neo4jProvider(logger, MagicMock())
    if not await asyncio.wait_for(provider.connect(), timeout=60):
        raise ConnectionError("connect returned False")
    return provider


async def _seed_neo4j(provider: Neo4jProvider, org_id: str) -> None:
    keys = _keys(org_id)
    stamps = _timestamps(keys)
    records = [
        {"id": key, "ts": ts, "connector": _connector(keys, key)} for key, ts in stamps.items()
    ]
    r = keys["records"]
    await provider.client.execute_query(
        """
        CREATE (t:Topics {id: $topic, name: 'Security', orgId: $org})
        CREATE (:User {id: $user, userId: $user, orgId: $org})
        CREATE (:Group {id: $group, orgId: $org})
        CREATE (:App {id: $kb, orgId: $org, name: 'KB', type: 'KB'})
        CREATE (:App {id: $conf, orgId: $org, name: 'Confluence', type: 'CONFLUENCE'})
        CREATE (:RecordGroup {id: $rg, orgId: $org, connectorId: $conf})
        CREATE (:RecordGroup {id: $closed, orgId: $org, connectorId: $conf})
        WITH t
        UNWIND $records AS row
        CREATE (rec:Record {id: row.id, orgId: $org, connectorId: row.connector,
                            recordName: row.id, recordType: 'FILE', isDeleted: false,
                            indexingStatus: 'COMPLETED', sourceLastModifiedTimestamp: row.ts})
        CREATE (rec)-[:BELONGS_TO_TOPIC]->(t)
        """,
        parameters={"topic": keys["topic"], "user": keys["user"], "group": keys["group"],
                    "rg": keys["rg"], "closed": keys["closed"], "kb": APP_LEVEL, "conf": RECORD_LEVEL,
                    "org": org_id, "records": records},
    )
    await provider.client.execute_query(
        """
        MATCH (u:User {id: $user}), (g:Group {id: $group}), (rg:RecordGroup {id: $rg})
        MATCH (direct:Record {id: $direct}), (viaGroup:Record {id: $viaGroup})
        MATCH (kb:App {id: $kb}), (conf:App {id: $conf}), (closed:RecordGroup {id: $closed})
        CREATE (u)-[:PERMISSION {type: 'USER', role: 'OWNER'}]->(kb)
        CREATE (u)-[:USER_APP_RELATION]->(conf)
        CREATE (conf)-[:NODE_RELATION {relationshipType: 'PARENT_CHILD'}]->(rg)
        CREATE (rg)-[:BELONGS_TO]->(conf)
        CREATE (conf)-[:NODE_RELATION {relationshipType: 'PARENT_CHILD'}]->(closed)
        CREATE (closed)-[:BELONGS_TO]->(conf)
        CREATE (u)-[:PERMISSION {type: 'USER', role: 'READER'}]->(direct)
        CREATE (u)-[:PERMISSION {type: 'USER', role: 'READER'}]->(g)
        CREATE (g)-[:PERMISSION {type: 'GROUP', role: 'READER'}]->(viaGroup)
        CREATE (u)-[:PERMISSION {type: 'USER', role: 'READER'}]->(rg)
        CREATE (:Anyone {file_key: $anyone, organization: $org, active: true, orgId: $org})
        CREATE (:Anyone {file_key: $anyoneOff, organization: $org, active: false, orgId: $org})
        """,
        parameters={"user": keys["user"], "group": keys["group"], "rg": keys["rg"], "org": org_id,
                    "closed": keys["closed"], "kb": APP_LEVEL, "conf": RECORD_LEVEL,
                    "direct": r["direct"], "viaGroup": r["group"],
                    "anyone": r["anyone"], "anyoneOff": r["anyone-off"]},
    )
    await provider.client.execute_query(
        """
        UNWIND $rows AS row
        MATCH (rec:Record {id: row.id})
        MATCH (parent:App|RecordGroup {id: row.parent})
        CREATE (parent)-[:NODE_RELATION {relationshipType: 'PARENT_CHILD'}]->(rec)
        CREATE (rec)-[:BELONGS_TO]->(parent)
        CREATE (rec)-[:INHERIT_PERMISSIONS]->(parent)
        """,
        parameters={"rows": [{"id": key, "parent": parent} for key, (_, parent) in _parents(keys).items()]},
    )
    await provider.client.execute_query(
        """
        MATCH (conf:App {id: $conf})
        CREATE (t:Topics {id: $topic, name: 'Onboarding', orgId: $org})
        CREATE (open:RecordGroup {id: $open, orgId: $org, connectorId: $conf})
        CREATE (rec:Record {id: $gated, orgId: $org, connectorId: $conf, recordName: $gated,
                            recordType: 'FILE', isDeleted: false, indexingStatus: 'COMPLETED',
                            sourceLastModifiedTimestamp: 1})
        CREATE (rec)-[:BELONGS_TO_TOPIC {extractedName: 'Onboarding'}]->(t)
        CREATE (conf)-[:NODE_RELATION {relationshipType: 'PARENT_CHILD'}]->(open)
        CREATE (open)-[:BELONGS_TO]->(conf)
        CREATE (open)-[:INHERIT_PERMISSIONS]->(conf)
        CREATE (open)-[:NODE_RELATION {relationshipType: 'PARENT_CHILD'}]->(rec)
        CREATE (rec)-[:BELONGS_TO]->(open)
        CREATE (rec)-[:INHERIT_PERMISSIONS]->(open)
        """,
        parameters={"conf": RECORD_LEVEL, "org": org_id, "topic": keys["gate_topic"],
                    "open": keys["open"], "gated": keys["gated"]},
    )
    await provider.client.execute_query(
        """
        MATCH (direct:Record {id: $direct}), (denied:Record {id: $denied})
        CREATE (seen:NamedEntity {id: $seen, orgId: $org, kind: 'organization', name: 'Acme', normKey: 'acme'})
        CREATE (hidden:NamedEntity {id: $hidden, orgId: $org, kind: 'organization', name: 'Initech', normKey: 'initech'})
        CREATE (direct)-[:MENTIONS_ENTITY {orgId: $org, mentionCount: 1, createdAtTimestamp: 1,
                                           extractedNames: ['Acme']}]->(seen)
        CREATE (denied)-[:MENTIONS_ENTITY {orgId: $org, mentionCount: 1, createdAtTimestamp: 1,
                                           extractedNames: ['Acme']}]->(seen)
        CREATE (denied)-[:MENTIONS_ENTITY {orgId: $org, mentionCount: 1, createdAtTimestamp: 1,
                                           extractedNames: ['Initech']}]->(hidden)
        """,
        parameters={"org": org_id, "direct": r["direct"], "denied": r["denied"],
                    "seen": keys["named_seen"], "hidden": keys["named_hidden"]},
    )


async def _close_neo4j(provider: Neo4jProvider, org_id: str) -> None:
    await provider.client.execute_query(
        "MATCH (n) WHERE n.orgId = $org DETACH DELETE n", parameters={"org": org_id},
    )
    await provider.disconnect()


async def _open_arango(monkeypatch: pytest.MonkeyPatch) -> ArangoHTTPProvider:
    arango_url = it_backends.endpoint("ARANGO_IT_URL")
    config_service = MagicMock()
    config_service.get_config = AsyncMock(return_value={
        "url": arango_url, "username": "root", "password": ARANGO_PASSWORD, "db": ARANGO_DB,
    })
    provider = ArangoHTTPProvider(logger, config_service)
    if not await asyncio.wait_for(provider.connect(), timeout=60):
        raise ConnectionError("connect returned False")
    await provider.ensure_schema()
    return provider


async def _insert(provider: ArangoHTTPProvider, collection: str, docs: list[dict[str, Any]]) -> None:
    await provider.http_client.execute_aql(f"FOR d IN @docs INSERT d INTO {collection}", {"docs": docs})


async def _seed_arango(provider: ArangoHTTPProvider, org_id: str) -> None:
    keys = _keys(org_id)
    stamps = _timestamps(keys)
    r = keys["records"]
    await provider.create_taxonomy_node_if_absent(CollectionNames.TOPICS.value, {
        "id": keys["topic"], "name": "Security", "normalizedName": "security", "orgId": org_id,
    })
    await _insert(provider, CollectionNames.RECORDS.value, [
        Record(
            id=key, org_id=org_id, record_name=key, record_type=RecordType.FILE,
            external_record_id=f"ext-{key}", version=0, origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.KNOWLEDGE_BASE, connector_id=_connector(keys, key),
            indexing_status=ProgressStatus.COMPLETED.value, source_updated_at=ts,
        ).to_arango_base_record()
        for key, ts in stamps.items()
    ])
    await _insert(provider, CollectionNames.BELONGS_TO_TOPIC.value, [
        {"_from": f"records/{key}", "_to": f"topics/{keys['topic']}", "createdAtTimestamp": 1,
         "extractedName": "Security"}
        for key in stamps
    ])
    await _insert(provider, CollectionNames.USERS.value, [
        {"_key": keys["user"], "userId": keys["user"], "orgId": org_id, "email": f"{org_id}@it.test"},
    ])
    await _insert(provider, CollectionNames.GROUPS.value, [{"_key": keys["group"], "orgId": org_id}])
    await _insert(provider, CollectionNames.APPS.value, [
        {"_key": key, "orgId": org_id, "name": name, "type": kind, "appGroup": name, "scope": "team",
         "isActive": True, "createdAtTimestamp": 1}
        for key, name, kind in (
            (APP_LEVEL, "KB", Connectors.KNOWLEDGE_BASE.value),
            (RECORD_LEVEL, "Confluence", Connectors.CONFLUENCE.value),
        )
    ])
    await _insert(provider, CollectionNames.RECORD_GROUPS.value, [
        {"_key": key, "orgId": org_id, "groupName": name, "groupType": RecordGroupType.KB.value,
         "connectorName": Connectors.KNOWLEDGE_BASE.value, "connectorId": RECORD_LEVEL, "createdAtTimestamp": 1}
        for key, name in ((keys["rg"], "Private"), (keys["closed"], "Closed"))
    ])
    user, group, rg = f"users/{keys['user']}", f"groups/{keys['group']}", f"recordGroups/{keys['rg']}"
    kb, conf, closed = f"apps/{APP_LEVEL}", f"apps/{RECORD_LEVEL}", f"recordGroups/{keys['closed']}"
    await _insert(provider, CollectionNames.PERMISSION.value, [
        {"_from": user, "_to": kb, "type": "USER", "role": "OWNER"},
        {"_from": user, "_to": f"records/{r['direct']}", "type": "USER", "role": "READER"},
        {"_from": user, "_to": group, "type": "USER", "role": "READER"},
        {"_from": group, "_to": f"records/{r['group']}", "type": "GROUP", "role": "READER"},
        {"_from": user, "_to": rg, "type": "USER", "role": "READER"},
    ])
    await _insert(provider, CollectionNames.USER_APP_RELATION.value, [
        {"_from": user, "_to": conf, "syncState": "COMPLETED", "lastSyncUpdate": 1, "createdAtTimestamp": 1},
    ])
    placed = [(f"records/{key}", f"{collection}/{parent}") for key, (collection, parent) in _parents(keys).items()]
    await _insert(provider, CollectionNames.NODE_RELATIONS.value, [
        {"_from": parent, "_to": child, "relationshipType": "PARENT_CHILD", "createdAtTimestamp": 1}
        for child, parent in [(rg, conf), (closed, conf), *placed]
    ])
    await _insert(provider, CollectionNames.BELONGS_TO.value, [
        {"_from": child, "_to": parent, "createdAtTimestamp": 1}
        for child, parent in [(rg, conf), (closed, conf), *placed]
    ])
    await _insert(provider, CollectionNames.INHERIT_PERMISSIONS.value, [
        {"_from": child, "_to": parent, "createdAtTimestamp": 1} for child, parent in placed
    ])
    await _insert(provider, CollectionNames.ANYONE.value, [
        {"file_key": r["anyone"], "organization": org_id, "active": True},
        {"file_key": r["anyone-off"], "organization": org_id, "active": False},
    ])
    await _insert(provider, CollectionNames.NAMED_ENTITIES.value, [
        {"_key": keys["named_seen"], "orgId": org_id, "kind": "organization", "name": "Acme", "normKey": "acme"},
        {"_key": keys["named_hidden"], "orgId": org_id, "kind": "organization", "name": "Initech",
         "normKey": "initech"},
    ])
    named = CollectionNames.NAMED_ENTITIES.value
    await _insert(provider, CollectionNames.MENTIONS_ENTITY.value, [
        {"_from": f"records/{source}", "_to": f"{named}/{target}", "orgId": org_id,
         "mentionCount": 1, "createdAtTimestamp": 1, "extractedNames": [spelling]}
        for source, target, spelling in (
            (r["direct"], keys["named_seen"], "Acme"),
            (r["denied"], keys["named_seen"], "Acme"),
            (r["denied"], keys["named_hidden"], "Initech"),
        )
    ])
    await provider.create_taxonomy_node_if_absent(CollectionNames.TOPICS.value, {
        "id": keys["gate_topic"], "name": "Onboarding", "normalizedName": "onboarding", "orgId": org_id,
    })
    await _insert(provider, CollectionNames.RECORDS.value, [
        Record(
            id=keys["gated"], org_id=org_id, record_name=keys["gated"], record_type=RecordType.FILE,
            external_record_id=f"ext-{keys['gated']}", version=0, origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.KNOWLEDGE_BASE, connector_id=RECORD_LEVEL,
            indexing_status=ProgressStatus.COMPLETED.value, source_updated_at=1,
        ).to_arango_base_record(),
    ])
    await _insert(provider, CollectionNames.BELONGS_TO_TOPIC.value, [
        {"_from": f"records/{keys['gated']}", "_to": f"topics/{keys['gate_topic']}", "createdAtTimestamp": 1,
         "extractedName": "Onboarding"},
    ])
    await _insert(provider, CollectionNames.RECORD_GROUPS.value, [
        {"_key": keys["open"], "orgId": org_id, "groupName": "Open", "groupType": RecordGroupType.KB.value,
         "connectorName": Connectors.KNOWLEDGE_BASE.value, "connectorId": RECORD_LEVEL, "createdAtTimestamp": 1},
    ])
    open_group = f"recordGroups/{keys['open']}"
    gate_only = [(open_group, conf), (f"records/{keys['gated']}", open_group)]
    await _insert(provider, CollectionNames.NODE_RELATIONS.value, [
        {"_from": parent, "_to": child, "relationshipType": "PARENT_CHILD", "createdAtTimestamp": 1}
        for child, parent in gate_only
    ])
    for collection in (CollectionNames.BELONGS_TO.value, CollectionNames.INHERIT_PERMISSIONS.value):
        await _insert(provider, collection, [
            {"_from": child, "_to": parent, "createdAtTimestamp": 1} for child, parent in gate_only
        ])


async def _close_arango(provider: ArangoHTTPProvider, org_id: str) -> None:
    edge_cleanup = {
        CollectionNames.BELONGS_TO_TOPIC.value: "e._from",
        CollectionNames.MENTIONS_ENTITY.value: "e._from",
        CollectionNames.PERMISSION.value: "e._from",
        CollectionNames.INHERIT_PERMISSIONS.value: "e._from",
        CollectionNames.NODE_RELATIONS.value: "e._from",
        CollectionNames.BELONGS_TO.value: "e._from",
        CollectionNames.USER_APP_RELATION.value: "e._from",
    }
    for collection, field in edge_cleanup.items():
        await provider.http_client.execute_aql(
            f"FOR e IN {collection} FILTER CONTAINS({field}, @org) OR CONTAINS(e._to, @org) "
            f"REMOVE e IN {collection}",
            {"org": org_id},
        )
    for collection in (
        CollectionNames.TOPICS.value, CollectionNames.RECORDS.value, CollectionNames.USERS.value,
        CollectionNames.GROUPS.value, CollectionNames.RECORD_GROUPS.value, CollectionNames.APPS.value,
        CollectionNames.NAMED_ENTITIES.value,
    ):
        await provider.http_client.execute_aql(
            f"FOR d IN {collection} FILTER d.orgId == @org REMOVE d IN {collection}", {"org": org_id},
        )
    await provider.http_client.execute_aql(
        f"FOR d IN {CollectionNames.ANYONE.value} FILTER d.organization == @org "
        f"REMOVE d IN {CollectionNames.ANYONE.value}",
        {"org": org_id},
    )


@pytest.fixture(params=["neo4j", "arango"])
async def backend(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[Any, str]]:
    open_, seed, close = {
        "neo4j": (_open_neo4j, _seed_neo4j, _close_neo4j),
        "arango": (_open_arango, _seed_arango, _close_arango),
    }[request.param]
    try:
        provider = await open_(monkeypatch)
    except Exception as exc:
        pytest.skip(f"{request.param} not available: {exc}")
    org_id = f"org-it-{uuid.uuid4().hex[:10]}"
    try:
        await seed(provider, org_id)
        yield provider, org_id
    finally:
        await close(provider, org_id)


def _context(org_id: str) -> EntityAccessContext:
    return EntityAccessContext(
        org_id=org_id,
        user_key=_keys(org_id)["user"],
        app_level_app_ids=frozenset({APP_LEVEL}),
        record_level_app_ids=frozenset({RECORD_LEVEL}),
        record_group_ids=frozenset(),
        app_names={APP_LEVEL: "KB", RECORD_LEVEL: "Confluence"},
    )


async def _permitted(
    provider: Neo4jProvider | ArangoHTTPProvider, org_id: str, **kwargs: int | float,
) -> PermittedEntityRows:
    keys = _keys(org_id)
    out = await provider.get_permitted_entity_records(
        [{"id": keys["topic"], "type": "topic", "connectorIds": [APP_LEVEL, RECORD_LEVEL]}],
        org_id,
        keys["user"],
        app_level_connector_ids=[APP_LEVEL],
        **kwargs,
    )
    return out[("topic", keys["topic"])]


class TestPermittedEntityRecords:
    async def test_every_grant_is_honoured_and_nothing_else(self, backend) -> None:
        provider, org_id = backend
        rows = await _permitted(provider, org_id, limit_per_entity=20, window=200, timeout_seconds=30)
        records = _keys(org_id)["records"]
        assert [row["_key"] for row in rows] == [records[name] for name in READABLE]
        assert rows.window_size == NOISE + len(READABLE) + len(HIDDEN)
        assert rows.examined == rows.window_size

    async def test_the_walk_stops_at_the_limit(self, backend) -> None:
        provider, org_id = backend
        rows = await _permitted(provider, org_id, limit_per_entity=2, window=200)
        records = _keys(org_id)["records"]
        assert [row["_key"] for row in rows] == [records["app"], records["direct"]]
        assert rows.examined == NOISE + 2

    async def test_windows_page_through_the_candidates(self, backend) -> None:
        provider, org_id = backend
        first = await _permitted(provider, org_id, limit_per_entity=5, window=60)
        assert first == [] and (first.window_size, first.examined) == (60, 60)
        second = await _permitted(provider, org_id, limit_per_entity=5, offset=60, window=60)
        assert len(second) == len(READABLE)

    async def test_an_unknown_user_reads_nothing(self, backend) -> None:
        provider, org_id = backend
        keys = _keys(org_id)
        out = await provider.get_permitted_entity_records(
            [{"id": keys["topic"], "type": "topic", "connectorIds": [APP_LEVEL, RECORD_LEVEL]}],
            org_id, f"{org_id}-nobody", app_level_connector_ids=[],
        )
        assert out[("topic", keys["topic"])] == []

    async def test_a_record_ref_is_checked_too(self, backend) -> None:
        provider, org_id = backend
        records = _keys(org_id)["records"]
        out = await provider.get_permitted_entity_records(
            [{"id": records["direct"], "type": "record", "connectorIds": [RECORD_LEVEL]},
             {"id": records["denied"], "type": "record", "connectorIds": [RECORD_LEVEL]}],
            org_id, _keys(org_id)["user"], app_level_connector_ids=[APP_LEVEL],
        )
        assert [r["_key"] for r in out[("record", records["direct"])]] == [records["direct"]]
        assert out[("record", records["denied"])] == []


# Only Neo4j's statement drops the walk, and the backend-matrix job fails on any skip, so
# the ArangoDB leg leaves these out of collection (graph_db/conftest.py).
@pytest.mark.neo4j_only
class TestNeo4jRoleWalkLeftOut:
    """When every ref's connectors are app-level, Neo4j sends the statement without the
    permission-role walk: its first UNION branch admits every such row, and the walk is most
    of the statement's planning time. On a real server both statements must return the same
    rows, positions and paging metadata for the same parameters."""

    @staticmethod
    async def _both(
        provider: Neo4jProvider, org_id: str, ref: dict[str, Any], *, offset: int, window: int, limit: int,
    ) -> dict[bool, list[dict[str, Any]]]:

        from app.services.graph_db.common.utils import (
            ENTITY_CANDIDATE_SCAN_CAP,
            within_param,
        )

        entity_type = ref["type"]
        typed = provider._entity_refs_by_type([ref])[entity_type]
        params = {
            "refs": typed, "org_id": org_id, "user_key": _keys(org_id)["user"],
            "app_level_connector_ids": sorted({c for r in typed for c in r["connectorIds"]}),
            "record_types": None, "offset": offset, "window": window, "limit": limit,
            "scan_cap": ENTITY_CANDIDATE_SCAN_CAP, "completed": ProgressStatus.COMPLETED.value,
            "within": within_param(None),
        }
        out: dict[bool, list[dict[str, Any]]] = {}
        for role_test in (True, False):
            statement = provider._permitted_entity_records_cypher(entity_type, role_test=role_test)
            # Both forms must really run: a generator that ignored role_test would pass parity.
            assert ("permission_role" in statement) is role_test
            rows = await provider.client.execute_query(statement, parameters=params)
            out[role_test] = [dict(row) for row in rows or []]
        return out

    @staticmethod
    def _same(both: dict[bool, list[dict[str, Any]]], ref_id: str, *, has_row: bool = True) -> dict[str, Any]:
        """The one row both forms returned for ``ref_id``, after checking it is the same row.
        A missing row must not read as an empty window: only a ref whose MATCH finds no
        record at all (``has_row=False``) gets none, which the provider reads as empty."""
        import json

        for rows in both.values():
            assert [row["id"] for row in rows] == ([ref_id] if has_row else [])
        if not has_row:
            return {"window_size": 0, "hits": []}
        assert json.dumps(both[False][0], sort_keys=True, default=str) == json.dumps(
            both[True][0], sort_keys=True, default=str,
        )
        return both[True][0]

    @pytest.mark.parametrize(
        ("connectors", "offset", "window", "limit", "expected_window", "expected_hits"),
        [
            ("both", 0, 200, 200, CANDIDATES, CANDIDATES),         # every candidate, in one window
            ("both", 0, 20, 5, 20, 5),                             # the walk stops at the limit
            ("both", 0, 20, 200, 20, 20),                          # the window bounds the walk
            ("both", 60, 60, 60, CANDIDATES - 60, CANDIDATES - 60),  # a later window
            ("both", 500, 60, 60, 0, 0),                           # past the last candidate: empty
            ("app", 0, 200, 200, 1, 1),                            # one connector: its one record
            ("none", 0, 200, 200, 0, 0),                           # no connectors: no candidates
        ],
    )
    async def test_a_topic_reads_the_same_with_and_without_the_walk(
        self, backend, connectors: str, offset: int, window: int, limit: int,
        expected_window: int, expected_hits: int,
    ) -> None:
        provider, org_id = backend
        connector_ids = {"both": [APP_LEVEL, RECORD_LEVEL], "app": [APP_LEVEL], "none": []}[connectors]
        ref = {"id": _keys(org_id)["topic"], "type": "topic", "connectorIds": connector_ids}

        both = await self._both(provider, org_id, ref, offset=offset, window=window, limit=limit)
        # A window past the last candidate still gets its row (window_size 0); a ref with no
        # connectors matches no record, so the statement returns no row for it.
        row = self._same(both, ref["id"], has_row=connectors != "none")

        assert row["window_size"] == expected_window
        # Every candidate is admitted here, so the walk keeps the first window rows, in order.
        assert [hit["pos"] for hit in row["hits"]] == list(range(expected_hits))

    async def test_a_record_ref_reads_the_same_with_and_without_the_walk(self, backend) -> None:
        provider, org_id = backend
        ref = {"id": _keys(org_id)["records"]["direct"], "type": "record", "connectorIds": [RECORD_LEVEL]}

        row = self._same(await self._both(provider, org_id, ref, offset=0, window=200, limit=200), ref["id"])

        assert row["window_size"] == 1
        assert [(hit["pos"], hit["row"]["_key"]) for hit in row["hits"]] == [(0, ref["id"])]

    async def test_the_provider_leaves_the_walk_out_and_returns_every_candidate(self, backend) -> None:
        """The decision itself, through the method: with both connectors app-level every
        candidate in the window comes back, in order."""
        provider, org_id = backend
        keys = _keys(org_id)
        sent: list[str] = []
        original = provider.client.execute_query

        async def recording(query: str, **kwargs: Any) -> Any:  # noqa: ANN401
            sent.append(query)
            return await original(query, **kwargs)

        provider.client.execute_query = recording  # type: ignore[method-assign]
        try:
            out = await provider.get_permitted_entity_records(
                [{"id": keys["topic"], "type": "topic", "connectorIds": [APP_LEVEL, RECORD_LEVEL]}],
                org_id, keys["user"], app_level_connector_ids=[APP_LEVEL, RECORD_LEVEL],
                limit_per_entity=200, window=200,
            )
        finally:
            provider.client.execute_query = original  # type: ignore[method-assign]

        rows = out[("topic", keys["topic"])]
        assert sent and all("permission_role" not in query for query in sent)
        assert len(rows) == rows.window_size == rows.examined == NOISE + len(READABLE) + len(HIDDEN)
        stamps = _timestamps(keys)
        assert [row["_key"] for row in rows] == sorted(stamps, key=stamps.__getitem__, reverse=True)


class TestThroughThePermissionLayer:
    @pytest.fixture(autouse=True)
    def _no_search_deadline(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # These cases are about which entities and records come back, not the deadline (its unit tests cover it): a
        # runner that plans the probes cold ran past the 4s and the search raised EntitySearchTimedOut.
        monkeypatch.setattr("app.modules.retrieval.entity_permissions.SEARCH_DEADLINE_SECONDS", 60.0)

    async def test_search_keeps_an_entity_whose_readable_records_are_old(self, backend) -> None:
        """KG-11: the newest 70 are unreadable; the old probe saw only 60."""
        provider, org_id = backend
        keys = _keys(org_id)
        store = MagicMock()
        store.search_entities_passes = AsyncMock(side_effect=lambda q, org, passes, **kw: [
            [{"entityId": keys["topic"], "entityType": "topic", "name": "Security", "score": 0.9}],
            *([] for _ in passes[1:]),
        ])
        hits = await search_entities_for_user(store, provider, _context(org_id), "security")
        assert [h.entity_id for h in hits] == [keys["topic"]]
        assert [r["_key"] for r in hits[0].records] == [keys["records"][n] for n in READABLE[:3]]
        assert hits[0].more_records is True

    async def test_search_hides_named_entities_only_unreadable_records_mention(self, backend) -> None:
        provider, org_id = backend
        keys = _keys(org_id)
        store = MagicMock()
        store.search_entities_passes = AsyncMock(side_effect=lambda q, org, passes, **kw: [
            [
                {"entityId": keys["named_hidden"], "entityType": "named_entity", "name": "Initech", "score": 0.95},
                {"entityId": keys["named_seen"], "entityType": "named_entity", "name": "Acme", "score": 0.9},
            ],
            *([] for _ in passes[1:]),
        ])
        hits = await search_entities_for_user(
            store, provider, _context(org_id), "acme", entity_types=["named_entity"], kinds=["organization"],
        )
        assert [h.entity_id for h in hits] == [keys["named_seen"]]
        assert [r["_key"] for r in hits[0].records] == [keys["records"]["direct"]]
        assert store.search_entities_passes.await_args.kwargs["kinds"] == ["organization"]

    async def test_listing_returns_the_readable_records_with_a_cursor(self, backend) -> None:
        provider, org_id = backend
        records = _keys(org_id)["records"]
        page = await list_accessible_entity_records(
            provider, _context(org_id), entity_id=_keys(org_id)["topic"], entity_type="topic", limit=3,
        )
        assert [r["_key"] for r in page.records] == [records[n] for n in READABLE[:3]]
        rest = await list_accessible_entity_records(
            provider, _context(org_id), entity_id=_keys(org_id)["topic"], entity_type="topic",
            limit=10, cursor=page.next_cursor,
        )
        assert [r["_key"] for r in rest.records] == [records[n] for n in READABLE[3:]]
        assert rest.next_cursor is None

    async def test_a_record_reached_through_the_gate_and_inheritance_alone_is_returned(self, backend) -> None:
        """No grant anywhere, so the query's role test never offers it; the access check admits it."""
        provider, org_id = backend
        keys = _keys(org_id)
        ref = {"id": keys["gate_topic"], "type": "topic", "connectorIds": [APP_LEVEL, RECORD_LEVEL]}
        by_role = await provider.get_permitted_entity_records(
            [ref], org_id, keys["user"], app_level_connector_ids=[APP_LEVEL],
        )
        assert by_role[("topic", keys["gate_topic"])] == []
        admitted = await provider.check_access(keys["user"], org_id, node_ids=[keys["gated"]])
        assert admitted.node_ids == {keys["gated"]}

        page = await list_accessible_entity_records(
            provider, _context(org_id), entity_id=keys["gate_topic"], entity_type="topic",
        )
        assert [r["_key"] for r in page.records] == [keys["gated"]]
        assert page.next_cursor is None

        store = MagicMock()
        store.search_entities_passes = AsyncMock(side_effect=lambda q, org, passes, **kw: [
            [{"entityId": keys["gate_topic"], "entityType": "topic", "name": "Onboarding", "score": 0.9}],
            *([] for _ in passes[1:]),
        ])
        hits = await search_entities_for_user(store, provider, _context(org_id), "onboarding")
        assert [h.entity_id for h in hits] == [keys["gate_topic"]]
        assert [r["_key"] for r in hits[0].records] == [keys["gated"]]
        assert hits[0].more_records is False


# ---------------------------------------------------------------------------
# A record named directly is returned whether or not its content is indexed.
# One fixture, both backends: the same rows, with the same keys.
# ---------------------------------------------------------------------------

TITLE_RECORDS = {
    "indexed": {"status": ProgressStatus.COMPLETED.value},
    "queued": {"status": ProgressStatus.QUEUED.value},
    "off": {"status": ProgressStatus.AUTO_INDEX_OFF.value},
    "trashed": {"status": ProgressStatus.QUEUED.value, "deleted": True},
    "other_org": {"status": ProgressStatus.QUEUED.value, "other_org": True},
    "other_connector": {"status": ProgressStatus.QUEUED.value, "connector": RECORD_LEVEL},
}
FOUND_BY_NAME = {"indexed", "queued", "off"}


def _title_rows(org_id: str) -> list[dict[str, Any]]:
    return [
        {
            "id": f"{org_id}-title-{name}",
            "name": name,
            "org": f"{org_id}-other" if spec.get("other_org") else org_id,
            "connector": spec.get("connector", APP_LEVEL),
            "status": spec["status"],
            "deleted": bool(spec.get("deleted")),
        }
        for name, spec in TITLE_RECORDS.items()
    ]


async def _seed_title_records(provider: Neo4jProvider | ArangoHTTPProvider, org_id: str) -> None:
    rows = _title_rows(org_id)
    if isinstance(provider, Neo4jProvider):
        await provider.client.execute_query(
            """
            UNWIND $rows AS row
            CREATE (:Record {id: row.id, orgId: row.org, connectorId: row.connector, recordName: row.name,
                             recordType: 'FILE', isDeleted: row.deleted, indexingStatus: row.status,
                             sourceLastModifiedTimestamp: 1})
            """,
            parameters={"rows": rows},
        )
        return
    await _insert(provider, CollectionNames.RECORDS.value, [
        {
            **Record(
                id=row["id"], org_id=row["org"], record_name=row["name"], record_type=RecordType.FILE,
                external_record_id=f"ext-{row['id']}", version=0, origin=OriginTypes.CONNECTOR,
                connector_name=Connectors.KNOWLEDGE_BASE, connector_id=row["connector"],
                indexing_status=row["status"], source_updated_at=1,
            ).to_arango_base_record(),
            "isDeleted": row["deleted"],
        }
        for row in rows
    ])


async def _remove_title_records(provider: Neo4jProvider | ArangoHTTPProvider, org_id: str) -> None:
    ids = [row["id"] for row in _title_rows(org_id)]
    if isinstance(provider, Neo4jProvider):
        await provider.client.execute_query(
            "MATCH (r:Record) WHERE r.id IN $ids DETACH DELETE r", parameters={"ids": ids},
        )
        return
    await provider.http_client.execute_aql(
        f"FOR d IN {CollectionNames.RECORDS.value} FILTER d._key IN @ids REMOVE d IN {CollectionNames.RECORDS.value}",
        {"ids": ids},
    )


@pytest.fixture
async def title_records(backend) -> AsyncIterator[dict[str, str]]:
    provider, org_id = backend
    await _seed_title_records(provider, org_id)
    try:
        yield {row["name"]: row["id"] for row in _title_rows(org_id)}
    finally:
        await _remove_title_records(provider, org_id)


class TestRecordsFoundByTheirName:
    async def test_candidates_are_the_live_records_of_the_org_and_connector_whatever_their_index_state(
        self, backend, title_records,
    ) -> None:
        provider, org_id = backend
        refs = [{"id": key, "type": "record", "connectorIds": [APP_LEVEL]} for key in title_records.values()]
        found = await provider.get_entity_candidate_records(refs, org_id)
        returned = {name for name, key in title_records.items() if found[("record", key)]}
        assert returned == FOUND_BY_NAME
        for name in returned:
            (row,) = found[("record", title_records[name])]
            assert set(row) == set(ArangoHTTPProvider._ENTITY_CANDIDATE_RECORD_FIELDS)
            assert row["indexingStatus"] == TITLE_RECORDS[name]["status"]

    async def test_permitted_rows_agree_with_the_candidates(self, backend, title_records) -> None:
        provider, org_id = backend
        refs = [{"id": key, "type": "record", "connectorIds": [APP_LEVEL]} for key in title_records.values()]
        out = await provider.get_permitted_entity_records(
            refs, org_id, _keys(org_id)["user"], app_level_connector_ids=[APP_LEVEL],
        )
        returned = {name for name, key in title_records.items() if out[("record", key)]}
        assert returned == FOUND_BY_NAME
        for name in returned:
            (row,) = out[("record", title_records[name])]
            assert set(row) == set(ArangoHTTPProvider._ENTITY_CANDIDATE_RECORD_FIELDS)
            assert row["indexingStatus"] == TITLE_RECORDS[name]["status"]


async def _set_rule(provider: Neo4jProvider | ArangoHTTPProvider, record_key: str, rule: str) -> None:
    if isinstance(provider, Neo4jProvider):
        await provider.client.execute_query("MATCH (r:Record {id: $id}) SET r.accessRule = $rule", parameters={"id": record_key, "rule": rule})
    else:
        await provider.http_client.execute_aql(
            f"UPDATE @id WITH {{accessRule: @rule}} IN {CollectionNames.RECORDS.value}", {"id": record_key, "rule": rule})


async def _grant_user(provider: Neo4jProvider | ArangoHTTPProvider, org_id: str, record_key: str) -> None:
    keys = _keys(org_id)
    if isinstance(provider, Neo4jProvider):
        await provider.client.execute_query(
            "MATCH (u:User {id: $user}), (r:Record {id: $id}) CREATE (u)-[:PERMISSION {type: 'USER', role: 'READER'}]->(r)",
            parameters={"user": keys["user"], "id": record_key})
    else:
        await _insert(provider, CollectionNames.PERMISSION.value, [{
            "_from": f"{CollectionNames.USERS.value}/{keys['user']}", "_to": f"{CollectionNames.RECORDS.value}/{record_key}",
            "type": "USER", "role": "READER"}])


@pytest.mark.parametrize("rule", ["PARENT_AND_GRANT", "RESTRICTED"])
async def test_a_record_that_needs_its_own_grant_takes_no_role_from_the_group_it_inherits(backend, rule: str) -> None:
    """The role test reads a role on the record group a record inherits from as a role on the record. A record whose rule needs its own grant
    takes no role from it: without a grant of its own it is not returned, and with one it is."""
    provider, org_id = backend
    inherited = _keys(org_id)["records"]["inherited"]
    await _set_rule(provider, inherited, rule)
    rows = await _permitted(provider, org_id, limit_per_entity=20, window=200, timeout_seconds=30)
    assert inherited not in {row["_key"] for row in rows}
    await _grant_user(provider, org_id, inherited)
    rows = await _permitted(provider, org_id, limit_per_entity=20, window=200, timeout_seconds=30)
    assert inherited in {row["_key"] for row in rows}


async def _grant_owner_on_group(provider: Neo4jProvider | ArangoHTTPProvider, org_id: str) -> None:
    keys = _keys(org_id)
    if isinstance(provider, Neo4jProvider):
        await provider.client.execute_query(
            "MATCH (u:User {id: $user}), (rg:RecordGroup {id: $rg}) CREATE (u)-[:PERMISSION {type: 'USER', role: 'OWNER'}]->(rg)",
            parameters={"user": keys["user"], "rg": keys["rg"]})
    else:
        await _insert(provider, CollectionNames.PERMISSION.value, [{
            "_from": f"{CollectionNames.USERS.value}/{keys['user']}", "_to": f"{CollectionNames.RECORD_GROUPS.value}/{keys['rg']}",
            "type": "USER", "role": "OWNER"}])


@pytest.mark.parametrize("rule", ["PARENT_AND_GRANT", "RESTRICTED", "OPEN"])
async def test_a_record_that_needs_its_own_grant_takes_its_role_from_its_own_grants_alone(backend, rule: str) -> None:
    """The user holds READER on the record and OWNER on the record group it inherits from. A record that needs its own grant reads
    READER (the group's grant never raises it); an OPEN one reads OWNER, inherited."""
    provider, org_id = backend
    keys = _keys(org_id)
    inherited = keys["records"]["inherited"]
    await _set_rule(provider, inherited, rule)
    await _grant_user(provider, org_id, inherited)
    await _grant_owner_on_group(provider, org_id)
    perms = await provider.get_knowledge_hub_context_permissions(keys["user"], org_id, inherited, parent_type="record")
    assert perms["role"] == ("OWNER" if rule == "OPEN" else "READER")


@pytest.mark.parametrize("rule", ["PARENT_AND_GRANT", "RESTRICTED", "OPEN"])
async def test_a_record_that_needs_its_own_grant_shows_the_role_of_its_own_grants_in_its_details(backend, rule: str) -> None:
    """The record's details name the role its own grants give: READER on the record and OWNER on the record group it inherits from read READER for a
    record that needs its own grant, as the role reads do; an OPEN one reads OWNER."""
    provider, org_id = backend
    keys = _keys(org_id)
    inherited = keys["records"]["inherited"]
    await _set_rule(provider, inherited, rule)
    await _grant_user(provider, org_id, inherited)
    await _grant_owner_on_group(provider, org_id)
    details = await provider.check_record_access_with_details(keys["user"], org_id, inherited)
    assert details is not None
    assert details["permissions"][0]["relationship"] == ("OWNER" if rule == "OPEN" else "READER")



# ---------------------------------------------------------------------------
# Sparse permissions: permitted rows scattered through the window so the
# walk's *selection* (not just its order) is verified.
# ---------------------------------------------------------------------------

SPARSE_COUNT = 20
# Positions 2, 7, 15 are readable (via direct user grant); the rest are not.
SPARSE_READABLE_POSITIONS = (2, 7, 15)


async def _seed_sparse(provider: Neo4jProvider | ArangoHTTPProvider, org_id: str) -> None:
    """Create a topic with ``SPARSE_COUNT`` records where only three (at known
    positions after newest-first sorting) carry a direct user permission.
    All records belong to a record-level connector the user has a
    ``USER_APP_RELATION`` on but *no* app-level grant, so the role walk is
    the only path to admission."""
    keys = _keys(org_id)
    sparse_connector = f"sparse-it-{_RUN}"
    sparse_topic = f"{org_id}-sparse-topic"
    sparse_rg = f"{org_id}-sparse-rg"
    # Timestamps: descending so position 0 is newest.  The walk sorts by
    # sourceLastModifiedTimestamp DESC, id ASC.
    records = [
        {"id": f"{org_id}-sp{i}", "ts": 50_000 - i * 100, "connector": sparse_connector}
        for i in range(SPARSE_COUNT)
    ]
    readable_ids = [records[p]["id"] for p in SPARSE_READABLE_POSITIONS]

    if isinstance(provider, Neo4jProvider):
        await provider.client.execute_query(
            """
            CREATE (t:Topics {id: $topic, name: 'Sparse', orgId: $org})
            CREATE (rg:RecordGroup {id: $rg, orgId: $org, connectorId: $connector})
            CREATE (app:App {id: $connector, orgId: $org, name: 'Sparse', type: 'CONFLUENCE'})
            MERGE (u:User {id: $user})
            CREATE (u)-[:USER_APP_RELATION]->(app)
            CREATE (app)-[:NODE_RELATION {relationshipType: 'PARENT_CHILD'}]->(rg)
            CREATE (rg)-[:BELONGS_TO]->(app)
            WITH t, rg, app, u
            UNWIND $records AS row
            CREATE (rec:Record {id: row.id, orgId: $org, connectorId: row.connector,
                                recordName: row.id, recordType: 'FILE', isDeleted: false,
                                indexingStatus: 'COMPLETED', sourceLastModifiedTimestamp: row.ts})
            CREATE (rec)-[:BELONGS_TO_TOPIC]->(t)
            CREATE (rg)-[:NODE_RELATION {relationshipType: 'PARENT_CHILD'}]->(rec)
            CREATE (rec)-[:BELONGS_TO]->(rg)
            CREATE (rec)-[:INHERIT_PERMISSIONS]->(rg)
            WITH rec, u
            WHERE rec.id IN $readable
            CREATE (u)-[:PERMISSION {type: 'USER', role: 'READER'}]->(rec)
            """,
            parameters={"topic": sparse_topic, "rg": sparse_rg, "connector": sparse_connector,
                        "user": keys["user"], "org": org_id, "records": records,
                        "readable": readable_ids},
        )
    else:
        await provider.create_taxonomy_node_if_absent(CollectionNames.TOPICS.value, {
            "id": sparse_topic, "name": "Sparse", "normalizedName": "sparse", "orgId": org_id,
        })
        await _insert(provider, CollectionNames.APPS.value, [
            {"_key": sparse_connector, "orgId": org_id, "name": "Sparse", "type": Connectors.CONFLUENCE.value,
             "appGroup": "Sparse", "scope": "team", "isActive": True, "createdAtTimestamp": 1},
        ])
        await _insert(provider, CollectionNames.RECORD_GROUPS.value, [
            {"_key": sparse_rg, "orgId": org_id, "groupName": "SparseRG", "groupType": RecordGroupType.KB.value,
             "connectorName": Connectors.KNOWLEDGE_BASE.value, "connectorId": sparse_connector, "createdAtTimestamp": 1},
        ])
        user_ref = f"{CollectionNames.USERS.value}/{keys['user']}"
        app_ref = f"{CollectionNames.APPS.value}/{sparse_connector}"
        rg_ref = f"{CollectionNames.RECORD_GROUPS.value}/{sparse_rg}"
        await _insert(provider, CollectionNames.USER_APP_RELATION.value, [
            {"_from": user_ref, "_to": app_ref, "syncState": "COMPLETED", "lastSyncUpdate": 1, "createdAtTimestamp": 1},
        ])
        await _insert(provider, CollectionNames.NODE_RELATIONS.value, [
            {"_from": app_ref, "_to": rg_ref, "relationshipType": "PARENT_CHILD", "createdAtTimestamp": 1},
        ])
        await _insert(provider, CollectionNames.BELONGS_TO.value, [
            {"_from": rg_ref, "_to": app_ref, "createdAtTimestamp": 1},
        ])
        await _insert(provider, CollectionNames.RECORDS.value, [
            Record(
                id=row["id"], org_id=org_id, record_name=row["id"], record_type=RecordType.FILE,
                external_record_id=f"ext-{row['id']}", version=0, origin=OriginTypes.CONNECTOR,
                connector_name=Connectors.KNOWLEDGE_BASE, connector_id=sparse_connector,
                indexing_status=ProgressStatus.COMPLETED.value, source_updated_at=row["ts"],
            ).to_arango_base_record()
            for row in records
        ])
        await _insert(provider, CollectionNames.BELONGS_TO_TOPIC.value, [
            {"_from": f"records/{row['id']}", "_to": f"topics/{sparse_topic}", "createdAtTimestamp": 1,
             "extractedName": "Sparse"}
            for row in records
        ])
        placed = [(f"records/{row['id']}", rg_ref) for row in records]
        await _insert(provider, CollectionNames.NODE_RELATIONS.value, [
            {"_from": parent, "_to": child, "relationshipType": "PARENT_CHILD", "createdAtTimestamp": 1}
            for child, parent in placed
        ])
        await _insert(provider, CollectionNames.BELONGS_TO.value, [
            {"_from": child, "_to": parent, "createdAtTimestamp": 1}
            for child, parent in placed
        ])
        await _insert(provider, CollectionNames.INHERIT_PERMISSIONS.value, [
            {"_from": child, "_to": parent, "createdAtTimestamp": 1}
            for child, parent in placed
        ])
        await _insert(provider, CollectionNames.PERMISSION.value, [
            {"_from": user_ref, "_to": f"records/{rid}", "type": "USER", "role": "READER"}
            for rid in readable_ids
        ])

    return sparse_topic, sparse_connector


async def _remove_sparse(provider: Neo4jProvider | ArangoHTTPProvider, org_id: str) -> None:
    sparse_connector = f"sparse-it-{_RUN}"
    ids = [f"{org_id}-sp{i}" for i in range(SPARSE_COUNT)]
    sparse_topic = f"{org_id}-sparse-topic"
    sparse_rg = f"{org_id}-sparse-rg"
    if isinstance(provider, Neo4jProvider):
        await provider.client.execute_query(
            "MATCH (n) WHERE n.id IN $ids DETACH DELETE n",
            parameters={"ids": [*ids, sparse_topic, sparse_rg, sparse_connector]},
        )
    else:
        for coll in (CollectionNames.BELONGS_TO_TOPIC.value, CollectionNames.PERMISSION.value,
                     CollectionNames.INHERIT_PERMISSIONS.value, CollectionNames.NODE_RELATIONS.value,
                     CollectionNames.BELONGS_TO.value, CollectionNames.USER_APP_RELATION.value):
            await provider.http_client.execute_aql(
                f"FOR e IN {coll} FILTER CONTAINS(e._from, @org) OR CONTAINS(e._to, @org) "
                f"OR CONTAINS(e._from, @conn) OR CONTAINS(e._to, @conn) "
                f"REMOVE e IN {coll} OPTIONS {{ignoreErrors: true}}",
                {"org": org_id, "conn": sparse_connector},
            )
        for coll, keys in (
            (CollectionNames.RECORDS.value, ids),
            (CollectionNames.TOPICS.value, [sparse_topic]),
            (CollectionNames.RECORD_GROUPS.value, [sparse_rg]),
            (CollectionNames.APPS.value, [sparse_connector]),
        ):
            await provider.http_client.execute_aql(
                f"FOR d IN {coll} FILTER d._key IN @keys REMOVE d IN {coll} OPTIONS {{ignoreErrors: true}}",
                {"keys": keys},
            )


@pytest.fixture
async def sparse_fixture(backend) -> AsyncIterator[tuple[str, str]]:
    provider, org_id = backend
    result = await _seed_sparse(provider, org_id)
    try:
        yield result
    finally:
        await _remove_sparse(provider, org_id)


class TestSparsePermissions:
    """Permitted rows are scattered through the window (not every row admitted)
    so the walk's *selection*, not just its order, is verified."""

    async def test_selects_earliest_permitted_rows(self, backend, sparse_fixture) -> None:
        """With limit=2, the walk must return exactly the first two permitted
        rows (positions 2 and 7), not an arbitrary pair of the three."""
        provider, org_id = backend
        sparse_topic, sparse_connector = sparse_fixture
        keys = _keys(org_id)
        out = await provider.get_permitted_entity_records(
            [{"id": sparse_topic, "type": "topic", "connectorIds": [sparse_connector]}],
            org_id, keys["user"], app_level_connector_ids=[],
            limit_per_entity=2, window=200, timeout_seconds=30,
        )
        rows = out[("topic", sparse_topic)]
        expected_ids = [f"{org_id}-sp{p}" for p in SPARSE_READABLE_POSITIONS[:2]]
        assert [row["_key"] for row in rows] == expected_ids
        # examined should be position 7 + 1 = 8 (walked through pos 7 to find 2 hits)
        assert rows.examined == SPARSE_READABLE_POSITIONS[1] + 1

    async def test_all_sparse_readable_returned_with_higher_limit(self, backend, sparse_fixture) -> None:
        """With limit >= 3, all three permitted rows come back in position order."""
        provider, org_id = backend
        sparse_topic, sparse_connector = sparse_fixture
        keys = _keys(org_id)
        out = await provider.get_permitted_entity_records(
            [{"id": sparse_topic, "type": "topic", "connectorIds": [sparse_connector]}],
            org_id, keys["user"], app_level_connector_ids=[],
            limit_per_entity=10, window=200, timeout_seconds=30,
        )
        rows = out[("topic", sparse_topic)]
        expected_ids = [f"{org_id}-sp{p}" for p in SPARSE_READABLE_POSITIONS]
        assert [row["_key"] for row in rows] == expected_ids
        assert rows.window_size == SPARSE_COUNT
        # All rows examined since limit was not reached.
        assert rows.examined == SPARSE_COUNT
