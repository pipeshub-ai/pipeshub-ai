"""An upload whose caller went away (a removed chip, a closed tab, Node's abort) stops, and leaves nothing behind.

Without this a deck went on being read, stored and described for up to the whole upload budget after nobody could
use it, and its record stayed in the graph. The last test runs a real server, a real socket closed mid-read, and a
real parse worker.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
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


def _route_dependency(app: Any, path: str, param: str) -> Any:  # noqa: ANN401
    """The callable the mounted route at *path* resolves *param* with: the app may mount the route with a dependency
    other than the one the route module defines, and an override keyed by the module's function would not apply."""
    for route in app.routes:
        if getattr(route, "path", None) == path:
            for dep in route.dependant.dependencies:
                if dep.name == param:
                    return dep.call
    raise LookupError(f"{path} has no dependency {param!r}")


def _request(content: bytes, disconnect_after: float | asyncio.Event) -> MagicMock:
    """A request whose caller goes away *disconnect_after* seconds after it is built, or once that event is set. A test that
    checks what a disconnect cancels waits for the work to reach that point (an event): on a busy runner the upload's earlier
    steps can take longer than a fixed delay, and the disconnect then cancels the upload before it got there."""
    req = MagicMock()
    req.json = AsyncMock(return_value={"attachments": [{
        "fileName": "deck.pptx", "mimeType": PPTX, "size": len(content),
        "contentBase64": base64.b64encode(content).decode("ascii"),
    }]})
    req.state.user = {"orgId": "org-1", "userId": "user-1", "isServiceAccount": False}
    req.app.container = MagicMock()
    started = time.monotonic()

    async def is_disconnected() -> bool:
        if isinstance(disconnect_after, asyncio.Event):
            return disconnect_after.is_set()
        return time.monotonic() - started >= disconnect_after

    req.is_disconnected = is_disconnected
    return req


@pytest.mark.asyncio
# 0.4 s: the upload's steps before the parse were slower than the old fixed 0.2 s disconnect on a busy CI runner.
@pytest.mark.parametrize("store_seconds", [0, 0.4], ids=["fast-store", "slow-store"])
async def test_a_deck_upload_whose_caller_went_away_stops_reading_and_stores_nothing(
    caplog: pytest.LogCaptureFixture, store_seconds: float,
) -> None:
    import logging

    from app.api.routes.chatbot import upload_chat_attachments
    from app.utils.logger import log_record_fields

    caplog.set_level(logging.INFO, logger="app.api.routes.chatbot")

    cancelled = asyncio.Event()
    reading_started = asyncio.Event()

    async def reading(*_args: Any, **_kwargs: Any) -> None:  # noqa: ANN401
        reading_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async def store(*_args: Any, **_kwargs: Any) -> tuple[str, None]:  # noqa: ANN401
        await asyncio.sleep(store_seconds)
        return ("doc-1", None)

    blob = AsyncMock(save_binary_to_storage=AsyncMock(side_effect=store))
    graph = AsyncMock()
    graph.get_user_by_user_id = AsyncMock(return_value={"_key": "uk"})
    with patch("app.api.routes.chatbot.BlobStorage", return_value=blob), patch(
        "app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock()
    ), patch("app.api.routes.chatbot._DISCONNECT_POLL_S", 0.05), patch(
        "app.services.chat_attachments.presentations.parse_pool.submit_dedicated", reading,
    ), patch("app.api.routes.chatbot.write_attachment_graph", new_callable=AsyncMock) as write:
        response = await upload_chat_attachments(_request(decks.text_deck(1), reading_started), graph, AsyncMock())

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
        response = await upload_chat_attachments(_request(decks.text_deck(1), describing), graph, AsyncMock())

    assert describing.is_set()
    assert vision_call_cancelled.is_set()
    assert response.status_code == 499
    blob.purge_document.assert_awaited_once_with("org-1", "doc-1")
    [(_org, virtual_record_id)] = [c.args for c in blob.purge_virtual_record_documents.await_args_list]
    deletes = [(c.args[1], tuple(c.args[0])) for c in graph.delete_nodes_and_edges.await_args_list]
    # The mapping node the sink wrote next to the parsed blocks goes too, after the bytes.
    assert [collection for collection, _ in deletes] == ["records", "files", "virtualRecordToDocIdMapping"]
    assert deletes[-1] == ("virtualRecordToDocIdMapping", (virtual_record_id,))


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
    config_dependency = _route_dependency(app, "/api/v1/chat/attachments/upload", "config_service")
    monkeypatch.setitem(app.dependency_overrides, config_dependency, lambda: AsyncMock())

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
    assert rollbacks_before_the_commit == 3  # RECORDS, FILES, the mapping node
    assert graph.delete_nodes_and_edges.await_count == 6  # undone once more, after the write landed


class _Kv:
    """The key-value store behind ``ConfigurationService``: what a marker is written to and the janitor reads back."""

    def __init__(self, *, fail_set_after: int | None = None, fail_delete: bool = False) -> None:
        self.values: dict[str, Any] = {}
        self.sets = 0
        self.fail_set_after = fail_set_after
        self.fail_delete = fail_delete

    async def set_config(self, key: str, value: Any, **_kwargs: Any) -> bool:  # noqa: ANN401
        if self.fail_set_after is not None and self.sets >= self.fail_set_after:
            raise ConnectionError("store down")
        self.sets += 1
        self.values[key] = json.loads(json.dumps(value))
        return True

    async def update_config(self, key: str, mutate: Any, **kwargs: Any) -> bool:  # noqa: ANN401
        # Through set_config, so a test that makes the store fail sees the marker write fail too.
        return await self.set_config(key, mutate(await self.get_config(key)), **kwargs)

    async def get_config(self, key: str, default: Any = None, **_kwargs: Any) -> Any:  # noqa: ANN401
        value = self.values.get(key, default)
        return json.loads(json.dumps(value)) if value is not None else value

    async def list_keys_in_directory(self, directory: str) -> list[str]:
        return [key for key in self.values if key.startswith(directory)]

    async def delete_config(self, key: str) -> bool:
        if self.fail_delete:
            raise ConnectionError("store down")
        return self.values.pop(key, None) is not None


class _Stores:
    """Storage and the graph as both the upload and the janitor see them."""

    RECORDS, FILES, MAPPING = "records", "files", "virtualRecordToDocIdMapping"

    def __init__(self) -> None:
        self.documents: set[str] = set()
        self.nodes: dict[str, dict[str, dict[str, Any]]] = {self.RECORDS: {}, self.FILES: {}, self.MAPPING: {}}
        self.saved = 0

    async def save_binary_to_storage(self, **kwargs: Any) -> tuple[str, None]:  # noqa: ANN401
        self.saved += 1
        document_id = f"doc-{kwargs['record_id']}"
        self.documents.add(document_id)
        return document_id, None

    async def purge_document(self, _org_id: str, document_id: str) -> int:
        present = document_id in self.documents
        self.documents.discard(document_id)
        return int(present)

    async def purge_virtual_record_documents(self, _org_id: str, virtual_record_id: str) -> int:
        present = virtual_record_id in self.documents
        self.documents.discard(virtual_record_id)
        return int(present)

    def blob(self) -> MagicMock:
        return MagicMock(
            save_binary_to_storage=self.save_binary_to_storage, purge_document=self.purge_document,
            purge_virtual_record_documents=self.purge_virtual_record_documents,
        )

    def graph(self) -> AsyncMock:
        async def get_document(key: str, collection: str, **_kwargs: Any) -> dict[str, Any] | None:  # noqa: ANN401
            return self.nodes.get(collection, {}).get(key)

        async def get_records_by_virtual_record_id(vrid: str, **_kwargs: Any) -> list[str]:  # noqa: ANN401
            return [k for k, r in self.nodes[self.RECORDS].items() if r.get("virtualRecordId") == vrid]

        async def delete_nodes_and_edges(keys: list[str], collection: str) -> None:
            for key in keys:
                self.nodes.setdefault(collection, {}).pop(key, None)

        graph = AsyncMock()
        graph.get_user_by_user_id = AsyncMock(return_value={"_key": "uk"})
        graph.get_document = AsyncMock(side_effect=get_document)
        graph.get_records_by_virtual_record_id = AsyncMock(side_effect=get_records_by_virtual_record_id)
        graph.delete_nodes_and_edges = AsyncMock(side_effect=delete_nodes_and_edges)
        graph.get_all_orgs = AsyncMock(return_value=[{"_key": "org-1"}])
        return graph

    async def write_graph(self, _graph: Any, org_id: str, record_docs: list[dict[str, Any]], *_args: Any) -> None:  # noqa: ANN401
        for doc in record_docs:
            self.nodes[self.RECORDS][doc["_key"]] = {**doc, "orgId": org_id, "connectorName": "ATTACHMENTS"}
            self.nodes[self.FILES][doc["_key"]] = {"_key": doc["_key"]}

    async def sink(self, ctx: SimpleNamespace) -> None:
        vrid = ctx.record.virtual_record_id
        self.documents.add(vrid)
        self.nodes[self.MAPPING][vrid] = {"_key": vrid}

    def left(self) -> tuple[set[str], dict[str, set[str]]]:
        return set(self.documents), {collection: set(nodes) for collection, nodes in self.nodes.items()}


def _carried(records: set[str]) -> Any:  # noqa: ANN401
    async def lookup(_org_id: str, record_ids: list[str], _uploaders: object) -> set[str]:
        return records & set(record_ids)

    return lookup


async def _janitor_passes(graph: Any, kv: _Kv, blob: Any, start_ms: int, *, carried: set[str] = frozenset(),  # noqa: ANN401
                          passes: int = 1) -> None:
    """``passes`` runs of ``chatCancelledUploads``, a settle window apart, from ``start_ms``."""
    from app.services.chat_attachments.cancelled import (
        SETTLE_MS,
        ChatCancelledUploadsTask,
    )
    from app.services.janitor.settings import RetentionSettings
    from app.services.janitor.state import AttemptLedger, TaskState
    from app.services.janitor.task import JanitorContext

    task = ChatCancelledUploadsTask(blobs=blob, carried=_carried(set(carried)))
    for n in range(passes):
        now = start_ms + n * SETTLE_MS
        cursor: dict[str, Any] = {}
        for _ in range(10):
            result = await task.run_batch(JanitorContext(
                app_container=None, graph_provider=graph, config_service=kv, raw_config_service=kv,
                settings=RetentionSettings.from_config({}, env={}), task=MagicMock(dry_run=False), cursor=cursor,
                attempts=AttemptLedger(TaskState(), now_ms=now), now_ms=now, logger=MagicMock(),
            ))
            assert result.failed == 0
            cursor = result.cursor or {}
            if not result.more:
                break


def _marker_created(kv: _Kv) -> int:
    [marker] = kv.values.values()
    return int(marker["createdAt"])


def _text_request() -> MagicMock:
    req = _request(b"hello", 999)
    req.json.return_value["attachments"][0]["mimeType"] = "text/plain"
    req.json.return_value["attachments"][0]["fileName"] = "notes.txt"
    return req


def _patched_stores(stores: _Stores, **extra: Any) -> contextlib.ExitStack:  # noqa: ANN401
    stack = contextlib.ExitStack()
    stack.enter_context(patch("app.api.routes.chatbot.BlobStorage", return_value=stores.blob()))
    stack.enter_context(patch("app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock()))
    stack.enter_context(patch("app.api.routes.chatbot.write_attachment_graph", side_effect=stores.write_graph))
    stack.enter_context(patch("app.api.routes.chatbot.SinkOrchestrator", return_value=MagicMock(index=stores.sink)))
    stack.enter_context(patch(
        "app.api.routes.chatbot.convert_record_dict_to_record",
        side_effect=lambda doc: SimpleNamespace(virtual_record_id=None, block_containers=None),
    ))
    stack.enter_context(patch(
        "app.api.routes.chatbot.TransformContext", lambda record, settings: SimpleNamespace(record=record),
    ))
    for target, value in extra.items():
        stack.enter_context(patch(f"app.api.routes.chatbot.{target}", value))
    return stack


@pytest.mark.asyncio
async def test_an_upload_whose_marker_cannot_be_written_is_refused_before_any_store_write() -> None:
    from fastapi import HTTPException

    from app.api.routes import chatbot

    stores, kv = _Stores(), _Kv(fail_set_after=0)
    req = _text_request()
    payload = await chatbot._parse_body(req, chatbot.AttachmentUploadRequest, "x")
    with _patched_stores(stores), pytest.raises(HTTPException) as raised:
        await chatbot._upload_chat_attachments(req, payload, stores.graph(), kv)

    assert raised.value.status_code == 503
    assert stores.saved == 0 and stores.left() == (set(), {"records": set(), "files": set(),
                                                            "virtualRecordToDocIdMapping": set()})


@pytest.mark.asyncio
async def test_a_stored_file_the_marker_cannot_name_is_purged_and_the_upload_refused() -> None:
    from fastapi import HTTPException

    from app.api.routes import chatbot

    stores, kv = _Stores(), _Kv(fail_set_after=1)
    req = _text_request()
    payload = await chatbot._parse_body(req, chatbot.AttachmentUploadRequest, "x")
    graph = stores.graph()
    with _patched_stores(stores), pytest.raises(HTTPException) as raised:
        await chatbot._upload_chat_attachments(req, payload, graph, kv)

    assert raised.value.status_code == 503
    assert stores.saved == 1 and stores.documents == set() and stores.nodes["records"] == {}
    assert len(kv.values) == 1, "the marker stays for the janitor, which finds nothing and drops it"


def test_an_upload_whose_process_ends_after_a_store_write_is_erased_by_the_next_janitor_pass() -> None:
    """The process ends mid-upload: no rollback, no purge, no late undo. Only the marker is left to go on."""
    import threading

    from app.api.routes import chatbot
    from app.services.chat_attachments.cancelled import SETTLE_MS

    stores, kv = _Stores(), _Kv()
    parsing = threading.Event()

    async def parse_never_ends(*_args: Any, **_kwargs: Any) -> None:  # noqa: ANN401
        parsing.set()
        await asyncio.Event().wait()

    req = _text_request()
    payload = asyncio.run(chatbot._parse_body(req, chatbot.AttachmentUploadRequest, "x"))
    graph = stores.graph()
    process = asyncio.new_event_loop()
    thread = threading.Thread(target=process.run_forever, daemon=True)
    upload = None
    try:
        with _patched_stores(stores, _build_text_blocks=parse_never_ends):
            thread.start()
            upload = asyncio.run_coroutine_threadsafe(
                chatbot._upload_chat_attachments(req, payload, graph, kv), process,
            )
            assert parsing.wait(5)
            process.call_soon_threadsafe(process.stop)
            thread.join(5)
        assert not thread.is_alive()
        [document_id] = stores.documents
        assert len(kv.values) == 1, "the upload died with its marker in place"

        asyncio.run(_janitor_passes(graph, kv, stores.blob(), _marker_created(kv) + SETTLE_MS))
        assert stores.documents == set(), "the next janitor pass left the dead upload's stored file"
        asyncio.run(_janitor_passes(graph, kv, stores.blob(), _marker_created(kv) + 2 * SETTLE_MS, passes=2))
        assert kv.values == {}
        assert document_id.startswith("doc-")
    finally:
        if upload is not None:
            upload.cancel()
        process.run_until_complete(asyncio.sleep(0.05))
        process.close()


@pytest.mark.asyncio
async def test_an_upload_that_answered_but_could_not_drop_its_marker_keeps_its_records() -> None:
    from app.api.routes import chatbot
    from app.services.chat_attachments.cancelled import SETTLE_MS

    stores, kv = _Stores(), _Kv(fail_delete=True)
    req = _text_request()
    payload = await chatbot._parse_body(req, chatbot.AttachmentUploadRequest, "x")
    graph = stores.graph()
    with _patched_stores(stores):
        response = await chatbot._upload_chat_attachments(req, payload, graph, kv)
    [ref] = response["attachments"]
    before = stores.left()
    assert ref["recordId"] in before[1]["records"] and ref["virtualRecordId"] in before[1]["virtualRecordToDocIdMapping"]
    assert len(kv.values) == 1, "the marker delete failed"

    kv.fail_delete = False
    await _janitor_passes(graph, kv, stores.blob(), _marker_created(kv) + SETTLE_MS, carried={ref["recordId"]},
                          passes=2)
    assert stores.left() == before, "the janitor erased an upload a message carries"
    assert kv.values == {}


@pytest.mark.asyncio
async def test_an_upload_that_answered_drops_its_marker() -> None:
    from app.api.routes import chatbot

    stores, kv = _Stores(), _Kv()
    req = _text_request()
    payload = await chatbot._parse_body(req, chatbot.AttachmentUploadRequest, "x")
    with _patched_stores(stores):
        await chatbot._upload_chat_attachments(req, payload, stores.graph(), kv)
    assert kv.sets == 2 and kv.values == {}, "one write before the store writes, one naming the file, one delete"


@pytest.mark.asyncio
@pytest.mark.parametrize("leaves_mapping", [False, True], ids=["blob_only", "blob_and_mapping_node"])
async def test_a_store_write_that_commits_after_the_undo_bound_is_erased_by_the_janitor(
    monkeypatch: pytest.MonkeyPatch, leaves_mapping: bool,
) -> None:
    """The write is cancelled at the late undo's bound, yet the store it reached commits after the second purge, and
    another after the janitor's first pass."""
    from app.api.routes import chatbot
    from app.config.constants.arangodb import CollectionNames
    from app.models.blocks import BlocksContainer
    from app.modules.transformers import sink_orchestrator
    from app.services.chat_attachments.cancelled import SETTLE_MS

    mapping = CollectionNames.VIRTUAL_RECORD_TO_DOC_ID_MAPPING.value
    monkeypatch.setattr(sink_orchestrator, "_LANDED_DEADLINE_S", 0.05)
    monkeypatch.setattr(chatbot, "_LATE_WRITE_UNDO_BOUND_S", 0.1)
    store = _StoreThatCommitsLate(commit_after=0.6)
    stores = _Stores()

    async def index(ctx: SimpleNamespace) -> None:
        await sink_orchestrator._landed(store.write(ctx.record.virtual_record_id))

    async def read(*_args: Any, **_kwargs: Any) -> BlocksContainer:  # noqa: ANN401
        return BlocksContainer(blocks=[], block_groups=[])

    blob = MagicMock(
        save_binary_to_storage=stores.save_binary_to_storage,
        purge_virtual_record_documents=store.purge_virtual_record_documents,
        purge_document=stores.purge_document,
    )
    graph = stores.graph()
    kv = _Kv()
    req = _request(decks.text_deck(1), 999)
    payload = await chatbot._parse_body(req, chatbot.AttachmentUploadRequest, "x")
    with patch("app.api.routes.chatbot.BlobStorage", return_value=blob), patch(
        "app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock()
    ), patch(
        "app.services.chat_attachments.presentations.parse_pool.submit_dedicated", read,
    ), patch("app.api.routes.chatbot.write_attachment_graph", side_effect=stores.write_graph), patch(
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
            stores.nodes[mapping][virtual_record_id] = {"_key": virtual_record_id}
        await _pump()

    assert store.documents, "the write landed after the second purge: this is the orphan the janitor must take"
    assert stores.documents == set() and stores.nodes["records"] == {}

    start = _marker_created(kv) + SETTLE_MS
    await _janitor_passes(graph, kv, blob, start)
    assert store.documents == set(), "one janitor pass left the late write's stored documents behind"
    assert stores.nodes[mapping] == {}, "one janitor pass left the late write's mapping node behind"
    assert len(kv.values) == 1, "one pass proves nothing about a write still to land"

    # Another write the store had received commits after that pass.
    store.documents.add(virtual_record_id)
    await _janitor_passes(graph, kv, blob, start + 1)
    assert store.documents == set()
    await _janitor_passes(graph, kv, blob, start + 2)
    await _janitor_passes(graph, kv, blob, start + 2 + SETTLE_MS // 2)
    assert len(kv.values) == 1, "the clean passes so far are not a settle window apart"
    await _janitor_passes(graph, kv, blob, start + 2 + SETTLE_MS)
    assert kv.values == {}, "the marker outlived two clean passes a settle window apart"


@pytest.mark.asyncio
async def test_a_save_that_finishes_at_the_late_undo_bound_is_still_named_and_purged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The save lands as the bound expires, before the naming step has resumed: the undo's cancel of that step must
    not lose the document from the purge or the marker."""
    from app.api.routes import chatbot

    monkeypatch.setattr(chatbot, "_LATE_WRITE_UNDO_BOUND_S", 0.05)
    loop = asyncio.get_running_loop()
    saving: asyncio.Future[tuple[str, None]] = loop.create_future()
    marker = MagicMock(stored=AsyncMock())
    stored: list[tuple[str, str]] = []
    naming = asyncio.ensure_future(chatbot._name_late_save(saving, marker, "rec-1", "vr-1", stored))
    await _pump()
    real_wait = asyncio.wait
    calls = 0

    async def bound_expires_as_the_save_lands(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        nonlocal calls
        calls += 1
        result = await real_wait(*args, **kwargs)
        if calls == 1:
            saving.set_result(("doc-late", None))
        return result

    monkeypatch.setattr(asyncio, "wait", bound_expires_as_the_save_lands)
    blob = MagicMock(purge_document=AsyncMock(), purge_virtual_record_documents=AsyncMock())
    graph = MagicMock(delete_nodes_and_edges=AsyncMock())
    await asyncio.wait_for(chatbot._undo_once_settled([naming], graph, ["rec-1"], blob, "org-1", stored), 5)

    blob.purge_document.assert_awaited_once_with("org-1", "doc-late")
    marker.stored.assert_awaited_once_with("rec-1", "doc-late")
    assert naming.cancelled()
