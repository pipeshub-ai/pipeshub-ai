"""What one chat turn reads once (app.utils.turn_memo) on PostgreSQL, and that nothing it decides rests on it: access lost during the turn is refused at the next check."""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from app.utils import turn_memo

from .pg_support import statements
from .test_access import (
    APP,
    World,
    rec,
    w,  # noqa: F401  (the fixture)
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

pytestmark = pytest.mark.integration


async def _in_turn[T](fn: Callable[[], Awaitable[T]]) -> T:
    async def run() -> T:
        turn_memo.begin_turn()
        return await fn()
    return await asyncio.create_task(run())


async def _world(w: World) -> None:  # noqa: F811
    await w.nodes("users", {"_key": "u", "userId": "uid-u", "email": "u@x.test"})
    await w.nodes("apps", {"_key": APP, "type": "CONNECTOR", "isActive": True, "vectorMembershipBackfilled": True, "permissionModel": "APP_LEVEL"})
    await w.nodes("records", rec("r", virtualRecordId="v-r", accessRule="RESTRICTED", indexingStatus="COMPLETED"))
    await w.child(("apps", APP), ("records", "r"), inherits=False)


async def test_a_turn_reads_the_user_and_the_search_scope_once(w: World, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    await _world(w)

    async def turn() -> None:
        users = await asyncio.gather(*(w.p.get_user_by_user_id("uid-u", org_id=w.org) for _ in range(5)))
        users[0]["email"] = "edited"
        assert {u["email"] for u in users[1:]} == {"u@x.test"}
        scopes = [await w.p.get_accessible_containers("uid-u", w.org) for _ in range(3)]
        assert all(s.app_ids == {APP} for s in scopes)
        assert (await w.p.get_accessible_containers("uid-u", w.org, {"apps": ["elsewhere"]})).app_ids == frozenset()      # another scope is another answer
    for _ in range(2):      # nothing is left for the next turn
        with statements(monkeypatch) as seen:
            await _in_turn(turn)
        assert seen["graph.accessible_container_apps"] == 2, seen
        assert seen["graph.user_by_user_id"] == 3, seen      # the user, and once in each scope's own unit
    with statements(monkeypatch) as seen:      # outside a turn every read is live
        for _ in range(2):
            await w.p.get_user_by_user_id("uid-u", org_id=w.org)
    assert seen["graph.user_by_user_id"] == 2, seen


async def test_access_lost_during_the_turn_is_refused_though_the_scope_was_read_before(w: World) -> None:  # noqa: F811
    await _world(w)

    async def turn() -> None:
        assert (await w.p.get_accessible_containers("uid-u", w.org)).app_ids == {APP}
        assert await w.allowed("u", "r") == {"r"}
        assert await w.p.filter_accessible_virtual_record_ids(["v-r"], "uid-u", w.org)
        await w.p.delete_edge("u", "users", APP, "apps", "permission")
        assert (await w.p.get_accessible_containers("uid-u", w.org)).app_ids == {APP}      # still looked in,
        assert await w.allowed("u", "r") == set()                                          # and nothing comes out
        assert not await w.p.filter_accessible_virtual_record_ids(["v-r"], "uid-u", w.org)
    await _in_turn(turn)


async def test_a_user_who_is_not_there_yet_is_looked_up_again(w: World) -> None:  # noqa: F811
    async def turn() -> None:
        assert await w.p.get_user_by_user_id("uid-new", org_id=w.org) is None
        assert (await w.p.get_accessible_containers("uid-new", w.org)).fallback_reason == "user_not_found"
        await w.nodes("users", {"_key": "new", "userId": "uid-new"})
        assert (await w.p.get_user_by_user_id("uid-new", org_id=w.org))["id"] == "new"
        assert (await w.p.get_accessible_containers("uid-new", w.org)).fallback_reason is None
    await _in_turn(turn)
