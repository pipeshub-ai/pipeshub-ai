"""``toolsetCredentialOrphans``: sign-ins whose user or agent is gone."""

from __future__ import annotations

from typing import Any

import pytest

from app.config.constants.arangodb import CollectionNames as C
from app.core.org_context import current_org_id
from app.services.janitor.tasks.toolset_credential_orphans import (
    ToolsetCredentialOrphansTask,
)
from tests.unit.services.janitor.support import DAY, NOW, FakeGraph, make_ctx

INSTANCE = "11111111-2222-3333-4444-555555555555"
LIVE_USER = "a" * 24
GONE_USER = "b" * 24
DELETED_USER = "c" * 24
ODD_KEY_USER = "d" * 24
LIVE_AGENT = "aaaaaaaa-0000-0000-0000-000000000001"
GONE_AGENT = "aaaaaaaa-0000-0000-0000-000000000002"


class Store:
    def __init__(self, values: dict[str, Any]) -> None:
        self.values = values

    async def list_keys_in_directory(self, prefix: str) -> list[str]:
        return [k for k in self.values if k.startswith(prefix)]

    async def get_config(self, key: str, default: object = None, use_cache: bool = True) -> object:
        return self.values.get(key, default)

    async def delete_config(self, key: str) -> bool:
        return self.values.pop(key, None) is not None


def _key(owner: str, instance: str = INSTANCE) -> str:
    return f"/services/toolsets/{instance}/{owner}"


@pytest.fixture(autouse=True)
def _no_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.agents.toolset_store._refresh_service", lambda: None)


def _graph() -> FakeGraph:
    graph = FakeGraph()
    graph.put(C.USERS.value, "u1", userId=LIVE_USER, orgId="org-a")
    graph.put(C.USERS.value, "u3", userId=DELETED_USER, orgId="org-a", isDeleted=True)
    graph.put(C.AGENT_INSTANCES.value, LIVE_AGENT, orgId="org-a")
    return graph


def _store(updated_at: int = NOW - 60 * DAY) -> Store:
    old = {"updatedAt": updated_at}
    return Store({
        _key(LIVE_USER): old,
        _key(GONE_USER): old,
        _key(DELETED_USER): old,
        _key(LIVE_AGENT): old,
        _key(GONE_AGENT): old,
        f"/services/toolsets/{GONE_USER}/jira": old,
        _key(ODD_KEY_USER, instance="not-a-uuid"): old,
    })


async def test_only_owners_that_are_gone_lose_their_sign_ins() -> None:
    store = _store()

    result = await ToolsetCredentialOrphansTask().run_batch(make_ctx(_graph(), config=store))

    assert result.deleted == 3
    assert set(store.values) == {
        _key(LIVE_USER), _key(LIVE_AGENT), f"/services/toolsets/{GONE_USER}/jira", _key(ODD_KEY_USER, instance="not-a-uuid"),
    }


async def test_dry_run_deletes_nothing() -> None:
    store = _store()

    result = await ToolsetCredentialOrphansTask().run_batch(make_ctx(_graph(), config=store, dry_run=True))

    assert result.deleted == 3 and len(store.values) == 7


async def test_recent_sign_ins_are_kept() -> None:
    store = _store(updated_at=NOW - DAY)

    result = await ToolsetCredentialOrphansTask().run_batch(make_ctx(_graph(), config=store))

    assert result.deleted == 0 and len(store.values) == 7


async def test_a_graph_error_deletes_nothing() -> None:
    graph = _graph()
    graph.fail_on.add("get_nodes_by_filters")
    store = _store()

    result = await ToolsetCredentialOrphansTask().run_batch(make_ctx(graph, config=store))

    assert result.deleted == 0 and result.failed > 0 and len(store.values) == 7


async def test_no_orgs_deletes_nothing() -> None:
    store = _store()

    result = await ToolsetCredentialOrphansTask().run_batch(make_ctx(FakeGraph(orgs=[]), config=store))

    assert result.deleted == 0 and len(store.values) == 7


async def test_a_switched_off_user_keeps_their_sign_ins() -> None:
    graph = _graph()
    graph.put(C.USERS.value, "u4", userId=GONE_USER, orgId="org-a", isActive=False)
    store = _store()

    await ToolsetCredentialOrphansTask().run_batch(make_ctx(graph, config=store))

    assert _key(GONE_USER) in store.values


async def test_owners_past_one_batch_are_reached_from_the_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.services.janitor.tasks.toolset_credential_orphans.MAX_OWNERS", 2)
    store = _store()
    task = ToolsetCredentialOrphansTask()

    first = await task.run_batch(make_ctx(_graph(), config=store))
    assert first.more is True and first.processed == 2
    second = await task.run_batch(make_ctx(_graph(), config=store, cursor=first.cursor))
    third = await task.run_batch(make_ctx(_graph(), config=store, cursor=second.cursor))

    assert third.more is False and third.cursor == {}
    assert first.processed + second.processed + third.processed == 5
    assert set(store.values) == {
        _key(LIVE_USER), _key(LIVE_AGENT), f"/services/toolsets/{GONE_USER}/jira", _key(ODD_KEY_USER, instance="not-a-uuid"),
    }


class OrgScopedGraph(FakeGraph):
    """Reads as on PostgreSQL: only the bound org's nodes are visible."""

    async def get_nodes_by_filters(self, collection: str, filters: dict, *args: object, **kwargs: object) -> list[dict]:
        found = await super().get_nodes_by_filters(collection, filters, raise_on_error=True)
        return [n for n in found if n.get("orgId") == current_org_id()]

    async def get_document(self, key: str, coll: str, transaction: str | None = None, *, raise_on_error: bool = False) -> dict | None:
        doc = await super().get_document(key, coll)
        return doc if doc and doc.get("orgId") == current_org_id() else None


async def test_an_owner_seen_only_from_its_own_org_is_never_taken_as_gone() -> None:
    graph = OrgScopedGraph(orgs=["org-a", "org-b"])
    graph.put(C.USERS.value, "u1", userId=LIVE_USER, orgId="org-b")
    graph.put(C.AGENT_INSTANCES.value, LIVE_AGENT, orgId="org-b")
    store = Store({_key(LIVE_USER): {"updatedAt": NOW - 60 * DAY}, _key(LIVE_AGENT): {"updatedAt": NOW - 60 * DAY},
                   _key(GONE_USER): {"updatedAt": NOW - 60 * DAY}})

    result = await ToolsetCredentialOrphansTask().run_batch(make_ctx(graph, config=store))

    assert result.deleted == 1 and set(store.values) == {_key(LIVE_USER), _key(LIVE_AGENT)}
