"""A chat's life after its delete: who loses access at once, and what the purge erases after the grace window.

Deleting a conversation takes away at once what its sharees could still read: the READER grants on its attachments go,
and the session records that its access was revoked (``accessRevokedAt``). The janitor's ``conversationPurge`` then
erases the deleted chat once ``softDeleteGraceDays`` has passed: its session, its messages, and its attachments with
their stored bytes. An attachment a sent message carries cannot be removed on its own (409); an upload no message
carries can, and one left unsent is swept by ``chatAbandonedUploads`` after ``abandonedUploadHours``.

The integration stack shortens the grace windows to 60s and the task intervals to 20s; the purges are dry runs by
default, so each test turns on the one it checks and puts the setting back. Chats are read from MongoDB directly; on a
stack whose chats live elsewhere the store checks skip.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
import requests
from bson import ObjectId
from pipeshub_client import PipeshubClient  # type: ignore[import-not-found]
from pymongo import MongoClient

from helper.agui_sse import (
    conversation_created_value,
    is_conversation_created,
    is_root_error,
    is_root_finished,
    iter_sse_envelopes,
    run_finished_result,
)
from helper.blob_store import BlobStoreProbe
from helper.config import MONGO_DB_NAME, MONGO_URI
from helper.conversation_seeds import seed_query
from helper.data_retention import retention_changed
from helper.graph_provider import GraphProviderProtocol  # type: ignore[import-not-found]
from helper.mongo_store import MongoStoreProbe
from helper.second_user import (
    NO_ACCESS_STATUSES,
    create_second_user,
    delete_second_user,
)

pytestmark = [pytest.mark.integration, pytest.mark.cleanup, pytest.mark.asyncio(loop_scope="session")]

PURGE_TIMEOUT_SEC = int(os.getenv("CHAT_PURGE_IT_TIMEOUT", "600"))
CHAT_TIMEOUT_SEC = 240
RECORDS = "records"
CONVERSATIONS = "/api/v1/conversations"


# --------------------------------------------------------------------------- #
# API
# --------------------------------------------------------------------------- #


def _upload(client: PipeshubClient, label: str) -> dict[str, Any]:
    """One text attachment uploaded and not sent; answers its ref (``recordId``, ``recordName``, ``mimeType``...)."""
    name = f"it-chat-{label}-{uuid.uuid4().hex[:8]}.txt"
    resp = requests.post(
        f"{client.base_url}{CONVERSATIONS}/attachments/upload",
        headers={"Authorization": client._headers()["Authorization"]},
        files=[("files", (name, f"Chat lifecycle {label} {uuid.uuid4().hex}\n".encode(), "text/plain"))],
        timeout=client.timeout_seconds,
    )
    assert resp.status_code < 300, f"uploading {name}: {resp.status_code} {resp.text[:300]}"
    refs = resp.json().get("attachments") or []
    assert len(refs) == 1 and refs[0].get("recordId"), f"the upload answered no attachment: {resp.text[:300]}"
    return refs[0]


def _chat(client: PipeshubClient, attachments: list[dict[str, Any]] | None = None) -> str:
    """A new conversation whose first message carries ``attachments``; answers its id once the turn finished."""
    body: dict[str, Any] = {"query": seed_query(uuid.uuid4().hex[:8]), "chatMode": "internal_search"}
    if attachments:
        body["attachments"] = [
            {k: ref[k] for k in ("recordId", "recordName", "mimeType", "extension", "virtualRecordId") if ref.get(k)}
            for ref in attachments
        ]
    conversation_id = ""
    with requests.post(
        f"{client.base_url}{CONVERSATIONS}/stream",
        headers={**client._headers(), "Accept": "text/event-stream"},
        json=body, stream=True, timeout=CHAT_TIMEOUT_SEC,
    ) as resp:
        assert resp.status_code == 200, f"starting a chat: {resp.status_code} {resp.text[:300]}"
        for envelope in iter_sse_envelopes(resp):
            try:
                payload = json.loads(envelope["data"])
            except json.JSONDecodeError:
                continue
            if is_conversation_created(payload):
                conversation_id = str(conversation_created_value(payload).get("conversationId") or conversation_id)
            elif is_root_error(envelope["event"], payload):
                raise AssertionError(f"the chat stream failed: {payload!r}")
            elif is_root_finished(envelope["event"], payload):
                conversation = run_finished_result(payload).get("conversation") or {}
                conversation_id = str(conversation.get("_id") or conversation_id)
                break
        else:
            raise AssertionError("the chat stream ended without RUN_FINISHED")
    assert conversation_id, "the chat stream never named its conversation"
    return conversation_id


def _delete_chat(client: PipeshubClient, conversation_id: str) -> requests.Response:
    return client.request("DELETE", f"{CONVERSATIONS}/{conversation_id}")


def _remove_attachment(client: PipeshubClient, record_id: str) -> requests.Response:
    return client.request("DELETE", f"{CONVERSATIONS}/attachments/{record_id}")


def _quietly(action: Callable[[], Any]) -> None:
    try:
        action()
    except Exception:  # noqa: BLE001 - teardown must not mask the test's own failure
        pass


# --------------------------------------------------------------------------- #
# Stores
# --------------------------------------------------------------------------- #


def _chat_db() -> Any:  # noqa: ANN401
    return MongoClient(MONGO_URI, serverSelectionTimeoutMS=10000)


def _session(conversation_id: str) -> dict[str, Any] | None:
    with _chat_db() as mongo:
        return mongo[MONGO_DB_NAME].chatSessions.find_one({"_id": ObjectId(conversation_id)})


def _message_count(conversation_id: str) -> int:
    with _chat_db() as mongo:
        return mongo[MONGO_DB_NAME].chatSessionMessages.count_documents({"sessionId": ObjectId(conversation_id)})


def _require_mongo_chats(conversation_id: str) -> None:
    if _session(conversation_id) is None:
        pytest.skip("chats are not stored in MongoDB on this stack; the store checks read chatSessions there")


async def _until(check: Callable[[], Awaitable[Any]], description: str, timeout: float, interval: float = 5) -> Any:  # noqa: ANN401
    deadline = time.monotonic() + timeout
    while True:
        value = await check()
        if value:
            return value
        assert time.monotonic() < deadline, f"timed out after {timeout}s waiting for {description}"
        await asyncio.sleep(interval)


async def _record(graph_provider: GraphProviderProtocol, record_id: str) -> dict[str, Any] | None:
    return await graph_provider.get_document(record_id, RECORDS)


async def _readers(graph_provider: GraphProviderProtocol, record_id: str) -> set[str]:
    users = await graph_provider.get_users_with_permission_to_node(record_id, RECORDS)
    return {str(u.email).lower() for u in users}


async def _stored(
    graph_provider: GraphProviderProtocol, mongo_store: MongoStoreProbe, blob_store: BlobStoreProbe, record_id: str,
) -> tuple[str, str]:
    """The upload's storage document id (its record's ``externalRecordId``) and folder, checked present first."""
    record = await _record(graph_provider, record_id)
    assert record, f"attachment {record_id} is not in the graph after its upload"
    document_id = str(record.get("externalRecordId") or "")
    assert document_id, f"attachment {record_id} names no storage document: {record}"
    document = await mongo_store.assert_document_present(document_id)
    folder = str(document.get("documentPath") or "")
    assert folder, f"storage document {document_id} names no path: {document}"
    await blob_store.assert_blobs_present(folder)
    return document_id, folder


async def _assert_attachment_erased(
    graph_provider: GraphProviderProtocol, mongo_store: MongoStoreProbe, blob_store: BlobStoreProbe,
    record_id: str, stored: tuple[str, str], timeout: float,
) -> None:
    async def record_gone() -> bool:
        return await _record(graph_provider, record_id) is None

    await _until(record_gone, f"attachment record {record_id} to leave the graph", timeout)
    document_id, folder = stored
    await mongo_store.assert_document_gone(document_id)
    await blob_store.assert_blobs_gone(folder)


# --------------------------------------------------------------------------- #
# Tests
# --------------------------------------------------------------------------- #


async def test_delete_revokes_a_sharee_at_once(
    pipeshub_client: PipeshubClient, graph_provider: GraphProviderProtocol,
) -> None:
    client = pipeshub_client
    sharee = create_second_user(client)
    conversation_id = ""
    try:
        attachment = _upload(client, "shared")
        record_id = attachment["recordId"]
        conversation_id = _chat(client, [attachment])
        resp = client.request("POST", f"{CONVERSATIONS}/{conversation_id}/share",
                              json={"userIds": [sharee.user_id], "accessLevel": "read"})
        assert resp.status_code == 200, f"sharing {conversation_id}: {resp.status_code} {resp.text[:300]}"
        # Opening the chat grants the sharee READER on its attachments, as the share does.
        opened = sharee.get(f"{CONVERSATIONS}/{conversation_id}")
        assert opened.status_code == 200, f"the sharee cannot open the shared chat: {opened.status_code} {opened.text[:200]}"

        async def sharee_reads() -> bool:
            return sharee.email.lower() in await _readers(graph_provider, record_id)

        await _until(sharee_reads, f"{sharee.email} to be granted the shared chat's attachment", timeout=60)

        resp = _delete_chat(client, conversation_id)
        assert resp.status_code == 200, f"deleting {conversation_id}: {resp.status_code} {resp.text[:300]}"

        after = sharee.get(f"{CONVERSATIONS}/{conversation_id}")
        assert after.status_code in NO_ACCESS_STATUSES, (
            f"the sharee still opens the deleted chat: {after.status_code} {after.text[:200]}")
        # No janitor run in between: the delete itself takes the grant away.
        assert sharee.email.lower() not in await _readers(graph_provider, record_id), (
            f"{sharee.email} still reads attachment {record_id} right after the chat's delete")
        session = _session(conversation_id)
        assert session is None or isinstance(session.get("accessRevokedAt"), (int, float)), (
            f"the deleted chat does not record that its access was revoked: {session}")
    finally:
        if conversation_id:
            _quietly(lambda: _delete_chat(client, conversation_id))
        delete_second_user(client, sharee)


async def test_deleted_chat_is_purged_after_the_grace_window(
    pipeshub_client: PipeshubClient, graph_provider: GraphProviderProtocol,
    mongo_store: MongoStoreProbe, blob_store: BlobStoreProbe,
) -> None:
    client = pipeshub_client
    attachment = _upload(client, "purged")
    record_id = attachment["recordId"]
    conversation_id = _chat(client, [attachment])
    try:
        _require_mongo_chats(conversation_id)
        assert _message_count(conversation_id) > 0, f"chat {conversation_id} has no messages before its delete"
        stored = await _stored(graph_provider, mongo_store, blob_store, record_id)

        resp = _delete_chat(client, conversation_id)
        assert resp.status_code == 200, f"deleting {conversation_id}: {resp.status_code} {resp.text[:300]}"

        with retention_changed(client, tasks={"conversationPurge": {"enabled": True, "dryRun": False}}):
            async def session_gone() -> bool:
                return _session(conversation_id) is None

            await _until(session_gone, f"deleted chat {conversation_id} to be purged (is conversationPurge live?)",
                         PURGE_TIMEOUT_SEC, interval=10)

        assert _message_count(conversation_id) == 0, f"the purged chat {conversation_id} left messages behind"
        await _assert_attachment_erased(graph_provider, mongo_store, blob_store, record_id, stored, timeout=60)
    finally:
        _quietly(lambda: _delete_chat(client, conversation_id))


async def test_a_sent_attachment_cannot_be_removed_but_an_unsent_one_can(
    pipeshub_client: PipeshubClient, graph_provider: GraphProviderProtocol,
    mongo_store: MongoStoreProbe, blob_store: BlobStoreProbe,
) -> None:
    client = pipeshub_client
    sent = _upload(client, "sent")
    unsent = _upload(client, "unsent")
    conversation_id = ""
    try:
        conversation_id = _chat(client, [sent])

        resp = _remove_attachment(client, sent["recordId"])
        assert resp.status_code == 409, (
            f"removing an attachment a sent message carries answered {resp.status_code}: {resp.text[:200]}")
        assert await _record(graph_provider, sent["recordId"]), "the refused remove still erased the sent attachment"

        stored = await _stored(graph_provider, mongo_store, blob_store, unsent["recordId"])
        resp = _remove_attachment(client, unsent["recordId"])
        assert resp.status_code == 204, f"removing an unsent attachment: {resp.status_code} {resp.text[:200]}"
        await _assert_attachment_erased(
            graph_provider, mongo_store, blob_store, unsent["recordId"], stored, timeout=30)
    finally:
        if conversation_id:
            _quietly(lambda: _delete_chat(client, conversation_id))
        _quietly(lambda: _remove_attachment(client, unsent["recordId"]))


async def test_an_abandoned_upload_is_swept_and_a_sent_one_kept(
    pipeshub_client: PipeshubClient, graph_provider: GraphProviderProtocol,
    mongo_store: MongoStoreProbe, blob_store: BlobStoreProbe,
) -> None:
    client = pipeshub_client
    abandoned = _upload(client, "abandoned")
    sent = _upload(client, "kept")
    conversation_id = ""
    try:
        record = await _record(graph_provider, abandoned["recordId"])
        if record and "awaitingSend" in record:
            pytest.skip("uploads are tracked on this stack (awaitingSend); chatAbandonedUploads sweeps untracked ones")
        conversation_id = _chat(client, [sent])
        stored = await _stored(graph_provider, mongo_store, blob_store, abandoned["recordId"])

        with retention_changed(client, tasks={"chatAbandonedUploads": {"enabled": True, "dryRun": False}}):
            await _assert_attachment_erased(
                graph_provider, mongo_store, blob_store, abandoned["recordId"], stored, PURGE_TIMEOUT_SEC)

        assert await _record(graph_provider, sent["recordId"]), (
            f"the sweep erased attachment {sent['recordId']}, which a live chat's message carries")
    finally:
        if conversation_id:
            _quietly(lambda: _delete_chat(client, conversation_id))
        _quietly(lambda: _remove_attachment(client, abandoned["recordId"]))
