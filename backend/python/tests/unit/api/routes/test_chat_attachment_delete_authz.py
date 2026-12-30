"""`DELETE /api/v1/chat/attachments/{record_id}` removes a record node and all its edges, and
the id comes from the client. It must not be a way around the rule on
`DELETE /api/v1/records/{id}`: only a chat attachment the caller owns may go.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

import app.edition_config  # noqa: F401  (binds the edition seams before any router loads)
from app.api.routes.chatbot import delete_chat_attachment
from app.config.constants.arangodb import Connectors
from app.services.chat_attachments.abandoned import CarriedLookupError
from app.services.chat_attachments.uploads import UPLOADER_USER_FIELD

ORG_A = "org-A"
ORG_B = "org-B"
RECORD_ID = "rec-1"
ATTACHMENT = {
    "orgId": ORG_A, "origin": "UPLOAD", "connectorName": Connectors.ATTACHMENTS.value,
    "connectorId": f"attachments_{ORG_A}",
}


def _request(org_id: str = ORG_A, user_id: str = "user-a") -> MagicMock:
    req = MagicMock()
    req.state.user = {"orgId": org_id, "userId": user_id}
    return req


def _provider(record: dict | None, permission: dict | None = None, user: dict | None = None) -> MagicMock:
    provider = MagicMock()
    provider.get_document = AsyncMock(return_value=record)
    provider.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-a"} if user is None else user)
    provider.get_edge = AsyncMock(return_value=permission)
    provider.delete_nodes_and_edges = AsyncMock()
    provider.delete_nodes = AsyncMock()
    return provider


def _assert_untouched(provider: MagicMock) -> None:
    provider.delete_nodes_and_edges.assert_not_awaited()
    provider.delete_nodes.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "record",
    [
        {"orgId": ORG_A, "origin": "CONNECTOR", "connectorName": "DRIVE", "connectorId": "conn-1"},
        {"orgId": ORG_A, "origin": "CONNECTOR", "connectorName": "CONFLUENCE", "connectorId": "conn-1"},
        {"orgId": ORG_A, "origin": "UPLOAD", "connectorName": "KB", "connectorId": "kb-1"},
        {"orgId": ORG_A, "origin": "UPLOAD", "connectorName": "CODING_SANDBOX"},
        {"orgId": ORG_A, "origin": "UPLOAD"},
    ],
    ids=["drive", "confluence", "kb-upload", "artifact", "legacy-no-connector-name"],
)
async def test_other_kinds_of_record_are_not_removed_even_by_their_owner(record: dict) -> None:
    provider = _provider(record, permission={"role": "OWNER"})

    with pytest.raises(HTTPException) as exc:
        await delete_chat_attachment(RECORD_ID, _request(), provider)

    assert exc.value.status_code == 404
    _assert_untouched(provider)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "permission",
    [None, {"role": "READER"}, {"role": "WRITER"}, {"role": "owner"}, {}],
    ids=["no-permission", "reader", "writer", "wrong-case", "no-role"],
)
async def test_an_attachment_the_caller_does_not_own_is_not_removed(permission: dict | None) -> None:
    provider = _provider(ATTACHMENT, permission=permission)

    with pytest.raises(HTTPException) as exc:
        await delete_chat_attachment(RECORD_ID, _request(), provider)

    assert exc.value.status_code == 404
    _assert_untouched(provider)


@pytest.mark.asyncio
async def test_a_caller_with_no_user_in_the_graph_removes_nothing() -> None:
    provider = _provider(ATTACHMENT, permission={"role": "OWNER"}, user={})
    provider.get_user_by_user_id = AsyncMock(return_value=None)

    with pytest.raises(HTTPException) as exc:
        await delete_chat_attachment(RECORD_ID, _request(), provider)

    assert exc.value.status_code == 404
    _assert_untouched(provider)


@pytest.mark.asyncio
async def test_a_request_without_a_user_removes_nothing() -> None:
    provider = _provider(ATTACHMENT, permission={"role": "OWNER"})

    with pytest.raises(HTTPException) as exc:
        await delete_chat_attachment(RECORD_ID, _request(user_id=""), provider)

    assert exc.value.status_code == 404
    _assert_untouched(provider)


@pytest.mark.asyncio
async def test_another_orgs_attachment_is_refused() -> None:
    provider = _provider(
        {**ATTACHMENT, "orgId": ORG_B, "connectorId": f"attachments_{ORG_B}"}, permission={"role": "OWNER"}
    )

    with pytest.raises(HTTPException) as exc:
        await delete_chat_attachment(RECORD_ID, _request(), provider)

    # The same answer as a missing id, so another org's record id is never confirmed.
    assert exc.value.status_code == 404
    _assert_untouched(provider)


@pytest.mark.asyncio
async def test_a_request_without_org_context_is_refused() -> None:
    provider = _provider(ATTACHMENT, permission={"role": "OWNER"})

    with pytest.raises(HTTPException) as exc:
        await delete_chat_attachment(RECORD_ID, _request(org_id=""), provider)

    assert exc.value.status_code == 400
    _assert_untouched(provider)


@pytest.mark.asyncio
async def test_the_owner_removes_their_own_attachment() -> None:
    provider = _provider(ATTACHMENT, permission={"role": "OWNER"})

    with patch("app.api.routes.chatbot.NodeCarriedLookup", return_value=AsyncMock(return_value=set())) as lookup:
        await delete_chat_attachment(RECORD_ID, _request(), provider, MagicMock())

    # The record names no uploader, so none is named to Node either.
    assert lookup.return_value.await_args.args == (ORG_A, [RECORD_ID], {})

    provider.get_edge.assert_awaited_once()
    assert provider.get_edge.await_args.kwargs["from_id"] == "user-key-a"
    assert provider.get_edge.await_args.kwargs["to_id"] == RECORD_ID
    # The FILES node, then the RECORDS node with its edges (CLEANUP-G5: stored bytes go first).
    assert [c.args[1] for c in provider.delete_nodes_and_edges.await_args_list] == ["files", "records"]


@pytest.mark.asyncio
async def test_an_attachment_that_is_already_gone_is_not_found() -> None:
    provider = _provider(None)

    with pytest.raises(HTTPException) as exc:
        await delete_chat_attachment(RECORD_ID, _request(), provider)

    assert exc.value.status_code == 404
    _assert_untouched(provider)


@pytest.mark.asyncio
async def test_an_attachment_a_sent_message_carries_is_kept() -> None:
    provider = _provider(ATTACHMENT, permission={"role": "OWNER"})

    with patch("app.api.routes.chatbot.NodeCarriedLookup", return_value=AsyncMock(return_value={RECORD_ID})):
        with pytest.raises(HTTPException) as exc:
            await delete_chat_attachment(RECORD_ID, _request(), provider, MagicMock())

    assert exc.value.status_code == 409
    _assert_untouched(provider)


async def _a_message_by_somebody_else(_org: str, record_ids: list[str], uploaders: dict[str, str]) -> set[str]:
    """Node's answer when the only message that shows the file is noted as somebody else's: it keeps the file unless
    the file is known to be another person's (`rowsCarrying`)."""
    return {rid for rid in record_ids if uploaders.get(rid) in (None, "user-b")}


@pytest.mark.asyncio
async def test_an_attachment_without_a_recorded_uploader_is_kept_while_somebody_elses_message_shows_it() -> None:
    """The OWNER edge lets the caller ask; it does not say who uploaded the file."""
    provider = _provider(ATTACHMENT, permission={"role": "OWNER"})

    with patch("app.api.routes.chatbot.NodeCarriedLookup", return_value=_a_message_by_somebody_else):
        with pytest.raises(HTTPException) as exc:
            await delete_chat_attachment(RECORD_ID, _request(), provider, MagicMock())

    assert exc.value.status_code == 409
    _assert_untouched(provider)


@pytest.mark.asyncio
async def test_a_recorded_upload_goes_although_somebody_elses_message_names_it() -> None:
    provider = _provider({**ATTACHMENT, UPLOADER_USER_FIELD: "user-a"}, permission={"role": "OWNER"})

    with patch("app.api.routes.chatbot.NodeCarriedLookup", return_value=_a_message_by_somebody_else):
        await delete_chat_attachment(RECORD_ID, _request(), provider, MagicMock())

    assert [c.args[1] for c in provider.delete_nodes_and_edges.await_args_list] == ["files", "records"]


@pytest.mark.asyncio
async def test_nothing_is_removed_when_node_cannot_say_whether_a_message_carries_it() -> None:
    provider = _provider(ATTACHMENT, permission={"role": "OWNER"})

    with patch(
        "app.api.routes.chatbot.NodeCarriedLookup",
        return_value=AsyncMock(side_effect=CarriedLookupError("status 500")),
    ):
        with pytest.raises(HTTPException) as exc:
            await delete_chat_attachment(RECORD_ID, _request(), provider, MagicMock())

    assert exc.value.status_code == 503
    _assert_untouched(provider)


@pytest.mark.asyncio
async def test_node_is_not_asked_about_an_attachment_the_caller_does_not_own() -> None:
    provider = _provider(ATTACHMENT, permission=None)

    with patch("app.api.routes.chatbot.NodeCarriedLookup") as lookup:
        with pytest.raises(HTTPException) as exc:
            await delete_chat_attachment(RECORD_ID, _request(), provider, MagicMock())

    assert exc.value.status_code == 404
    lookup.assert_not_called()
