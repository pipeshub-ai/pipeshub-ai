"""The first calls of a brand-new organisation's admin, before its sign-up events are consumed (shared by the
real-graph tests: test_fresh_org_first_call_real_backends.py and postgres/test_fresh_org_first_call.py)."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.sources.localKB.handlers.kb_service import KnowledgeBaseService
from app.core.org_context import OrgContext, bind
from app.scripts.leftover_memberships import read_projects, remove_leftover_memberships
from app.services.messaging.kafka.handlers.entity import EntityEventService
from app.services.principal_lifecycle.user_handover import (
    give_back_handover,
    handover_key,
    record_handover,
)
from app.services.principal_lifecycle.user_purge import private_items
from app.services.principal_lifecycle.user_transfer import (
    HeirNotActiveError,
    team_edge,
    transfer_user_ownership,
)
from app.utils import user_lookup
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.unit.services.principal_lifecycle.support import FakeKv

logger = logging.getLogger("fresh-org-first-call-it")


async def first_calls_after_signup(graph: Any, org_id: str, *, events_after_creates: bool = False) -> None:  # noqa: ANN401
    """Two knowledge-base creates by the new admin, straight after sign-up, then the sign-up events themselves.

    With ``events_after_creates`` both creates finish before any event is delivered, so the creates alone must write
    the user and their default, and the events must then add no second of either."""
    run = uuid.uuid4().hex[:10]
    user_id, email = f"uid-fresh-{run}", f"admin-{run}@example.com"
    live = {
        "/api/v1/org/internal": {"_id": org_id, "accountType": "business", "registeredName": f"Fresh {run}"},
        f"/api/v1/users/internal/{user_id}": {"_id": user_id, "orgId": org_id, "email": email, "fullName": "Fresh Admin"},
    }

    async def node(_config: object, asked_org: str, asked_user: str, path: str) -> dict | None:
        assert (asked_org, asked_user) == (org_id, user_id)
        return live.get(path)

    def worker() -> EntityEventService:
        """One connectors-service process; two of them write at once, as two replicas would."""
        container = MagicMock()
        container.connectors_map = {}
        container.data_store = AsyncMock()
        return EntityEventService(logger, graph, container)

    first, second = worker(), worker()
    kb = KnowledgeBaseService(logger, graph, MagicMock(), processor_for_kb=AsyncMock())
    org_event = {"orgId": org_id, "accountType": "business", "registeredName": f"Fresh {run}"}
    user_event = {"orgId": org_id, "userId": user_id, "email": email, "fullName": "Fresh Admin", "syncAction": "none"}

    async def events_arrive(events: EntityEventService) -> None:
        assert await events.process_event("orgCreated", dict(org_event))
        assert await events.process_event("userAdded", dict(user_event))

    with (
        patch("app.services.messaging.kafka.handlers.entity.fetch_own_identity", AsyncMock(side_effect=node)),
        patch("app.services.messaging.kafka.handlers.entity.notify_principals_changed", AsyncMock()),
        patch.dict(user_lookup._ensurer, {"caller_node": first.ensure_user}),
        bind(OrgContext(org_id, user_id, "user", "jwt", "t")),
    ):
        assert await graph.get_user_by_user_id(user_id=user_id, raise_on_error=True) is None
        assert await graph.get_document(org_id, CollectionNames.ORGS.value) is None

        creates = [kb.create_knowledge_base(user_id=user_id, org_id=org_id, name=f"First {i}") for i in range(2)]
        if events_after_creates:
            results = await asyncio.gather(*creates)
            await events_arrive(second)
            await events_arrive(first)
        else:
            # The admin's first two creates, the sign-up events on the other worker and a redelivery on this one, at once.
            *results, _, _ = await asyncio.gather(*creates, events_arrive(second), events_arrive(first))
        assert all(r.get("success") for r in results), results

        users = await graph.get_nodes_by_filters(CollectionNames.USERS.value, {"userId": user_id}, raise_on_error=True)
        assert len(users) == 1, users
        assert (users[0]["orgId"], users[0]["email"]) == (org_id, email)
        apps = await graph.get_nodes_by_filters(
            CollectionNames.APPS.value,
            {"createdBy": user_id, "orgId": org_id, "type": Connectors.KNOWLEDGE_BASE.value},
            raise_on_error=True,
        )
        assert sorted(a["name"] for a in apps) == ["First 0", "First 1", "Fresh Admin's Private"], apps
        listed = await kb.list_user_knowledge_bases(user_id=user_id, org_id=org_id, page=1, limit=100)
        assert {k["name"] for k in listed["knowledgeBases"]} == {"First 0", "First 1", "Fresh Admin's Private"}, listed


async def a_new_users_writers_race(graph: Any, org_id: str) -> None:  # noqa: ANN401
    """Four writers of one new user (two workers' events and redeliveries) at once, after the org exists: one user,
    one default knowledge base, reachable by that user."""
    run = uuid.uuid4().hex[:10]
    user_id, email = f"uid-race-{run}", f"race-{run}@example.com"
    workers = []
    for _ in range(2):
        container = MagicMock()
        container.connectors_map = {}
        container.data_store = AsyncMock()
        workers.append(EntityEventService(logger, graph, container))
    event = {"orgId": org_id, "userId": user_id, "email": email, "fullName": "Race", "syncAction": "none"}
    with (
        patch("app.services.messaging.kafka.handlers.entity.notify_principals_changed", AsyncMock()),
        bind(OrgContext(org_id, None, "job", "job:test", "t")),
    ):
        assert await workers[0].process_event("orgCreated", {"orgId": org_id, "accountType": "business", "registeredName": "Race"})
        assert await asyncio.gather(*(w.process_event("userAdded", dict(event)) for w in workers + workers)) == [True] * 4
        users = await graph.get_nodes_by_filters(CollectionNames.USERS.value, {"userId": user_id}, raise_on_error=True)
        assert len(users) == 1, users
        apps = await graph.get_nodes_by_filters(
            CollectionNames.APPS.value,
            {"createdBy": user_id, "orgId": org_id, "type": Connectors.KNOWLEDGE_BASE.value},
            raise_on_error=True,
        )
        assert [a["name"] for a in apps] == ["Race's Private"], apps
        user_key = users[0].get("id") or users[0].get("_key")
        assert await graph.get_user_kb_permission(apps[0].get("id") or apps[0].get("_key"), user_key) == "OWNER"


async def a_readded_user_keeps_one_node(graph: Any, org_id: str, *, older_random_key: bool) -> None:  # noqa: ANN401
    """A user whose address changed while they were away is re-added: the same node, under whatever key it has, with
    the new address and the knowledge base it already owned; no second node."""
    run = uuid.uuid4().hex[:10]
    user_id = f"uid-readd-{run}"
    old_email, new_email = f"old-{run}@example.com", f"new-{run}@example.com"
    container = MagicMock()
    container.connectors_map = {}
    container.data_store = AsyncMock()
    events = EntityEventService(logger, graph, container)
    event = {"orgId": org_id, "userId": user_id, "email": old_email, "fullName": "Readd", "syncAction": "none"}
    with (
        patch("app.services.messaging.kafka.handlers.entity.notify_principals_changed", AsyncMock()),
        bind(OrgContext(org_id, None, "job", "job:test", "t")),
    ):
        assert await events.process_event("orgCreated", {"orgId": org_id, "accountType": "business", "registeredName": "Readd"})
        if older_random_key:  # a user written before keys were derived from (org, userId)
            key = f"older-{run}"
            now = 1
            assert await graph.batch_upsert_nodes([{
                "id": key, "userId": user_id, "orgId": org_id, "email": old_email, "fullName": "Readd", "firstName": "",
                "middleName": "", "lastName": "", "designation": "", "businessPhones": [], "isActive": True, "kind": "human",
                "createdAtTimestamp": now, "updatedAtTimestamp": now,
            }], CollectionNames.USERS.value)
            await events._get_or_create_knowledge_base(key, user_id, org_id, name="Readd's Private")
        else:
            assert await events.process_event("userAdded", dict(event))
        (before,) = await graph.get_nodes_by_filters(CollectionNames.USERS.value, {"userId": user_id}, raise_on_error=True)
        key = before.get("id") or before.get("_key")
        (kb_before,) = await graph.get_nodes_by_filters(
            CollectionNames.APPS.value,
            {"createdBy": user_id, "orgId": org_id, "type": Connectors.KNOWLEDGE_BASE.value},
            raise_on_error=True,
        )

        assert await events.process_event("userAdded", {**event, "email": new_email})

        users = await graph.get_nodes_by_filters(CollectionNames.USERS.value, {"userId": user_id}, raise_on_error=True)
        assert [(u.get("id") or u.get("_key"), u["email"]) for u in users] == [(key, new_email)], users
        apps = await graph.get_nodes_by_filters(
            CollectionNames.APPS.value,
            {"createdBy": user_id, "orgId": org_id, "type": Connectors.KNOWLEDGE_BASE.value},
            raise_on_error=True,
        )
        kb_key = kb_before.get("id") or kb_before.get("_key")
        assert [(a.get("id") or a.get("_key"), a["name"]) for a in apps] == [(kb_key, "Readd's Private")], apps
        assert await graph.get_user_kb_permission(kb_key, key) == "OWNER"


def _worker(graph: Any) -> EntityEventService:  # noqa: ANN401
    container = MagicMock()
    container.connectors_map = {}
    container.data_store = AsyncMock()
    return EntityEventService(logger, graph, container)


async def a_first_request_after_add_and_delete_writes_nothing(graph: Any, org_id: str) -> None:  # noqa: ANN401
    """Node answered that the caller is live; before the first request wrote anything, their userAdded and userDeleted
    were consumed. The first request must not bring the deleted user back."""
    run = uuid.uuid4().hex[:10]
    user_id, email = f"uid-gone-{run}", f"gone-{run}@example.com"
    live = {
        "/api/v1/org/internal": {"_id": org_id, "accountType": "business", "registeredName": "Gone"},
        f"/api/v1/users/internal/{user_id}": {"_id": user_id, "orgId": org_id, "email": email, "fullName": "Gone"},
    }
    events = _worker(graph)

    async def node_then_events(_config: object, asked_org: str, asked_user: str, path: str) -> dict | None:
        answer = live.get(path)
        if path.startswith("/api/v1/users/internal/"):  # what is consumed while the request is in flight
            assert await events.process_event(
                "userAdded", {"orgId": org_id, "userId": user_id, "email": email, "fullName": "Gone", "syncAction": "none"},
            )
            (user,) = await graph.get_nodes_by_filters(CollectionNames.USERS.value, {"userId": user_id}, raise_on_error=True)
            await graph.batch_upsert_nodes(
                [{"id": user.get("id") or user.get("_key"), "isActive": False, "updatedAtTimestamp": 2}],
                CollectionNames.USERS.value,
            )
        return answer

    with (
        patch("app.services.messaging.kafka.handlers.entity.fetch_own_identity", AsyncMock(side_effect=node_then_events)),
        patch("app.services.messaging.kafka.handlers.entity.notify_principals_changed", AsyncMock()),
        bind(OrgContext(org_id, None, "job", "job:test", "t")),
    ):
        assert await events.process_event("orgCreated", {"orgId": org_id, "accountType": "business", "registeredName": "Gone"})
        assert await events.ensure_user(org_id, user_id) is False
        users = await graph.get_nodes_by_filters(CollectionNames.USERS.value, {"userId": user_id}, raise_on_error=True)
        assert [u.get("isActive") for u in users] == [False], users


async def a_removed_default_is_not_made_again_under_its_key(graph: Any, org_id: str) -> None:  # noqa: ANN401
    """A default knowledge base deleted with its row gone; cleanup queued for it is keyed by its id. A later userAdded
    makes a new default under a key of its own, which that cleanup cannot reach."""
    run = uuid.uuid4().hex[:10]
    user_id = f"uid-kb-{run}"
    events = _worker(graph)
    event = {"orgId": org_id, "userId": user_id, "email": f"kb-{run}@example.com", "fullName": "Kb", "syncAction": "none"}

    async def defaults() -> list[dict]:
        return await graph.get_nodes_by_filters(
            CollectionNames.APPS.value,
            {"createdBy": user_id, "orgId": org_id, "type": Connectors.KNOWLEDGE_BASE.value},
            raise_on_error=True,
        )

    with (
        patch("app.services.messaging.kafka.handlers.entity.notify_principals_changed", AsyncMock()),
        bind(OrgContext(org_id, None, "job", "job:test", "t")),
    ):
        assert await events.process_event("orgCreated", {"orgId": org_id, "accountType": "business", "registeredName": "Kb"})
        assert await events.process_event("userAdded", dict(event))
        (first,) = await defaults()
        first_key = first.get("id") or first.get("_key")
        (user,) = await graph.get_nodes_by_filters(CollectionNames.USERS.value, {"userId": user_id}, raise_on_error=True)
        user_key = user.get("id") or user.get("_key")
        # A collection of their own, which must not be taken for their default.
        sibling_key = f"sibling-{run}"
        assert await graph.batch_upsert_nodes([{
            "id": sibling_key, "createdBy": user_id, "orgId": org_id, "name": "Sibling",
            "type": Connectors.KNOWLEDGE_BASE.value, "appGroup": first["appGroup"], "authType": "NONE",
            "scope": first["scope"], "isActive": True, "isAgentActive": True, "isConfigured": True, "isAuthenticated": True,
            "vectorMembershipBackfilled": True, "hideConnector": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
        }], CollectionNames.APPS.value)
        await graph.delete_nodes_and_edges([first_key], CollectionNames.APPS.value)

        assert await events.process_event("userAdded", dict(event))
        keys = {kb.get("id") or kb.get("_key") for kb in await defaults()}
        (second_key,) = keys - {sibling_key}
        assert second_key not in (first_key, sibling_key)
        (user,) = await graph.get_nodes_by_filters(CollectionNames.USERS.value, {"userId": user_id}, raise_on_error=True)
        assert user.get("defaultKnowledgeBaseId") == second_key
        assert await graph.get_user_kb_permission(second_key, user_key) == "OWNER"


async def a_failed_default_write_is_made_by_the_redelivery(graph: Any, org_id: str) -> None:  # noqa: ANN401
    """The default's write fails once (the event is then delivered again): nothing of it stays, the user's name for
    their default included, and the redelivery makes exactly one, which the user names and owns."""
    run = uuid.uuid4().hex[:10]
    user_id = f"uid-retry-{run}"
    events = _worker(graph)
    event = {"orgId": org_id, "userId": user_id, "email": f"retry-{run}@example.com", "fullName": "Retry", "syncAction": "none"}
    upsert = graph.batch_upsert_nodes
    failures = {"left": 1}

    async def fails_once(nodes: list[dict], collection: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        if collection == CollectionNames.APPS.value and failures["left"]:
            failures["left"] -= 1
            raise RuntimeError("connection reset by peer")
        return await upsert(nodes, collection, *args, **kwargs)

    async def defaults() -> list[dict]:
        return await graph.get_nodes_by_filters(
            CollectionNames.APPS.value, {"createdBy": user_id, "orgId": org_id, "type": Connectors.KNOWLEDGE_BASE.value},
            raise_on_error=True,
        )

    with (
        patch("app.services.messaging.kafka.handlers.entity.notify_principals_changed", AsyncMock()),
        bind(OrgContext(org_id, None, "job", "job:test", "t")),
    ):
        assert await events.process_event("orgCreated", {"orgId": org_id, "accountType": "business", "registeredName": "Retry"})
        with patch.object(graph, "batch_upsert_nodes", fails_once), pytest.raises(RuntimeError, match="connection reset"):
            await events.process_event("userAdded", dict(event))
        (user,) = await graph.get_nodes_by_filters(CollectionNames.USERS.value, {"userId": user_id}, raise_on_error=True)
        assert (await defaults(), user.get("defaultKnowledgeBaseId")) == ([], None)

        assert await events.process_event("userAdded", dict(event))  # the redelivery
        (default,) = await defaults()
        key = default.get("id") or default.get("_key")
        (user,) = await graph.get_nodes_by_filters(CollectionNames.USERS.value, {"userId": user_id}, raise_on_error=True)
        assert user.get("defaultKnowledgeBaseId") == key
        assert await graph.get_user_kb_permission(key, user.get("id") or user.get("_key")) == "OWNER"


async def a_new_account_takes_nothing_of_a_removed_one(graph: Any, org_id: str) -> None:  # noqa: ANN401
    """An account is removed and another is made with its address: a user of its own, with none of the first one's
    collections, grants or teams. A user of that address in another org is not touched."""
    run = uuid.uuid4().hex[:10]
    first, second, email = f"uid-first-{run}", f"uid-second-{run}", f"again-{run}@example.com"
    other_org, stranger = uuid.uuid4().hex[:24], f"else-{run}"  # 24 hex digits: PostgreSQL refuses any other org id
    events = _worker(graph)
    users, apps, permission = CollectionNames.USERS.value, CollectionNames.APPS.value, CollectionNames.PERMISSION.value

    async def user(user_id: str) -> dict:
        (found,) = await graph.get_nodes_by_filters(users, {"userId": user_id}, raise_on_error=True)
        return found

    async def default_of(user_id: str) -> str:
        (kb,) = await graph.get_nodes_by_filters(
            apps, {"createdBy": user_id, "orgId": org_id, "type": Connectors.KNOWLEDGE_BASE.value}, raise_on_error=True,
        )
        return kb.get("id") or kb.get("_key")

    with bind(OrgContext(other_org, None, "job", "job:test", "t")):
        await graph.batch_upsert_nodes([{
            "id": stranger, "userId": f"uid-{stranger}", "orgId": other_org, "email": email, "fullName": "Else", "firstName": "",
            "middleName": "", "lastName": "", "designation": "", "businessPhones": [], "isActive": False, "kind": "human",
            "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
        }], users)
    with (
        patch("app.services.messaging.kafka.handlers.entity.notify_principals_changed", AsyncMock()),
        bind(OrgContext(org_id, None, "job", "job:test", "t")),
    ):
        event = {"orgId": org_id, "email": email, "fullName": "Again", "syncAction": "none"}
        assert await events.process_event("orgCreated", {"orgId": org_id, "accountType": "business", "registeredName": "Again"})
        assert await events.process_event("userAdded", {**event, "userId": first})
        old = await user(first)
        old_key = old.get("id") or old.get("_key")
        old_kb = await default_of(first)
        assert await graph.batch_upsert_nodes([{"id": old_key, "isActive": False, "updatedAtTimestamp": 2}], users)
        grants = {(e.get("_to") or f"{e['to_collection']}/{e['to_id']}", e["role"])
                  for e in await graph.get_edges_from_node(f"{users}/{old_key}", permission, raise_on_error=True)}

        assert await events.process_event("userAdded", {**event, "userId": second})

        new = await user(second)
        new_key = new.get("id") or new.get("_key")
        assert new_key != old_key and new["isActive"] is True and new["email"] == email
        old = await user(first)
        assert (old.get("id") or old.get("_key")) == old_key and old["isActive"] is False
        assert old["email"] == f"removed+{first}@removed.invalid"
        assert await default_of(second) != old_kb and await default_of(first) == old_kb
        assert await graph.get_user_kb_permission(old_kb, new_key) is None
        assert {(e.get("_to") or f"{e['to_collection']}/{e['to_id']}", e["role"])
                for e in await graph.get_edges_from_node(f"{users}/{old_key}", permission, raise_on_error=True)} == grants

    with bind(OrgContext(other_org, None, "job", "job:test", "t")):
        try:
            other = await graph.get_document(stranger, users, raise_on_error=True)
            assert (other["orgId"], other["userId"], other["email"], other["isActive"]) == (other_org, f"uid-{stranger}", email, False)
        finally:
            await graph.delete_nodes_and_edges([stranger], users)


async def an_address_changed_after_the_read_is_not_overwritten(graph: Any, org_id: str) -> None:  # noqa: ANN401
    """Both handlers that write a removed account's address, each overtaken between its read and its write: a new account
    with the address while the removed one is restored, and a late update while the address is given up."""
    run = uuid.uuid4().hex[:10]
    events, users = _worker(graph), CollectionNames.USERS.value
    ids = {name: f"uid-{name}-{run}" for name in ("restored", "same", "other")}

    async def user(user_id: str) -> dict:
        (found,) = await graph.get_nodes_by_filters(users, {"userId": user_id}, raise_on_error=True)
        return found

    def once_after(read: Any, wanted: str, then: Any) -> AsyncMock:  # noqa: ANN401
        pending = [then]

        async def overtaken(asked: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            found = await read(asked, *args, **kwargs)
            if asked == wanted and pending:
                await pending.pop()()
            return found

        return AsyncMock(side_effect=overtaken)

    with (
        patch("app.services.messaging.kafka.handlers.entity.notify_principals_changed", AsyncMock()),
        bind(OrgContext(org_id, None, "job", "job:test", "t")),
    ):
        assert await events.process_event("orgCreated", {"orgId": org_id, "accountType": "business", "registeredName": "Turns"})
        keys = {}
        for name, user_id in ids.items():
            event = {"orgId": org_id, "userId": user_id, "email": f"{name}-{run}@example.com", "fullName": name, "syncAction": "none"}
            assert await events.process_event("userAdded", event)
            found = await user(user_id)
            keys[name] = found.get("id") or found.get("_key")
            assert await graph.batch_upsert_nodes([{"id": keys[name], "isActive": False, "updatedAtTimestamp": 2}], users)

        def added(name: str) -> dict:
            return {"orgId": org_id, "userId": f"uid-new-{name}-{run}", "email": f"{name}-{run}@example.com", "fullName": "New",
                    "syncAction": "none"}

        async def restore() -> None:
            assert await graph.batch_upsert_nodes([{"id": keys["restored"], "isActive": True, "updatedAtTimestamp": 3}], users)

        with patch.object(graph, "get_document", once_after(graph.get_document, keys["restored"], restore)):
            assert await events.process_event("userAdded", added("restored"))
        kept = await user(ids["restored"])
        assert (kept["email"], kept["isActive"]) == (f"restored-{run}@example.com", True)
        new = await user(f"uid-new-restored-{run}")
        assert (new.get("id") or new.get("_key")) != keys["restored"]

        for name, late in (("same", f"same-{run}@example.com"), ("other", f"older-{run}@example.com")):
            async def release(name: str = name) -> None:
                assert await events.process_event("userAdded", added(name))

            with patch.object(graph, "get_user_by_user_id", once_after(graph.get_user_by_user_id, ids[name], release)):
                assert await events.process_event("userUpdated", {"orgId": org_id, "userId": ids[name], "email": late, "fullName": "Late"})
            old = await user(ids[name])
            assert (old["email"], old["isActive"], old["fullName"]) == (f"removed+{ids[name]}@removed.invalid", False, "Late")
            assert (await user(f"uid-new-{name}-{run}"))["email"] == f"{name}-{run}@example.com"


async def a_removed_owners_team_gets_the_heir_until_a_restore(graph: Any, org_id: str) -> None:  # noqa: ANN401
    """A team only the removed user owned gets the heir as owner; a restore puts it back as it was. The other team,
    which someone else owns too, does not change."""
    run = uuid.uuid4().hex[:10]
    users, teams, permission = CollectionNames.USERS.value, CollectionNames.TEAMS.value, CollectionNames.PERMISSION.value
    keys = {name: f"{name}-{run}" for name in ("gone", "heir", "other")}
    alone, shared = f"team-alone-{run}", f"team-shared-{run}"
    kv = FakeKv({})

    def edge(name: str, team: str, role: str) -> dict:
        return team_edge(keys[name], team, role, 1)

    async def role(name: str, team: str) -> str | None:
        return ((await graph.get_edge(keys[name], users, team, teams, permission, raise_on_error=True)) or {}).get("role")

    async def record(items: list[dict]) -> None:
        await record_handover(graph, kv, org_id, f"uid-{keys['gone']}", heir_user_id=f"uid-{keys['heir']}", heir_key=keys["heir"], items=items)

    with bind(OrgContext(org_id, None, "job", "job:test", "t")):
        await graph.batch_upsert_nodes([{
            "id": key, "userId": f"uid-{key}", "orgId": org_id, "email": f"{key}@example.com", "fullName": name, "firstName": "",
            "middleName": "", "lastName": "", "designation": "", "businessPhones": [], "isActive": name != "gone", "kind": "human",
            "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
        } for name, key in keys.items()], users)
        await graph.batch_upsert_nodes([{
            "id": team, "name": team, "orgId": org_id, "createdBy": keys["gone"], "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
        } for team in (alone, shared)], teams)
        try:
            await graph.batch_create_edges([
                edge("gone", alone, "OWNER"), edge("heir", alone, "READER"), edge("gone", shared, "OWNER"), edge("other", shared, "OWNER"),
            ], permission)
            person = {"user_key": keys["gone"], "user_id": f"uid-{keys['gone']}", "heir_user_id": f"uid-{keys['heir']}"}
            assert (await transfer_user_ownership(graph, org_id, **person, record=record)).teams == 1
            assert (await transfer_user_ownership(graph, org_id, **person, record=record)).teams == 0
            assert (await role("heir", alone), await role("heir", shared), await role("gone", alone)) == ("OWNER", None, "OWNER")

            # Nobody active but the heir owns it yet: the heir keeps it. The entry goes with the record, so it is read back first.
            kept = await kv.get_config(handover_key(org_id, person["user_id"]))
            assert await give_back_handover(graph, kv, org_id, person["user_id"], keys["gone"]) == 0
            assert await role("heir", alone) == "OWNER"

            await kv.set_config(handover_key(org_id, person["user_id"]), kept)
            await graph.update_node(keys["gone"], users, {"isActive": True})  # as the restore does before it gives back
            assert await give_back_handover(graph, kv, org_id, person["user_id"], keys["gone"]) == 1
            assert (await role("heir", alone), await role("gone", alone), await role("other", shared)) == ("READER", "OWNER", "OWNER")
        finally:
            await graph.delete_nodes_and_edges([alone, shared], teams)


async def an_heir_who_cannot_act_gets_nothing(graph: Any, org_id: str, state: dict[str, bool]) -> None:  # noqa: ANN401
    """The person chosen as heir was removed or switched off before the hand-over. Nothing moves and nothing is recorded, so
    the heir's own purge finds nothing of the first person, a restore finds everything, and a later heir gets it all."""
    run = uuid.uuid4().hex[:10]
    users, apps, teams, permission = (
        CollectionNames.USERS.value, CollectionNames.APPS.value, CollectionNames.TEAMS.value, CollectionNames.PERMISSION.value,
    )
    keys = {name: f"{name}-{run}" for name in ("gone", "heir", "next")}
    uid = {name: f"uid-{key}" for name, key in keys.items()}
    kb, team = f"kb-{run}", f"team-{run}"
    kv = FakeKv({})

    async def role(name: str, key: str, collection: str) -> str | None:
        return ((await graph.get_edge(keys[name], users, key, collection, permission, raise_on_error=True)) or {}).get("role")

    async def roles(name: str) -> tuple[str | None, str | None]:
        return await role(name, kb, apps), await role(name, team, teams)

    async def record(items: list[dict]) -> None:
        await record_handover(graph, kv, org_id, uid["gone"], heir_user_id=uid["heir"], heir_key=keys["heir"], items=items)

    with bind(OrgContext(org_id, None, "job", "job:test", "t")):
        await graph.batch_upsert_nodes([{
            "id": key, "userId": uid[name], "orgId": org_id, "email": f"{key}@example.com", "fullName": name, "firstName": "",
            "middleName": "", "lastName": "", "designation": "", "businessPhones": [], "isActive": name != "gone", "kind": "human",
            "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
        } for name, key in keys.items()], users)
        await graph.batch_upsert_nodes([{
            "id": kb, "name": "Plans", "type": Connectors.KNOWLEDGE_BASE.value, "orgId": org_id, "appGroup": "Local Storage",
            "scope": "personal", "isActive": True, "createdBy": uid["gone"], "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
        }], apps)
        await graph.batch_upsert_nodes([{
            "id": team, "name": team, "orgId": org_id, "createdBy": keys["gone"], "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
        }], teams)
        try:
            await graph.batch_create_edges([
                team_edge(keys["gone"], team, "OWNER", 1),
                {
                    "from_id": keys["gone"], "from_collection": users, "to_id": kb, "to_collection": apps, "type": "USER", "role": "OWNER",
                    "externalPermissionId": "", "createdAtTimestamp": 1, "updatedAtTimestamp": 1, "lastUpdatedTimestampAtSource": 1,
                },
            ], permission)
            # Written as the event of the removal, or of the switch-off, does.
            await graph.batch_upsert_nodes([{"id": keys["heir"], "orgId": org_id, "updatedAtTimestamp": 2, **state}], users)

            person = {"user_key": keys["gone"], "user_id": uid["gone"]}
            for _ in range(2):  # the event is delivered twice
                with pytest.raises(HeirNotActiveError):
                    await transfer_user_ownership(graph, org_id, **person, heir_user_id=uid["heir"], record=record)
            assert (await roles("gone"), await roles("heir"), kv.keys) == (("OWNER", "OWNER"), (None, None), {})
            assert (await graph.get_document(kb, apps, raise_on_error=True))["createdBy"] == uid["gone"]
            assert (await private_items(graph, org_id, uid["heir"], keys["heir"]))["kbs"][1] == []
            assert await give_back_handover(graph, kv, org_id, uid["gone"], keys["gone"]) == 0
            assert await roles("gone") == ("OWNER", "OWNER")

            moved = await transfer_user_ownership(graph, org_id, **person, heir_user_id=uid["next"])  # as the purge does
            assert (moved.kbs, moved.teams, await roles("next")) == (1, 1, ("OWNER", "OWNER"))
            assert (await graph.get_document(kb, apps, raise_on_error=True))["createdBy"] == uid["next"]
        finally:
            await graph.delete_nodes_and_edges([kb], apps)
            await graph.delete_nodes_and_edges([team], teams)


async def an_owner_removed_first_passes_the_files_on(graph: Any, org_id: str, only_shared: bool) -> None:  # noqa: ANN401
    """The owner of a project was removed, and that was handled, before the removal of the person whose files it has. That
    one was announced earlier and still names them. The files reach the project's next owner with the owner's own purge."""
    run = uuid.uuid4().hex[:10]
    users, apps, permission = CollectionNames.USERS.value, CollectionNames.APPS.value, CollectionNames.PERMISSION.value
    keys = {name: f"{name}-{run}" for name in ("gone", "owner", "next")}
    uid = {name: f"uid-{key}" for name, key in keys.items()}
    files = f"files-{run}"

    async def holds() -> tuple[str, list[str]]:
        """Who created the collection, and everyone with a role on it."""
        held = [n for n, key in keys.items() if await graph.get_edge(key, users, files, apps, permission, raise_on_error=True)]
        by = (await graph.get_document(files, apps, raise_on_error=True))["createdBy"]
        return next(n for n, u in uid.items() if u == by), held

    async def passes_on(name: str, owners: dict[str, str]) -> int:
        return (await transfer_user_ownership(
            graph, org_id, user_key=keys[name], user_id=uid[name], heir_user_id=uid["next"], only_shared=only_shared,
            project_owners=owners,
        )).kbs

    with bind(OrgContext(org_id, None, "job", "job:test", "t")):
        await graph.batch_upsert_nodes([{
            "id": key, "userId": uid[name], "orgId": org_id, "email": f"{key}@example.com", "fullName": name, "firstName": "",
            "middleName": "", "lastName": "", "designation": "", "businessPhones": [], "isActive": name == "next", "kind": "human",
            "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
        } for name, key in keys.items()], users)
        await graph.batch_upsert_nodes([{
            "id": files, "name": f"project:{run}", "type": Connectors.KNOWLEDGE_BASE.value, "orgId": org_id, "appGroup": "Local Storage",
            "scope": "personal", "isActive": True, "isHidden": True, "createdBy": uid["gone"],
            "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
        }], apps)
        try:
            await graph.batch_create_edges([{
                "from_id": keys["gone"], "from_collection": users, "to_id": files, "to_collection": apps, "type": "USER", "role": "OWNER",
                "externalPermissionId": "", "createdAtTimestamp": 1, "updatedAtTimestamp": 1, "lastUpdatedTimestampAtSource": 1,
            }], permission)
            assert (await passes_on("owner", {files: uid["next"]}), await holds()) == (0, ("gone", ["gone"]))
            assert (await passes_on("gone", {files: uid["owner"]}), await holds()) == (1, ("owner", ["owner"]))
            # The owner's purge: first what goes to others, then what is deleted.
            assert (await passes_on("owner", {files: uid["next"]}), await holds()) == (1, ("next", ["next"]))
            assert (await private_items(graph, org_id, uid["owner"], keys["owner"]))["kbs"][1] == []
        finally:
            await graph.delete_nodes_and_edges([files], apps)


# What a removed person's collection can be: a normal one; the hidden one of a project, made before the removal; and
# one the heir made, or was made an owner of, while the project was theirs.
GIVEN_BACK = ("collection", "project", "project, made by the heir", "project, made by an editor")


async def a_collection_given_back_leaves_the_heir_what_they_had(
    graph: Any, org_id: str, kind: str, role_before: str | None,  # noqa: ANN401
) -> None:
    """A removed user's collection passes to the heir and comes back with a restore, also when the service saved it in
    between. The heir then reads what their role from before lets them read (nothing without one): the collection, its old
    file and one added later. A stranger reads nothing at any time. The operator command does the same for what an
    earlier version left."""
    run = uuid.uuid4().hex[:10]
    users, apps, records = CollectionNames.USERS.value, CollectionNames.APPS.value, CollectionNames.RECORDS.value
    permission, membership = CollectionNames.PERMISSION.value, CollectionNames.USER_APP_RELATION.value
    keys = {name: f"{name}-{run}" for name in ("gone", "heir", "editor", "stranger")}
    uid = {name: f"uid-{key}" for name, key in keys.items()}
    kb, old, new = f"kb-{run}", f"old-{run}", f"new-{run}"
    kv = FakeKv({})
    hidden, later = kind != "collection", kind.startswith("project, ")
    creator = {"project, made by the heir": "heir", "project, made by an editor": "editor"}.get(kind, "gone")

    async def add_file(record_id: str) -> None:
        await graph.batch_upsert_nodes([{
            "id": record_id, "orgId": org_id, "recordName": record_id, "recordType": "FILE", "origin": "UPLOAD", "connectorName": "KB",
            "connectorId": kb, "externalRecordId": f"ext-{record_id}", "virtualRecordId": f"v-{record_id}", "mimeType": "application/pdf",
            "indexingStatus": "COMPLETED", "version": 1, "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
        }], records)
        edge = {"from_id": record_id, "from_collection": records, "to_id": kb, "to_collection": apps, "createdAtTimestamp": 1, "updatedAtTimestamp": 1}
        await graph.batch_create_edges([{**edge, "entityType": "KB"}], CollectionNames.BELONGS_TO.value)
        await graph.batch_create_edges([edge], CollectionNames.INHERIT_PERMISSIONS.value)

    def share(name: str, role: str) -> dict:
        return {
            "from_id": keys[name], "from_collection": users, "to_id": kb, "to_collection": apps, "type": "USER", "role": role,
            "externalPermissionId": "", "createdAtTimestamp": 1, "updatedAtTimestamp": 1, "lastUpdatedTimestampAtSource": 1,
        }

    async def make_collection() -> None:
        await graph.batch_upsert_nodes([{
            "id": kb, "name": "Plans", "type": Connectors.KNOWLEDGE_BASE.value, "orgId": org_id, "appGroup": "Local Storage", "scope": "personal",
            "isActive": True, "isHidden": hidden, "hideConnector": True, "createdBy": uid[creator], "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
        }], apps)
        owner = "heir" if later else "gone"
        shares = [share(owner, "OWNER"), share("editor", "WRITER")]
        if role_before and not later:
            shares.append(share("heir", role_before))
        await graph.batch_create_edges(shares, permission)
        await graph.ensure_app_membership(keys[creator], users, kb, is_external=False)
        await add_file(old)

    async def reads(name: str, files: list[str]) -> bool:
        """Whether the person reads the collection and all these files; every way of asking must agree."""
        gate = await graph.get_knowledge_hub_access_v3(keys[name], org_id)  # what a listing and All records may enter
        checked = await graph.check_access(keys[name], org_id, node_ids=[kb, *files], virtual_record_ids=[f"v-{f}" for f in files])
        # Search. A project's collection is searched only by name.
        found = await graph.get_accessible_virtual_record_ids(uid[name], org_id, {"kb": [kb]} if hidden else None, raise_on_error=True)
        opened = [f for f in files if await graph.check_record_access_with_details(uid[name], org_id, f) is not None]  # file and bytes
        answers = [
            kb in gate["gated_app_ids"], *(n in checked.node_ids for n in (kb, *files)), *(f"v-{f}" in checked.records_by_vrid for f in files),
            *(f"v-{f}" in found for f in files), *(f in opened for f in files),
            await graph.get_user_kb_permission(kb, keys[name], org_id=org_id) is not None,
        ]
        assert len(set(answers)) == 1, (name, answers)
        return answers[0]

    async def edge_of(name: str, edges: str) -> dict | None:
        return await graph.get_edge(keys[name], users, kb, apps, edges, raise_on_error=True)

    async def record(items: list[dict]) -> None:
        await record_handover(graph, kv, org_id, uid["gone"], heir_user_id=uid["heir"], heir_key=keys["heir"], items=items)

    with bind(OrgContext(org_id, None, "job", "job:test", "t")):
        await graph.batch_upsert_nodes([{
            "id": key, "userId": uid[name], "orgId": org_id, "email": f"{key}@example.com", "fullName": name, "firstName": "",
            "middleName": "", "lastName": "", "designation": "", "businessPhones": [], "isActive": True, "kind": "human",
            "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
        } for name, key in keys.items()], users)
        try:
            had = role_before is not None
            if not later:
                await make_collection()
                assert (await reads("gone", [old]), await reads("heir", [old]), await reads("stranger", [old])) == (True, had, False)
            person = {"user_key": keys["gone"], "user_id": uid["gone"], "heir_user_id": uid["heir"]}
            for moved in (0 if later else 1, 0):  # the event is delivered twice
                assert (await transfer_user_ownership(graph, org_id, **person, record=record)).kbs == moved
            if later:
                await make_collection()
            assert (await reads("heir", [old]), await reads("gone", [old]), await reads("stranger", [old])) == (True, False, False)
            assert await edge_of("gone", membership) is None
            await graph.update_node(kb, apps, {"updatedAtTimestamp": 2})  # a start or a sync of the service saves it

            projects = {"heir_user_id": uid["heir"], "returned": {kb: role_before}} if hidden else {}
            for came in (1, 0):  # delivered twice
                assert await give_back_handover(graph, kv, org_id, uid["gone"], keys["gone"], **projects) == came
            await add_file(new)

            files = [old, new]

            async def as_it_should_be() -> None:
                assert (await reads("gone", files), await reads("heir", files), await reads("stranger", files)) == (True, had, False)
                assert await reads("editor", files)
                assert ((await edge_of("heir", permission) or {}).get("role"), await edge_of("heir", membership)) == (role_before, None)
                assert (await edge_of("gone", permission) or {}).get("role") == "OWNER"

            await as_it_should_be()
            assert await edge_of("gone", membership), "the owner's membership does not depend on how often the event came"
            member = {"READER": "viewer", "WRITER": "editor"}.get(role_before or "")
            listed = read_projects(org_id, json.dumps({"org": org_id, "at": get_epoch_timestamp_in_ms() + 1000, "projects": [{
                "collection": kb, "owner": uid["gone"], "members": [{"type": "user", "id": uid["heir"], "role": member}] if member else [],
            }]})) if hidden else None

            # The operator command on what an earlier version left: the heir's membership beside whatever role they have.
            await graph.ensure_app_membership(keys["heir"], users, kb, is_external=False)
            for apply in (False, True):
                # Only the listing is asked: the collection's page wants a role, and so does search in some stores.
                assert kb in (await graph.get_knowledge_hub_access_v3(keys["heir"], org_id))["gated_app_ids"]
                result = await remove_leftover_memberships(graph, org_id, apply=apply, projects=listed)
                assert result["found"] == [{"collection": kb, "user": keys["heir"]}], result
            await as_it_should_be()
            assert (await remove_leftover_memberships(graph, org_id, apply=True, projects=listed))["found"] == []

            if hidden:
                # And on a project's collection that stayed with the heir.
                await graph.update_node(kb, apps, {"createdBy": uid["heir"], "updatedAtTimestamp": 3})
                await graph.batch_delete_edges([share("gone", "OWNER")], permission)
                await graph.batch_delete_edges([share("gone", "OWNER")], membership)
                await graph.batch_create_edges([share("heir", "OWNER")], permission)
                await graph.ensure_app_membership(keys["heir"], users, kb, is_external=False)
                for apply in (False, True):
                    assert (await reads("heir", files), await reads("gone", files)) == (True, False)
                    result = await remove_leftover_memberships(graph, org_id, apply=apply, projects=listed)
                    assert result["given_to_project_owner"] == [
                        {"collection": kb, "from": keys["heir"], "to": keys["gone"], "role": role_before},
                    ], result
                await as_it_should_be()
        finally:
            await graph.delete_nodes_and_edges([old, new], records)
            await graph.delete_nodes_and_edges([kb], apps)


async def a_collection_that_does_not_come_back_is_closed_to_the_restored_person(graph: Any, org_id: str) -> None:  # noqa: ANN401
    """A hand-over by an earlier version left the removed person a membership, and the heir renamed the collection. A
    restore takes the membership; one of what did come back stays, also when the event is delivered again."""
    run = uuid.uuid4().hex[:10]
    users, apps, membership = CollectionNames.USERS.value, CollectionNames.APPS.value, CollectionNames.USER_APP_RELATION.value
    gone, heir, kept, back = f"gone-{run}", f"heir-{run}", f"kept-{run}", f"back-{run}"
    kv = FakeKv({})

    async def record(items: list[dict]) -> None:
        await record_handover(graph, kv, org_id, f"uid-{gone}", heir_user_id=f"uid-{heir}", heir_key=heir, items=items)

    with bind(OrgContext(org_id, None, "job", "job:test", "t")):
        await graph.batch_upsert_nodes([{
            "id": key, "userId": f"uid-{key}", "orgId": org_id, "email": f"{key}@example.com", "fullName": key, "firstName": "",
            "middleName": "", "lastName": "", "designation": "", "businessPhones": [], "isActive": True, "kind": "human",
            "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
        } for key in (gone, heir)], users)
        await graph.batch_upsert_nodes([{
            "id": kb, "name": kb, "type": Connectors.KNOWLEDGE_BASE.value, "orgId": org_id, "appGroup": "Local Storage", "scope": "personal",
            "isActive": True, "createdBy": f"uid-{gone}", "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
        } for kb in (kept, back)], apps)
        try:
            moved = await transfer_user_ownership(
                graph, org_id, user_key=gone, user_id=f"uid-{gone}", heir_user_id=f"uid-{heir}", record=record,
            )
            assert moved.kbs == 2
            for kb in (kept, back):
                await graph.ensure_app_membership(gone, users, kb, is_external=False)
            await graph.update_node(kept, apps, {"name": "Mine now"})
            stored = dict(kv.keys)
            for came in (1, 0):
                assert await give_back_handover(graph, kv, org_id, f"uid-{gone}", gone) == came
                kv.keys.update(stored)
                gate = (await graph.get_knowledge_hub_access_v3(gone, org_id))["gated_app_ids"]
                assert (kept in gate, back in gate) == (False, True)
                assert await graph.get_edge(gone, users, kept, apps, membership, raise_on_error=True) is None
            assert kept in (await graph.get_knowledge_hub_access_v3(heir, org_id))["gated_app_ids"]
        finally:
            await graph.delete_nodes_and_edges([kept, back], apps)


async def a_service_account_of_a_used_name_gets_nothing(graph: Any, org_id: str, other_org: str) -> None:  # noqa: ANN401
    """The graph user of an earlier service account is still there with all it was given, at the very address the new
    account of its name has. The new account gets a graph user of its own and none of it; the earlier one and the other
    organisation's, live or deleted, stay as they are."""
    run = uuid.uuid4().hex[:10]
    address = f"svc-sync{run}-{org_id}@service.pipeshub.internal".lower()
    events = _worker(graph)

    async def user(user_id: str) -> dict:
        (found,) = await graph.get_nodes_by_filters(CollectionNames.USERS.value, {"userId": user_id}, raise_on_error=True)
        return found

    def key_of(node: dict) -> str:
        return node.get("id") or node.get("_key")

    async def added(org: str, user_id: str, email: str, **extra: Any) -> str:  # noqa: ANN401
        assert await events.process_event(
            "userAdded", {"orgId": org, "userId": user_id, "email": email, "fullName": user_id, "syncAction": "none", **extra},
        )
        return key_of(await user(user_id))

    async def org_with_an_account(org: str, name: str) -> tuple[str, str, str]:
        """A person's collection shared with a service account at `address`: the collection, the account and its key."""
        assert await events.process_event("orgCreated", {"orgId": org, "accountType": "business", "registeredName": name})
        owner = f"uid-{name}-{run}"
        await added(org, owner, f"{owner}@example.com")
        (kb,) = await graph.get_nodes_by_filters(
            CollectionNames.APPS.value,
            {"createdBy": owner, "orgId": org, "type": Connectors.KNOWLEDGE_BASE.value},
            raise_on_error=True,
        )
        account = f"sa-{name}-{run}"
        key = await added(org, account, address, kind="service")
        await graph.batch_create_edges([{
            "from_id": key, "from_collection": CollectionNames.USERS.value,
            "to_id": key_of(kb), "to_collection": CollectionNames.APPS.value,
            "externalPermissionId": "", "type": "USER", "role": "WRITER",
            "createdAtTimestamp": 1, "updatedAtTimestamp": 1, "lastUpdatedTimestampAtSource": 1,
        }], CollectionNames.PERMISSION.value)
        assert await graph.get_user_kb_permission(key_of(kb), key) == "WRITER"
        return key_of(kb), account, key

    async def state(kb: str, account: str, key: str) -> tuple:
        node = await user(account)
        return key_of(node), node["email"], node["orgId"], node.get("isActive"), await graph.get_user_kb_permission(kb, key)

    def in_org(org: str) -> Any:  # noqa: ANN401
        return bind(OrgContext(org, None, "job", "job:test", "t"))

    with patch("app.services.messaging.kafka.handlers.entity.notify_principals_changed", AsyncMock()):
        with in_org(other_org):
            theirs = await org_with_an_account(other_org, "theirs")
            their_state = await state(*theirs)
        with in_org(org_id):
            kb, account, old_key = await org_with_an_account(org_id, "ours")

        for round_, active in enumerate((True, False)):
            for org, key in ((org_id, old_key), (other_org, theirs[2])):
                with in_org(org):
                    await graph.batch_upsert_nodes(
                        [{"id": key, "isActive": active, "updatedAtTimestamp": 2}], CollectionNames.USERS.value,
                    )
            with in_org(org_id):
                old_state = await state(kb, account, old_key)
                new_key = await added(org_id, f"sa-new{round_}-{run}", address, kind="service")
                node = await user(f"sa-new{round_}-{run}")
                assert (node["orgId"], node["email"], node["kind"], node["isActive"]) == (org_id, address, "service", True)
                assert new_key not in (old_key, theirs[2])
                assert await graph.get_user_kb_permission(kb, new_key) is None
                assert await graph.get_user_kb_permission(theirs[0], new_key) is None
                assert await state(kb, account, old_key) == old_state
                # Delivered again: still the same graph user, still nothing of the old one's.
                assert await added(org_id, f"sa-new{round_}-{run}", address, kind="service") == new_key
                assert await graph.get_user_kb_permission(kb, new_key) is None
            with in_org(other_org):
                assert await graph.get_user_kb_permission(theirs[0], new_key) is None
                assert await state(*theirs) == (*their_state[:3], active, their_state[4])
