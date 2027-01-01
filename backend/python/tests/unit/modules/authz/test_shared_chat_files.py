"""A file of a shared chat opens for a reader while a chat opens it to them, whatever grant an earlier visit left."""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.authz import shared_chat_files
from app.modules.authz.shared_chat_files import closed_chat_files
from app.services.artifact_registry.access import reader_edge
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.utils.chat_helpers import accessible_node_ids
from tests.support.log_capture import assert_not_logged, logged_line
from tests.support.shared_chats import SharedChats

ORG, OTHER_ORG = "org-1", "org-2"
BOB, CAROL, EVE = "k-bob", "k-carol", "k-eve"
FILE, MADE = "file-1", "made-1"

USER_IDS = {BOB: "u-bob", CAROL: "u-carol", EVE: "u-eve"}
CONVERSATIONS = {MADE: "chat-1"}


def _edge(user_key: str, role: str = "READER", **extra: object) -> dict[str, Any]:
    return {"from_id": user_key, "from_collection": "users", "role": role, "type": "USER", **extra}


def _provider(
    edges: dict[str, list[dict[str, Any]]], *, teams: tuple[str, ...] = (), uploaders: dict[str, str] | None = None,
) -> Neo4jProvider:
    """The real check over a graph that admits each record of ``edges`` as a file outside every App."""
    provider = Neo4jProvider.__new__(Neo4jProvider)
    provider.logger = MagicMock()
    provider.config_service = None

    async def rows(_key: str, _org: str, node_ids: list[str], vrids: list[str], **_: object) -> list[dict[str, Any]]:
        return [
            {"id": rid, "vrid": f"v-{rid}", "connectorId": "attachments_org-1", "indexingStatus": "COMPLETED", "chatFile": True}
            for rid in edges if rid in node_ids or f"v-{rid}" in vrids
        ]

    async def edges_to(ref: str, _collection: str, _txn: str | None = None, *, raise_on_error: bool = False) -> list[dict]:
        assert raise_on_error
        return edges[ref.removeprefix("records/")]

    async def by_field(collection: str, _field: str, ids: list[str], *, return_fields: list[str], **_: object) -> list[dict]:
        stored = {"users": USER_IDS, "records": uploaders or {}}.get(collection, CONVERSATIONS)
        return [{"id": i, return_fields[1]: stored[i]} for i in ids if i in stored]

    provider._kh_v3_accessible_rows = rows
    provider.get_edges_to_node = edges_to
    provider.get_record_grants = AsyncMock(side_effect=lambda ids, *_a: {i: edges[i] for i in ids if i in edges})
    provider.get_nodes_by_field_in = by_field
    provider.get_user_team_roles = AsyncMock(return_value=[{"teamId": t, "role": "READER"} for t in teams])
    provider.get_user_by_user_id = AsyncMock(return_value={"_key": CAROL, "userId": "u-carol"})
    return provider


SHARED = {FILE: [_edge(BOB, "OWNER"), _edge(CAROL)]}


@pytest.fixture
def chats(monkeypatch: pytest.MonkeyPatch) -> SharedChats:
    return SharedChats(monkeypatch)


async def _opens(provider: Neo4jProvider, record_id: str = FILE, user_key: str = CAROL, org: str = ORG) -> bool:
    """By record id and by the content id alike, which must agree."""
    found = await provider.check_access(user_key, org, node_ids=[record_id], virtual_record_ids=[f"v-{record_id}"])
    assert (record_id in found.node_ids) == (f"v-{record_id}" in found.records_by_vrid)
    return record_id in found.node_ids


async def test_the_grant_a_chat_left_opens_the_file_only_while_the_chat_opens(chats: SharedChats) -> None:
    provider = _provider(SHARED)
    chats.opens = {(ORG, "u-carol", FILE)}
    assert await _opens(provider)
    assert await provider.filter_accessible_record_ids([FILE], "u-carol", ORG) == {FILE}
    chats.opens = set()
    assert not await _opens(provider)
    assert await provider.filter_accessible_record_ids([FILE], "u-carol", ORG) == set()


async def test_the_question_names_the_reader_their_teams_the_owner_and_where_a_file_was_made(chats: SharedChats) -> None:
    provider = _provider({**SHARED, MADE: [_edge(BOB, "OWNER"), _edge(CAROL)]}, teams=("team-1",))
    await provider.check_access(CAROL, ORG, node_ids=[FILE, MADE])
    [asked] = chats.asked
    assert {k: asked[k] for k in ("orgId", "readerId", "teamIds")} == {
        "orgId": ORG, "readerId": "u-carol", "teamIds": ["team-1"],
    }
    assert sorted(asked["files"], key=lambda f: f["recordId"]) == [
        {"recordId": FILE, "ownerId": "u-bob"}, {"recordId": MADE, "ownerId": "u-bob", "conversationId": "chat-1"},
    ]


@pytest.mark.parametrize("edges", [
    pytest.param([_edge(CAROL, "OWNER")], id="their own file"),
    pytest.param([_edge(BOB, "OWNER"), reader_edge(CAROL, FILE, direct=True, chat=False, now=1)], id="shared with them"),
    pytest.param([_edge(BOB, "OWNER"), reader_edge(CAROL, FILE, direct=True, chat=True, now=1)], id="shared, and in a chat"),
    pytest.param([{"from_id": ORG, "from_collection": "organizations", "role": "READER", "type": "ORGANIZATION"}],
                 id="uploaded by a service account"),
])
async def test_a_file_the_person_has_another_way_needs_no_chat(chats: SharedChats, edges: list[dict]) -> None:
    assert await _opens(_provider({FILE: edges}))
    assert chats.asked == []


DIRECT = reader_edge(CAROL, FILE, direct=True, chat=False, now=1)


@pytest.mark.parametrize("ask_about_all", [False, True])
@pytest.mark.parametrize(("one", "other", "closed"), [
    pytest.param(_edge(CAROL), _edge(CAROL, "OWNER"), False, id="a chat's and their own"),
    pytest.param(_edge(CAROL), DIRECT, False, id="a chat's and a direct share"),
    pytest.param(_edge(CAROL), _edge(CAROL), True, id="two of chats"),
])
async def test_of_two_edges_of_one_person_the_one_that_is_no_chats_opens_the_file_in_either_order(
    chats: SharedChats, one: dict, other: dict, closed: bool, ask_about_all: bool,
) -> None:
    for own in ([one, other], [other, one]):
        provider = _provider({FILE: [_edge(BOB, "OWNER"), *own]})
        found = await closed_chat_files(provider, CAROL, ORG, [FILE], ask_about_all=ask_about_all)
        assert found == ({FILE} if closed else set(), set())
        assert await _opens(provider) is not closed


@pytest.mark.parametrize("node", ["opens it", "holds it for the reader", "holds it for the owner", "could not decide it", "closes it"])
@pytest.mark.parametrize(("edges", "uploader", "owner"), [
    pytest.param([_edge(BOB, "OWNER"), _edge(CAROL)], None, "u-bob", id="the owner is there"),
    pytest.param([_edge(BOB), _edge(BOB, "OWNER"), _edge(CAROL)], None, "u-bob", id="an owner with two edges, a chat's first"),
    pytest.param([_edge(BOB, "OWNER"), _edge(BOB), _edge(CAROL)], None, "u-bob", id="an owner with two edges, a chat's last"),
    pytest.param([_edge("k-removed", "OWNER"), _edge(CAROL)], "u-removed", "u-removed", id="a removed owner whom the record names"),
    pytest.param([_edge("k-removed", "OWNER"), _edge(CAROL)], None, None, id="a removed owner whom nothing names"),
    pytest.param([_edge(CAROL)], None, None, id="no owner"),
    pytest.param([_edge(CAROL), _edge(CAROL)], None, None, id="no owner, two edges of the reader"),
    pytest.param([_edge(CAROL), _edge(CAROL, "OWNER")], None, "u-carol", id="their own, and a chat's"),
])
async def test_a_file_among_many_is_open_exactly_when_it_is_alone(
    chats: SharedChats, node: str, edges: list[dict], uploader: str | None, owner: str | None,
) -> None:
    """Among many, Node is also asked about files that no owner can be named for, under the reader's name. A yes to that, as
    for a message of the reader's own that names the file, opens nothing."""
    provider = _provider({FILE: edges}, uploaders={FILE: uploader} if uploader else None)
    if node != "closes it" and node != "could not decide it":
        chats.opens = {(ORG, "u-carol", FILE)}
    chats.undecided = {FILE} if node == "could not decide it" else set()
    chats.held_for = {"holds it for the reader": {FILE: "u-carol"}, "holds it for the owner": {FILE: owner or "u-removed"}}.get(node, {})
    alone = await closed_chat_files(provider, CAROL, ORG, [FILE])
    among_many = await closed_chat_files(provider, CAROL, ORG, [FILE, "another"], ask_about_all=True)
    assert among_many == alone
    through_a_chat = owner not in (None, "u-carol") and node in ("opens it", "holds it for the owner")
    assert (FILE not in alone.closed) is (through_a_chat or owner == "u-carol")


async def test_an_edge_as_arangodb_returns_it_is_read_the_same(chats: SharedChats) -> None:
    edges = [{"_from": f"users/{BOB}", "role": "OWNER"}, {"_from": f"users/{CAROL}", "role": "READER"}]
    assert not await _opens(_provider({FILE: edges}))
    chats.opens = {(ORG, "u-carol", FILE)}
    assert await _opens(_provider({FILE: edges}))


async def test_the_teams_are_read_in_the_transaction_of_the_check(chats: SharedChats) -> None:
    provider = _provider(SHARED)
    chats.opens = {(ORG, "u-carol", FILE)}
    assert (await closed_chat_files(provider, CAROL, ORG, [FILE], "txn-1")).closed == set()
    provider.get_user_team_roles.assert_awaited_once_with(CAROL, ORG, transaction="txn-1")


@pytest.mark.parametrize("slow", ["get_edges_to_node", "get_nodes_by_field_in", "get_user_team_roles", "node"])
async def test_a_slow_read_or_answer_ends_with_the_limit_of_the_check(
    chats: SharedChats, monkeypatch: pytest.MonkeyPatch, slow: str,
) -> None:
    provider = _provider(SHARED)
    chats.opens = {(ORG, "u-carol", FILE)}

    async def never(*_: object, **__: object) -> None:
        await asyncio.sleep(30)

    if slow == "node":
        monkeypatch.setattr("app.services.janitor.node_call.post_to_node", never)
    else:
        monkeypatch.setattr(provider, slow, never)
    async with asyncio.timeout(5):
        with pytest.raises(PermissionVerificationUnavailableError):
            await provider.check_access(CAROL, ORG, node_ids=[FILE], timeout=0.05)


async def test_no_answer_is_an_outage_never_access(chats: SharedChats) -> None:
    provider = _provider(SHARED)
    chats.opens = {(ORG, "u-carol", FILE)}
    # An older Node has no such route: its 404 is a failed call, as a refused connection is.
    for failure in (RuntimeError("Node answered 404"), ConnectionError("refused"), TimeoutError()):
        chats.failure = failure
        with pytest.raises(PermissionVerificationUnavailableError):
            await _opens(provider)
        with pytest.raises(PermissionVerificationUnavailableError):
            await provider.filter_accessible_record_ids([FILE], "u-carol", ORG)
    chats.failure = None
    provider.get_edges_to_node = AsyncMock(side_effect=ConnectionError("graph down"))
    with pytest.raises(PermissionVerificationUnavailableError):
        await _opens(provider)


@pytest.mark.parametrize("answer", [{}, {"readable": [FILE]}, {"undecided": []}])
async def test_a_malformed_answer_is_an_outage_too(
    chats: SharedChats, monkeypatch: pytest.MonkeyPatch, answer: dict[str, list[str]],
) -> None:
    monkeypatch.setattr("app.services.janitor.node_call.post_to_node", AsyncMock(return_value=answer))
    with pytest.raises(PermissionVerificationUnavailableError):
        await _opens(_provider(SHARED))


async def test_an_undecided_file_is_left_out_of_a_list_and_is_an_error_to_open(
    chats: SharedChats, caplog: pytest.LogCaptureFixture,
) -> None:
    provider = _provider({**SHARED, MADE: [_edge(BOB, "OWNER"), _edge(CAROL)]})
    chats.opens, chats.undecided = {(ORG, "u-carol", MADE)}, {FILE}
    with caplog.at_level("WARNING"):
        found = await provider.check_access(CAROL, ORG, node_ids=[FILE, MADE], virtual_record_ids=[f"v-{FILE}"])
    assert (found.node_ids, found.records_by_vrid, found.undecided) == ({MADE}, {}, {FILE, f"v-{FILE}"})
    assert logged_line(caplog.records, logging.WARNING, "too many chats").getMessage().endswith(": 1")
    assert_not_logged(caplog.records, FILE, "u-carol", "u-bob", ORG)
    assert await provider.filter_accessible_record_ids([FILE, MADE], "u-carol", ORG) == {MADE}

    assert found.opens(MADE)
    assert not found.opens("no-such-file")
    with pytest.raises(PermissionVerificationUnavailableError):
        found.opens(FILE)
    # A list of one is still a list.
    assert await accessible_node_ids(provider, {FILE}, "u-carol", ORG) == set()
    with pytest.raises(PermissionVerificationUnavailableError):
        await accessible_node_ids(provider, {FILE}, "u-carol", ORG, opening=True)


async def test_a_file_one_chat_opens_is_decided(chats: SharedChats) -> None:
    chats.opens, chats.undecided = {(ORG, "u-carol", FILE)}, {FILE}
    found = await _provider(SHARED).check_access(CAROL, ORG, node_ids=[FILE])
    assert found.opens(FILE)


NO_OWNER = pytest.mark.parametrize("edges", [
    pytest.param([_edge(CAROL)], id="no owner left"),
    pytest.param([_edge("k-removed", "OWNER"), _edge(CAROL)], id="the owner's account is gone"),
])


@NO_OWNER
async def test_a_removed_owners_file_is_asked_about_by_the_uploader_its_record_names(
    chats: SharedChats, edges: list[dict],
) -> None:
    provider = _provider({FILE: edges}, uploaders={FILE: "u-removed"})
    chats.opens = {(ORG, "u-carol", FILE)}
    assert await _opens(provider)
    assert chats.asked[0]["files"] == [{"recordId": FILE, "ownerId": "u-removed"}]
    chats.opens = {(OTHER_ORG, "u-carol", FILE)}
    assert not await _opens(provider)


async def test_the_owner_goes_before_the_uploader_a_record_names(chats: SharedChats) -> None:
    await _provider(SHARED, uploaders={FILE: "u-eve"}).check_access(CAROL, ORG, node_ids=[FILE])
    assert chats.asked[0]["files"] == [{"recordId": FILE, "ownerId": "u-bob"}]


@NO_OWNER
async def test_a_file_that_nothing_ties_to_a_person_stays_closed(chats: SharedChats, edges: list[dict]) -> None:
    chats.opens = {(ORG, "u-carol", FILE)}
    assert not await _opens(_provider({FILE: edges}))
    assert chats.asked == []


async def test_an_unknown_reader_opens_nothing(chats: SharedChats) -> None:
    edges = {FILE: [_edge(BOB, "OWNER"), _edge("k-removed")]}
    assert not await _opens(_provider(edges), user_key="k-removed")
    # No key at all, with the grants resolved beforehand.
    found = await _provider(SHARED).check_access("", ORG, node_ids=[FILE], access={})
    assert found.node_ids == frozenset()
    assert chats.asked == []


async def test_a_chat_of_another_organization_opens_nothing_here(chats: SharedChats) -> None:
    provider = _provider({FILE: [_edge(BOB, "OWNER"), _edge(CAROL), _edge(EVE)]})
    chats.opens = {(OTHER_ORG, "u-carol", FILE), (OTHER_ORG, "u-eve", FILE), (ORG, "u-carol", "other-org-file")}
    assert not await _opens(provider)
    assert not await _opens(provider, user_key=EVE)
    # The organization asked about is always the request's.
    assert {asked["orgId"] for asked in chats.asked} == {ORG}


async def test_where_edges_grant_no_chat_content_a_chats_grant_opens_nothing_and_no_chat_is_asked(
    chats: SharedChats, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(shared_chat_files, "get_chat_content_access", lambda: MagicMock(graph_grants_chat_content=False))
    chats.opens = {(ORG, "u-carol", FILE)}
    provider = _provider(SHARED)
    assert not await _opens(provider)
    assert await provider.filter_accessible_record_ids([FILE], "u-carol", ORG) == set()
    # The owner, and a person it was shared with directly, still open it.
    assert await _opens(provider, user_key=BOB)
    direct = [_edge(BOB, "OWNER"), reader_edge(CAROL, FILE, direct=True, chat=False, now=1)]
    assert await _opens(_provider({FILE: direct}))
    assert chats.asked == []


async def test_a_long_list_is_asked_in_pages(chats: SharedChats) -> None:
    files = {f"f{i}": [_edge(BOB, "OWNER"), _edge(CAROL)] for i in range(450)}
    chats.opens = {(ORG, "u-carol", "f0"), (ORG, "u-carol", "f449")}
    closed = await closed_chat_files(_provider(files), CAROL, ORG, files)
    assert set(files) - closed.closed == {"f0", "f449"}
    assert [len(asked["files"]) for asked in chats.asked] == [200, 200, 50]
