"""``container`` with the id of a whole source counts what the asker can open there, asked through the tools on a real Neo4j,
ArangoDB and PostgreSQL, and so does the call a listing names for it.

A record stores the id of the group it is in, never the one of its source, and a file uploaded into a knowledge base stores no
group at all. The knowledge base is made and filled by the product's own service, so this holds for what it really writes.

Runs in backend-matrix on both graph jobs (NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD) and in
pg-runtime. PostgreSQL: ``scripts/pg_graph_it_local.sh`` (``tests/integration/real_graph.py`` says what it needs).
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents.actions.knowledge_graph.knowledge_graph import KnowledgeGraph
from app.agents.agent_loop.knowledge_graph_policy import decide_knowledge_graph_policy
from app.config.constants.arangodb import CollectionNames as C
from app.config.constants.arangodb import Connectors, OriginTypes, ProgressStatus
from app.config.constants.service import config_node_constants
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.sources.localKB.handlers.kb_service import KnowledgeBaseService
from app.core.org_context import OrgContext, bind
from app.models.entities import RecordType, TicketRecord
from app.services.featureflag.config.config import CONFIG
from tests.integration.graph_db.postgres.pg_support import OrgBound, copy_kg_of_org
from tests.integration.graph_db.test_kb_duplicate_name_mime_type import PDF, TEXT, _Kb
from tests.integration.kb_org import bound_to_org
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
    connect_postgres,
)
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]
logger = logging.getLogger("count-of-a-whole-source-it")
ARANGO_DB = "count_of_a_whole_source_it"


class _Settings:
    """The org's settings: exact record queries on, and the secret the pages of a listing are signed with."""

    async def get_config(self, key: str, default: Any = None, **_: Any) -> Any:  # noqa: ANN401
        if key == config_node_constants.SECRET_KEYS.value:
            return {"scopedJwtSecret": "count-of-a-whole-source-it-secret"}
        return {"featureFlags": {CONFIG.KNOWLEDGE_GRAPH_RECORD_QUERY: True}} if "platform" in key else default


@dataclass
class World:
    """The asker has a knowledge base of a folder and three files, and a tracker of which they read one team of two, with its
    sub-team."""

    graph: IGraphDBProvider
    org: str
    kb: str = ""
    folder: str = ""
    ids: dict[str, str] = field(default_factory=dict)
    written: list[str] = field(default_factory=list)

    def id(self, name: str) -> str:
        """The id of ``name``; one never written is an id that names nothing."""
        return self.ids.setdefault(name, str(uuid.uuid4()))

    async def ask(self, tool: str, *, refused: bool = False, **call: Any) -> str:  # noqa: ANN401
        state = {"graph_provider": self.graph, "org_id": self.org, "user_id": self.id("asker"), "user_email": "asker@acme.example", "config_service": _Settings(),
                 "filters": {"apps": [self.id("tracker"), self.kb]}, "logger": logger}
        with bind(OrgContext(self.org, self.id("asker"), "job", "job:test", "t")):
            policy = await decide_knowledge_graph_policy(state)
            assert policy.record_query, "the store serves the record query, so the Labs flag offers the tool"
            ok, text = await getattr(KnowledgeGraph(state=state), tool)(**call)
        assert ok is not refused, text
        return text

    async def count(self, *containers: str, condition: str = "container") -> str:
        where = {"inside": {"id": containers[0]}} if condition == "inside" else {"field": "container", "in": list(containers)}
        return await self.ask("find_records", where=[where], limit=0)


def _total(text: str) -> int:
    said = re.search(r"^Total: (\d+) matching records you can open \(exact\)$", text, re.M)
    assert said, text
    return int(said.group(1))


async def _fill(w: World) -> None:
    graph, org, records, groups, apps, users = w.graph, w.org, C.RECORDS.value, C.RECORD_GROUPS.value, C.APPS.value, C.USERS.value

    def edge(from_id: str, from_col: str, to_id: str, to_col: str, **props: Any) -> dict[str, Any]:  # noqa: ANN401
        return {"from_id": from_id, "from_collection": from_col, "to_id": to_id, "to_collection": to_col, "createdAtTimestamp": 1, **props}

    await graph.batch_upsert_nodes([{"id": w.id(f"{who}-key"), "userId": w.id(who), "orgId": org, "email": f"{who}@acme.example", "fullName": who, "isActive": True}
                                    for who in ("asker", "other")], users)
    # Two sources: the tracker both have, and one that is the other person's alone.
    teams = {"mine": ("tracker", 4), "sub-team": ("tracker", 2), "theirs": ("tracker", 3), "private": ("personal", 2)}
    await graph.batch_upsert_nodes([{"id": w.id(a), "orgId": org, "name": a, "type": Connectors.JIRA.value, "appGroup": "Atlassian", "scope": "team" if a == "tracker" else "personal",
                                     "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1} for a in ("tracker", "personal")], apps)
    await graph.batch_upsert_nodes([{"id": w.id(p), "orgId": org, "groupName": p, "groupType": "PROJECT", "connectorName": Connectors.JIRA.value, "connectorId": w.id(a),
                                     "externalGroupId": w.id(p), "createdAtTimestamp": 1} for p, (a, _) in teams.items()], groups)
    tickets = [(p, a, w.id(f"{p}-{n}")) for p, (a, count) in teams.items() for n in range(count)]
    await graph.batch_upsert_records([
        TicketRecord(id=i, org_id=org, external_record_id=i, record_name=f"a ticket of {p}", origin=OriginTypes.CONNECTOR, connector_name=Connectors.JIRA, connector_id=w.id(a),
                     version=1, source_created_at=1_000, source_updated_at=2_000, weburl=f"https://example.test/{i}", extraction_status=ProgressStatus.COMPLETED.value,
                     indexing_status=ProgressStatus.COMPLETED.value, record_group_id=w.id(p), record_type=RecordType.TICKET, state_category="not_started")
        for p, a, i in tickets])
    held = [edge(i, records, w.id(p), groups) for p, _, i in tickets]
    # One ticket of the asker's team lies below another, and one team below it.
    below = [edge(w.id("mine-0"), records, w.id("mine-1"), records, relationshipType="PARENT_CHILD"),
             edge(w.id("mine"), groups, w.id("sub-team"), groups, relationshipType="PARENT_CHILD")]
    await graph.batch_create_edges([*(edge(w.id(a), apps, w.id(p), groups, relationshipType="PARENT_CHILD") for p, (a, _) in teams.items() if p != "sub-team"),
                                    *(edge(w.id(p), groups, i, records, relationshipType="PARENT_CHILD") for p, _, i in tickets), *below], C.NODE_RELATIONS.value)
    await graph.batch_create_edges([*(edge(w.id(p), groups, w.id(a), apps) for p, (a, _) in teams.items()), *held], C.BELONGS_TO.value)
    await graph.batch_create_edges(held, C.INHERIT_PERMISSIONS.value)
    await graph.batch_create_edges([edge(w.id(f"{who}-key"), users, w.id(a), apps, syncState="COMPLETED", lastSyncUpdate=1)
                                    for who, a in (("asker", "tracker"), ("other", "tracker"), ("other", "personal"))], C.USER_APP_RELATION.value)
    await graph.batch_create_edges([edge(w.id(f"{who}-key"), users, w.id(p), groups, type="USER", role="READER")
                                    for who, p in (("asker", "mine"), ("asker", "sub-team"), ("other", "theirs"), ("other", "private"))], C.PERMISSION.value)

    processor = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, graph), InMemoryConfigService())
    processor.org_id = org
    processor.messaging_producer = AsyncMock()
    processor.messaging_producer.send_messages.side_effect = lambda _topic, messages: [True] * len(messages)

    async def processor_for_kb(_kb_id: str) -> DataSourceEntitiesProcessor:
        return processor

    service = bound_to_org(KnowledgeBaseService(logger, graph, MagicMock(), processor_for_kb=processor_for_kb), org)
    created = await service.create_knowledge_base(user_id=w.id("asker"), org_id=org, name="handbook")
    folder = await service.create_folder_in_kb(created["id"], "drafts", w.id("asker"), org)
    w.kb, w.folder = created["id"], folder["id"]
    kb = _Kb(graph, service, w.kb, org, w.id("asker"), w.folder, [])
    await kb.upload("report", TEXT)
    for name in ("sketch", "plan"):
        await kb.upload(name, PDF, folder=w.folder)
    w.written += [w.kb, w.folder, *kb.records]


async def _cleanup(w: World) -> None:
    for collection in (C.RECORDS, C.TICKETS, C.FILES, C.RECORD_GROUPS, C.APPS, C.USERS, C.ORGS):
        with contextlib.suppress(Exception):
            await w.graph.delete_nodes_and_edges([*w.ids.values(), *w.written, w.org], collection.value)


@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    async with contextlib.AsyncExitStack() as stack:
        if request.param == "postgres":
            graph, db, org = await stack.enter_async_context(connect_postgres(logger))
            w = World(OrgBound(graph._p, org), org)
            await _fill(w)
            await copy_kg_of_org(db, org)      # a listing reads the typed copy, finished a while after the first sync
            yield w
            return
        try:
            graph = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, ARANGO_DB))
        except Exception as exc:
            backend_unavailable(request.param, exc)
        if (disconnect := getattr(graph, "disconnect", None)) is not None:
            stack.push_async_callback(disconnect)
        w = World(graph, f"org-whole-{uuid.uuid4().hex[:10]}")
        stack.push_async_callback(_cleanup, w)
        await graph.batch_upsert_nodes([{"id": w.org, "accountType": "enterprise", "isActive": True, "name": "Acme"}], C.ORGS.value)
        await _fill(w)
        yield w


async def test_a_whole_source_counts_what_the_asker_can_open_there(world: World) -> None:
    counted = [_total(await world.count(i)) for i in (world.kb, world.id("tracker"), world.id("mine"), world.id("sub-team"))]
    # The folder and its three files; the two teams the asker reads; a team with the one below it, and that one, as before.
    assert counted == [4, 6, 6, 2]
    assert _total(await world.count(world.kb, world.id("tracker"))) == 10


async def test_the_conditions_the_refusal_of_a_record_condition_names_give_the_numbers(world: World) -> None:
    for node, right in ((world.kb, [4]), (world.id("tracker"), [6]), (world.id("mine"), [4, 6])):      # a team: its own, then with the one below it
        said = await world.ask("find_records", refused=True, where=[{"inside": {"id": node}}])
        named = [json.JSONDecoder().raw_decode(said, at.start())[0] for at in re.finditer(r'\{"(?:entity|field)"', said)]
        assert [_total(await world.ask("find_records", where=[condition], limit=0)) for condition in named] == right, said


async def test_the_call_a_listing_names_gives_the_number(world: World) -> None:
    for node, inside, n in ((world.kb, "container", 4), (world.id("mine"), "container", 6), (world.id("mine-0"), "inside", 1), (world.folder, "inside", 2)):
        listing = await world.ask("navigate", node_id=node)
        named = re.search(r"to count, use knowledgegraph__find_records with (\w+)", listing)
        if node in (world.kb, world.id("mine")):    # rows with children of their own: a folder, a ticket
            assert named and named[1] == inside, listing
        else:
            assert named is None, listing
        assert _total(await world.count(node, condition=inside)) == n


async def test_a_source_the_asker_does_not_have_reads_as_an_id_that_names_nothing(world: World) -> None:
    gone = world.id("gone")
    await world.graph.batch_upsert_nodes([{"id": gone, "orgId": world.org, "name": "gone", "type": Connectors.JIRA.value, "appGroup": "Atlassian", "scope": "team",
                                           "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1}], C.APPS.value)
    await world.graph.delete_nodes_and_edges([gone], C.APPS.value)
    for condition in ("container", "inside"):
        said = {name: (await world.count(world.id(name), condition=condition)).replace(world.id(name), "ID") for name in ("made up", "personal", "gone", "theirs", "private")}
        assert len(set(said.values())) == 1 and _total(said["made up"]) == 0, said
