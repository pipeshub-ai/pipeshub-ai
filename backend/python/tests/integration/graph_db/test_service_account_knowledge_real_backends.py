"""A service-account agent uses only the sources shared with its org, on every graph store.

The agent runs on one identity (its creator, unless bound to a service account) while anyone in
the org may use it, so of that identity's sources it keeps only the org's team connectors, and a
collection only when it is bound. The same rule refuses such sources when the agent is saved.

Runs in backend-matrix on both graph jobs (NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL,
ARANGO_IT_PASSWORD); the PostgreSQL graph store runs the same checks from
``postgres/test_service_account_knowledge.py``.
"""
from __future__ import annotations

import contextlib
import logging
import uuid
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest

from app.agents.actions.knowledge_graph.knowledge_graph import KnowledgeGraph
from app.agents.actions.knowledge_graph.ops.index_pending import pending_records
from app.agents.actions.knowledge_graph.ops.scope import (
    ids_by_turn_filters,
    ids_within_scope,
)
from app.agents.actions.util.attachments import resolve_attachments
from app.api.routes.agent import (
    InvalidRequestError,
    _assert_service_account_knowledge,
    _resolve_turn_filters,
)
from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    OriginTypes,
    RecordRelations,
)
from app.connectors.sources.custom_source import graph_writes as gw
from app.connectors.sources.custom_source.model import AccessWrite
from app.core.org_context import for_org
from app.harness.assembly.context import RunContext
from app.harness.assembly.tool_environment import _turn_scope
from app.models.entities import (
    ArtifactRecord,
    FileRecord,
    RecordType,
    TicketRecord,
)
from app.modules.agents.knowledge_scope import service_account_knowledge
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.record_content import RecordTooLargeError
from app.services.record_content.resolver import RecordContentResolver
from app.utils.connector_instances import fetch_user_connector_instances
from app.utils.fetch_full_record import _enrich_sql_table_with_fk_relations
from tests.integration.graph_db.test_custom_source_doors import Doored
from tests.integration.graph_db.test_custom_source_graph_writes import World
from tests.integration.graph_db.test_custom_source_writer import STORED, box, doc
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)
from tests.unit.harness.assembly.world import claim, pinned_spec

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ARANGO_DB = "service_account_knowledge_it"
APPS = CollectionNames.APPS.value
ORGS = CollectionNames.ORGS.value
USERS = CollectionNames.USERS.value
AGENTS = CollectionNames.AGENT_INSTANCES.value
KNOWLEDGE = CollectionNames.AGENT_KNOWLEDGE.value
logger = logging.getLogger("service-account-knowledge-it")


async def _licensed() -> bool:
    return True


async def check_service_account_knowledge(graph: IGraphDBProvider) -> None:
    run = uuid.uuid4().hex[:10]
    org, other_org = run.rjust(24, "0"), run.rjust(24, "1")
    creator = f"creator-{run}"
    pg, drive, kb = Connectors.POSTGRESQL.value, Connectors.GOOGLE_DRIVE.value, Connectors.KNOWLEDGE_BASE.value
    # name -> (key, type, scope, org, created by[, access limit])
    apps = {
        "pg_team": (f"pg-team-{run}", pg, "team", org, creator),
        "pg_mine": (f"pg-mine-{run}", pg, "personal", org, creator),
        "drive_team": (f"drive-team-{run}", drive, "team", org, creator),
        "drive_mine": (f"drive-mine-{run}", drive, "personal", org, creator),
        "drive_colleague": (f"drive-colleague-{run}", drive, "personal", org, f"colleague-{run}"),
        # Team connectors with an access limit: one open to the org, one limited to its creator (the identity the agent runs as).
        "drive_open": (f"drive-open-{run}", drive, "team", org, creator, "ORG"),
        "drive_limited": (f"drive-limited-{run}", drive, "team", org, creator, "CREATOR"),
        "collection": (f"kb-{run}", kb, "team", org, creator),
        "other_org": (f"pg-other-{run}", pg, "team", other_org, f"other-{run}"),
        # Linked to this org, but its orgId names the other one.
        "other_org_linked": (f"pg-linked-{run}", pg, "team", org, f"other-{run}"),
    }
    key = {name: spec[0] for name, spec in apps.items()}
    agent_key = f"agent-{run}"
    linked = ("pg_team", "drive_limited", "other_org", "other_org_linked")
    try:
        for app_key, app_type, scope, app_org, created_by, *limit in apps.values():
            with for_org(app_org, job="test"):
                await graph.batch_upsert_nodes([{
                    "_key": app_org, "name": app_org, "accountType": "enterprise", "isActive": True, "createdAtTimestamp": 1,
                }], ORGS)
                await graph.batch_upsert_nodes([{
                    "_key": app_key, "orgId": other_org if app_key == key["other_org_linked"] else app_org, "name": f"Name {app_key}", "type": app_type, "appGroup": app_type,
                    "scope": scope, "createdBy": created_by, "isActive": True, "isConfigured": True,
                    "createdAtTimestamp": 1, "updatedAtTimestamp": 1, **({"accessLimit": limit[0]} if limit else {}),
                }], APPS)
                await graph.batch_create_edges([{
                    "from_id": app_org, "from_collection": ORGS, "to_id": app_key, "to_collection": APPS, "createdAtTimestamp": 1,
                }], collection=CollectionNames.ORG_APP_RELATION.value)

        with for_org(org, job="test"):
            # The agent's creator and the user who lists it are users of the org: an agent
            # belongs to its creator's org, and the listing is a user's.
            await graph.batch_upsert_nodes([{
                "_key": u, "userId": u, "orgId": org, "email": f"{u}@example.com", "isActive": True,
                "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
            } for u in (creator, f"user-{run}")], USERS)
            # An agent whose knowledge names one of its org's apps and one of another org's.
            await graph.batch_upsert_nodes([{
                "_key": agent_key, "name": "agent", "description": "d", "startMessage": "s", "systemPrompt": "p",
                "models": [], "createdBy": creator, "isDeleted": False, "isServiceAccount": True, "orgId": org,
                "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
            }], AGENTS)
            await graph.batch_upsert_nodes([{
                "_key": f"k-{name}-{run}", "connectorId": key[name], "filters": "{}", "createdBy": creator,
                "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
            } for name in linked], KNOWLEDGE)
            await graph.batch_create_edges([{
                "from_id": agent_key, "from_collection": AGENTS, "to_id": f"k-{name}-{run}", "to_collection": KNOWLEDGE,
                "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
            } for name in linked], collection=CollectionNames.AGENT_HAS_KNOWLEDGE.value)
            # Shared with the org, so the agent list reads it too.
            await graph.batch_create_edges([{
                "from_id": org, "from_collection": ORGS, "to_id": agent_key, "to_collection": AGENTS,
                "type": "ORG", "role": "READER", "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
            }], collection=CollectionNames.PERMISSION.value)
            agent = await graph.get_agent(agent_key, org)
            listed = [a for a in await graph.get_all_agents(f"user-{run}", org) if a.get("_key") == agent_key]
            assert agent is not None and len(listed) == 1
            for read in (agent, listed[0]):
                projected = {k["connectorId"]: (k["type"], k["name"]) for k in read["knowledge"]}
                assert projected == {
                    key["pg_team"]: (pg, f"Name {key['pg_team']}"),
                    key["drive_limited"]: (drive, f"Name {key['drive_limited']}"),
                    # Another org's app is unresolved: neither its type nor its name crosses over.
                    key["other_org"]: ("UNKNOWN", key["other_org"]),
                    key["other_org_linked"]: ("UNKNOWN", key["other_org_linked"]),
                }
                # Each source carries its connector's limit, so a viewer it refuses is not given the name.
                assert {k["connectorId"]: k.get("accessLimit") for k in read["knowledge"]} == {
                    key["pg_team"]: None, key["drive_limited"]: "CREATOR", key["other_org"]: None, key["other_org_linked"]: None,
                }
            # The id filter reads only the org's apps among the ids asked.
            by_id = await graph.get_org_apps(
                org, active_only=False, app_ids=[key["pg_team"], key["other_org"], key["other_org_linked"], f"missing-{run}"],
            )
        assert [a.get("_key") or a.get("id") for a in by_id] == [key["pg_team"]]

        knowledge = [{"connectorId": app_key, "type": app_type} for app_key, app_type, *_ in apps.values()]
        with for_org(org, job="test"):
            own = await fetch_user_connector_instances(graph, creator, org, logger)
            unbound = await service_account_knowledge(graph, knowledge, creator, org, logger, bound=False, licensed=True)
            bound = await service_account_knowledge(graph, knowledge, creator, org, logger, bound=True, licensed=True)
            # Saving: a personal source is refused, a collection too unless bound, the org's connectors pass.
            with pytest.raises(InvalidRequestError, match=f"Personal sources \\(Name {key['drive_mine']}\\)"):
                await _assert_service_account_knowledge([key["drive_team"], key["drive_mine"]], graph, org, creator, bound=True, licensed=_licensed)
            # Someone else's source is not named.
            with pytest.raises(InvalidRequestError, match=r"Personal sources \(one that someone else owns\)"):
                await _assert_service_account_knowledge([key["drive_colleague"]], graph, org, creator, bound=True, licensed=_licensed)
            with pytest.raises(InvalidRequestError, match="Collections"):
                await _assert_service_account_knowledge([key["collection"]], graph, org, creator, bound=False, licensed=_licensed)
            await _assert_service_account_knowledge([key["pg_team"], key["drive_team"], key["collection"]], graph, org, creator, bound=True, licensed=_licensed)
            # Another organisation's connector, or an id that names nothing, is refused.
            for foreign in (key["other_org"], key["other_org_linked"], f"missing-{run}"):
                with pytest.raises(InvalidRequestError, match="not found in your organization"):
                    await _assert_service_account_knowledge([key["drive_team"], foreign], graph, org, creator, bound=True, licensed=_licensed)
        # The creator reads their own sources when they run an agent themselves...
        assert {key["pg_mine"], key["drive_mine"]} <= {d.get("_key") or d.get("id") for d in own}
        # ...but an agent the whole org runs on their identity does not, nor a team connector limited to them.
        assert key["drive_limited"] in {d.get("_key") or d.get("id") for d in own}
        assert [k["connectorId"] for k in unbound] == [key["pg_team"], key["drive_team"], key["drive_open"]]
        assert [k["connectorId"] for k in bound] == [key["pg_team"], key["drive_team"], key["drive_open"], key["collection"]]
    finally:
        for o in (org, other_org):
            with contextlib.suppress(Exception), for_org(o, job="test"):
                if isinstance(graph, Neo4jProvider):
                    await graph.client.execute_query("MATCH (n) WHERE n.id ENDS WITH $run DETACH DELETE n", parameters={"run": run})
                    continue
                await graph.delete_nodes_and_edges([s[0] for s in apps.values() if s[3] == o], APPS)
                if o == org:
                    await graph.delete_nodes_and_edges([agent_key], AGENTS)
                    await graph.delete_nodes_and_edges([creator, f"user-{run}"], USERS)
                    await graph.delete_nodes([f"k-{name}-{run}" for name in linked], KNOWLEDGE)
                await graph.delete_nodes([o], ORGS)


@contextlib.asynccontextmanager
async def _custom_source_world(graph: IGraphDBProvider) -> AsyncIterator[SimpleNamespace]:
    """A real custom source with an item only ann (an agent's creator) reads and one only bob (its bound account)
    reads, beside a built-in source with a record both read. cat, an administrator, reads none of them."""
    await graph.ensure_schema()
    if type(graph).__name__.startswith("Arango"):
        from app.services.graph_db.arango.ingest_rows import ArangoIngestRows

        await ArangoIngestRows(graph).ensure_schema()
    s = Doored(graph)
    with for_org(s.org, job="test"):
        await s.seed()
        try:
            built_in = s.other_conn
            await s.settle()
            assert await s.push(box("box"), doc("mine", "ann"), doc("shared", "bob")) == [STORED] * 3
            for key, _ in (s.people["ann"], s.people["bob"]):
                await graph.batch_create_edges([{
                    "from_id": key, "from_collection": USERS, "to_id": built_in, "to_collection": APPS,
                    "syncState": "COMPLETED", "lastSyncUpdate": 1, "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
                }], CollectionNames.USER_APP_RELATION.value)
            plain = f"plain-{built_in}"

            async def work(tx: object) -> None:
                await gw.put_item(tx, World.record(s, plain, conn=built_in), container_id=None, parent_id=None)
                await gw.replace_access(
                    tx, gw.Node(s.org, built_in, "item", plain), AccessWrite("none", "any"),
                    holders=[World.user(s, "ann"), World.user(s, "bob")], above_id=None)

            await s.write(work)
            names = {s.id("item", "mine"): "mine", s.id("item", "shared"): "shared", plain: "plain"}
            for node, name in names.items():
                await graph.batch_update_nodes([{
                    "_key": node, "id": node, "virtualRecordId": f"v-{name}-{s.conn}", "indexingStatus": "COMPLETED",
                }], CollectionNames.RECORDS.value)

            async def turn(reader: str, sources: list[str], *, bound: bool, picked: list[str] | None = None) -> dict:
                """The filters of cat's turn with an agent that has ``sources`` and reads as ``reader``."""
                knowledge = [{"connectorId": c, "type": Connectors.CUSTOM_SOURCE.value if c == s.conn else "WEB"}
                             for c in sources]
                kept = await service_account_knowledge(
                    graph, knowledge, s.people[reader][1], s.org, logger, bound=bound, licensed=True,
                )
                filters = await _resolve_turn_filters(
                    agent_id="agent", agent_knowledge=kept, requested_filters={"apps": picked} if picked else None,
                    graph_provider=graph,
                    caller_user_id=s.people["cat"][1], org_id=s.org, logger=logger,
                    retrieval_user_id=s.people[reader][1], admit_project_collections=False,
                )
                # As the agent route, for every service agent.
                return filters | {"kb": filters.get("kb") or ["NO_KB_SELECTED"], "strictScope": True}

            async def state(
                reader: str, sources: list[str], *, bound: bool, service_agent: bool = True,
                picked: list[str] | None = None,
            ) -> dict:
                """The tool state of cat's turn with that agent."""
                filters = await turn(reader, sources, bound=bound, picked=picked)
                return {
                    "org_id": s.org, "user_id": s.people["cat"][1], "knowledge_user_id": s.people[reader][1],
                    "graph_provider": graph, "logger": logger, "filters": filters, "apps": filters.get("apps") or [],
                    "agent_knowledge": [{"connectorId": c} for c in filters.get("apps") or []], "has_knowledge": True,
                    "service_agent": service_agent,
                }

            yield SimpleNamespace(source=s, built_in=built_in, names=names, turn=turn, state=state)
        finally:
            await s.clean()


async def check_an_unbound_agent_searches_no_custom_source(graph: IGraphDBProvider) -> None:
    """What a turn reaches, read back by id and by search under the filters it is given."""
    async with _custom_source_world(graph) as w:
        s = w.source
        src, built_in, ids = s.conn, w.built_in, list(w.names)
        mine = s.id("item", "mine")

        async def reached(reader: str, sources: list[str], *, bound: bool) -> tuple[set, set]:
            filters = await w.turn(reader, sources, bound=bound)
            key, user_id = s.people[reader]
            state = {"filters": filters, "user_id": s.people["cat"][1], "knowledge_user_id": user_id}
            by_id = await ids_within_scope(state, graph, key, s.org, ids)
            by_id &= set((await graph.check_access(key, s.org, node_ids=ids)).node_ids)
            searched = await graph.get_accessible_virtual_record_ids(user_id, s.org, filters=filters)
            return {w.names[i] for i in by_id}, {v.split("-")[1] for v in searched}

        # The creator does read their item: only the agent must not.
        assert mine in (await graph.check_access(s.people["ann"][0], s.org, node_ids=[mine])).node_ids
        assert await reached("ann", [src], bound=False) == (set(), set())
        assert await reached("ann", [], bound=False) == (set(), set())
        assert await reached("ann", [src, built_in], bound=False) == ({"plain"}, {"plain"})
        assert await reached("bob", [src, built_in], bound=True) == ({"shared", "plain"}, {"shared", "plain"})


async def check_a_record_outside_the_agents_sources_is_not_named_as_being_indexed(graph: IGraphDBProvider) -> None:
    """A turn may pick a record by id. One outside the agent's sources reads as an id that names nothing."""
    async with _custom_source_world(graph) as w:
        s = w.source
        mine, plain = s.id("item", "mine"), next(i for i, name in w.names.items() if name == "plain")
        for node in (mine, plain):
            await graph.batch_update_nodes(
                [{"_key": node, "id": node, "indexingStatus": "QUEUED", "virtualRecordId": None}],
                CollectionNames.RECORDS.value,
            )
        state = {
            "filters": await w.turn("ann", [w.built_in], bound=False), "graph_provider": graph,
            "user_id": s.people["cat"][1], "knowledge_user_id": s.people["ann"][1],
        }

        assert await pending_records(state, [mine]) == []
        assert await pending_records(state, [f"no-such-{s.conn}"]) == []
        assert [r["recordId"] for r in await pending_records(state, [mine, plain])] == [plain]


async def check_a_service_agent_names_no_record_beside_a_hit_outside_its_sources(graph: IGraphDBProvider) -> None:
    """A table that links by foreign key to an item of a custom source: the link is named only where the item is inside
    the agent's sources."""
    async with _custom_source_world(graph) as w:
        s = w.source
        plain = next(i for i, name in w.names.items() if name == "plain")
        mine, shared = s.id("item", "mine"), s.id("item", "shared")
        await graph.batch_create_edges([{
            "from_id": node, "from_collection": CollectionNames.RECORDS.value, "to_id": plain,
            "to_collection": CollectionNames.RECORDS.value, "relationshipType": RecordRelations.FOREIGN_KEY.value,
            "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
        } for node in (mine, shared)], CollectionNames.NODE_RELATIONS.value)

        async def linked(reader: str, sources: list[str], **kwargs: object) -> set[str]:
            state = await w.state(reader, sources, **kwargs)
            record = await _enrich_sql_table_with_fk_relations(
                {"id": plain}, graph, s.people[reader][1], s.org,
                admit_ids=lambda ids: ids_by_turn_filters(state, graph, s.org, ids),
            )
            entries = [e for key, value in record.items() if key.endswith("_record_ids") for e in value]
            return {w.names[e.get("record_id") if isinstance(e, dict) else e] for e in entries}

        assert await linked("ann", [w.built_in], bound=False) == set()
        assert await linked("ann", [w.built_in], bound=False, service_agent=False) == {"mine"}
        assert await linked("bob", [s.conn, w.built_in], bound=True) == {"shared"}
        # What the person picks for the turn narrows it too.
        assert await linked("bob", [s.conn, w.built_in], bound=True, picked=[s.conn]) == {"shared"}
        assert await linked("bob", [s.conn, w.built_in], bound=True, picked=[w.built_in]) == set()
        # A store that is down ends the read with its error: nothing comes back, so nothing is named.
        with patch.object(graph, "check_access", AsyncMock(side_effect=RuntimeError("down"))), pytest.raises(RuntimeError):
            await linked("bob", [s.conn, w.built_in], bound=True)
        # The turn's own check failing, with the person's access answered: the table is read and nothing is named.
        down = AsyncMock(side_effect=RuntimeError("down"))
        with patch("app.agents.actions.knowledge_graph.ops.scope.ids_within_scope", down):
            assert await linked("bob", [s.conn, w.built_in], bound=True) == set()
        assert down.await_count


async def check_a_service_agent_names_no_record_outside_its_sources_by_address_or_key(graph: IGraphDBProvider) -> None:
    """cat asks an agent that has only the built-in source for records its creator reads elsewhere."""
    async with _custom_source_world(graph) as w:
        s = w.source
        ann = s.people["ann"]
        address, key = f"https://pushed.example.com/{s.conn}", "PA-7"
        mine = s.id("item", "mine")
        await graph.batch_update_nodes(
            [{"_key": mine, "id": mine, "webUrl": address, "recordName": "Plan of mine"}], CollectionNames.RECORDS.value,
        )
        jira, ticket = f"jira-{s.conn}", f"ticket-{s.conn}"
        await graph.batch_upsert_nodes([{
            "_key": jira, "id": jira, "orgId": s.org, "name": "Other Jira", "type": "Jira", "appGroup": "Atlassian",
            "scope": "team", "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
        }], APPS)
        await graph.batch_create_edges([{
            "from_id": s.org, "from_collection": CollectionNames.ORGS.value, "to_id": jira, "to_collection": APPS,
            "createdAtTimestamp": 1,
        }], CollectionNames.ORG_APP_RELATION.value)
        await graph.batch_create_edges([{
            "from_id": ann[0], "from_collection": USERS, "to_id": jira, "to_collection": APPS,
            "syncState": "COMPLETED", "lastSyncUpdate": 1, "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
        }], CollectionNames.USER_APP_RELATION.value)
        record = TicketRecord(
            id=ticket, org_id=s.org, record_name="Ticket of mine", record_type=RecordType.TICKET,
            external_record_id=f"x-{ticket}", version=0, origin=OriginTypes.CONNECTOR, connector_name=Connectors.JIRA,
            connector_id=jira, weburl=f"https://acme.atlassian.net/browse/{key}",
        )

        async def work(tx: object) -> None:
            await gw.put_item(tx, record, container_id=None, parent_id=None)
            await gw.replace_access(
                tx, gw.Node(s.org, jira, "item", ticket), AccessWrite("none", "any"), holders=[World.user(s, "ann")],
                above_id=None)

        # Both sources are the agent's, with their types (a key is looked up only in the Jira ones), and the
        # turn's filters keep it to the built-in source: the ticket is readable and outside the conversation.
        has = [{"connectorId": w.built_in, "type": "WEB"}, {"connectorId": jira, "type": "JIRA"}]
        try:
            await s.write(work)
            for asked, missing, name in ((address, address + "-none", "Plan of mine"), (key, "PA-999", "Ticket of mine")):
                turn = await w.state("ann", [w.built_in], bound=False)
                agent = KnowledgeGraph(turn | {"agent_knowledge": has})
                hidden = await agent.navigate(node_id=asked)
                unknown = await agent.navigate(node_id=missing)
                assert (hidden.success, hidden.error_code) == (unknown.success, unknown.error_code) == (False, "not_found")
                assert hidden.error.replace(asked, "?") == unknown.error.replace(missing, "?")
                assert name not in hidden.error
                turn = await w.state("ann", [w.built_in], bound=False, service_agent=False)
                ordinary = KnowledgeGraph(turn | {"agent_knowledge": has})
                _, hint = await ordinary.navigate(node_id=asked)
                assert name in hint and "A copy the user can open elsewhere" in hint
        finally:
            await graph.delete_nodes_and_edges([ticket], CollectionNames.RECORDS.value)
            await graph.delete_nodes_and_edges([jira], APPS)


async def check_a_service_agents_attachments_come_from_its_sources(graph: IGraphDBProvider) -> None:
    """Which records get through the whole resolver, its own access check included. Only the bytes are stubbed:
    reaching them is the answer."""
    async with _custom_source_world(graph) as w:
        s = w.source
        plain = next(i for i, name in w.names.items() if name == "plain")
        mine = s.id("item", "mine")
        upload, artifact, theirs = f"upload-{s.conn}", f"artifact-{s.conn}", f"creators-artifact-{s.conn}"
        files = [
            FileRecord(
                id=upload, org_id=s.org, record_name="up.txt", record_type=RecordType.FILE, external_record_id=upload,
                version=0, origin=OriginTypes.UPLOAD, connector_name=Connectors.KNOWLEDGE_BASE,
                connector_id=f"attachments_{s.org}", is_file=True, mime_type="text/plain",
            ),
        ]
        made = [
            ArtifactRecord(
                id=i, org_id=s.org, record_name=f"{i}.png", record_type=RecordType.ARTIFACT, external_record_id=i,
                version=1, origin=OriginTypes.UPLOAD, connector_name=Connectors.KNOWLEDGE_BASE,
                connector_id=f"knowledge_base_{s.org}", mime_type="image/png",
            )
            for i in (artifact, theirs)
        ]
        reached: list[str] = []

        async def read(_self: object, record: object, **_kwargs: object) -> None:
            reached.append(record.id)
            raise RecordTooLargeError(record.id, 2, 1)

        async def sent(state: dict, *refs: str) -> tuple[list[str], list[tuple[str, str, str]]]:
            reached.clear()
            state |= {"config_service": SimpleNamespace(), "attachments": [{"recordId": upload}]}
            bundle = await resolve_attachments(state, list(refs))
            return sorted(reached), sorted(
                (f.ref, f.error_type, f.error) for f in bundle.failures if f.error_type != "RecordTooLargeError"
            )

        def missing(ref: str) -> tuple[str, str, str]:
            return ref, "RecordNotFoundError", f"Record not found: {ref}"

        try:
            await graph.batch_upsert_records(files)
            await graph.batch_upsert_nodes([a.to_arango_base_record() for a in made], CollectionNames.RECORDS.value)
            await graph.batch_upsert_nodes([a.to_arango_artifact_record() for a in made], CollectionNames.ARTIFACTS.value)
            await graph.batch_create_edges([{
                "from_id": a.id, "from_collection": CollectionNames.RECORDS.value, "to_id": a.id,
                "to_collection": CollectionNames.ARTIFACTS.value, "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
            } for a in made], CollectionNames.IS_OF_TYPE.value)
            # The upload and one artifact are the asker's (cat); the other artifact only the agent's creator holds.
            await graph.batch_create_edges([{
                "from_id": s.people[who][0], "from_collection": USERS, "to_id": i,
                "to_collection": CollectionNames.RECORDS.value, "role": "OWNER", "type": "USER",
                "externalPermissionId": "", "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
                "lastUpdatedTimestampAtSource": 1,
            } for who, i in (("cat", upload), ("cat", artifact), ("ann", theirs))], CollectionNames.PERMISSION.value)
            agent = await w.state("ann", [w.built_in], bound=False)
            with patch.object(RecordContentResolver, "_fetch", read):
                # Changed forms of a refused id, and a name that is no id, reach nothing either.
                odd = [mine.upper(), f" {mine}", f"{mine}\n", "report.pdf"]
                got, failures = await sent(agent, mine, upload, artifact, theirs, plain, *odd)
                assert got == sorted([upload, artifact, plain])
                assert missing(mine) in failures and theirs in {f[0] for f in failures}
                ordinary = await w.state("ann", [w.built_in], bound=False, service_agent=False)
                assert await sent(ordinary, mine) == ([mine], [])
                bound = await w.state("bob", [s.conn, w.built_in], bound=True)
                assert await sent(bound, s.id("item", "shared"), plain) == (
                    sorted([s.id("item", "shared"), plain]), [],
                )
                with patch.object(graph, "get_record_by_id", AsyncMock(side_effect=RuntimeError("down"))):
                    nothing, failures = await sent(agent, plain)
                    assert (nothing, [f[1] for f in failures]) == ([], ["RecordContentError"])
            # A missing record reads the same, unstubbed.
            _, failures = await sent(agent, f"no-such-{s.conn}")
            assert failures == [missing(f"no-such-{s.conn}")]
        finally:
            await graph.delete_nodes_and_edges([upload, artifact, theirs], CollectionNames.RECORDS.value)
            await graph.delete_nodes_and_edges([artifact, theirs], CollectionNames.ARTIFACTS.value)


async def check_a_durable_turn_of_a_service_agent_without_sources_reads_nothing(graph: IGraphDBProvider) -> None:
    """The durable path's own scope, for an agent that has only tools: its creator's records are not sent or named."""
    async with _custom_source_world(graph) as w:
        s = w.source
        plain = next(i for i, name in w.names.items() if name == "plain")
        ann, cat = s.people["ann"][1], s.people["cat"][1]
        run = RunContext.from_claim(claim(pinned_spec(tool_ids=[], strict_scope=False))).model_copy(
            update={"org_id": s.org, "actor_id": cat},
        )
        filters, _ = await _turn_scope(
            run, {"_key": "tools-only", "isServiceAccount": True, "knowledge": []}, {"userId": cat}, graph, logger,
            SimpleNamespace(get_config=AsyncMock(return_value={"allowed": True})), knowledge_user_id=ann,
        )
        state = {
            "org_id": s.org, "user_id": cat, "knowledge_user_id": ann, "graph_provider": graph,
            "filters": filters, "service_agent": True, "config_service": SimpleNamespace(),
        }
        mine = s.id("item", "mine")

        bundle = await resolve_attachments(state, [mine, plain])

        assert sorted((f.ref, f.error_type) for f in bundle.failures) == sorted(
            (ref, "RecordNotFoundError") for ref in (mine, plain))
        assert await ids_by_turn_filters(state, graph, s.org, [mine, plain]) == set()


@pytest.fixture(params=["neo4j", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[IGraphDBProvider]:
    try:
        provider = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, ARANGO_DB))
    except Exception as exc:
        backend_unavailable(request.param, exc)
    yield provider
    if (disconnect := getattr(provider, "disconnect", None)) is not None:
        await disconnect()


async def test_a_service_account_agent_keeps_only_what_is_shared_with_the_org(graph: IGraphDBProvider) -> None:
    await check_service_account_knowledge(graph)


async def test_an_unbound_agent_searches_no_custom_source(graph: IGraphDBProvider) -> None:
    await check_an_unbound_agent_searches_no_custom_source(graph)


async def test_a_record_outside_the_agents_sources_is_not_named_as_being_indexed(graph: IGraphDBProvider) -> None:
    await check_a_record_outside_the_agents_sources_is_not_named_as_being_indexed(graph)


async def test_a_service_agent_names_no_record_beside_a_hit_outside_its_sources(graph: IGraphDBProvider) -> None:
    await check_a_service_agent_names_no_record_beside_a_hit_outside_its_sources(graph)


async def test_a_service_agent_names_no_record_outside_its_sources_by_address_or_key(graph: IGraphDBProvider) -> None:
    await check_a_service_agent_names_no_record_outside_its_sources_by_address_or_key(graph)


async def test_a_service_agents_attachments_come_from_its_sources(graph: IGraphDBProvider) -> None:
    await check_a_service_agents_attachments_come_from_its_sources(graph)


async def test_a_durable_turn_of_a_service_agent_without_sources_reads_nothing(graph: IGraphDBProvider) -> None:
    await check_a_durable_turn_of_a_service_agent_without_sources_reads_nothing(graph)
