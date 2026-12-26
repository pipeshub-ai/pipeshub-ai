"""A shared chat is rendered per viewer: Node asks which of the records it shows
the viewer (named in the service token) may read."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.api.routes.chatbot import check_viewer_record_access
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.services.graph_db.interface.graph_db_provider import AccessCheck

VIEWER = {"orgId": "org-1", "userId": "viewer"}


def _without_time(out: dict) -> dict:
    assert isinstance(out.pop("validUntil"), int)
    # Nothing is published to anyone here (test_chat_record_access_publications.py).
    assert out.pop("published") == []
    assert out.pop("publishedUnread") == []
    return out


def _request(body: dict) -> MagicMock:
    request = MagicMock()
    request.json = AsyncMock(return_value=body)
    return request


@pytest.mark.asyncio
async def test_returns_only_records_the_token_viewer_may_read() -> None:
    graph = AsyncMock()
    graph.get_nodes_by_field_in = AsyncMock(return_value=[{"id": "b", "orgId": "org-1", "isDeleted": False}])
    with patch("app.api.routes.chatbot.readable_for_reader", AsyncMock(return_value={"a": "Plans"})) as check:
        out = await check_viewer_record_access(_request({"recordIds": ["a", "b", "a"]}), graph, VIEWER)
    check.assert_awaited_once_with(graph, {"a", "b"}, "viewer", "org-1", timeout=2.0)
    assert _without_time(out) == {"accessible": ["a"], "names": {"a": "Plans"}, "accessibleUrls": [], "unmatchedUrls": [], "deleted": []}


@pytest.mark.asyncio
@pytest.mark.parametrize(("asked", "readable"), [({}, ["file"]), ({"includePlaceholders": True}, ["file", "stub"])])
async def test_a_placeholder_folder_counts_only_when_asked(asked: dict, readable: list[str]) -> None:
    graph = AsyncMock()
    graph.get_nodes_by_field_in = AsyncMock(return_value=[])
    graph.check_access = AsyncMock(return_value=AccessCheck(
        node_ids=frozenset({"file", "stub"}), placeholder_ids=frozenset({"stub"}), names={"file": "File", "stub": "Folder"},
    ))
    with patch("app.api.routes.chatbot.get_caller_user", AsyncMock(return_value={"id": "k-viewer", "isActive": True})):
        out = await check_viewer_record_access(_request({"recordIds": ["file", "stub", "shut"], **asked}), graph, VIEWER)
    assert sorted(out["accessible"]) == readable
    assert sorted(out["names"]) == readable


@pytest.mark.asyncio
async def test_check_that_cannot_answer_is_a_503_not_an_empty_or_full_answer() -> None:
    with patch(
        "app.api.routes.chatbot.readable_for_reader",
        AsyncMock(side_effect=PermissionVerificationUnavailableError("down")),
    ):
        with pytest.raises(HTTPException) as err:
            await check_viewer_record_access(_request({"recordIds": ["a"]}), AsyncMock(), VIEWER)
    assert err.value.status_code == 503


@pytest.mark.asyncio
async def test_token_without_viewer_is_rejected() -> None:
    with pytest.raises(HTTPException) as err:
        await check_viewer_record_access(_request({"recordIds": ["a"]}), AsyncMock(), {"orgId": "org-1"})
    assert err.value.status_code == 400


def _rows(*pairs: tuple[str, str]) -> list[dict]:
    return [{"id": i, "webUrl": u} for i, u in pairs]


@pytest.mark.asyncio
async def test_urls_map_to_records_and_are_readable_only_when_every_record_is() -> None:
    graph = AsyncMock()
    graph.get_nodes_by_field_in = AsyncMock(return_value=[{"id": "a", "orgId": "org-1", "isDeleted": False}])
    graph.get_records_by_weburls = AsyncMock(
        return_value=_rows(("r1", "u1"), ("r2", "u2"), ("r3", "u2"))
    )
    with patch("app.api.routes.chatbot.readable_for_reader", AsyncMock(return_value={"r1": "R1", "r2": "R2"})) as check:
        out = await check_viewer_record_access(
            _request({"recordIds": ["a"], "webUrls": ["u1", "u2", "gone", "u1"]}), graph, VIEWER
        )
    graph.get_records_by_weburls.assert_awaited_once_with(["u1", "u2", "gone"], "org-1", per_address=50, include_deleted=True)
    check.assert_awaited_once_with(graph, {"a", "r1", "r2", "r3"}, "viewer", "org-1", timeout=2.0)
    # u2 has an unreadable record at its address, "gone" resolves to nothing.
    # Records found only by address are not named: they were not asked for.
    assert _without_time(out) == {"accessible": [], "names": {}, "accessibleUrls": ["u1"], "unmatchedUrls": ["gone"], "deleted": []}


@pytest.mark.asyncio
async def test_no_urls_means_no_url_lookup() -> None:
    graph = AsyncMock()
    with patch("app.api.routes.chatbot.readable_for_reader", AsyncMock(return_value={"a": "Plans"})):
        out = await check_viewer_record_access(_request({"recordIds": ["a"]}), graph, VIEWER)
    graph.get_records_by_weburls.assert_not_awaited()
    assert _without_time(out) == {"accessible": ["a"], "names": {"a": "Plans"}, "accessibleUrls": [], "unmatchedUrls": [], "deleted": []}


@pytest.mark.asyncio
async def test_address_with_a_full_page_of_records_is_not_readable() -> None:
    graph = AsyncMock()
    graph.get_records_by_weburls = AsyncMock(
        return_value=_rows(*[(f"r{i}", "full") for i in range(50)], ("s1", "few"))
    )
    everything = {f"r{i}" for i in range(50)} | {"s1"}
    with patch("app.api.routes.chatbot.readable_for_reader", AsyncMock(return_value=dict.fromkeys(everything, ""))):
        out = await check_viewer_record_access(_request({"webUrls": ["full", "few"]}), graph, VIEWER)
    assert out["accessibleUrls"] == ["few"]


@pytest.mark.asyncio
async def test_failed_url_lookup_is_a_503() -> None:
    graph = AsyncMock()
    graph.get_records_by_weburls = AsyncMock(side_effect=RuntimeError("db down"))
    with pytest.raises(HTTPException) as err:
        await check_viewer_record_access(_request({"webUrls": ["u"]}), graph, VIEWER)
    assert err.value.status_code == 503


@pytest.mark.asyncio
async def test_an_address_with_no_record_is_unmatched_not_unreadable() -> None:
    graph = AsyncMock()
    graph.get_records_by_weburls = AsyncMock(return_value=_rows(("r1", "known")))
    with patch("app.api.routes.chatbot.readable_for_reader", AsyncMock(return_value={})):
        out = await check_viewer_record_access(_request({"webUrls": ["known", "https://example.com/page"]}), graph, VIEWER)
    assert out["accessibleUrls"] == []
    assert out["unmatchedUrls"] == ["https://example.com/page"]


@pytest.mark.asyncio
async def test_a_deleted_records_address_is_unreadable_like_its_id() -> None:
    graph = AsyncMock()
    # The graph returns the deleted record at its address; deleted nodes are never accessible.
    graph.get_records_by_weburls = AsyncMock(return_value=_rows(("gone-record", "https://wiki/page")))
    with patch("app.api.routes.chatbot.readable_for_reader", AsyncMock(return_value={})):
        out = await check_viewer_record_access(_request({"webUrls": ["https://wiki/page"]}), graph, VIEWER)
    assert out["accessibleUrls"] == []
    assert out["unmatchedUrls"] == []
    assert graph.get_records_by_weburls.await_args.kwargs["include_deleted"] is True


# ---- provenance, asked for with include: ["provenance"] (TS-PRV-07, TS-ISO-04)

_PROV = {"sourceCreatedAtTimestamp": 1, "sourceLastModifiedTimestamp": 2, "location": ["Drive"],
         "author": {"id": "u-a", "name": "Ann", "isCurrentUser": False}, "lastModifiedBy": None}


def _graph(user: dict | None = None, *, lookup_error: Exception | None = None) -> AsyncMock:
    graph = AsyncMock()
    graph.get_nodes_by_field_in = AsyncMock(return_value=[])
    graph.get_user_by_user_id = AsyncMock(
        side_effect=lookup_error, return_value=user if user is not None else {"_key": "viewer-key", "orgId": "org-1"},
    )
    return graph


@pytest.mark.asyncio
async def test_access_returns_provenance_only_for_readable() -> None:
    graph = _graph()
    read = AsyncMock(return_value={"a": _PROV})
    with patch("app.api.routes.chatbot.readable_for_reader", AsyncMock(return_value={"a": "A"})), \
            patch("app.api.routes.chatbot.read_provenance", read):
        out = await check_viewer_record_access(
            _request({"recordIds": ["a", "b"], "webUrls": [], "include": ["provenance"]}), graph, VIEWER)
    assert out["accessible"] == ["a"] and out["provenance"] == {"a": _PROV}
    # Only the records the viewer was just found to read, for the viewer's own graph user.
    assert read.await_args.args == (["a"],)
    assert read.await_args.kwargs["viewer_user_key"] == "viewer-key"
    assert read.await_args.kwargs["org_id"] == "org-1"
    assert read.await_args.kwargs["connection_limit"] is None


@pytest.mark.asyncio
async def test_the_viewer_is_read_in_the_tokens_org_only() -> None:
    """A person in two orgs has a user in each: the provenance is worked out as this org's user, never the other's."""
    graph = _graph()
    read = AsyncMock(return_value={"a": _PROV})
    with patch("app.api.routes.chatbot.readable_for_reader", AsyncMock(return_value={"a": "A"})), \
            patch("app.api.routes.chatbot.read_provenance", read):
        await check_viewer_record_access(_request({"recordIds": ["a"], "include": ["provenance"]}), graph, VIEWER)
    assert graph.get_user_by_user_id.await_args.kwargs.get("org_id") == "org-1"


@pytest.mark.asyncio
async def test_a_person_in_two_orgs_gets_provenance_as_this_orgs_user() -> None:
    """The store holds one user per org for the person; read without the org it may answer the other org's."""
    users = {"org-1": {"_key": "org-1-key", "orgId": "org-1"}, "org-2": {"_key": "org-2-key", "orgId": "org-2"}}
    graph = _graph()
    graph.get_user_by_user_id = AsyncMock(side_effect=lambda uid, **kw: users[kw.get("org_id", "org-2")])
    read = AsyncMock(return_value={"a": _PROV})
    with patch("app.api.routes.chatbot.readable_for_reader", AsyncMock(return_value={"a": "A"})), \
            patch("app.api.routes.chatbot.read_provenance", read):
        await check_viewer_record_access(_request({"recordIds": ["a"], "include": ["provenance"]}), graph, VIEWER)
    assert read.await_args.kwargs["viewer_user_key"] == "org-1-key"


@pytest.mark.asyncio
async def test_no_include_no_provenance_read() -> None:
    read = AsyncMock()
    with patch("app.api.routes.chatbot.readable_for_reader", AsyncMock(return_value={"a": "A"})), \
            patch("app.api.routes.chatbot.read_provenance", read):
        out = await check_viewer_record_access(_request({"recordIds": ["a"]}), _graph(), VIEWER)
    assert "provenance" not in out
    read.assert_not_awaited()


@pytest.mark.asyncio
async def test_nothing_readable_reads_no_provenance() -> None:
    read = AsyncMock(return_value={})
    with patch("app.api.routes.chatbot.readable_for_reader", AsyncMock(return_value={})), \
            patch("app.api.routes.chatbot.read_provenance", read):
        out = await check_viewer_record_access(
            _request({"recordIds": ["b"], "include": ["provenance"]}), _graph(), VIEWER)
    assert out["provenance"] == {}
    read.assert_not_awaited()


@pytest.mark.asyncio
async def test_connection_limit_goes_to_the_provenance_read() -> None:
    read = AsyncMock(return_value={})
    limit = {"apps": ["app-1"], "recordGroups": ["g"], "records": []}
    with patch("app.api.routes.chatbot.readable_for_reader", AsyncMock(return_value={"a": "A"})), \
            patch("app.api.routes.chatbot.read_provenance", read):
        await check_viewer_record_access(
            _request({"recordIds": ["a"], "include": ["provenance"], "connectionLimit": limit}), _graph(), VIEWER)
    assert read.await_args.kwargs["connection_limit"] == limit


@pytest.mark.asyncio
async def test_the_tokens_knowledge_limit_narrows_the_trails_when_no_connection_limit_is_named() -> None:
    read = AsyncMock(return_value={})
    limit = {"apps": ["app-1"], "recordGroups": [], "records": []}
    with patch("app.api.routes.chatbot.readable_for_reader", AsyncMock(return_value={"a": "A"})), \
            patch("app.api.routes.chatbot.outside_connection", AsyncMock(return_value=set())), \
            patch("app.api.routes.chatbot.read_provenance", read):
        out = await check_viewer_record_access(
            _request({"recordIds": ["a"], "include": ["provenance"], "knowledgeLimit": limit}), _graph(), VIEWER)
    assert out["accessible"] == ["a"]
    assert read.await_args.kwargs["connection_limit"] == limit


@pytest.mark.asyncio
async def test_a_record_outside_the_tokens_knowledge_limit_gets_no_provenance() -> None:
    read = AsyncMock(return_value={})
    limit = {"apps": ["app-1"], "recordGroups": [], "records": []}
    with patch("app.api.routes.chatbot.readable_for_reader", AsyncMock(return_value={"a": "A", "b": "B"})), \
            patch("app.api.routes.chatbot.outside_connection", AsyncMock(return_value={"b"})), \
            patch("app.api.routes.chatbot.read_provenance", read):
        out = await check_viewer_record_access(
            _request({"recordIds": ["a", "b"], "include": ["provenance"], "knowledgeLimit": limit}), _graph(), VIEWER)
    assert out["accessible"] == ["a"]
    assert read.await_args.args == (["a"],)


@pytest.mark.asyncio
async def test_viewer_lookup_outage_gives_no_provenance_and_still_answers() -> None:
    graph = _graph(lookup_error=ConnectionError("down"))
    with patch("app.api.routes.chatbot.readable_for_reader", AsyncMock(return_value={"a": "A"})):
        out = await check_viewer_record_access(
            _request({"recordIds": ["a"], "include": ["provenance"]}), graph, VIEWER)
    assert out["accessible"] == ["a"] and out["provenance"] == {}


@pytest.mark.asyncio
async def test_unknown_include_is_refused() -> None:
    with pytest.raises(HTTPException) as err:
        await check_viewer_record_access(_request({"recordIds": ["a"], "include": ["emails"]}), AsyncMock(), VIEWER)
    assert err.value.status_code in (400, 422)
