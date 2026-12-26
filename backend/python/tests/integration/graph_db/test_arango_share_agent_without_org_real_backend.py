"""An agent created before agents kept their organization (``orgId``) can be shared, unshared and deleted on ArangoDB.

A grant holds the lock document of the node it goes into: for an agent, its organization's. An agent written by release 1.3.0 or earlier
names none, so the bound organization's document is the lock, unless the agent's creator or its ORG grant names another organization. The
lock is not the access check: ``AgentService.update`` asks ``check_agent_permission`` first, which goes by the creator's organization, so it
holds for these agents too. Runs in backend-matrix's ArangoDB job. Environment: ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""
from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents.agent_purge import purge_agent
from app.config.constants.arangodb import CollectionNames
from app.core.org_context import for_org
from app.exceptions.graph_db_exceptions import GraphWriteError
from app.modules.agents.service.agent_service import AgentService
from app.modules.agents.service.errors import AgentNotFoundError
from app.modules.agents.service.models import AgentActor, AgentPatch
from tests.integration.real_graph import backend_unavailable, connect_arango

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.arango_only, pytest.mark.timeout(120)]

AGENTS, ORGS, USERS, P = (c.value for c in (CollectionNames.AGENT_INSTANCES, CollectionNames.ORGS, CollectionNames.USERS, CollectionNames.PERMISSION))

OWN = "<own>"  # stands for the id of the agent's organization, which each test makes
any_org = pytest.mark.parametrize("stored", [{}, {"orgId": ""}, {"orgId": OWN}], ids=["absent", "empty", "kept"])


@dataclass
class _World:
    """Two organizations with one person each."""

    graph: Any
    org: str = field(default_factory=lambda: uuid.uuid4().hex[:24])
    other: str = field(default_factory=lambda: uuid.uuid4().hex[:24])
    agents: list[str] = field(default_factory=list)

    @staticmethod
    def person(org: str) -> str:
        return f"u-{org}"

    async def seed(self) -> None:
        for org in (self.org, self.other):
            with for_org(org, job="share-agent-it"):
                await self.graph.batch_upsert_nodes([{"_key": org, "id": org, "name": "o", "accountType": "enterprise", "isActive": True,
                                                      "createdAtTimestamp": 1, "updatedAtTimestamp": 1}], ORGS)
                await self.graph.batch_upsert_nodes([{"_key": u, "id": u, "userId": f"id-{u}", "orgId": org, "email": f"{u}@example.com",
                                                      "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1}
                                                     for u in (self.person(org), f"c-{org}")], USERS)

    async def agent(self, org: str, *, creator: str | None = None, **more: object) -> str:
        """An agent of ``org`` as release 1.3.0 stored it (its fields, none of them ``orgId``), with its creator's OWNER grant.
        Written as it is stored: that release's own write is not this one's."""
        key, owner = str(uuid.uuid4()), creator or self.person(org)
        self.agents.append(key)
        doc = {"_key": key, "name": "Helper", "description": "d", "startMessage": "s", "systemPrompt": "p", "instructions": None, "models": [],
               "tags": [], "webSearch": None, "isActive": True, "isServiceAccount": False, "sendUserContext": True, "createdBy": owner,
               "updatedBy": None, "createdAtTimestamp": 1, "updatedAtTimestamp": 1, "isDeleted": False, **more}
        if doc.get("orgId") == OWN:
            doc["orgId"] = org
        await self.graph.http_client.execute_aql(f"INSERT @d INTO {AGENTS}", {"d": doc})
        await self.graph.http_client.execute_aql(f"INSERT @e INTO {P}", {"e": {
            "_from": f"{USERS}/{owner}", "_to": f"{AGENTS}/{key}", "role": "OWNER", "type": "USER", "createdAtTimestamp": 1, "updatedAtTimestamp": 1}})
        return key

    async def share(self, agent: str, *, on: bool = True, **more: object) -> None:
        """The person of ``org`` turns sharing with the organization on or off, as the agent page does; ``more`` is saved with it."""
        config = MagicMock()
        config.get_config = AsyncMock(return_value={})
        u = self.person(self.org)
        with for_org(self.org, job="share-agent-it"):
            await AgentService(self.graph, config, logging.getLogger("share-agent-it")).update(
                AgentActor(user_key=u, user_id=f"id-{u}", org_id=self.org), agent, AgentPatch(share_with_org=on, **more))

    def org_grant(self, agent: str) -> dict[str, object]:
        return {"from_id": self.org, "from_collection": ORGS, "to_id": agent, "to_collection": AGENTS, "type": "ORG", "role": "READER",
                "createdAtTimestamp": 1, "updatedAtTimestamp": 1}

    async def grants(self, agent: str) -> dict[str, str]:
        """Who has a grant on the agent, by key, and its role."""
        rows = await self.graph.http_client.execute_aql(
            f"FOR e IN {P} FILTER e._to == @a RETURN [PARSE_IDENTIFIER(e._from).key, e.role]", {"a": f"{AGENTS}/{agent}"})
        return dict(rows)

    async def shared_with(self, agent: str) -> list[str]:
        """The organizations the agent is shared with."""
        return await self.graph.http_client.execute_aql(
            f'FOR e IN {P} FILTER e._to == @a AND e.type == "ORG" RETURN PARSE_IDENTIFIER(e._from).key', {"a": f"{AGENTS}/{agent}"})

    async def remove(self) -> None:
        aql = self.graph.http_client.execute_aql
        await aql(f"FOR e IN {P} FILTER e._to IN @a REMOVE e IN {P}", {"a": [f"{AGENTS}/{k}" for k in self.agents]})
        for coll, keys in ((AGENTS, self.agents), (USERS, [f"{who}-{org}" for who in "uc" for org in (self.org, self.other)]), (ORGS, [self.org, self.other])):
            await aql(f"FOR d IN {coll} FILTER d._key IN @k REMOVE d IN {coll}", {"k": keys})


@pytest.fixture
async def world() -> AsyncIterator[_World]:
    try:
        graph = await connect_arango(logging.getLogger("share-agent-it"), "grant_writers_it")
    except Exception as exc:
        backend_unavailable("arango", exc)
    w = _World(graph)
    try:
        await w.seed()
        yield w
    finally:
        await w.remove()
        await graph.disconnect()


@pytest.mark.parametrize("more", [{}, {"knowledge": []}], ids=["alone", "with-knowledge"])
@any_org
async def test_an_agent_is_shared_by_its_owner(world: _World, stored: dict[str, object], more: dict[str, object]) -> None:
    agent = await world.agent(world.org, **stored)
    before = await world.graph.http_client.execute_aql(f'RETURN DOCUMENT("{ORGS}", @k)._rev', {"k": world.org})
    await world.share(agent, **more)
    assert await world.shared_with(agent) == [world.org]
    # the grant was written under a lock: the organization's document was replaced by itself
    assert before != await world.graph.http_client.execute_aql(f'RETURN DOCUMENT("{ORGS}", @k)._rev', {"k": world.org})


@any_org
async def test_a_share_is_lowered_and_taken_back(world: _World, stored: dict[str, object]) -> None:
    agent, owner, colleague = await world.agent(world.org, **stored), world.person(world.org), f"c-{world.org}"
    with for_org(world.org, job="share-agent-it"):
        await world.graph.batch_create_edges([{
            "from_id": colleague, "from_collection": USERS, "to_id": agent, "to_collection": AGENTS, "type": "USER", "role": "WRITER",
            "createdAtTimestamp": 1, "updatedAtTimestamp": 1}], P)
        lowered = await world.graph.update_agent_permission(agent, owner, world.org, [colleague], None, "READER")
    assert lowered["success"] is True, lowered
    assert await world.grants(agent) == {owner: "OWNER", colleague: "READER"}

    await world.share(agent)
    await world.share(agent, on=False)
    assert await world.shared_with(agent) == []


@any_org
async def test_a_shared_agent_is_deleted_with_its_grants(world: _World, stored: dict[str, object]) -> None:
    agent, owner = await world.agent(world.org, **stored), world.person(world.org)
    await world.share(agent)
    with for_org(world.org, job="share-agent-it"):
        assert await world.graph.delete_agent(agent, owner, world.org)
        assert (await world.graph.get_document(agent, AGENTS))["isDeleted"] is True
        await purge_agent(world.graph, world.org, agent)
    assert await world.graph.get_document(agent, AGENTS) is None
    assert await world.grants(agent) == {}


async def test_another_organizations_agent_answers_as_an_unknown_one(world: _World) -> None:
    """With or without its organization on it, and for the same reason: the caller has no access."""
    answers = []
    theirs = [await world.agent(world.other, **stored) for stored in ({}, {"orgId": ""}, {"orgId": world.other})]
    for agent in (*theirs, str(uuid.uuid4())):
        with pytest.raises(AgentNotFoundError) as refused:
            await world.share(agent)
        answers.append(str(refused.value).replace(agent, "<id>"))
        assert await world.shared_with(agent) == []
    assert len(set(answers)) == 1


@pytest.mark.parametrize("stored", [{}, {"orgId": ""}], ids=["absent", "empty"])
@pytest.mark.parametrize("evidence", ["creator", "org-grant"])
async def test_a_grant_is_not_written_when_the_agent_points_at_another_organization(
    world: _World, evidence: str, stored: dict[str, object],
) -> None:
    """Under the access check: the bound organization's lock does not stand in for another's."""
    agent = await world.agent(world.other, creator=None if evidence == "creator" else "gone", **stored)
    shared: list[str] = []
    if evidence == "org-grant":
        await world.graph.http_client.execute_aql(f"INSERT @e INTO {P}", {"e": {
            "_from": f"{ORGS}/{world.other}", "_to": f"{AGENTS}/{agent}", "role": "READER", "type": "ORG", "createdAtTimestamp": 1, "updatedAtTimestamp": 1}})
        shared = [world.other]
    with for_org(world.org, job="share-agent-it"), pytest.raises(GraphWriteError, match="not written"):
        await world.graph.batch_create_edges([world.org_grant(agent)], P)
    assert await world.shared_with(agent) == shared


async def test_a_grant_is_not_written_with_no_organization_bound(world: _World) -> None:
    agent = await world.agent(world.org)
    with pytest.raises(GraphWriteError, match="not written"):
        await world.graph.batch_create_edges([world.org_grant(agent)], P)
    assert await world.shared_with(agent) == []
