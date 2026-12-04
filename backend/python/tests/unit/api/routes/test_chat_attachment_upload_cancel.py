"""An upload whose caller went away (a removed chip, a closed tab, Node's abort) stops, and leaves nothing behind.

Without this a deck went on being read, stored and described for up to the whole upload budget after nobody could
use it, and its record stayed in the graph. The last test runs a real server, a real socket closed mid-read, and a
real parse worker.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import socket
import threading
import time
import uuid
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.parsers import parse_pool
from tests.support import presentation_decks as decks
from tests.support.free_port import free_port
from tests.support.presentation_worker_jobs import RELEASE_ENV, held_deck

if TYPE_CHECKING:
    from pathlib import Path

PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"


def _request(content: bytes, disconnect_after: float) -> MagicMock:
    req = MagicMock()
    req.json = AsyncMock(return_value={"attachments": [{
        "fileName": "deck.pptx", "mimeType": PPTX, "size": len(content),
        "contentBase64": base64.b64encode(content).decode("ascii"),
    }]})
    req.state.user = {"orgId": "org-1", "userId": "user-1", "isServiceAccount": False}
    req.app.container = MagicMock()
    started = time.monotonic()

    async def is_disconnected() -> bool:
        return time.monotonic() - started >= disconnect_after

    req.is_disconnected = is_disconnected
    return req


@pytest.mark.asyncio
async def test_a_deck_upload_whose_caller_went_away_stops_reading_and_stores_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    from app.api.routes.chatbot import upload_chat_attachments
    from app.utils.logger import log_record_fields

    caplog.set_level(logging.INFO, logger="app.api.routes.chatbot")

    cancelled = asyncio.Event()

    async def reading(*_args: Any, **_kwargs: Any) -> None:  # noqa: ANN401
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    blob = AsyncMock(save_binary_to_storage=AsyncMock(return_value=("doc-1", None)))
    graph = AsyncMock()
    graph.get_user_by_user_id = AsyncMock(return_value={"_key": "uk"})
    with patch("app.api.routes.chatbot.BlobStorage", return_value=blob), patch(
        "app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock()
    ), patch("app.api.routes.chatbot._DISCONNECT_POLL_S", 0.05), patch(
        "app.services.chat_attachments.presentations.parse_pool.submit_dedicated", reading,
    ), patch("app.api.routes.chatbot.write_attachment_graph", new_callable=AsyncMock) as write:
        response = await upload_chat_attachments(_request(decks.text_deck(1), 0.2), graph, AsyncMock())

    assert response.status_code == 499
    assert cancelled.is_set()
    blob.purge_document.assert_awaited_once_with("org-1", "doc-1")
    write.assert_not_called()
    [line] = [r for r in caplog.records if r.getMessage() == "chat_attachment.upload"]
    assert log_record_fields(line)["outcome"] == "client_disconnected"


@pytest.mark.asyncio
async def test_an_upload_cancelled_while_its_images_are_described_takes_its_records_back_out() -> None:
    from app.api.routes.chatbot import upload_chat_attachments
    from app.models.blocks import BlocksContainer

    describing = asyncio.Event()
    vision_call_cancelled = asyncio.Event()

    async def index(_ctx: object) -> None:
        describing.set()
        try:
            await asyncio.Event().wait()  # a vision call that has not answered
        except asyncio.CancelledError:
            vision_call_cancelled.set()
            raise

    async def read(*_args: Any, **_kwargs: Any) -> BlocksContainer:  # noqa: ANN401
        return BlocksContainer(blocks=[], block_groups=[])

    blob = AsyncMock(save_binary_to_storage=AsyncMock(return_value=("doc-1", None)))
    graph = AsyncMock()
    graph.get_user_by_user_id = AsyncMock(return_value={"_key": "uk"})
    with patch("app.api.routes.chatbot.BlobStorage", return_value=blob), patch(
        "app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock()
    ), patch("app.api.routes.chatbot._DISCONNECT_POLL_S", 0.05), patch(
        "app.services.chat_attachments.presentations.parse_pool.submit_dedicated", read,
    ), patch("app.api.routes.chatbot.write_attachment_graph", new_callable=AsyncMock), patch(
        "app.api.routes.chatbot.SinkOrchestrator", return_value=MagicMock(index=index),
    ), patch("app.api.routes.chatbot.convert_record_dict_to_record", return_value=MagicMock()), patch(
        "app.api.routes.chatbot.TransformContext", MagicMock(),
    ):
        response = await upload_chat_attachments(_request(decks.text_deck(1), 0.3), graph, AsyncMock())

    assert describing.is_set()
    assert vision_call_cancelled.is_set()
    assert response.status_code == 499
    assert graph.delete_nodes_and_edges.await_count == 2  # RECORDS, then FILES
    blob.purge_document.assert_awaited_once_with("org-1", "doc-1")


@pytest.mark.asyncio
async def test_an_upload_still_answers_when_its_request_cannot_say_whether_the_caller_is_there() -> None:
    from app.api.routes.chatbot import _until_disconnected

    async def work() -> str:
        await asyncio.sleep(0.2)
        return "done"

    req = MagicMock()
    req.is_disconnected = AsyncMock(side_effect=RuntimeError("no receive channel"))

    with patch("app.api.routes.chatbot._DISCONNECT_POLL_S", 0.05):
        assert await _until_disconnected(req, work()) == "done"


class _Rollback:
    """An upload that waits until cancelled, then rolls back until released, noting a cancel that interrupts it."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.rolling_back = asyncio.Event()
        self.release = asyncio.Event()
        self.rolled_back = False
        self.interrupted = False

    async def __call__(self) -> str:
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.rolling_back.set()
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.interrupted = True
                raise
            self.rolled_back = True
            raise
        return "unreachable"


async def _pump() -> None:
    """Let every ready callback run, so a cancel just sent has reached whatever it reaches."""
    for _ in range(10):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_a_shutdown_during_a_disconnected_uploads_rollback_waits_for_it_then_goes_on() -> None:
    """The disconnect cancels the upload once; a later cancel of the route must not cut its rollback short."""
    from app.api.routes.chatbot import _until_disconnected

    upload = _Rollback()
    req = MagicMock()
    req.is_disconnected = AsyncMock(return_value=True)
    with patch("app.api.routes.chatbot._DISCONNECT_POLL_S", 0.01):
        route = asyncio.ensure_future(_until_disconnected(req, upload()))
        await asyncio.wait_for(upload.rolling_back.wait(), 5)
        route.cancel()
        await _pump()
        assert not upload.interrupted and not route.done()
        upload.release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(route, 5)

    assert upload.rolled_back and not upload.interrupted


@pytest.mark.asyncio
async def test_a_second_cancel_of_the_route_does_not_reach_the_uploads_rollback() -> None:
    from app.api.routes.chatbot import _until_disconnected

    upload = _Rollback()
    req = MagicMock()
    req.is_disconnected = AsyncMock(return_value=False)
    with patch("app.api.routes.chatbot._DISCONNECT_POLL_S", 0.01):
        route = asyncio.ensure_future(_until_disconnected(req, upload()))
        await asyncio.wait_for(upload.started.wait(), 5)
        route.cancel()
        await asyncio.wait_for(upload.rolling_back.wait(), 5)
        route.cancel()
        await _pump()
        assert not upload.interrupted and not route.done()
        upload.release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(route, 5)

    assert upload.rolled_back and not upload.interrupted


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        _, status = os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        return True
    return status == 0


@pytest.mark.timeout(180)
def test_a_real_client_that_closes_its_socket_mid_read_stops_the_parse_worker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import uvicorn

    from app import query_main
    from app.api.routes import chatbot

    monkeypatch.setenv(RELEASE_ENV, str(tmp_path / f"never-{uuid.uuid4().hex}"))
    monkeypatch.setenv(parse_pool.WORKERS_ENV, "1")
    monkeypatch.delenv("PARSE_LANES", raising=False)
    monkeypatch.delenv("PARSE_ADMISSION", raising=False)
    workers: list[int] = []
    spawn = parse_pool._Worker.__init__

    def recording(self: Any, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        spawn(self, *args, **kwargs)
        workers.append(self.process.pid)

    async def authenticated(request: Any) -> None:  # noqa: ANN401
        request.state.user = {"orgId": "org-1", "userId": "user-1", "isServiceAccount": False}

    blob = AsyncMock(save_binary_to_storage=AsyncMock(return_value=("doc-1", None)))
    write = AsyncMock()
    graph = AsyncMock()
    graph.get_user_by_user_id = AsyncMock(return_value={"_key": "uk"})
    # The service's own app, its middleware included: what reads a disconnect off the socket is part of the test.
    app = query_main.app
    monkeypatch.setattr(app, "container", MagicMock(), raising=False)
    monkeypatch.setattr(query_main, "authMiddleware", authenticated)
    monkeypatch.setitem(app.dependency_overrides, query_main.get_initialized_container, lambda: MagicMock())
    monkeypatch.setitem(app.dependency_overrides, chatbot.get_graph_provider, lambda: graph)
    monkeypatch.setitem(app.dependency_overrides, chatbot.get_config_service, lambda: AsyncMock())

    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="off"))
    body = json.dumps({"attachments": [{
        "fileName": "deck.pptx", "mimeType": PPTX, "size": 1,
        "contentBase64": base64.b64encode(decks.text_deck(2)).decode("ascii"),
    }]}).encode()

    with patch.object(parse_pool._Worker, "__init__", recording), patch(
        "app.api.routes.chatbot.BlobStorage", return_value=blob,
    ), patch("app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock()), patch(
        "app.api.routes.chatbot.write_attachment_graph", write,
    ), patch("app.services.chat_attachments.presentations.presentation_to_blocks", held_deck):
        parse_pool.set_resource_governor(MagicMock(ceilings=SimpleNamespace(heavy=2)))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        try:
            for _ in range(200):
                if server.started:
                    break
                time.sleep(0.05)
            client = socket.create_connection(("127.0.0.1", port))
            client.sendall(
                b"POST /api/v1/chat/attachments/upload HTTP/1.1\r\nHost: localhost\r\n"
                b"Content-Type: application/json\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
            )
            for _ in range(600):
                if workers and blob.save_binary_to_storage.await_count:
                    break
                time.sleep(0.05)
            time.sleep(1.0)  # the deck is held in its worker
            assert workers and _alive(workers[-1])

            client.close()

            for _ in range(200):
                if not _alive(workers[-1]) and blob.purge_document.await_count:
                    break
                time.sleep(0.05)
            assert not _alive(workers[-1])
            blob.purge_document.assert_awaited_once_with("org-1", "doc-1")
            write.assert_not_called()
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            parse_pool.shutdown_parse_pool()
            parse_pool.set_resource_governor(None)


@pytest.mark.asyncio
async def test_a_cancel_that_lands_while_the_file_is_written_still_purges_it() -> None:
    from app.api.routes.chatbot import (
        AttachmentUploadRequest,
        _parse_body,
        _upload_chat_attachments,
    )

    writing = asyncio.Event()

    async def slow_save(**_kwargs: Any) -> tuple[str, None]:  # noqa: ANN401
        writing.set()
        await asyncio.sleep(0.3)
        return "doc-late", None

    blob = AsyncMock(save_binary_to_storage=slow_save)
    graph = AsyncMock()
    graph.get_user_by_user_id = AsyncMock(return_value={"_key": "uk"})
    req = _request(b"hello", 999)
    payload = await _parse_body(req, AttachmentUploadRequest, "x")
    req.json.return_value["attachments"][0]["mimeType"] = "text/plain"
    payload.attachments[0].mimeType = "text/plain"
    with patch("app.api.routes.chatbot.BlobStorage", return_value=blob), patch(
        "app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock()
    ):
        task = asyncio.ensure_future(_upload_chat_attachments(req, payload, graph, AsyncMock()))
        await writing.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    blob.purge_document.assert_awaited_once_with("org-1", "doc-late")


class _StoreThatCommitsLate:
    """A store that holds a write it received and commits it later whatever its client does: cancelling the client's
    call only stops the client waiting for the answer, as with a request already on the wire."""

    def __init__(self, commit_after: float) -> None:
        self.commit_after = commit_after
        self.documents: set[str] = set()
        self.received = asyncio.Event()
        self.committed = asyncio.Event()

    async def write(self, virtual_record_id: str) -> None:
        answered = asyncio.get_running_loop().create_future()

        def commit() -> None:
            self.documents.add(virtual_record_id)
            self.committed.set()
            if not answered.done():
                answered.set_result(None)

        asyncio.get_running_loop().call_later(self.commit_after, commit)
        self.received.set()
        await answered

    async def purge_virtual_record_documents(self, _org_id: str, virtual_record_id: str) -> int:
        present = virtual_record_id in self.documents
        self.documents.discard(virtual_record_id)
        return int(present)


@pytest.mark.asyncio
async def test_a_store_write_that_commits_after_the_deadline_and_the_purge_is_undone_once_it_lands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api.routes import chatbot
    from app.models.blocks import BlocksContainer
    from app.modules.transformers import sink_orchestrator

    monkeypatch.setattr(sink_orchestrator, "_LANDED_DEADLINE_S", 0.05)
    store = _StoreThatCommitsLate(commit_after=0.4)

    async def index(ctx: SimpleNamespace) -> None:
        await sink_orchestrator._landed(store.write(ctx.record.virtual_record_id))

    async def read(*_args: Any, **_kwargs: Any) -> BlocksContainer:  # noqa: ANN401
        return BlocksContainer(blocks=[], block_groups=[])

    blob = AsyncMock(
        save_binary_to_storage=AsyncMock(return_value=("doc-1", None)),
        purge_virtual_record_documents=store.purge_virtual_record_documents,
    )
    graph = AsyncMock()
    graph.get_user_by_user_id = AsyncMock(return_value={"_key": "uk"})
    req = _request(decks.text_deck(1), 999)
    payload = await chatbot._parse_body(req, chatbot.AttachmentUploadRequest, "x")
    with patch("app.api.routes.chatbot.BlobStorage", return_value=blob), patch(
        "app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock()
    ), patch(
        "app.services.chat_attachments.presentations.parse_pool.submit_dedicated", read,
    ), patch("app.api.routes.chatbot.write_attachment_graph", new_callable=AsyncMock), patch(
        "app.api.routes.chatbot.SinkOrchestrator", return_value=MagicMock(index=index),
    ), patch("app.api.routes.chatbot.convert_record_dict_to_record", return_value=MagicMock()), patch(
        "app.api.routes.chatbot.TransformContext", lambda record, settings: SimpleNamespace(record=record),
    ):
        upload = asyncio.ensure_future(chatbot._upload_chat_attachments(req, payload, graph, AsyncMock()))
        await asyncio.wait_for(store.received.wait(), 5)
        upload.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(upload, 5)
        rollbacks_before_the_commit = graph.delete_nodes_and_edges.await_count
        assert not store.committed.is_set(), "the upload's own undo must not have waited for the late write"

        await asyncio.wait_for(store.committed.wait(), 5)
        await asyncio.wait_for(asyncio.gather(*getattr(chatbot, "_late_undos", set())), 5)
        await _pump()

    assert store.documents == set(), "the write that landed after the purge was left behind"
    assert rollbacks_before_the_commit == 2
    assert graph.delete_nodes_and_edges.await_count == 4  # undone once more, after the write landed


class _Kv:
    """The key-value store behind ``ConfigurationService``: what a marker is written to and the janitor reads back."""

    def __init__(self) -> None:
        self.values: dict[str, Any] = {}

    async def set_config(self, key: str, value: Any, **_kwargs: Any) -> bool:  # noqa: ANN401
        self.values[key] = value
        return True

    async def get_config(self, key: str, default: Any = None, **_kwargs: Any) -> Any:  # noqa: ANN401
        return self.values.get(key, default)

    async def list_keys_in_directory(self, directory: str) -> list[str]:
        return [key for key in self.values if key.startswith(directory)]

    async def delete_config(self, key: str) -> bool:
        return self.values.pop(key, None) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("leaves_mapping", [False, True], ids=["blob_only", "blob_and_mapping_node"])
async def test_a_store_write_that_commits_after_the_undo_bound_is_erased_by_the_next_janitor_pass(
    monkeypatch: pytest.MonkeyPatch, leaves_mapping: bool,
) -> None:
    """The write is cancelled at the late undo's bound, yet the store it reached commits after the second purge."""
    from app.api.routes import chatbot
    from app.config.constants.arangodb import CollectionNames
    from app.models.blocks import BlocksContainer
    from app.modules.transformers import sink_orchestrator
    from app.services.janitor import registry
    from app.services.janitor.settings import RetentionSettings
    from app.services.janitor.state import AttemptLedger, TaskState
    from app.services.janitor.task import JanitorContext
    from app.utils.time_conversion import get_epoch_timestamp_in_ms

    mapping = CollectionNames.VIRTUAL_RECORD_TO_DOC_ID_MAPPING.value
    monkeypatch.setattr(sink_orchestrator, "_LANDED_DEADLINE_S", 0.05)
    monkeypatch.setattr(chatbot, "_LATE_WRITE_UNDO_BOUND_S", 0.1)
    store = _StoreThatCommitsLate(commit_after=0.6)
    nodes: dict[str, set[str]] = {mapping: set()}

    async def index(ctx: SimpleNamespace) -> None:
        await sink_orchestrator._landed(store.write(ctx.record.virtual_record_id))

    async def read(*_args: Any, **_kwargs: Any) -> BlocksContainer:  # noqa: ANN401
        return BlocksContainer(blocks=[], block_groups=[])

    async def delete_nodes_and_edges(keys: list[str], collection: str) -> None:
        nodes.setdefault(collection, set()).difference_update(keys)

    blob = AsyncMock(
        save_binary_to_storage=AsyncMock(return_value=("doc-1", None)),
        purge_virtual_record_documents=AsyncMock(side_effect=store.purge_virtual_record_documents),
        purge_document=AsyncMock(return_value=0),
    )
    graph = AsyncMock()
    graph.get_user_by_user_id = AsyncMock(return_value={"_key": "uk"})
    graph.delete_nodes_and_edges = AsyncMock(side_effect=delete_nodes_and_edges)
    graph.get_all_orgs = AsyncMock(return_value=[{"_key": "org-1"}])
    graph.get_documents_paginated = AsyncMock(return_value=[])
    graph.get_document = AsyncMock(return_value=None)
    graph.get_records_by_virtual_record_id = AsyncMock(return_value=[])
    kv = _Kv()
    req = _request(decks.text_deck(1), 999)
    payload = await chatbot._parse_body(req, chatbot.AttachmentUploadRequest, "x")
    with patch("app.api.routes.chatbot.BlobStorage", return_value=blob), patch(
        "app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock()
    ), patch(
        "app.services.chat_attachments.presentations.parse_pool.submit_dedicated", read,
    ), patch("app.api.routes.chatbot.write_attachment_graph", new_callable=AsyncMock), patch(
        "app.api.routes.chatbot.SinkOrchestrator", return_value=MagicMock(index=index),
    ), patch("app.api.routes.chatbot.convert_record_dict_to_record", return_value=MagicMock()), patch(
        "app.api.routes.chatbot.TransformContext", lambda record, settings: SimpleNamespace(record=record),
    ):
        upload = asyncio.ensure_future(chatbot._upload_chat_attachments(req, payload, graph, kv))
        await asyncio.wait_for(store.received.wait(), 5)
        upload.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(upload, 5)
        await asyncio.wait_for(asyncio.gather(*getattr(chatbot, "_late_undos", set())), 5)
        assert not store.committed.is_set(), "the second undo must have run before the store commits"

        await asyncio.wait_for(store.committed.wait(), 5)
        [virtual_record_id] = store.documents
        if leaves_mapping:
            nodes[mapping].add(virtual_record_id)
        await _pump()

    assert store.documents, "the write landed after the second purge: this is the orphan the janitor must take"

    def janitor_ctx(task: Any) -> JanitorContext:  # noqa: ANN401
        return JanitorContext(
            app_container=None, graph_provider=graph, config_service=kv, raw_config_service=kv,
            settings=RetentionSettings.from_config({}, env={}), task=MagicMock(dry_run=False), cursor={},
            attempts=AttemptLedger(TaskState(), now_ms=get_epoch_timestamp_in_ms()),
            now_ms=get_epoch_timestamp_in_ms() + 24 * 3600 * 1000, logger=MagicMock(),
        )

    with patch("app.modules.transformers.blob_storage.BlobStorage", return_value=blob):
        for task in registry.default_tasks(MagicMock(), graph):
            if task.name.startswith("chat"):
                await task.run_batch(janitor_ctx(task))

    assert store.documents == set(), "one janitor pass left the late write's stored documents behind"
    assert nodes[mapping] == set(), "one janitor pass left the late write's mapping node behind"
    assert kv.values == {}, "the marker outlived the erase it stood for"
