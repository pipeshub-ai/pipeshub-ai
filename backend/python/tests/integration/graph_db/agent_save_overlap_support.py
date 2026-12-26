"""Two saves of one agent at the same moment, on a real store: the later one waits for the earlier one, then reads what it
left, and a save checked against sources that are no longer the agent's writes none. Run by
``test_agent_save_overlap_real_backends.py`` (Neo4j, ArangoDB) and ``postgres/test_agent_save_overlap.py``."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.modules.agents.service.agent_service import AgentService, AgentWriteHooks
from app.modules.agents.service.errors import (
    AgentChangedError,
    InvalidRequestError,
)
from app.modules.agents.service.models import AgentActor, AgentPatch
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.support.edition_defaults import (
    REMOVED_SERVICE_ACCOUNT_ANSWER,
    SERVICE_AGENTS_ARE_BOUND,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

AGENTS, KNOWLEDGE, HAS_KNOWLEDGE = (
    CollectionNames.AGENT_INSTANCES.value, CollectionNames.AGENT_KNOWLEDGE.value, CollectionNames.AGENT_HAS_KNOWLEDGE.value,
)
ORGS, USERS, PERMISSION = CollectionNames.ORGS.value, CollectionNames.USERS.value, CollectionNames.PERMISSION.value
TOOLSETS, HAS_TOOLSET = CollectionNames.AGENT_TOOLSETS.value, CollectionNames.AGENT_HAS_TOOLSET.value
LIMITED = {"records": ["f1"]}


class Agent:
    """One agent with one source, stored without a limit, and its owner."""

    def __init__(self, graph: IGraphDBProvider, org: str, run: str) -> None:
        self.graph, self.org = graph, org
        self.owner, self.key, self.source = f"owner-{run}", f"agent-{run}", f"source-{run}"
        self.account, self.other_account = f"svc-{run}", f"svc2-{run}"
        # What a save may change the agent's account to: no account, or only another one where a service agent keeps one.
        self.next_account = self.other_account if SERVICE_AGENTS_ARE_BOUND else None
        self.saved = 0

    async def seed(self, *, service: bool, account: str | None = None, source: bool = True) -> None:
        now = get_epoch_timestamp_in_ms()
        await self.graph.batch_upsert_nodes(
            [{"_key": self.org, "accountType": "individual", "isActive": True, "name": "overlap"}], ORGS)
        await self.graph.batch_upsert_nodes(
            [{"_key": self.owner, "userId": f"uid-{self.owner}", "orgId": self.org, "email": f"{self.owner}@example.com",
              "isActive": True},
             *({"_key": key, "userId": key, "orgId": self.org, "email": f"{key}@service.example.com", "kind": "service",
                "isActive": True} for key in (self.account, self.other_account))], USERS)
        await self.graph.batch_upsert_nodes(
            [{"_key": self.key, "orgId": self.org, "name": "agent", "description": "d", "startMessage": "s", "systemPrompt": "p", "models": [],
              "isServiceAccount": service, "serviceAccountUserId": account, "createdBy": self.owner, "createdAtTimestamp": now, "updatedAtTimestamp": now,
              "isDeleted": False}], AGENTS)
        await self.graph.batch_create_edges(
            [{"from_id": self.owner, "from_collection": USERS, "to_id": self.key, "to_collection": AGENTS, "type": "USER",
              "role": "OWNER", "createdAtTimestamp": now, "updatedAtTimestamp": now}], PERMISSION)
        if source:
            await self.store_source({})

    async def store_source(self, limit: dict[str, Any], transaction: str | None = None) -> None:
        """The source as a save stores it: under a new key, the old one gone."""
        old = [e["_to"] for e in await self.graph.get_edges_from_node(f"{AGENTS}/{self.key}", HAS_KNOWLEDGE, transaction=transaction)]
        now = get_epoch_timestamp_in_ms()
        self.saved += 1
        key = f"k{self.saved}-{self.key}"
        await self.graph.batch_upsert_nodes(
            [{"_key": key, "connectorId": self.source, "filters": json.dumps(limit), "createdBy": self.owner,
              "createdAtTimestamp": now, "updatedAtTimestamp": now}], KNOWLEDGE, transaction=transaction)
        await self.graph.batch_create_edges(
            [{"_from": f"{AGENTS}/{self.key}", "_to": f"{KNOWLEDGE}/{key}", "createdAtTimestamp": now, "updatedAtTimestamp": now}],
            HAS_KNOWLEDGE, transaction=transaction)
        for node in old:
            await self.graph.delete_all_edges_for_node(node, HAS_KNOWLEDGE, transaction=transaction)
        if old:
            await self.graph.delete_nodes([node.split("/", 1)[1] for node in old], KNOWLEDGE, transaction=transaction)

    async def limits(self, transaction: str | None = None) -> list[dict[str, Any]]:
        agent = await self.graph.get_agent(self.key, self.org, transaction=transaction, raise_on_error=True)
        assert agent
        return [{k: v for k, v in json.loads(source["filters"]).items() if v} for source in agent["knowledge"]]

    async def remove(self) -> None:
        nodes = [e["_to"].split("/", 1)[1] for e in await self.graph.get_edges_from_node(f"{AGENTS}/{self.key}", HAS_KNOWLEDGE)]
        for keys, collection in ((nodes, KNOWLEDGE), ([self.key], AGENTS), ([self.owner, self.account, self.other_account], USERS), ([self.org], ORGS)):
            if keys:
                await self.graph.delete_nodes_and_edges(keys, collection)

    def service(self) -> AgentService:
        async def closed(source_ids: list[str]) -> list[str]:
            return source_ids

        async def administers(**_: object) -> None:
            """The caller may choose the account."""
        # The source is one the editor can't open: the service's own rule leaves it as it is.
        return AgentService(
            self.graph, MagicMock(), logging.getLogger("agent-save-overlap-it"), admin_check=administers,
            hooks=AgentWriteHooks(closed_sources=closed),
        )

    async def save(self, limit: dict[str, Any]) -> None:
        await self.update({"knowledge": [{"connectorId": self.source, "filters": limit}]})

    async def update(self, body: dict[str, Any]) -> None:
        await self.service().update(
            AgentActor(user_key=self.owner, user_id=f"uid-{self.owner}", org_id=self.org), self.key,
            AgentPatch.model_validate(body),
        )


@contextmanager
def _before_the_sources_are_written(graph: IGraphDBProvider, change: Callable[[], Awaitable[object]]) -> Iterator[None]:
    """``change`` is saved after the next save read the agent and before its transaction begins."""
    real, left = graph.begin_transaction, [change]

    async def begin(*args: Any, **kwargs: Any) -> str:  # noqa: ANN401 - the provider's arguments
        if left:
            await left.pop()()
        return await real(*args, **kwargs)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(graph, "begin_transaction", begin)
        yield


async def check_a_save_does_not_undo_a_limit_set_meanwhile(agent: Agent) -> None:
    await agent.seed(service=True)
    with _before_the_sources_are_written(agent.graph, lambda: agent.store_source(LIMITED)), pytest.raises(AgentChangedError):
        await agent.save({})
    assert await agent.limits() == [LIMITED]

    await agent.save(LIMITED)      # saves one after the other are never refused
    await agent.save(LIMITED)
    assert await agent.limits() == [LIMITED]


async def check_a_save_does_not_widen_an_agent_turned_into_a_service_agent_meanwhile(agent: Agent) -> None:
    await agent.seed(service=False)
    await agent.save(LIMITED)

    async def convert() -> None:
        assert await agent.graph.update_node(agent.key, AGENTS, {"isServiceAccount": True})
    with _before_the_sources_are_written(agent.graph, convert), pytest.raises(AgentChangedError):
        await agent.save({})
    assert await agent.limits() == [LIMITED]
    stored = await agent.graph.get_document(agent.key, AGENTS)
    assert stored
    assert stored["isServiceAccount"] is True


async def check_a_save_does_not_widen_an_agent_that_lost_its_account_meanwhile(agent: Agent) -> None:
    await agent.seed(service=True, account="svc")
    await agent.save(LIMITED)

    async def unbind() -> None:
        assert await agent.graph.update_node(agent.key, AGENTS, {"serviceAccountUserId": None})
    with _before_the_sources_are_written(agent.graph, unbind), pytest.raises(AgentChangedError):
        await agent.save({"records": []})
    assert await agent.limits() == [LIMITED]


async def check_the_account_is_not_changed_when_a_source_was_added_meanwhile(agent: Agent) -> None:
    await agent.seed(service=True, account=agent.account, source=False)
    with _before_the_sources_are_written(agent.graph, lambda: agent.store_source({})), pytest.raises(AgentChangedError):
        await agent.update({"serviceAccountUserId": agent.next_account})
    stored = await agent.graph.get_document(agent.key, AGENTS)
    assert stored
    assert stored["serviceAccountUserId"] == agent.account


async def check_the_account_of_an_unchanged_agent_is_changed(agent: Agent) -> None:
    await agent.seed(service=True, account=agent.account, source=False)
    if SERVICE_AGENTS_ARE_BOUND:
        with pytest.raises(InvalidRequestError, match=REMOVED_SERVICE_ACCOUNT_ANSWER):
            await agent.update({"serviceAccountUserId": None})
    await agent.update({"serviceAccountUserId": agent.next_account})
    stored = await agent.graph.get_document(agent.key, AGENTS)
    assert stored
    assert stored.get("serviceAccountUserId") == agent.next_account


async def check_a_conversion_shares_the_agent_only_when_it_is_saved(agent: Agent) -> None:
    await agent.seed(service=False, source=False)

    async def stored() -> tuple[bool, bool]:
        found = await agent.graph.get_agent(agent.key, agent.org, raise_on_error=True)
        assert found
        return bool(found.get("isServiceAccount")), bool(found.get("shareWithOrg"))
    conversion: dict[str, Any] = {"isServiceAccount": True}
    if SERVICE_AGENTS_ARE_BOUND:
        conversion |= {"serviceAccountUserId": agent.account, "shareWithOrg": True}
    with _before_the_sources_are_written(agent.graph, lambda: agent.store_source({})), pytest.raises(AgentChangedError):
        await agent.update(conversion)
    assert await stored() == (False, False)

    await agent.update({"knowledge": []})
    await agent.update(conversion)
    assert await stored() == (True, True)


async def check_a_refused_save_changes_nothing(agent: Agent) -> None:
    await agent.seed(service=False)
    toolset, now = f"toolset-{agent.key}", get_epoch_timestamp_in_ms()
    await agent.graph.batch_upsert_nodes(
        [{"_key": toolset, "name": "slack", "displayName": "Slack", "type": "app", "userId": f"uid-{agent.owner}",
          "createdBy": agent.owner, "createdAtTimestamp": now, "updatedAtTimestamp": now}], TOOLSETS)
    await agent.graph.batch_create_edges(
        [{"_from": f"{AGENTS}/{agent.key}", "_to": f"{TOOLSETS}/{toolset}", "createdAtTimestamp": now, "updatedAtTimestamp": now}],
        HAS_TOOLSET)

    async def stored() -> tuple[Any, ...]:
        found = await agent.graph.get_agent(agent.key, agent.org, raise_on_error=True)
        assert found
        links = await agent.graph.get_edges_from_node(f"{AGENTS}/{agent.key}", HAS_TOOLSET)
        return found["name"], found["description"], bool(found.get("tags")), bool(found.get("shareWithOrg")), [e["_to"] for e in links]
    body = {"name": "renamed", "description": "new", "tags": ["t"], "shareWithOrg": True, "toolsets": [], "knowledge": []}

    async def convert() -> None:
        assert await agent.graph.update_node(agent.key, AGENTS, {"isServiceAccount": True})
    try:
        with _before_the_sources_are_written(agent.graph, convert), pytest.raises(AgentChangedError):
            await agent.update(body)
        assert await stored() == ("agent", "d", False, False, [f"{TOOLSETS}/{toolset}"])
        assert await agent.limits() == [{}]

        await agent.update(body)      # the same save, checked against the agent as it is now, stores all of it
        assert await stored() == ("renamed", "new", True, True, [])
        assert await agent.limits() == []
    finally:
        await agent.graph.delete_nodes_and_edges([toolset], TOOLSETS)


async def check_the_later_save_waits_and_reads_what_the_earlier_one_left(agent: Agent) -> None:
    await agent.seed(service=True)
    service = agent.service()
    first = await service._lock_agent(agent.key)
    real, asked = agent.graph.update_node, asyncio.Event()

    async def update_node(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 - the provider's arguments
        asked.set()
        return await real(*args, **kwargs)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(agent.graph, "update_node", update_node)
        waiting = asyncio.create_task(service._lock_agent(agent.key))
        try:
            await asyncio.wait_for(asked.wait(), timeout=30)      # the later save asks for the lock
            await asyncio.sleep(0.3)      # and would have it by now, were it free
            assert not waiting.done()
            await agent.store_source(LIMITED, transaction=first)
            await agent.graph.commit_transaction(first)
        except BaseException:
            waiting.cancel()
            await agent.graph.rollback_transaction(first)
            raise
    second = await asyncio.wait_for(waiting, timeout=30)
    try:
        assert await agent.limits(transaction=second) == [LIMITED]
    finally:
        await agent.graph.rollback_transaction(second)
