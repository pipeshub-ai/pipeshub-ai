from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import jwt
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from app.connectors.sources.custom_source import upload_storage
from app.connectors.sources.custom_source.upload_storage import (
    StorageBusy,
    StorageElsewhere,
    StorageRejected,
    UploadStorage,
)
from tests.support.platform_event_capture import captured_events, facts

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


@pytest.fixture
async def service() -> AsyncIterator[tuple]:
    seen: list = []
    answers: list = []

    async def handle(request: web.Request) -> web.Response:
        seen.append((request.method, request.path, dict(request.headers), await request.read()))
        status, body = answers.pop(0) if answers else (200, {"deleted": True})
        return web.json_response(body, status=status)

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handle)
    server = TestServer(app)
    await server.start_server()
    base = f"http://{server.host}:{server.port}"

    class Config:
        async def get_config(self, key, *_, **__) -> dict:
            return {"scopedJwtSecret": "s" * 32, "storage": {"endpoint": base}}

    yield UploadStorage(Config(), logging.getLogger("t")), seen, answers, base
    await server.close()


async def test_a_call_carries_a_storage_token_of_its_org(service) -> None:
    storage, seen, answers, _ = service
    answers.append((200, {"url": "u"}))
    assert await storage.sign("o1", uploadId="u1") == {"url": "u"}
    [(method, path, headers, body)] = seen
    assert (method, path, body) == ("POST", "/api/v1/document/internal/ingest-uploads/sign", b'{"uploadId": "u1"}')
    claims = jwt.decode(headers["Authorization"].split()[1], "s" * 32, algorithms=["HS256"])
    assert (claims["orgId"], claims["scopes"]) == ("o1", ["storage:token"])


async def test_no_call_is_made_without_an_org(service) -> None:
    storage, seen, *_ = service
    with pytest.raises(ValueError, match="org"):
        await storage.delete("", uploadId="u1")
    assert seen == []


@pytest.mark.parametrize("status", [409, 429, 500, 503])
async def test_an_answer_that_means_later(service, status) -> None:
    storage, _, answers, _ = service
    answers.append((status, {}))
    with pytest.raises(StorageBusy) as error:
        await storage.sign("o1")
    assert error.value.status == status


@pytest.mark.parametrize("status", [302, 400, 403, 413, 415])
async def test_an_answer_that_will_not_change(service, status) -> None:
    storage, _, answers, _ = service
    answers.append((status, {}))
    with pytest.raises(StorageRejected):
        await storage.sign("o1")


async def test_a_local_link_is_reached_at_the_storage_services_own_address(service) -> None:
    storage, seen, _, _ = service
    await storage.put({
        "url": "http://public.invalid/api/v1/document/ingest-uploads/local", "method": "PUT",
        "headers": {"x-upload-token": "t"},
    }, b"data")
    [(method, path, headers, body)] = seen
    assert (method, path, body) == ("PUT", "/api/v1/document/ingest-uploads/local", b"data")
    assert headers["x-upload-token"] == "t" and "Authorization" not in headers


async def test_every_request_is_counted_and_none_tells_its_link(service) -> None:
    storage, _, answers, base = service
    answers += [(200, {}), (200, {}), (503, {})]
    link = {"url": f"{base}/bucket/key?X-Amz-Signature=abc", "method": "PUT", "headers": {"x-upload-token": "abc"}}
    with captured_events("http.client.request.completed") as events:
        await storage.sign("o1")
        await storage.put(link, b"data")
        with pytest.raises(StorageBusy):
            await storage.put(link, b"data")
    sent = facts(events, "http.client.request.completed")
    assert [(r["upstream"], r["method"], r["status_class"]) for r in sent] == [
        ("storage", "POST", "2xx"), ("storage", "PUT", "2xx"), ("storage", "PUT", "5xx")]
    assert "abc" not in repr(sent) and "bucket" not in repr(sent)


async def test_a_link_that_cannot_be_reached_is_not_named_in_the_error(service) -> None:
    storage, *_ = service
    with pytest.raises(StorageBusy) as error:
        await storage.put({"url": "http://127.0.0.1:1/bucket/key?X-Amz-Signature=abc", "method": "PUT", "headers": {}}, b"")
    assert "abc" not in f"{error.value}{error.value.__cause__}"


@pytest.mark.parametrize(("status", "stores", "calls"), [(200, True, 1), (415, True, 1), (501, False, 1), (503, True, 2)])
async def test_only_a_storage_that_says_so_cannot_keep_uploads(service, status, stores, calls) -> None:
    storage, seen, answers, _ = service
    answers += [(status, {}), (status, {})]
    assert [await storage.can_store("o1"), await storage.can_store("o1")] == [stores, stores]
    # An answer is kept for a while; no answer is not one.
    assert len(seen) == calls


async def test_what_is_known_of_the_storage_is_asked_again_and_for_each_org(service, monkeypatch) -> None:
    storage, seen, answers, _ = service
    answers += [(501, {}), (200, {}), (200, {})]
    assert await storage.can_store("o1") is False
    assert await storage.can_store("o2") is True
    monkeypatch.setattr(upload_storage, "_KNOWN_SECONDS", 0)
    assert await storage.can_store("o1") is True
    assert len(seen) == 3


async def test_a_delete_is_done_only_when_storage_says_so(service) -> None:
    storage, _, answers, _ = service
    answers += [(200, {"deleted": True}), (200, {"deleted": False}), (503, {})]
    await storage.delete("o1", uploadId="u1")
    with pytest.raises(StorageElsewhere):
        await storage.delete("o1", uploadId="u1")
    with pytest.raises(StorageBusy):
        await storage.delete("o1", uploadId="u1")
