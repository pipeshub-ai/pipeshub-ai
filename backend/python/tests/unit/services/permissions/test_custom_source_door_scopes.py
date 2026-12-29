"""The scope cache and a custom source's door: an entry that holds one is used only while the person node answers the door it
was read under, without any bump; nothing more is read for anyone else."""

from __future__ import annotations

import fakeredis
import pytest

from app.services.permissions import (
    Principal,
    ViewerScopeResolver,
    ViewerScopes,
    ViewerScopeService,
    ViewerScopesUnavailable,
)
from app.services.permissions.adapters.graph import GraphPrincipalView
from app.services.permissions.cache import ViewerScopeCache
from app.services.permissions.fakes import InMemoryHierarchyView, InMemoryPrincipalView
from app.services.permissions.ports import AppFacts

ORG, USER, APP, OTHER = "org-1", "node-1", "source", "drive"
TOKENS = frozenset({"u:node-1"})


def _build(*, gated: frozenset[str] = frozenset({APP})):  # noqa: ANN202
    hierarchy = InMemoryHierarchyView(
        ORG, {APP: frozenset({"g1"}), OTHER: frozenset({"g2"})}, (),
        {APP: AppFacts(False, "Custom Source"), OTHER: AppFacts(False, "DRIVE")})
    principals = InMemoryPrincipalView({(ORG, USER): Principal(TOKENS, gated)}, {(ORG, USER): frozenset({"g1", "g2"})},
                                       doors={(ORG, USER): "account-1"})
    cache = ViewerScopeCache(lambda client=fakeredis.FakeAsyncRedis(decode_responses=True): client)
    return principals, ViewerScopeService(ViewerScopeResolver(hierarchy, principals), cache)


@pytest.mark.parametrize("door_now", ["account-2", ""], ids=["another-account", "closed"])
async def test_a_warm_entry_is_not_used_once_the_door_differs(door_now: str) -> None:
    principals, service = _build()
    assert (await service.resolve_now(ORG, USER)).readable_groups == {"g1"}
    assert (await service.scopes(ORG, USER)).door == "account-1"
    principals.doors[(ORG, USER)] = door_now
    if not door_now:      # the gate closes with the door
        principals.principals[(ORG, USER)] = Principal(TOKENS, frozenset())
    else:
        principals.admitted = {(ORG, USER): frozenset()}
    with pytest.raises(ViewerScopesUnavailable, match="miss"):
        await service.scopes(ORG, USER)
    await service.wait_for_fills()
    assert (await service.resolve_now(ORG, USER)).readable_groups == frozenset()


async def test_a_door_that_cannot_be_read_serves_nothing_cached() -> None:
    principals, service = _build()
    await service.resolve_now(ORG, USER)
    principals.failure = ViewerScopesUnavailable("graph_error")
    with pytest.raises(ViewerScopesUnavailable):
        await service.scopes(ORG, USER)


async def test_an_answer_gated_while_the_door_was_closing_is_not_kept() -> None:
    principals, service = _build()
    principals.doors.clear()      # the gate was read while open; the door is closed by the time it is read
    with pytest.raises(ViewerScopesUnavailable, match="door_moved"):
        await service.resolve_now(ORG, USER)


async def test_the_answer_is_made_of_what_the_node_carries_under_the_door_it_is_filed_under() -> None:
    """The node passes to the next account between the first read and the door: nothing of the earlier one stays."""
    principals, service = _build()
    read_door = principals.door

    async def passed_on(org_id: str, user_key: str) -> str:
        principals.principals[(ORG, USER)] = Principal(frozenset({"u:next"}), frozenset({APP}))
        principals.doors[(ORG, USER)] = "account-2"
        return await read_door(org_id, user_key)

    principals.door = passed_on
    held = await service.resolve_now(ORG, USER)
    assert (held.door, held.principal_tokens) == ("account-2", frozenset({"u:next"}))


async def test_an_entry_an_earlier_release_wrote_is_not_read() -> None:
    """It names no door, so nothing would look at the person node for it."""
    _, service = _build()
    cache = service._cache
    version = await cache.version(ORG)
    old = ViewerScopes(ORG, USER, gated_apps=frozenset({APP}), readable_groups=frozenset({"old"}), version=version)
    await cache._client().set(f"{cache.KEY_PREFIX}:vs:{ORG}:{USER}:{version}", old.to_json())
    with pytest.raises(ViewerScopesUnavailable, match="miss"):
        await service.scopes(ORG, USER)
    await service.wait_for_fills()
    assert (await service.scopes(ORG, USER)).readable_groups == {"g1"}


async def test_nothing_more_is_read_without_a_custom_source() -> None:
    principals, service = _build(gated=frozenset({OTHER}))
    await service.resolve_now(ORG, USER)
    assert (await service.scopes(ORG, USER)).door == ""
    assert principals.door_reads == 0


def test_the_door_is_kept_in_the_entry_and_an_old_entry_still_reads() -> None:
    held = ViewerScopes(ORG, USER, door="account-1", version=1)
    assert ViewerScopes.from_json(held.to_json()) == held
    plain = ViewerScopes(ORG, USER, version=1)
    assert '"door"' not in plain.to_json() and ViewerScopes.from_json(plain.to_json()) == plain


class _Nodes:
    """A person node read by key, and the store's own answer to "who is this account in this organisation"."""

    def __init__(self, member: dict | None) -> None:
        self.member, self.asked = member, []

    async def get_document(self, key: str, collection: str, **_: object) -> dict:
        return {"_key": key, "userId": "u", "pushOpenFor": "u", "pushOwnerAccount": "u", "pushOwnerLife": "1"}

    async def get_user_by_user_id(self, user_id: str, *, org_id: str, **_: object) -> dict | None:
        self.asked.append((user_id, org_id))
        return self.member


@pytest.mark.parametrize(("member", "opened"), [
    ({"_key": "k"}, True), ({"id": "k"}, True), (None, False), ({"_key": "somebody else"}, False)])
async def test_the_adapter_opens_only_the_node_the_store_gives_for_this_organisation(member, opened) -> None:
    nodes = _Nodes(member)
    door = await GraphPrincipalView(nodes).door("org-1", "k")
    assert bool(door) is opened and nodes.asked == [("u", "org-1")]
