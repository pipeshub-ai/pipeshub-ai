"""A flipped bit in a multi-chunk object, end to end through the real serving stack and the real indexing download.

The connector side is the real LocalRepoConnector.stream_record behind the router's real ``_invoke_connector_stream`` (eager first chunk, error
mapping), a BaseHTTPMiddleware like the service's auth middleware, the service's request-log middleware, served by a real uvicorn on a free port.
The indexing side is the real RecordEventHandler.process_event with its real ``make_api_call`` download to that port; only the graph, the event
processor (parse/embed) and the JWT are doubles. Then the janitor's repair, the consumer's later deliveries, and the next sync."""
# ruff: noqa: ANN201, ANN202
from __future__ import annotations

import asyncio
import hashlib
import socket
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import uvicorn
from fastapi import FastAPI

from app.api.middlewares.request_log import install_request_logging
from app.config.constants.arangodb import EventTypes, ProgressStatus
from app.connectors.api import router as crouter
from app.connectors.core.base.connector.stream_purpose import streaming_for_indexing
from app.connectors.sources.local_repo import store
from app.services.messaging.config import (
    IndexingEvent,
    PipelineEvent,
    PipelineEventData,
)
from tests.support.record_handler import make_record_handler
from tests.unit.connectors.sources.local_folder.harness import FilterCollection, mod
from tests.unit.connectors.sources.local_repo.test_connector import KEY, connector

CHUNK = 256 * 1024


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_READ_SNAPSHOTS", "1")
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_MAX_FILE_BYTES", str(8 * 1024 * 1024))
    repo = store.Repo("org-1", "u1", KEY)
    repo.save_meta(name="shop")
    patcher = patch.object(mod, "load_connector_filters", AsyncMock(return_value=(FilterCollection(), FilterCollection())))
    patcher.start()
    yield repo
    patcher.stop()


class Served:
    def __init__(self, c, graph, base_http_middleware=True) -> None:
        app = FastAPI()

        if base_http_middleware:
            @app.middleware("http")
            async def authenticate(request, call_next):  # the service's auth middleware is a BaseHTTPMiddleware (connectors_main.py)
                return await call_next(request)

        install_request_logging(app)

        @app.get("/api/v1/internal/stream/record/{record_id}")
        async def stream(record_id: str):
            rec = next(r for r in graph.records.values() if r.id == record_id)
            with streaming_for_indexing():
                return await crouter._invoke_connector_stream(c, rec, None)

        self.sock = socket.socket()  # bound here and handed to the server: the port cannot be taken by another process in between
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="info", access_log=False))

    async def __aenter__(self) -> Served:
        self.task = asyncio.create_task(self.server.serve(sockets=[self.sock]))
        while not self.server.started:
            if self.task.done():  # the server stopped before it started: its error, not a wait for a flag that will never be set
                self.sock.close()
                await self.task
                raise RuntimeError("the test server stopped before it started")
            await asyncio.sleep(0.02)
        return self

    async def __aexit__(self, *exc) -> None:
        self.server.should_exit = True
        try:
            await self.task
        finally:
            self.sock.close()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"


def handler_for(url, record_id, seen):
    import logging
    lg = logging.getLogger("qa.indexer")
    lg.setLevel(logging.DEBUG)
    if not lg.handlers:
        h = logging.StreamHandler(__import__("sys").stdout)
        h.setFormatter(logging.Formatter("qa.indexer %(levelname)s %(message)s"))
        lg.addHandler(h)
        lg.propagate = False
    handler = make_record_handler(logger=lg)
    gp = handler.event_processor.graph_provider
    doc = {"_key": record_id, "virtualRecordId": "vr1", "indexingStatus": ProgressStatus.QUEUED.value, "mimeType": "text/csv"}
    gp.get_document = AsyncMock(return_value=doc)
    gp.update_queued_duplicates_status = AsyncMock(return_value=0)
    handler._trigger_next_queued_duplicate = AsyncMock()
    handler.config_service.get_config = AsyncMock(return_value={"connectors": {"endpoint": url}})

    def on_event(data):
        seen.append(bytes(data["payload"]["buffer"]))

        async def gen():
            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
        return gen()

    handler.event_processor.on_event = MagicMock(side_effect=on_event)
    return handler, gp


def statuses(gp):
    return [repr(call)[:300] for call in gp.mock_calls if "get_document" not in repr(call)]


async def deliver(url, record_id, final, seen, rec=None):
    handler, gp = handler_for(url, record_id, seen)
    mime = getattr(rec, "mime_type", None) or "text/plain"
    ext = (getattr(rec, "record_name", "") or "x.txt").rsplit(".", 1)[-1]
    gp.get_document.return_value.update({"mimeType": mime, "recordName": getattr(rec, "record_name", "x.txt")})
    payload = {"recordId": record_id, "virtualRecordId": "vr1", "orgId": "org-1", "mimeType": mime, "extension": ext,
               "recordName": getattr(rec, "record_name", "x.txt"), "is_final_failure": final}
    err = None
    from app.utils import api_call as _ac

    async def spy(*a, **k):
        try:
            out = await _ac.make_api_call(*a, **k)
        except BaseException as exc:
            print("  download raised", type(exc).__name__, str(exc)[:200])
            raise
        print("  download returned", len(out["data"]), "bytes")
        return out
    with patch("app.services.messaging.kafka.handlers.record.make_api_call", spy), \
         patch("app.services.messaging.kafka.handlers.record.generate_jwt", AsyncMock(return_value="tok")):
        try:
            async for ev in handler.process_event(EventTypes.NEW_RECORD.value, payload):
                print("  event", ev.event)
        except BaseException as exc:
            err = exc
    return err, statuses(gp)


def big_text(n_chunks: float) -> bytes:
    line = b"0123456789,abcdefghij,klmnopqrst,uvwxyz\n"
    return line * int(n_chunks * CHUNK / len(line) + 1)


@pytest.mark.parametrize("where", ["first_chunk", "middle", "last_chunk"])
@pytest.mark.parametrize("damage", ["in_place", "separate_inode"])
async def test_a_flipped_bit_in_a_multi_chunk_object_is_never_indexed_and_what_repairs_it(world, where, damage, capsys):
    data = big_text(4.5)  # five chunks
    world.store([{"path": "data.csv", "sha256": sha(data), "content": data.decode()}])
    world.commit()
    c, graph = connector(extra_sync={"max_file_size_mb": 64})
    await c.run_sync()
    rec = graph.records["data.csv"]
    obj = world._object(sha(data))
    tree = world.current_tree() / "data.csv"
    print("object nlink", obj.stat().st_nlink, "same inode as tree", obj.stat().st_ino == tree.stat().st_ino)
    pos = {"first_chunk": 10, "middle": len(data) // 2, "last_chunk": len(data) - 5}[where]
    bad = bytearray(data)
    bad[pos] ^= 0x01
    if damage == "in_place":  # a bit flip on disk: the inode changes, every name of it with it
        with open(obj, "r+b") as f:
            f.seek(pos)
            f.write(bytes([bad[pos]]))
    else:  # only the object's own inode is damaged
        obj.unlink()
        obj.write_bytes(bytes(bad))
    seen: list[bytes] = []
    async with Served(c, graph) as srv:
        err1, st1 = await deliver(srv.url, rec.id, False, seen, rec)
        print("delivery 1:", type(err1).__name__, str(err1)[:200], "parser got", [len(b) for b in seen], "of", len(data), "bytes")
        verdict = {"delivery1_error": err1 is not None, "parser_got_partial": bool(seen)}
        print("object taken away:", not obj.exists())
        err2, st2 = await deliver(srv.url, rec.id, False, seen, rec)
        print("delivery 2:", type(err2).__name__, str(err2)[:200], st2)
        err3, st3 = await deliver(srv.url, rec.id, True, seen, rec)
        print("delivery 3 (final):", type(err3).__name__, str(err3)[:200], [x for x in st3 if "FAILED" in x or "failed" in x][:2])
        fixed = world.repair_objects()
        with world._db().read() as conn:
            state = conn.execute("SELECT state FROM files WHERE path = 'data.csv'").fetchone()
        print("repair fixed", fixed, "row state", state, "object back", obj.exists(), "object intact", obj.exists() and sha(obj.read_bytes()) == sha(data))
        graph.new_calls.clear()
        await c.run_sync()
        print("next sync re-sent the record:", any("data.csv" in call for call in graph.new_calls), "record still there:", "data.csv" in graph.records)
        err4, st4 = await deliver(srv.url, rec.id, False, seen, rec)
        print("a later delivery (manual reindex):", type(err4).__name__ if err4 else None, "parsed intact:", bool(seen) and seen[-1] == data)
    assert not verdict["parser_got_partial"] and verdict["delivery1_error"], verdict
    capsys.readouterr()


async def test_a_damaged_object_of_one_chunk_gets_an_error_status_not_a_200(world, capsys):
    data = b"x = 1\n" * 1000
    world.store([{"path": "a.csv", "sha256": sha(data), "content": data.decode()}])
    world.commit()
    c, graph = connector()
    await c.run_sync()
    obj = world._object(sha(data))
    bad = bytearray(data)
    bad[100] ^= 1
    obj.unlink()
    obj.write_bytes(bytes(bad))
    seen: list[bytes] = []
    async with Served(c, graph) as srv:
        err, st = await deliver(srv.url, graph.records["a.csv"].id, False, seen, graph.records["a.csv"])
    print("one chunk:", type(err).__name__, str(err)[:300])
    assert err is not None and seen == []
    assert "status" in str(err).lower(), "one chunk should be refused before the status is committed"


async def test_an_intact_multi_chunk_object_is_served_whole_through_the_stack(world):
    data = big_text(6.2)
    world.store([{"path": "ok.csv", "sha256": sha(data), "content": data.decode()}])
    world.commit()
    c, graph = connector(extra_sync={"max_file_size_mb": 64})
    await c.run_sync()
    seen: list[bytes] = []
    async with Served(c, graph) as srv:
        err, _ = await deliver(srv.url, graph.records["ok.csv"].id, False, seen, graph.records["ok.csv"])
    assert err is None and seen == [data]


async def test_a_commit_between_the_open_and_the_check_neither_fails_the_read_nor_removes_the_new_object(world):
    """stream_record opens the object of the row at the current generation, then looks the row up again for the check. A commit that lands in
    between (a push in another thread) makes the check compare the old bytes with the NEW row's sha."""
    old, new = b"v = 1\n" * 50000, b"v = 2\n" * 50000
    world.store([{"path": "a.csv", "sha256": sha(old), "content": old.decode()}])
    world.commit()
    c, graph = connector(extra_sync={"max_file_size_mb": 64})
    await c.run_sync()
    real = c._open_for_reading

    def open_then_commit(rel):
        fd = real(rel)
        world.store([{"path": "a.csv", "sha256": sha(new), "content": new.decode()}])
        world.commit()
        return fd

    c._open_for_reading = open_then_commit
    response = await c.stream_record(graph.records["a.csv"])
    got, err = [], None
    try:
        async for chunk in response.body_iterator:
            got.append(chunk)  # noqa: PERF401 - what was served before the failure is kept
    except Exception as exc:
        err = exc
    new_obj = world._object(sha(new))
    print("read error:", repr(err), "bytes served:", sum(map(len, got)), "new object still there:", new_obj.exists())
    assert new_obj.exists(), "an intact object of the new version was taken away"
    assert err is None and b"".join(got) == old, "a consistent read of the opened version failed"


@pytest.mark.parametrize("base_http_middleware", [True, False])
async def test_the_download_of_a_read_that_fails_midway_through_the_services_middleware(world, base_http_middleware):
    """Root cause probe: the same damaged multi-chunk read, served with and without a BaseHTTPMiddleware (the service has one: authenticate_requests)."""
    from app.utils import api_call

    data = big_text(4.5)
    world.store([{"path": "data.csv", "sha256": sha(data), "content": data.decode()}])
    world.commit()
    c, graph = connector(extra_sync={"max_file_size_mb": 64})
    await c.run_sync()
    rec = graph.records["data.csv"]
    obj = world._object(sha(data))
    bad = bytearray(data)
    bad[len(data) // 2] ^= 1
    obj.unlink()
    obj.write_bytes(bytes(bad))
    async with Served(c, graph, base_http_middleware) as srv:
        outcome = {}
        for limit in (None, 64 * 1024 * 1024):
            try:
                got = await api_call.make_api_call(f"{srv.url}/api/v1/internal/stream/record/{rec.id}", "t", max_bytes=limit)
                outcome[limit] = f"returned {len(got['data'])} of {len(data)} bytes as a success"
            except Exception as exc:
                outcome[limit] = f"raised {type(exc).__name__}"
            obj.unlink(missing_ok=True)
            obj.write_bytes(bytes(bad))
    print("BaseHTTPMiddleware" if base_http_middleware else "no BaseHTTPMiddleware", outcome)
    assert all(v.startswith("raised") for v in outcome.values()), outcome
