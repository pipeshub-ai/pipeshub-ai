"""Provenance on the chat access check never tells a viewer more than the records they may read.

Each case is an oracle: the answer in a world with records the viewer cannot read must equal the answer in the same
world with those records deleted. The stores filter by org as the real ones do; the reader check is main's
``readable_for_reader`` over the world's ``check_access``.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.api.routes import chatbot
from app.api.routes.chatbot import check_viewer_record_access
from app.services.graph_db.interface.graph_db_provider import AccessCheck
from tests.support.loop_clock import virtual_loop_time

if TYPE_CHECKING:
    from collections.abc import Iterable

ORG = "org-1"
OTHER_ORG = "org-2"
VIEWER = {"orgId": ORG, "userId": "viewer"}


@dataclass
class Rec:
    org: str
    readers: frozenset[str]
    trail: list[str]
    author: str
    vrid: str = ""


@dataclass
class World:
    records: dict[str, Rec]
    # (userId, org) -> user node: a person in two orgs has one user in each.
    users: dict[tuple[str, str], dict[str, Any]] = field(default_factory=lambda: {
        ("viewer", ORG): {"_key": "vk-1", "orgId": ORG},
        ("viewer", OTHER_ORG): {"_key": "vk-2", "orgId": OTHER_ORG},
    })

    def without(self, ids: Iterable[str]) -> World:
        gone = set(ids)
        return World({r: rec for r, rec in self.records.items() if r not in gone}, dict(self.users))

    def unreadable_by(self, user_key: str) -> list[str]:
        return [r for r, rec in self.records.items() if rec.org != ORG or user_key not in rec.readers]

    def graph(self) -> AsyncMock:
        g = AsyncMock()

        async def user(user_id: str, *, raise_on_error: bool = False, org_id: str | None = None) -> dict | None:
            # Read without an org, a store may answer any of the person's users: here the other org's.
            return self.users.get((user_id, org_id or OTHER_ORG))

        async def check_access(user_key: str, org_id: str, *, node_ids=(), access=None, **_k) -> AccessCheck:
            ok = {n for n in node_ids
                  if (rec := self.records.get(n)) and rec.org == org_id and user_key in rec.readers}
            return AccessCheck(node_ids=frozenset(ok), names={n: f"name-{n}" for n in ok})

        async def nodes_in(collection: str, fld: str, ids: list[str], **_k) -> list[dict]:
            return [{"id": i, "isDeleted": False} for i in ids if i in self.records and collection == "records"]

        async def by_ids(ids: list[str], org_id: str) -> list[dict]:
            return [{"_key": i, "orgId": org_id, "connectorId": "app-1"} for i in ids
                    if (rec := self.records.get(i)) and rec.org == org_id]

        async def people(ids: list[str], org_id: str, **_k) -> dict:
            return {i: {"author": {"id": f"u-{self.records[i].author}", "collection": "users",
                                   "name": self.records[i].author}, "lastModifiedBy": None}
                    for i in ids if i in self.records and self.records[i].org == org_id}

        g.get_user_by_user_id = AsyncMock(side_effect=user)
        g.get_knowledge_hub_access_v3 = AsyncMock(return_value={})
        g.check_access = AsyncMock(side_effect=check_access)
        g.get_nodes_by_field_in = AsyncMock(side_effect=nodes_in)
        g.get_records_by_record_ids = AsyncMock(side_effect=by_ids)
        g.get_records_people_summary = AsyncMock(side_effect=people)
        return g

    async def trails(self, ids, *, org_id: str, **_k) -> dict:
        return {i: [{"id": f"{i}-{n}", "type": "record", "name": n} for n in self.records[i].trail]
                for i in ids if i in self.records and self.records[i].org == org_id}


def _request(body: dict) -> MagicMock:
    request = MagicMock()
    request.json = AsyncMock(return_value=body)
    return request


async def _ask(world: World, ids: list[str]) -> dict:
    with patch("app.modules.retrieval.result_provenance.resolve_ancestor_trails", AsyncMock(side_effect=world.trails)):
        out = await check_viewer_record_access(
            _request({"recordIds": ids, "include": ["provenance"]}), world.graph(), VIEWER)
    out.pop("validUntil")
    # Not compared: main says a gone id apart from one the viewer may not open (`deleted`), by design.
    out.pop("deleted")
    return out


def _world() -> World:
    return World({
        "rec-ok": Rec(ORG, frozenset({"vk-1"}), ["Drive", "Plans"], "Priya Rao", vrid="v-1"),
        # Smaller id, same virtual record, same org, not readable: the readable copy decides, alone.
        "rec-0": Rec(ORG, frozenset(), ["Drive", "Board only"], "Hidden Person", vrid="v-1"),
        # Another org's record the viewer's other user can read.
        "rec-x": Rec(OTHER_ORG, frozenset({"vk-2"}), ["Their drive"], "Other Org Person"),
    })


@pytest.mark.asyncio
async def test_unreadable_records_change_nothing_in_the_answer() -> None:
    world = _world()
    ids = ["rec-0", "rec-ok", "rec-x"]
    seen = await _ask(world, ids)
    assert seen == await _ask(world.without(world.unreadable_by("vk-1")), ids)
    assert seen["accessible"] == ["rec-ok"]
    assert seen["provenance"]["rec-ok"]["location"] == ["Drive", "Plans"]
    assert seen["provenance"]["rec-ok"]["author"]["name"] == "Priya Rao"
    for leaked in ("Board only", "Hidden Person", "Their drive", "Other Org Person", "rec-0", "rec-x"):
        assert leaked not in str(seen["provenance"])


@pytest.mark.asyncio
async def test_an_other_org_record_the_viewers_other_user_reads_gets_nothing() -> None:
    world = _world()
    seen = await _ask(world, ["rec-x"])
    assert seen == await _ask(world.without(["rec-x"]), ["rec-x"])
    assert seen["accessible"] == [] and seen["provenance"] == {}


@pytest.mark.asyncio
async def test_a_copy_sharing_a_virtual_record_is_judged_alone() -> None:
    world = _world()
    seen = await _ask(world, ["rec-0", "rec-ok"])
    assert seen == await _ask(world.without(["rec-0"]), ["rec-0", "rec-ok"])
    assert list(seen["provenance"]) == ["rec-ok"]


@pytest.mark.asyncio
async def test_a_removed_viewer_gets_no_answer_and_no_provenance_read() -> None:
    world = _world()
    world.users[("viewer", ORG)] = {"_key": "vk-1", "orgId": ORG, "isActive": False}
    graph = world.graph()
    with pytest.raises(HTTPException) as err:
        await check_viewer_record_access(_request({"recordIds": ["rec-ok"], "include": ["provenance"]}), graph, VIEWER)
    assert err.value.status_code == 403
    graph.get_records_by_record_ids.assert_not_awaited()
    graph.get_records_people_summary.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_slow_provenance_read_is_dropped_within_the_budget_and_the_answer_stands(monkeypatch: pytest.MonkeyPatch) -> None:
    virtual_loop_time(monkeypatch)
    loop = asyncio.get_running_loop()
    world = _world()

    async def slow(*_a: Any, **_k: Any) -> dict:  # noqa: ANN401
        await asyncio.sleep(5)
        return {"rec-ok": {"location": ["late"]}}

    started = loop.time()
    with patch.object(chatbot, "RECORD_ACCESS_BUDGET_SECONDS", 0.3), patch.object(chatbot, "read_provenance", slow):
        out = await check_viewer_record_access(
            _request({"recordIds": ["rec-ok"], "include": ["provenance"]}), world.graph(), VIEWER)
    assert loop.time() - started < 1.5
    assert out["accessible"] == ["rec-ok"] and out["names"] == {"rec-ok": "name-rec-ok"}
    assert out["provenance"] == {}


@pytest.mark.asyncio
async def test_the_provenance_read_gets_only_what_the_access_check_left_of_the_budget() -> None:
    """0.25 s of a 0.3 s budget goes to the check: a 0.2 s provenance read, which the whole budget would fit, is dropped."""
    world = _world()
    graph = world.graph()
    real_check = graph.check_access.side_effect

    async def slow_check(*a: Any, **k: Any) -> AccessCheck:  # noqa: ANN401
        await asyncio.sleep(0.25)
        return await real_check(*a, **k)

    async def provenance(*_a: Any, **_k: Any) -> dict:  # noqa: ANN401
        await asyncio.sleep(0.2)
        return {"rec-ok": {"location": ["late"]}}

    graph.check_access = AsyncMock(side_effect=slow_check)
    with patch.object(chatbot, "RECORD_ACCESS_BUDGET_SECONDS", 0.3), \
            patch.object(chatbot, "_viewer_provenance", provenance):
        out = await check_viewer_record_access(
            _request({"recordIds": ["rec-ok"], "include": ["provenance"]}), graph, VIEWER)
    assert out["accessible"] == ["rec-ok"] and out["provenance"] == {}


async def _timed_ask(monkeypatch: pytest.MonkeyPatch, body: dict, provenance_seconds: float) -> tuple[dict, float]:
    """The route with an access check of 0.1 s and a provenance read of ``provenance_seconds``, on a loop clock the test
    controls (the route times itself on the loop's clock)."""
    virtual_loop_time(monkeypatch)
    loop = asyncio.get_running_loop()
    world = _world()
    graph = world.graph()
    real_check = graph.check_access.side_effect

    async def check(*a: Any, **k: Any) -> AccessCheck:  # noqa: ANN401
        await asyncio.sleep(0.1)
        return await real_check(*a, **k)

    async def provenance(*_a: Any, **_k: Any) -> dict:  # noqa: ANN401
        await asyncio.sleep(provenance_seconds)
        return {"rec-ok": {"location": ["Drive"]}}

    graph.check_access = AsyncMock(side_effect=check)
    started = loop.time()
    with patch.object(chatbot, "_viewer_provenance", provenance):
        out = await check_viewer_record_access(_request(body), graph, VIEWER)
    return out, loop.time() - started


@pytest.mark.asyncio
async def test_provenance_never_holds_the_answer_past_the_callers_answer_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """The caller (Node) gives up at its read deadline: a 2 s provenance read must not take the answer past the
    answer time it sent, and the verdict stands without provenance."""
    out, took = await _timed_ask(monkeypatch, {"recordIds": ["rec-ok"], "include": ["provenance"], "answerWithinMs": 400}, 2.0)
    assert took < 0.9, took
    assert out["accessible"] == ["rec-ok"] and out["names"] == {"rec-ok": "name-rec-ok"}
    assert out["provenance"] == {}


@pytest.mark.asyncio
async def test_without_an_answer_time_provenance_adds_at_most_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    out, took = await _timed_ask(monkeypatch, {"recordIds": ["rec-ok"], "include": ["provenance"]}, 2.0)
    assert took < 0.1 + chatbot.PROVENANCE_DEFAULT_SECONDS + 0.4, took
    assert out["accessible"] == ["rec-ok"] and out["provenance"] == {}


@pytest.mark.asyncio
async def test_provenance_inside_the_answer_time_is_answered(monkeypatch: pytest.MonkeyPatch) -> None:
    out, _ = await _timed_ask(monkeypatch, {"recordIds": ["rec-ok"], "include": ["provenance"], "answerWithinMs": 2000}, 0.05)
    assert out["accessible"] == ["rec-ok"] and out["provenance"] == {"rec-ok": {"location": ["Drive"]}}
