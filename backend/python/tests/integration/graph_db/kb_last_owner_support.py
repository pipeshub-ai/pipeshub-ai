"""Owners of a collection who give up the role at the same moment, against a real graph store.

Shared by the Neo4j/ArangoDB file and the PostgreSQL one, so every store answers the same cases.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.sources.localKB.handlers.kb_service import KnowledgeBaseService
from app.core.org_context import for_org
from tests.integration.kb_org import bound_to_org

if TYPE_CHECKING:
    import pytest

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

USERS, APPS, PERMISSION = CollectionNames.USERS.value, CollectionNames.APPS.value, CollectionNames.PERMISSION.value
ROUNDS = 5

logger = logging.getLogger("kb-last-owner-it")


@dataclass
class OwnedCollection:
    """A collection with two active owners, "a" and "b". Whoever else made it left since: a removed user, who stays in the graph."""

    graph: IGraphDBProvider
    org_id: str
    run: str = field(default_factory=lambda: uuid.uuid4().hex[:10])

    @property
    def kb(self) -> str:
        return f"kb-owned-{self.run}"

    def key(self, name: str) -> str:
        return f"key-{name}-{self.run}"

    def uid(self, name: str) -> str:
        return f"uid-{name}-{self.run}"

    def keys(self) -> dict[str, list[str]]:
        return {USERS: [self.key("a"), self.key("b"), self.key("someone-else")], APPS: [self.kb]}

    async def seed(self, creator: str) -> None:
        with for_org(self.org_id, job="it"):
            assert await self.graph.batch_upsert_nodes([{
                "id": self.key(name), "userId": self.uid(name), "orgId": self.org_id, "email": f"{name}-{self.run}@example.com", "fullName": name,
                "firstName": "", "middleName": "", "lastName": "", "designation": "", "businessPhones": [], "isActive": name != "someone-else", "kind": "human",
                "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
            } for name in ("a", "b", "someone-else")], USERS)
            assert await self.graph.batch_upsert_nodes([{
                "id": self.kb, "name": "Plans", "type": Connectors.KNOWLEDGE_BASE.value, "orgId": self.org_id, "appGroup": "Local Storage",
                "scope": "personal", "isActive": True, "createdBy": self.uid(creator), "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
            }], APPS)
        await self.make_owners()

    async def make_owners(self) -> None:
        with for_org(self.org_id, job="it"):
            assert await self.graph.batch_create_edges([{
                "from_id": self.key(name), "from_collection": USERS, "to_id": self.kb, "to_collection": APPS, "type": "USER", "role": "OWNER",
                "externalPermissionId": "", "createdAtTimestamp": 1, "updatedAtTimestamp": 1, "lastUpdatedTimestampAtSource": 1,
            } for name in ("a", "b")], PERMISSION)

    async def change(self, how: str, caller: str, target: str) -> dict[str, Any]:
        service = bound_to_org(KnowledgeBaseService(logger, self.graph, MagicMock(), processor_for_kb=AsyncMock()), self.org_id)
        if how == "update":
            return await service.update_kb_permission(self.kb, self.uid(caller), [self.uid(target)], [], "READER")
        return await service.remove_kb_permission(self.kb, self.uid(caller), [self.uid(target)], [])

    async def owners(self) -> set[str]:
        with for_org(self.org_id, job="it"):
            edges = {
                name: await self.graph.get_edge(self.key(name), USERS, self.kb, APPS, PERMISSION, raise_on_error=True)
                for name in ("a", "b")
            }
        return {name for name, edge in edges.items() if (edge or {}).get("role") == "OWNER"}


def _commits_first(world: OwnedCollection, monkeypatch: pytest.MonkeyPatch, how: str, caller: str, target: str) -> list[dict[str, Any]]:
    """The next change opens its transaction and reads in it; before it takes the lock, this one runs and commits. Its
    answer is put in the list returned."""
    lock, answers, begun = world.graph.update_node_fields_if_match, [], []

    async def after_the_other(*args: Any, transaction: str | None = None, **kwargs: Any) -> bool:  # noqa: ANN401
        if not begun:
            begun.append(transaction)
            assert transaction is not None
            assert await world.graph.count_kb_owners(world.kb, transaction) == 2
            # In a context of its own, as another request: not inside the transaction that is open here.
            other = asyncio.create_task(world.change(how, caller, target), context=contextvars.Context())
            answers.append(await asyncio.wait_for(other, 60))
        return await lock(*args, transaction=transaction, **kwargs)

    monkeypatch.setattr(world.graph, "update_node_fields_if_match", after_the_other)
    return answers


async def the_last_owner_stays_when_the_other_left_after_the_transaction_began(
    world: OwnedCollection, monkeypatch: pytest.MonkeyPatch, how: str,
) -> None:
    await world.seed(creator="someone-else")
    first = _commits_first(world, monkeypatch, how, "a", "a")

    second = await world.change(how, "b", "b")

    assert [answer["success"] for answer in first] == [True], first
    assert (second["success"], second.get("code")) == (False, 400), second
    assert await world.owners() == {"b"}


async def two_owners_who_leave_at_once_leave_one(world: OwnedCollection, how: str) -> None:
    await world.seed(creator="someone-else")
    for _ in range(ROUNDS):
        answers = await asyncio.gather(world.change(how, "a", "a"), world.change(how, "b", "b"))
        # The loser is told so, by the first count or by the one under the lock.
        assert sorted(answer["success"] for answer in answers) == [False, True], answers
        assert next(answer["code"] for answer in answers if not answer["success"]) == 400, answers
        assert len(await world.owners()) == 1
        await world.make_owners()


async def the_same_owner_changed_twice_at_once_is_no_refusal(
    world: OwnedCollection, monkeypatch: pytest.MonkeyPatch, how: str,
) -> None:
    await world.seed(creator="a")
    first = _commits_first(world, monkeypatch, how, "a", "b")

    second = await world.change(how, "a", "b")

    assert [answer["success"] for answer in (*first, second)] == [True, True], (first, second)
    assert await world.owners() == {"a"}
