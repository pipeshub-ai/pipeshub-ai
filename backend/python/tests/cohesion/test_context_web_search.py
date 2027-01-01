"""Registered Context search through the native tool and a real loopback HTTP recipient.

Only the transport destination is redirected; the provider's original URL, headers and
JSON are checked before the ordinary HTTPX socket transport sends the request.
"""

import json
import threading
import traceback
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from app.web.chain import Cooldowns
from app.web.container import search_providers
from app.web.deadline import Deadline
from app.web.errors import NotConfigured, TimedOut, UpstreamError, WebError
from app.web.health import check_provider
from app.web.models import CallerContext, WebResult
from app.web.ports import AccessDecision
from app.web.search import spec_for
from app.web.services import WebSearchService
from app.web.tools.web_search import create_web_search_tool

KEY = "synthetic-context-'\\-credential"
ANSWER = {"results": [{"url": "https://example.org/page", "title": "Example", "highlights": ["Focused", "passage"], "description": "Fallback"}]}


@pytest.fixture
def recipient() -> Iterator[dict]:
    state = {"status": 200, "answer": ANSWER, "received": [], "headers": {}, "response_stop": threading.Event()}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state["received"].append((self.path, self.headers.get("Authorization"), payload))
            self.send_response(state["status"])
            for name, value in state["headers"].items():
                self.send_header(name, value)
            self.end_headers()
            body = state["answer"]
            encoded = body if isinstance(body, bytes) else json.dumps(body).encode()
            if state.get("slow_response"):
                for offset in range(0, len(encoded), 20):
                    if state["response_stop"].wait(0.06):
                        break
                    try:
                        self.wfile.write(encoded[offset:offset + 20])
                        self.wfile.flush()
                    except BrokenPipeError:
                        break
            else:
                self.wfile.write(encoded)

        def log_message(self, format, *args) -> None:  # noqa: A002 - HTTP server protocol
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state["port"] = server.server_address[1]
    try:
        yield state
    finally:
        state["response_stop"].set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        assert not thread.is_alive()


class LoopbackTransport(httpx.AsyncHTTPTransport):
    def __init__(self, port) -> None:
        super().__init__()
        self.port = port

    async def handle_async_request(self, request) -> httpx.Response:
        assert str(request.url) == "https://api.context.dev/v1/search"
        request.url = request.url.copy_with(scheme="http", host="127.0.0.1", port=self.port)
        return await super().handle_async_request(request)


class Allow:
    async def check(self, request) -> AccessDecision:
        return AccessDecision(True)

    async def after_search(self, request, attempts) -> None:
        pass


async def search(recipient, configuration=None) -> list[WebResult]:
    async with httpx.AsyncClient(transport=LoopbackTransport(recipient["port"])) as http:
        provider = spec_for("context").build(configuration if configuration is not None else {"apiKey": KEY}, http)
        return await provider.search("public example", Deadline.after(2))


async def test_registered_native_tool_uses_highlights_and_bearer(recipient, monkeypatch) -> None:
    async with httpx.AsyncClient(transport=LoopbackTransport(recipient["port"])) as http:
        monkeypatch.setattr("app.web.container.shared_http_client", lambda: http)
        providers = search_providers({"provider": "context", "configuration": {"apiKey": KEY}})
        service = WebSearchService(providers, Allow(), cooldowns=Cooldowns())
        tool = create_web_search_tool(service, CallerContext("org", "user"))
        output = await tool.ainvoke({"query": "public example"})
    assert "Focused passage" in str(output)
    assert recipient["received"] == [("/v1/search", f"Bearer {KEY}", {"query": "public example", "index": {"id": "web", "highlights": {}}, "limit": 10})]


@pytest.mark.parametrize("highlights", [[], ["", " \n"], None])
async def test_blank_highlights_use_description(recipient, highlights) -> None:
    recipient["answer"] = {"results": [{**ANSWER["results"][0], "highlights": highlights}]}
    assert (await search(recipient))[0].snippet == "Fallback"


async def test_empty_results_are_success(recipient) -> None:
    recipient["answer"] = {"results": []}
    assert await search(recipient) == []


@pytest.mark.parametrize("answer", [{}, {"results": None}, {"results": {}}, {"results": [{"url": "bad"}]}, []])
async def test_malformed_response_is_static_failure(recipient, answer) -> None:
    recipient["answer"] = answer
    with pytest.raises(UpstreamError):
        await search(recipient)


@pytest.mark.parametrize("key", [None, "", " ", {"token": KEY}, [KEY], True, 42, "prefix-${UNSET}", "prefix-<MISSING:UNSET>"])
async def test_invalid_configuration_never_reaches_recipient(recipient, key) -> None:
    with pytest.raises(NotConfigured):
        await search(recipient, {"apiKey": key})
    assert recipient["received"] == []


@pytest.mark.parametrize(("status", "kind"), [(401, "auth_failed"), (403, "auth_failed"), (402, "quota_exceeded"), (429, "rate_limited"), (500, "upstream_error")])
async def test_http_failures_remain_typed_and_static(recipient, status, kind) -> None:
    recipient.update(status=status, answer={"error": KEY}, headers={"Retry-After": "7"})
    with pytest.raises(WebError) as failure:
        await search(recipient)
    assert failure.value.error_type == kind
    assert KEY not in str(failure.value)
    if status == 429:
        assert failure.value.retry_after_s == 7


async def test_invalid_json_does_not_retain_provider_payload(recipient) -> None:
    recipient["answer"] = KEY.encode()
    with pytest.raises(UpstreamError) as failure:
        await search(recipient)
    assert failure.value.__cause__ is None
    assert failure.value.__context__ is None
    assert KEY not in "".join(traceback.format_exception(failure.value))
    assert repr(KEY) not in "".join(traceback.format_exception(failure.value))


async def test_expired_deadline_never_sends(recipient) -> None:
    async with httpx.AsyncClient(transport=LoopbackTransport(recipient["port"])) as http:
        provider = spec_for("context").build({"apiKey": KEY}, http)
        with pytest.raises(TimedOut):
            await provider.search("public example", Deadline(expires_at=0, clock=lambda: 1))
    assert recipient["received"] == []


async def test_transport_failure_does_not_retain_credentials(recipient) -> None:
    class UnavailableTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request) -> httpx.Response:
            raise httpx.ConnectError(f"Synthetic unavailable connection: {KEY!r}", request=request)

    async with httpx.AsyncClient(transport=UnavailableTransport()) as http:
        provider = spec_for("context").build({"apiKey": KEY}, http)
        with pytest.raises(WebError) as failure:
            await provider.search("public example", Deadline.after(2))
    assert failure.value.error_type == "unreachable"
    assert failure.value.__cause__ is None
    assert failure.value.__context__ is None
    assert KEY not in "".join(traceback.format_exception(failure.value))
    assert repr(KEY) not in "".join(traceback.format_exception(failure.value))


async def test_rotated_configuration_uses_new_key(recipient) -> None:
    async with httpx.AsyncClient(transport=LoopbackTransport(recipient["port"])) as http:
        first = spec_for("context").build({"apiKey": KEY}, http)
        second = spec_for("context").build({"apiKey": "synthetic-rotated-key"}, http)
        assert first.cooldown_key != second.cooldown_key
        await second.search("public example", Deadline.after(2))
    assert recipient["received"][0][1] == "Bearer synthetic-rotated-key"


async def test_admin_health_check_uses_registered_provider(recipient, monkeypatch) -> None:
    async with httpx.AsyncClient(transport=LoopbackTransport(recipient["port"])) as http:
        monkeypatch.setattr("app.web.health.shared_http_client", lambda: http)
        await check_provider("context", {"apiKey": KEY}, Deadline.after(2))
    assert recipient["received"][0][1] == f"Bearer {KEY}"
    assert recipient["received"][0][2]["query"] == "health check test"


async def test_slow_response_obeys_complete_request_deadline(recipient) -> None:
    recipient["slow_response"] = True
    async with httpx.AsyncClient(transport=LoopbackTransport(recipient["port"])) as http:
        provider = spec_for("context").build({"apiKey": KEY}, http)
        with pytest.raises(TimedOut) as failure:
            await provider.search("public example", Deadline.after(0.2))
    assert recipient["received"]
    assert failure.value.__cause__ is None
    assert failure.value.__context__ is None


@pytest.mark.parametrize(("published_at", "expected"), [("2026-12-20T12:34:56Z", "2026-12-20T12:34:56Z"), (None, None), ("", None), (42, None), ({"date": "2026-12-20"}, None), (" unknown date ", "unknown date")])
async def test_registered_tool_preserves_provider_publication_field(recipient, monkeypatch, published_at, expected) -> None:
    recipient["answer"] = {"results": [{**ANSWER["results"][0], "published_at": published_at}]}
    async with httpx.AsyncClient(transport=LoopbackTransport(recipient["port"])) as http:
        monkeypatch.setattr("app.web.container.shared_http_client", lambda: http)
        providers = search_providers({"provider": "context", "configuration": {"apiKey": KEY}})
        service = WebSearchService(providers, Allow(), cooldowns=Cooldowns())
        tool = create_web_search_tool(service, CallerContext("org", "user"))
        output = json.loads(await tool.ainvoke({"query": "public example"}))
    assert output["web_results"][0]["published"] == expected
    assert recipient["received"][0][1] == f"Bearer {KEY}"
