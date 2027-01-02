"""``GET /search/people`` also lists the caller's org members (PPL-MEMBERS): after the caller and the people linked to
readable records, the org's other active members follow by name, marked ``linked`` false. A person who is not a member
is still listed only through a readable record, and no other org's member, service account or removed member is listed.

The lookup runs for real over the fake graph of ``people_lookup_fakes``.
"""
from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import Response

import app.edition_config  # noqa: F401  (the route modules load cleanly only after this)
from app.api.routes import entity_tools as et
from app.core.org_context import OrgContext, bind
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.retrieval.people_lookup import RECENT_NODE_READ, add_org_members
from tests.unit.api.routes.people_lookup_fakes import (
    ME_KEY,
    ORG,
    OTHER_ORG,
    USER,
    World,
    authored,
    graph_of,
    node,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

ADA = node(ME_KEY, "Ada Lovelace", "ada@acme.test")
PRIYA = node("u-priya", "Priya Shah", "priya@acme.test")
ZED = node("u-zed", "Zed Adams", "zed@acme.test")
BOB = node("u-bob", "Bob Stone", "bob@acme.test")
LENA = node("p-lena", "Lena Berg", "lena@outside.test")
PRIS = node("p-pris", "Priscilla Hunt", "pris@outside.test")


@pytest.fixture(autouse=True)
def _signed_in() -> Iterator[None]:
    with bind(OrgContext(ORG, USER, "user", "jwt", "req-1")):
        yield


async def _call(world: World, *, graph: MagicMock | None = None, user: dict | None = None,
                **params: object) -> list[dict]:
    graph = graph or graph_of(world)
    state = {"filters": {}, "graph_provider": graph, "org_id": ORG, "user_id": USER}
    with patch.object(et, "_entity_state", AsyncMock(return_value=state)):
        request = MagicMock()
        request.state.user = user or {"orgId": ORG, "userId": USER, "email": "ada@acme.test"}
        request.app.container.logger.return_value = MagicMock()
        args = {"q": "", "agentKey": None, "role": "author", "limit": 20, "connectorIds": None, "members": True, **params}
        return [p.model_dump() for p in await et.search_people(request, Response(), graph_provider=graph, **args)]


def _row(n: dict, *, linked: bool, me: bool = False) -> dict:
    return {"id": n["id"], "name": n["fullName"], "isCurrentUser": me, "linked": linked}


async def test_empty_name_lists_linked_people_then_every_other_member_by_name() -> None:
    world = World(users=[ADA, ZED, PRIYA, BOB], people=[LENA, PRIS],
                  links={"u-priya": authored("a1"), "p-lena": authored("a2"), "p-pris": authored("x9")},
                  readable={"a1", "a2"}, record_ts={"a1": 2, "a2": 1})
    assert await _call(world) == [
        _row(ADA, linked=True, me=True), _row(PRIYA, linked=True), _row(LENA, linked=True),
        # Members with nothing readable follow by name; Priscilla (not a member, only an unreadable record) never does.
        _row(BOB, linked=False), _row(ZED, linked=False),
    ]


async def test_a_typed_name_lists_the_members_it_names_but_never_an_unreadable_outsider() -> None:
    world = World(users=[ADA, PRIYA, BOB], people=[PRIS], links={"p-pris": authored("x9")}, readable=set())
    assert await _call(world, q="pri") == [_row(PRIYA, linked=False)]
    assert await _call(world, q="priya shah") == [_row(PRIYA, linked=False)]
    assert await _call(world, q="priscilla") == []
    assert await _call(world, q="nobody") == []


async def test_a_linked_member_is_listed_once() -> None:
    world = World(users=[ADA, PRIYA], links={"u-priya": authored("a1")}, readable={"a1"})
    assert await _call(world, q="priya") == [_row(PRIYA, linked=True)]


async def test_the_caller_without_records_is_listed_once_under_a_typed_name() -> None:
    world = World(users=[ADA, BOB])
    assert await _call(world, q="ada") == [_row(ADA, linked=False, me=True)]


async def test_limit_counts_the_whole_list_linked_first() -> None:
    world = World(users=[ADA, PRIYA, BOB, ZED], links={"u-priya": authored("a1")}, readable={"a1"})
    assert [p["id"] for p in await _call(world, limit=3)] == [ME_KEY, "u-priya", "u-bob"]


async def test_reads_only_the_callers_org_and_judges_liveness_itself() -> None:
    graph = graph_of(World(users=[ADA]))
    await _call(World(users=[ADA]), graph=graph)
    graph.get_users.assert_awaited_once_with(ORG, active=False, raise_on_error=True)


@pytest.mark.parametrize("doc", [
    {"_key": "u-svc", "orgId": ORG, "fullName": "Sync Bot", "email": "bot@acme.test", "kind": "service"},
    {"_key": "u-svc", "orgId": ORG, "fullName": "Sync Bot", "email": "bot@service.pipeshub.internal"},
    {"_key": "u-far", "orgId": OTHER_ORG, "fullName": "Far Away", "email": "far@other.test"},
    {"_key": "u-far2", "orgId": OTHER_ORG, "fullName": "Far Too", "email": "far2@acme.test"},
    {"_key": "", "orgId": ORG, "fullName": "No Id"},
    {"_key": "u-blank", "orgId": ORG, "fullName": " ", "email": ""},
])
async def test_never_lists_a_service_account_another_orgs_user_or_a_nameless_node(doc: dict) -> None:
    graph = MagicMock()
    graph.get_users = AsyncMock(return_value=[doc])
    assert await add_org_members(graph, ORG, [], q="", limit=20, caller_nodes=[("users", ME_KEY)]) == []


async def test_a_member_whose_org_field_is_blank_is_listed() -> None:
    graph = MagicMock()
    graph.get_users = AsyncMock(return_value=[{"_key": "u-old", "fullName": "Old Member", "email": "old@acme.test"},
                                              {"_key": "u-old2", "orgId": "", "fullName": "Old Two", "email": ""}])
    got = await add_org_members(graph, ORG, [], q="", limit=20, caller_nodes=[])
    assert [p["id"] for p in got] == ["u-old", "u-old2"]


async def test_members_sharing_an_email_are_one_person_and_a_listed_email_hides_them() -> None:
    graph = MagicMock()
    graph.get_users = AsyncMock(return_value=[
        {"_key": "u-b1", "orgId": ORG, "fullName": "Bob Stone", "email": "BOB@acme.test"},
        {"_key": "u-b2", "orgId": ORG, "fullName": "Bob Stone", "email": "bob@acme.test"},
        {"_key": "u-p1", "orgId": ORG, "fullName": "Priya Shah", "email": "priya@acme.test"},
        {"_key": "u-p2", "orgId": ORG, "fullName": "Priya S", "email": "priya@acme.test"},
    ])
    listed = [{"id": "u-p1", "name": "Priya Shah", "isCurrentUser": False}]
    got = await add_org_members(graph, ORG, listed, q="", limit=20, caller_nodes=[])
    assert got == [{**listed[0], "linked": True},
                   {"id": "u-b1", "name": "Bob Stone", "isCurrentUser": False, "linked": False}]


async def test_a_failed_member_read_is_503_not_an_empty_list() -> None:
    """An outage is not an absence: with members asked for, a member list that cannot be read answers 503."""
    world = World(users=[ADA, PRIYA, BOB], links={"u-priya": authored("a1")}, readable={"a1"})
    for q in ("", "Bob"):
        with pytest.raises(et.HTTPException) as raised:
            await _call(world, graph=graph_of(world, fail="get_users"), q=q)
        assert raised.value.status_code == 503
    # Callers that do not ask for members never read the member list, so its outage does not reach them.
    assert await _call(world, graph=graph_of(world, fail="get_users"), members=False) == [
        _row(ADA, linked=True, me=True), _row(PRIYA, linked=True)]
    graph = MagicMock()
    graph.get_users = AsyncMock(side_effect=RuntimeError("down"))
    with pytest.raises(PermissionVerificationUnavailableError):
        await add_org_members(graph, ORG, [], q="", limit=20, caller_nodes=[])


async def test_the_member_read_is_skipped_when_linked_people_fill_the_limit() -> None:
    graph = MagicMock()
    graph.get_users = AsyncMock(return_value=[])
    listed = [{"id": f"u{i}", "name": f"P{i}", "isCurrentUser": False} for i in range(3)]
    assert len(await add_org_members(graph, ORG, listed, q="", limit=3, caller_nodes=[])) == 3
    graph.get_users.assert_not_awaited()


@pytest.mark.parametrize(("scopes", "members"), [
    (["semantic:read"], False),
    ([], False),
    (["semantic:read", "user:read"], True),
])
async def test_an_oauth_token_lists_members_only_with_user_read(scopes: list[str], members: bool) -> None:
    """A token that may search but not list users gets only the linked people, as before."""
    world = World(users=[ADA, PRIYA, BOB], links={"u-priya": authored("a1")}, readable={"a1"})
    graph = graph_of(world)
    user = {"orgId": ORG, "userId": USER, "email": "ada@acme.test", "isOAuth": True, "oauthScopes": scopes}
    got = await _call(world, graph=graph, user=user)
    linked = [_row(ADA, linked=True, me=True), _row(PRIYA, linked=True)]
    assert got == ([*linked, _row(BOB, linked=False)] if members else linked)
    assert graph.get_users.await_count == (1 if members else 0)


async def test_without_members_the_answer_is_the_linked_people_alone() -> None:
    """Existing API, SDK and token callers do not send ``members``: their answer keeps its meaning."""
    world = World(users=[ADA, PRIYA, BOB], links={"u-priya": authored("a1")}, readable={"a1"})
    graph = graph_of(world)
    for q in ("", "bob", "Priya"):
        got = await _call(world, graph=graph, q=q, members=False)
        assert all(p["linked"] for p in got)
        assert "u-bob" not in {p["id"] for p in got}
    graph.get_users.assert_not_awaited()


async def test_a_member_behind_a_listed_person_node_with_their_email_is_not_listed_again() -> None:
    """A non-member person node that shares a member's email is that member: listed once, as linked."""
    p_bob = node("p-bob", "Bob Stone", "BOB@acme.test")
    world = World(users=[ADA, BOB], people=[p_bob], links={"p-bob": authored("r1")}, readable={"r1"})
    for q in ("", "Bob", "bob@acme.test"):
        got = await _call(world, q=q)
        assert [p["id"] for p in got if p["id"] != ME_KEY] == ["p-bob"], q
        assert all(p["linked"] for p in got)


async def test_a_disabled_or_inactive_member_is_never_listed() -> None:
    graph = MagicMock()
    graph.get_users = AsyncMock(return_value=[
        {"_key": "u-off", "orgId": ORG, "fullName": "Off Duty", "email": "off@acme.test", "isActive": True,
         "isDisabled": True},
        {"_key": "u-gone", "orgId": ORG, "fullName": "Gone Away", "email": "gone@acme.test", "isActive": False},
        {"_key": "u-on", "orgId": ORG, "fullName": "On Duty", "email": "on@acme.test", "isActive": True},
    ])
    got = await add_org_members(graph, ORG, [], q="", limit=20, caller_nodes=[])
    assert [p["id"] for p in got] == ["u-on"]


async def test_a_listed_members_other_account_is_not_listed_when_only_it_matches_the_name() -> None:
    """Two accounts share an email; the listed one does not match the typed name, the other does: still one person."""
    graph = MagicMock()
    graph.get_users = AsyncMock(return_value=[
        {"_key": "u-r1", "orgId": ORG, "fullName": "Robert Stone", "email": "rstone@acme.test"},
        {"_key": "u-r2", "orgId": ORG, "fullName": "Bob Stone", "email": "RStone@acme.test"},
    ])
    listed = [{"id": "u-r1", "name": "Robert Stone", "isCurrentUser": False}]
    got = await add_org_members(graph, ORG, listed, q="Bob", limit=20, caller_nodes=[])
    assert got == [{**listed[0], "linked": True}]


async def test_a_member_whose_id_sorts_before_the_listed_person_node_is_still_not_listed_again() -> None:
    """The person-node read returns email-mates sorted by id; the member's row sorting first must not hide the node."""
    z_bob = node("z-bob", "Bob Stone", "bob@acme.test")
    world = World(users=[ADA, BOB], people=[z_bob], links={"z-bob": authored("r1")}, readable={"r1"})
    for q in ("", "Bob"):
        got = await _call(world, q=q)
        assert [p["id"] for p in got if p["id"] != ME_KEY] == ["z-bob"], q


async def test_a_full_page_of_person_nodes_is_a_failed_read() -> None:
    graph = MagicMock()
    graph.get_users = AsyncMock(return_value=[{"_key": "u-x", "orgId": ORG, "fullName": "X Y", "email": "x@acme.test"}])
    graph.get_person_nodes = AsyncMock(return_value=[{"id": f"p{i}", "collection": "person"} for i in range(RECENT_NODE_READ)])
    listed = [{"id": "p-out", "name": "Out Side", "isCurrentUser": False}]
    with pytest.raises(PermissionVerificationUnavailableError):
        await add_org_members(graph, ORG, listed, q="", limit=20, caller_nodes=[])


async def test_a_member_written_before_is_active_existed_is_listed() -> None:
    """The stores' active filter needs isActive == true; a member node without the field is still live."""
    rows = [
        {"_key": "u-old", "orgId": ORG, "fullName": "Old Timer", "email": "old@acme.test"},
        {"_key": "u-gone", "orgId": ORG, "fullName": "Gone Away", "email": "gone@acme.test", "isActive": False},
    ]
    graph = MagicMock()
    graph.get_users = AsyncMock(side_effect=lambda org, *, active=True, raise_on_error=False:
                                [r for r in rows if not active or r.get("isActive") is True])
    got = await add_org_members(graph, ORG, [], q="", limit=20, caller_nodes=[])
    assert [p["id"] for p in got] == ["u-old"]
