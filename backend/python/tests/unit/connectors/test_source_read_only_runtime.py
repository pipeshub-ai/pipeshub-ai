"""The Box and SharePoint connectors cannot write to the source at run time, however the call is written.

Each case plants a write the static check (``test_source_read_only_calls.py``) once let through, and sends it through
the real clients these connectors build: the Microsoft Graph client with its middleware, the SharePoint REST httpx
client, and the Box SDK client on its requests session. Every one is refused before it leaves the process, and the
guard keeps the refusal, so a run whose code caught it still fails. Reads, the token exchange, Graph search and a
batch of GETs still go out.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import time
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import aiohttp
import httpx
import pytest
import requests
from azure.core.credentials import AccessToken
from box_sdk_gen import CreateFolderParent
from box_sdk_gen.networking.box_network_client import BoxNetworkClient
from kiota_abstractions.method import Method as M
from kiota_abstractions.request_information import RequestInformation
from msgraph import GraphServiceClient
from msgraph.generated.models.drive_item import DriveItem
from requests.adapters import HTTPAdapter

from app.connectors.sources.microsoft.sharepoint_online.connector import (
    SharePointConnector,
)
from app.sources.client.box.box import (
    BoxCCGConfig,
    BoxClient,
    BoxRESTClientViaToken,
    box_network_session,
)
from app.sources.client.http.read_only import (
    ReadOnlyGuard,
    SourceWriteRefused,
    _ReadOnlyTransport,
    reads_only,
)
from app.sources.client.microsoft.send_safe_middleware import credential_graph_adapter
from app.sources.external.box.box import BoxDataSource
from tests.support.log_capture import assert_not_logged_mock
from tests.support.read_only_census import (
    ClientCensus,
    assert_every_client_refuses_writes,
    without_proxy_env,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

GRAPH = "https://graph.microsoft.com/v1.0"


@pytest.fixture(autouse=True)
def no_machine_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    without_proxy_env(monkeypatch)


class _Credential:
    async def get_token(self, *_scopes: str, **_kwargs: object) -> AccessToken:
        return AccessToken("token", int(time.time()) + 3600)


class _Sent:
    """The network: records what reached it and answers 200 with an empty JSON body."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str]] = []

    def httpx(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.method, str(request.url)))
        return httpx.Response(200, json={"value": []})


def _graph(guard: ReadOnlyGuard, sent: _Sent) -> GraphServiceClient:
    """The Graph client the SharePoint connector builds, its last hop answered by ``sent``."""
    adapter = credential_graph_adapter(_Credential(), read_only=guard)  # type: ignore[arg-type]
    adapter._http_client._transport.pipeline._transport._inner = httpx.MockTransport(sent.httpx)
    return GraphServiceClient(request_adapter=adapter)


def _sharepoint(guard: ReadOnlyGuard, sent: _Sent) -> SharePointConnector:
    connector = SharePointConnector.__new__(SharePointConnector)
    connector._read_only = guard
    connector.client = _graph(guard, sent)
    connector.rate_limiter = asyncio.Semaphore(1)
    connector.logger = MagicMock()
    return connector


@pytest.fixture
def guard() -> ReadOnlyGuard:
    return ReadOnlyGuard("source", MagicMock())


@pytest.fixture
def sent() -> _Sent:
    return _Sent()


def _item(client: GraphServiceClient) -> Any:  # noqa: ANN401
    return client.drives.by_drive_id("d").items.by_drive_item_id("i")


async def _refused(call: Awaitable[object], guard: ReadOnlyGuard, sent: _Sent) -> None:
    with pytest.raises(SourceWriteRefused):
        await call
    assert sent.requests == []
    with pytest.raises(SourceWriteRefused):
        guard.raise_if_refused()


class TestGraphWritesAreRefused:
    async def test_an_uncalled_write_method_passed_to_the_read_helper(self, guard, sent) -> None:
        connector = _sharepoint(guard, sent)
        await _refused(connector._graph_read(_item(connector.client).delete), guard, sent)

    async def test_a_partial_of_a_write_passed_to_the_probe_that_swallows_errors(self, guard, sent) -> None:
        connector = _sharepoint(guard, sent)
        write = functools.partial(_item(connector.client).patch, DriveItem(name="x"))

        assert await connector._graph_probe(write) == (False, None)

        assert sent.requests == []
        with pytest.raises(SourceWriteRefused, match="PATCH"):
            guard.raise_if_refused()

    async def test_a_write_reached_by_getattr(self, guard, sent) -> None:
        client = _graph(guard, sent)
        await _refused(getattr(_item(client), "patch")(DriveItem(name="x")), guard, sent)

    async def test_a_new_list_and_a_sharing_link(self, guard, sent) -> None:
        client = _graph(guard, sent)
        from msgraph.generated.drives.item.items.item.create_link.create_link_post_request_body import (
            CreateLinkPostRequestBody,
        )
        from msgraph.generated.models.list_ import List_

        await _refused(client.sites.by_site_id("s").lists.post(List_(display_name="x")), guard, sent)
        await _refused(_item(client).create_link.post(CreateLinkPostRequestBody(type="view")), guard, sent)

    @pytest.mark.parametrize("method", [M.POST, M["PUT"], M.DELETE, M.PATCH])
    async def test_a_hand_built_request_with_any_write_method(self, method: M, guard, sent) -> None:
        client = _graph(guard, sent)
        info = RequestInformation(method, f"{GRAPH}/sites/root/lists")
        info.http_method = method
        await _refused(client.request_adapter.send_primitive_async(info, "bytes", {}), guard, sent)

    async def test_a_batch_that_holds_a_write(self, guard, sent) -> None:
        client = _graph(guard, sent)
        info = RequestInformation(M.POST, f"{GRAPH}/$batch")
        body = {"requests": [{"id": "1", "method": "GET", "url": "/me"}, {"id": "2", "method": "DELETE", "url": "/x"}]}
        info.set_stream_content(json.dumps(body).encode(), "application/json")
        await _refused(client.request_adapter.send_primitive_async(info, "bytes", {}), guard, sent)


OVERRIDES = ["X-HTTP-Method-Override", "X-HTTP-Method", "X-Method-Override", "x-http-method"]


def _batch(body: str | bytes) -> RequestInformation:
    info = RequestInformation(M.POST, f"{GRAPH}/$batch")
    info.set_stream_content(body.encode() if isinstance(body, str) else body, "application/json")
    return info


class TestAmbiguousRequestsAreRefused:
    """A request a server could read as a write is refused, whichever reading the server takes."""

    @pytest.mark.parametrize("body", [
        '{"requests":[{"id":"1","method":"GET","method":"DELETE","url":"/drives/d/items/i"}]}',
        '{"requests":[{"id":"1","method":"DELETE","method":"GET","url":"/drives/d/items/i"}]}',
        '{"requests":[{"id":"1","method":"PATCH","url":"/x","body":{}}],"requests":[{"id":"1","method":"GET","url":"/me"}]}',
        '{"requests":[{"id":"1","method":"GET","url":"/me","headers":{"a":"1","a":"2"}}]}',
    ], ids=["method-write-last", "method-write-first", "two-request-lists", "nested-duplicate"])
    async def test_a_batch_with_a_duplicate_key(self, body: str, guard, sent) -> None:
        client = _graph(guard, sent)
        await _refused(client.request_adapter.send_primitive_async(_batch(body), "bytes", {}), guard, sent)

    @pytest.mark.parametrize("header", OVERRIDES)
    async def test_a_batch_get_that_carries_a_method_override(self, header: str, guard, sent) -> None:
        body = {"requests": [{"id": "1", "method": "GET", "url": "/drives/d/items/i", "headers": {header: "DELETE"}}]}
        client = _graph(guard, sent)
        await _refused(client.request_adapter.send_primitive_async(_batch(json.dumps(body)), "bytes", {}), guard, sent)

    async def test_a_batch_that_is_not_utf8(self, guard, sent) -> None:
        body = json.dumps({"requests": [{"id": "1", "method": "GET", "url": "/me"}]}).encode("utf-16")
        client = _graph(guard, sent)
        await _refused(client.request_adapter.send_primitive_async(_batch(body), "bytes", {}), guard, sent)

    @pytest.mark.parametrize("header", OVERRIDES)
    async def test_a_graph_get_or_search_that_carries_a_method_override(self, header: str, guard, sent) -> None:
        client = _graph(guard, sent)
        info = RequestInformation(M.GET, f"{GRAPH}/drives/d/items/i")
        info.headers.add(header, "DELETE")
        await _refused(client.request_adapter.send_primitive_async(info, "bytes", {}), guard, sent)
        search = RequestInformation(M.POST, f"{GRAPH}/search/query")
        search.headers.add(header, "DELETE")
        search.set_stream_content(b"{}", "application/json")
        await _refused(client.request_adapter.send_primitive_async(search, "bytes", {}), guard, sent)

    @pytest.mark.parametrize("header", OVERRIDES)
    async def test_a_sharepoint_rest_get_that_carries_a_method_override(self, header: str, guard, sent) -> None:
        async with guard.httpx_client() as client:
            client._transport._inner = httpx.MockTransport(sent.httpx)
            url = "https://contoso.sharepoint.com/_api/web/lists/getbytitle('x')/items(1)"
            await _refused(client.get(url, headers={header: "DELETE", "IF-MATCH": "*"}), guard, sent)

    async def test_a_box_get_that_carries_a_method_override(self, guard) -> None:
        _, holder, network = await _box(guard)
        session = holder.network_session.network_client.requests_session  # type: ignore[union-attr]
        _box_refused(lambda: session.get("https://api.box.com/2.0/files/1",
                                         headers={"X-HTTP-Method-Override": "DELETE"}), guard, network)

    @pytest.mark.parametrize("body", [
        '{"requests":[{"id":"1","method":"GET","url":"/me","headers":[["X-HTTP-Method","DELETE"]]}]}',
        '{"requests":[{"id":"1","method":"GET","url":"/me","headers":"X-HTTP-Method: DELETE"}]}',
        '{"requests":[{"id":"1","method":"GET","url":"/me"}],"atomicityGroup":"g"}',
        '{"requests":[{"id":"1","method":"GET","url":"/me","verb":"DELETE"}]}',
        '{"requests":[{"id":"1","method":"GET","url":"/me"}],"x":{"method":"DELETE"}}',
        '[{"id":"1","method":"GET","url":"/me"}]',
    ], ids=["headers-as-pairs", "headers-as-text", "unknown-top-key", "unknown-request-key", "extra-object",
            "not-an-object"])
    def test_a_batch_with_a_key_or_shape_a_batch_does_not_have(self, body: str) -> None:
        """A key this check does not read could carry a write on some server: only the known keys pass."""
        assert not reads_only("POST", f"{GRAPH}/$batch", body.encode())

    def test_known_keys_in_any_case_still_read(self) -> None:
        body = '{"Requests":[{"ID":"1","Method":"GET","URL":"/me","Headers":{"ConsistencyLevel":"eventual"},"dependsOn":[]}]}'
        assert reads_only("POST", f"{GRAPH}/$batch", body.encode())

    def test_a_batch_of_gets_with_ordinary_inner_headers_still_reads(self) -> None:
        body = {"requests": [{"id": "1", "method": "GET", "url": "/me", "headers": {"ConsistencyLevel": "eventual"}}]}
        assert reads_only("POST", f"{GRAPH}/$batch", json.dumps(body).encode())


class TestSharePointRestWritesAreRefused:
    @pytest.mark.parametrize("send", [
        lambda c, u: c.send(httpx.Request("POST", u)),
        lambda c, u: c.request(method="POST", url=u),
        lambda c, u: c.request("post", u),
        lambda c, u: c.post(u, json={}),
        lambda c, u: c.request("MERGE", u),
    ], ids=["httpx.Request", "method keyword", "lowercase", "post", "merge"])
    async def test_every_form(self, send: Callable[..., Awaitable[httpx.Response]], guard, sent) -> None:
        async with guard.httpx_client() as client:
            client._transport._inner = httpx.MockTransport(sent.httpx)
            await _refused(send(client, "https://contoso.sharepoint.com/_api/web/lists"), guard, sent)


class _Adapter(HTTPAdapter):
    def __init__(self) -> None:
        super().__init__()
        self.sent: list[tuple[str, str]] = []

    def send(self, request: requests.PreparedRequest, *_args: object, **_kwargs: object) -> requests.Response:
        self.sent.append((request.method or "", request.url or ""))
        response = requests.Response()
        response.status_code, response._content = 200, b'{"id": "1", "type": "file"}'
        response.headers["content-type"] = "application/json"
        response.request, response.url = request, request.url or ""
        return response


async def _box(guard: ReadOnlyGuard) -> tuple[Any, BoxRESTClientViaToken, _Adapter]:
    holder = BoxRESTClientViaToken("token")
    holder.read_only = guard
    raw = await holder.create_client()
    session = holder.network_session.network_client.requests_session  # type: ignore[union-attr]
    network = _Adapter()
    session.adapters["https://"]._inner = network
    return raw, holder, network


def _box_refused(call: Callable[[], object], guard: ReadOnlyGuard, network: _Adapter) -> None:
    with pytest.raises(SourceWriteRefused):
        call()
    assert network.sent == []
    with pytest.raises(SourceWriteRefused):
        guard.raise_if_refused()


class TestBoxWritesAreRefused:
    async def test_the_raw_client_held_in_a_variable(self, guard) -> None:
        raw, _, network = await _box(guard)
        _box_refused(lambda: raw.files.delete_file_by_id("1"), guard, network)

    async def test_a_shared_link_create(self, guard) -> None:
        raw, _, network = await _box(guard)
        _box_refused(lambda: raw.shared_links_files.add_share_link_to_file("1", "shared_link"), guard, network)

    async def test_an_update_that_sets_a_shared_link(self, guard) -> None:
        raw, _, network = await _box(guard)
        _box_refused(lambda: raw.files.update_file_by_id("1", name="x"), guard, network)

    async def test_a_create(self, guard) -> None:
        raw, _, network = await _box(guard)
        _box_refused(lambda: raw.folders.create_folder("x", CreateFolderParent(id="0")), guard, network)

    async def test_a_data_source_write_reached_by_getattr_fails_the_run_though_it_is_answered_as_a_failure(
        self, guard
    ) -> None:
        _, holder, network = await _box(guard)
        with ThreadPoolExecutor(max_workers=2) as pool:
            ds = BoxDataSource(BoxClient(holder), pool)
            response = await getattr(ds, "files_delete_file_by_id")("1")

        assert response.success is False
        assert network.sent == []
        with pytest.raises(SourceWriteRefused, match="DELETE"):
            guard.raise_if_refused()


class TestReadsStillGoOut:
    async def test_a_graph_read_search_and_a_batch_of_gets(self, guard, sent) -> None:
        client = _graph(guard, sent)
        await client.sites.by_site_id("root").get()
        info = RequestInformation(M.POST, f"{GRAPH}/$batch")
        info.set_stream_content(json.dumps({"requests": [{"id": "1", "method": "GET", "url": "/me"}]}).encode(),
                                "application/json")
        await client.request_adapter.send_primitive_async(info, "bytes", {})
        search = RequestInformation(M.POST, f"{GRAPH}/search/query")
        search.set_stream_content(b"{}", "application/json")
        await client.request_adapter.send_primitive_async(search, "bytes", {})

        assert [m for m, _ in sent.requests] == ["GET", "POST", "POST"]
        guard.raise_if_refused()

    async def test_a_box_read(self, guard) -> None:
        raw, _, network = await _box(guard)
        raw.files.get_file_by_id("1")
        assert [m for m, _ in network.sent] == ["GET"]
        guard.raise_if_refused()

    @pytest.mark.parametrize(("method", "url", "body", "read"), [
        ("POST", "https://api.box.com/oauth2/token", b"grant_type=client_credentials", True),
        ("POST", "https://api.box.com/oauth2/revoke", b"", False),
        ("POST", "https://graph.microsoft.com/beta/search/query", b"{}", True),
        ("POST", "https://graph.microsoft.com/v1.0/search/query/x", b"{}", False),
        ("POST", "http://graph.microsoft.com/v1.0/search/query", b"{}", False),
        ("POST", "https://evil.example/v1.0/search/query", b"{}", False),
        ("POST", "https://graph.microsoft.com/v1.0/$batch", b"not json", False),
        ("POST", "https://graph.microsoft.com/v1.0/$batch", None, False),
        ("POST", "https://graph.microsoft.com/v1.0/$batch", b'{"requests": []}', False),
        ("HEAD", "https://api.box.com/2.0/files/1", None, True),
        ("OPTIONS", "https://api.box.com/2.0/files/1", None, False),
    ])
    def test_only_the_listed_posts_read(self, method: str, url: str, body: bytes | None, read: bool) -> None:
        assert reads_only(method, url, body) is read

    def test_a_refusal_logs_no_query(self, guard) -> None:
        with pytest.raises(SourceWriteRefused):
            guard.check("DELETE", "https://api.box.com/2.0/files/1?sig=secret")
        assert_not_logged_mock(guard.logger, "secret")
        assert "secret" not in str(guard.refused)

    def test_an_operation_fails_only_for_a_refusal_made_while_it_ran(self, guard) -> None:
        with pytest.raises(SourceWriteRefused):
            guard.check("PUT", "https://api.box.com/2.0/files/1")
        with guard.operation():
            pass

        def swallowed() -> None:
            with contextlib.suppress(SourceWriteRefused):
                guard.check("DELETE", "https://api.box.com/2.0/files/1")

        with pytest.raises(SourceWriteRefused), guard.operation():
            swallowed()

    def test_a_nested_or_concurrent_operation_cannot_clear_another_s_refusal(self, guard) -> None:
        """Counted, never reset: an inner operation that starts after the refusal does not hide it from the outer."""
        with pytest.raises(SourceWriteRefused), guard.operation():
            with contextlib.suppress(SourceWriteRefused):
                guard.check("PATCH", "https://api.box.com/2.0/files/1")
            with guard.operation():
                pass

    def test_a_body_that_raised_keeps_its_own_error(self, guard) -> None:
        with pytest.raises(KeyError), guard.operation():
            with contextlib.suppress(SourceWriteRefused):
                guard.check("PATCH", "https://api.box.com/2.0/files/1")
            raise KeyError("x")


UNGUARDED = {
    "httpx alias": lambda: __import__("httpx").AsyncClient(),
    "httpx module function client": lambda: httpx.Client(),
    "requests alias": lambda: __import__("requests").Session(),
    "kiota factory": lambda: __import__(
        "kiota_http.kiota_client_factory", fromlist=["x"]).KiotaClientFactory.create_with_default_middleware(),
    "graph factory": lambda: __import__("msgraph_core", fromlist=["x"]).GraphClientFactory.create_with_default_middleware(),
    "graph adapter without a guard": lambda: credential_graph_adapter(_Credential(), read_only=None),  # type: ignore[arg-type]
    "box session without a guard": lambda: box_network_session(4),
    "fresh box network client": lambda: BoxNetworkClient(),
}


class TestTheCensusFindsEveryUnguardedClient:
    """The census (``tests/support/read_only_census.py``) the connector census tests use: every client built without
    the guard, however it is reached, fails it; every client the guard builds passes."""

    @pytest.mark.parametrize("build", UNGUARDED.values(), ids=UNGUARDED.keys())
    async def test_an_unguarded_client(self, build: Callable[[], object], monkeypatch: pytest.MonkeyPatch) -> None:
        census = ClientCensus().watch(monkeypatch)
        build()
        with pytest.raises((AssertionError, pytest.fail.Exception)):
            await assert_every_client_refuses_writes(census, monkeypatch)

    async def test_a_second_box_client_built_without_the_guard(self, monkeypatch: pytest.MonkeyPatch) -> None:
        census = ClientCensus().watch(monkeypatch)
        client = await BoxClient.build_with_config(BoxCCGConfig(client_id="c", client_secret="s", enterprise_id="1"))
        await client.get_client().create_client()
        with pytest.raises((AssertionError, pytest.fail.Exception)):
            await assert_every_client_refuses_writes(census, monkeypatch)

    async def test_an_aiohttp_session_or_a_raw_connection(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import http.client

        import aiohttp
        census = ClientCensus().watch(monkeypatch)
        async with aiohttp.ClientSession():
            pass
        with pytest.raises(AssertionError):
            await assert_every_client_refuses_writes(census, monkeypatch)
        census = ClientCensus().watch(monkeypatch)
        http.client.HTTPSConnection("example.invalid")
        with pytest.raises(AssertionError):
            await assert_every_client_refuses_writes(census, monkeypatch)

    async def test_a_guarded_client_with_an_unguarded_mount(self, guard, monkeypatch: pytest.MonkeyPatch) -> None:
        census = ClientCensus().watch(monkeypatch)
        httpx.AsyncClient(transport=guard.httpx_transport(),
                          mounts={"https://graph.microsoft.com": httpx.AsyncHTTPTransport()})
        with pytest.raises((AssertionError, pytest.fail.Exception)):
            await assert_every_client_refuses_writes(census, monkeypatch)

    async def test_the_guarded_clients_pass(self, guard, monkeypatch: pytest.MonkeyPatch) -> None:
        census = ClientCensus().watch(monkeypatch)
        credential_graph_adapter(_Credential(), read_only=guard)  # type: ignore[arg-type]
        await aiohttp.ClientSession(middlewares=(guard.aiohttp_middleware(),),
                                    connector=guard.aiohttp_connector_class()()).close()
        guard.httpx_client()
        box_network_session(4, read_only=guard)
        client = await BoxClient.build_with_config(
            BoxCCGConfig(client_id="c", client_secret="s", enterprise_id="1", read_only=guard))
        await client.get_client().create_client()
        assert await assert_every_client_refuses_writes(census, monkeypatch) >= 5


class TestTheGuardedClientKeepsTheEnvironmentProxy:
    """httpx ignores HTTPS_PROXY when it is given a transport: the guarded client must still route through the proxy,
    with the guard in front of the proxy's transport too."""

    async def test_a_proxied_request_goes_through_a_guarded_proxy_transport(
        self, guard, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
        monkeypatch.setenv("NO_PROXY", "internal.example")
        url = httpx.URL("https://contoso.sharepoint.com/_api/web/lists")
        async with guard.httpx_client() as client:
            transport = client._transport_for_url(url)
            assert isinstance(transport, _ReadOnlyTransport)
            assert transport._inner is not client._transport._inner  # the proxy's transport, not the direct pool
            with pytest.raises(SourceWriteRefused):
                await transport.handle_async_request(httpx.Request("POST", url))
            assert client._transport_for_url(httpx.URL("https://internal.example/x")) is client._transport

    async def test_without_a_proxy_it_uses_its_guarded_pool(self, guard, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
            monkeypatch.delenv(name, raising=False)
        async with guard.httpx_client() as client:
            assert client._transport_for_url(httpx.URL("https://contoso.sharepoint.com/x")) is client._transport
            assert isinstance(client._transport, _ReadOnlyTransport)
