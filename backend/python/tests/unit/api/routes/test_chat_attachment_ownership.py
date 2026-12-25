"""The chat attachment share, unshare and delete routes take record and user ids
from the client, and a READER edge they write is honoured by every permission
check: only the uploader may act, only on chat attachments of their org, and
only for users of that org. Share and unshare name the uploader through the
service token Node signs; delete takes the caller from the request."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.api.routes.chatbot import (
    _grant_reader_permissions,
    _revoke_reader_permissions,
    delete_chat_attachment,
    grant_attachment_permissions,
    revoke_attachment_permissions,
)
from app.config.constants.arangodb import Connectors

ORG = "org-1"


def _attachment(org: str = ORG) -> dict:
    return {
        "orgId": org,
        "origin": "UPLOAD",
        "connectorId": f"attachments_{org}",
        "connectorName": Connectors.ATTACHMENTS.value,
    }


def _graph(records: dict, owned: set, users: dict, readers: frozenset = frozenset()) -> AsyncMock:
    """``records``: id -> document; ``owned``: record ids the caller (key "k-me")
    uploaded; ``users``: auth userId -> user document; ``readers``: existing
    (user key, record id) READER edges."""
    graph = AsyncMock()
    graph.get_document = AsyncMock(side_effect=lambda rid, _collection, **_: records.get(rid))

    def edge(*, from_id, to_id, **_) -> dict[str, str] | None:
        if from_id == "k-me" and to_id in owned:
            return {"role": "OWNER"}
        return {"role": "READER"} if (from_id, to_id) in readers else None

    graph.get_edge = AsyncMock(side_effect=edge)
    graph.get_user_by_user_id = AsyncMock(side_effect=lambda uid, **_: users.get(uid))
    return graph


USERS = {
    "me": {"_key": "k-me", "orgId": ORG},
    "colleague": {"_key": "k-col", "orgId": ORG},
    "outsider": {"_key": "k-out", "orgId": "org-2"},
}


CLAIMS = {"orgId": ORG, "userId": "me"}


def _request(body: dict | None = None, **user) -> MagicMock:
    request = MagicMock()
    request.json = AsyncMock(return_value=body or {})
    request.state.user = {"orgId": ORG, "userId": "me", **user}
    return request


@pytest.mark.asyncio
async def test_grant_writes_readers_only_on_own_attachments_for_org_users() -> None:
    records = {
        "mine": _attachment(),
        "theirs": _attachment(),
        "kb-file": {"orgId": ORG, "origin": "UPLOAD", "connectorId": "knowledgeBase_org-1"},
        "connector": {"orgId": ORG, "origin": "CONNECTOR", "connectorId": "gdrive-1"},
    }
    graph = _graph(records, owned={"mine", "kb-file", "connector"}, users=USERS)
    body = {"userIds": ["colleague", "outsider", "me"], "recordIds": list(records)}

    out = await grant_attachment_permissions(_request(body), graph, CLAIMS)

    edges = graph.batch_create_edges.await_args.args[0]
    assert {(e["from_id"], e["to_id"], e["role"]) for e in edges} == {("k-col", "mine", "READER")}
    assert out == {"granted": 1}


@pytest.mark.asyncio
async def test_grant_for_a_grantor_who_uploaded_nothing_writes_nothing() -> None:
    graph = _graph({"theirs": _attachment()}, owned=set(), users=USERS)
    body = {"userIds": ["colleague"], "recordIds": ["theirs"]}

    out = await grant_attachment_permissions(_request(body), graph, CLAIMS)

    assert out == {"granted": 0}
    graph.batch_create_edges.assert_not_called()


@pytest.mark.asyncio
async def test_a_grantor_whose_account_is_gone_gives_what_names_them() -> None:
    records = {
        "theirs": {**_attachment(), "uploaderUserId": "gone"},
        "made": {"orgId": ORG, "recordType": "ARTIFACT", "uploaderUserId": "gone"},
        "someone-elses": {**_attachment(), "uploaderUserId": "me"},
        "unnamed": _attachment(),
        "other-org": {**_attachment("org-2"), "uploaderUserId": "gone"},
    }
    graph = _graph(records, owned=set(), users=USERS)
    graph.get_nodes_by_field_in = AsyncMock(
        side_effect=lambda _collection, _field, ids, **_: [{"_key": rid, **records[rid]} for rid in ids],
    )
    body = {"userIds": ["colleague", "outsider"], "recordIds": list(records)}

    out = await grant_attachment_permissions(_request(body), graph, {"orgId": ORG, "userId": "gone"})

    edges = graph.batch_create_edges.await_args.args[0]
    # A file made in a chat goes through the artifact route.
    assert [(e["from_id"], e["to_id"], e["role"]) for e in edges] == [("k-col", "theirs", "READER")]
    assert out == {"granted": 1}
    assert await _grant_reader_permissions(graph, ORG, "gone", ["colleague"], list(records)) == 2
    given = graph.batch_create_edges.await_args.args[0]
    assert {e["to_id"] for e in given} == {"theirs", "made"}

    # While the account is there, only its OWNER edge counts.
    graph.batch_create_edges.reset_mock()
    assert await _grant_reader_permissions(graph, ORG, "me", ["colleague"], ["someone-elses"]) == 0
    graph.batch_create_edges.assert_not_called()


@pytest.mark.asyncio
async def test_revoke_never_removes_the_uploaders_own_edge() -> None:
    graph = _graph({"mine": _attachment(), "theirs": _attachment()}, owned={"mine"}, users=USERS,
                   readers=frozenset({("k-col", "mine"), ("k-col", "theirs")}))
    body = {"userIds": ["colleague", "me"], "recordIds": ["mine", "theirs"]}

    out = await revoke_attachment_permissions(_request(body), graph, CLAIMS)

    edges = graph.batch_delete_edges.await_args.args[0]
    assert [(e["from_id"], e["to_id"]) for e in edges] == [("k-col", "mine")]
    assert out == {"revoked": 1}


@pytest.mark.asyncio
async def test_what_a_grantor_whose_account_is_gone_gave_can_be_taken_back() -> None:
    records = {
        "theirs": {**_attachment(), "uploaderUserId": "gone"},
        "made": {"orgId": ORG, "recordType": "ARTIFACT", "uploaderUserId": "gone"},
        "someone-elses": {**_attachment(), "uploaderUserId": "me"},
        "other-org": {**_attachment("org-2"), "uploaderUserId": "gone"},
    }
    graph = _graph(records, owned=set(), users=USERS, readers=frozenset(("k-col", rid) for rid in records))
    graph.get_nodes_by_field_in = AsyncMock(
        side_effect=lambda _collection, _field, ids, **_: [{"_key": rid, **records[rid]} for rid in ids],
    )
    body = {"userIds": ["colleague"], "recordIds": list(records)}

    out = await revoke_attachment_permissions(_request(body), graph, {"orgId": ORG, "userId": "gone"})

    assert [(e["from_id"], e["to_id"]) for e in graph.batch_delete_edges.await_args.args[0]] == [("k-col", "theirs")]
    assert out == {"revoked": 1}
    # The artifact route takes a made file back through the same helper.
    assert await _revoke_reader_permissions(graph, ORG, "gone", ["colleague"], list(records)) == 2
    assert {e["to_id"] for e in graph.batch_delete_edges.await_args.args[0]} == {"theirs", "made"}

    # While the account is there, only its OWNER edge counts.
    graph.batch_delete_edges.reset_mock()
    assert await _revoke_reader_permissions(graph, ORG, "me", ["colleague"], ["someone-elses"]) == 0
    graph.batch_delete_edges.assert_not_called()


# A refused delete answers 404 whatever the reason, so the id is not confirmed.
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "record",
    [
        {"orgId": ORG, "origin": "UPLOAD", "connectorId": "kb", "connectorName": "KB"},
        {**_attachment(), "connectorName": "KB"},
        {**_attachment(), "connectorId": "kb"},
        {**_attachment(), "origin": "CONNECTOR"},
    ],
    ids=["kb-file", "wrong-connector-name", "wrong-connector-id", "wrong-origin"],
)
async def test_delete_refuses_a_record_that_is_not_a_chat_attachment(record: dict) -> None:
    graph = _graph({"not-an-attachment": record}, owned={"not-an-attachment"}, users=USERS)
    with pytest.raises(HTTPException) as exc:
        await delete_chat_attachment("not-an-attachment", _request(), graph)
    assert exc.value.status_code == 404
    graph.delete_nodes_and_edges.assert_not_called()


@pytest.mark.asyncio
async def test_delete_refuses_another_users_attachment() -> None:
    graph = _graph({"theirs": _attachment()}, owned=set(), users=USERS)
    with pytest.raises(HTTPException) as exc:
        await delete_chat_attachment("theirs", _request(), graph)
    assert exc.value.status_code == 404
    graph.delete_nodes_and_edges.assert_not_called()


@pytest.mark.asyncio
async def test_delete_answers_alike_for_every_id_that_is_not_the_callers() -> None:
    """A different status for "no such record" than for "not yours" would tell
    any member which record ids exist, in their org or another."""
    records = {
        "theirs": _attachment(),
        "other-org": _attachment("org-2"),
        "kb-file": {"orgId": ORG, "origin": "UPLOAD", "connectorId": "kb", "connectorName": "KB"},
    }
    graph = _graph(records, owned={"other-org", "kb-file"}, users=USERS)

    answers = set()
    for record_id in ("missing", *records):
        with pytest.raises(HTTPException) as exc:
            await delete_chat_attachment(record_id, _request(), graph)
        answers.add((exc.value.status_code, exc.value.detail))

    assert answers == {(404, "Attachment not found")}
    graph.delete_nodes_and_edges.assert_not_called()
    graph.delete_nodes.assert_not_called()


@pytest.mark.asyncio
async def test_the_uploader_deletes_their_attachment() -> None:
    graph = _graph({"mine": _attachment()}, owned={"mine"}, users=USERS)
    with patch("app.api.routes.chatbot.NodeCarriedLookup", return_value=AsyncMock(return_value=set())):
        await delete_chat_attachment("mine", _request(), graph, MagicMock())
    # The FILES node, then the RECORDS node with every edge touching it (CLEANUP-G5: the bytes go first).
    assert [c.args for c in graph.delete_nodes_and_edges.await_args_list] == [(["mine"], "files"), (["mine"], "records")]


@pytest.mark.asyncio
async def test_a_service_account_is_refused() -> None:
    graph = _graph({"svc-upload": _attachment()}, owned={"svc-upload"}, users=USERS)
    with pytest.raises(HTTPException) as exc:
        await delete_chat_attachment("svc-upload", _request(isServiceAccount=True), graph)
    assert exc.value.status_code == 404
    graph.delete_nodes_and_edges.assert_not_called()


@pytest.mark.asyncio
async def test_revoke_all_readers_takes_viewers_the_request_does_not_name() -> None:
    """A deleted chat's project members got READER by viewing it, not by a share: ``allReaders`` finds them on the records."""
    graph = _graph({"mine": _attachment()}, owned={"mine"}, users=USERS, readers=frozenset({("k-col", "mine")}))
    graph.get_users_with_permission_to_node = AsyncMock(
        return_value=[MagicMock(user_id="me"), MagicMock(user_id="colleague"), MagicMock(user_id=None)],
    )
    body = {"userIds": [], "recordIds": ["mine"], "allReaders": True}

    out = await revoke_attachment_permissions(_request(body), graph, CLAIMS)

    graph.get_users_with_permission_to_node.assert_awaited_once()
    assert graph.get_users_with_permission_to_node.await_args.kwargs == {"raise_on_error": True}
    edges = graph.batch_delete_edges.await_args.args[0]
    assert [(e["from_id"], e["to_id"]) for e in edges] == [("k-col", "mine")]
    assert out == {"revoked": 1}


@pytest.mark.asyncio
async def test_revoke_without_all_readers_never_lists_the_records_holders() -> None:
    graph = _graph({"mine": _attachment()}, owned={"mine"}, users=USERS, readers=frozenset({("k-col", "mine")}))
    body = {"userIds": [], "recordIds": ["mine"]}

    out = await revoke_attachment_permissions(_request(body), graph, CLAIMS)

    graph.get_users_with_permission_to_node.assert_not_called()
    assert out == {"revoked": 0}
