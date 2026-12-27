"""Attacks on the read-only guard through the real clients (Graph, SharePoint REST, Box): batch keys in any case,
verbs in any case, every send form, streamed bodies, redirects that keep the method, Box upload helpers, a write-scoped
Box token, middleware anywhere in the Graph pipeline, and the census's own blind spots.

``test_refused_*`` asserts the attack is refused. ``test_pins_*`` documents what goes out on purpose (reads that carry
a body).
"""
from __future__ import annotations

import io
import json
import sys
import time
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import httpx
import pytest
import requests
from azure.core.credentials import AccessToken
from kiota_abstractions.method import Method as M
from kiota_abstractions.request_information import RequestInformation
from kiota_http.kiota_client_factory import KiotaClientFactory
from kiota_http.middleware import BaseMiddleware
from msgraph import GraphServiceClient
from requests.adapters import HTTPAdapter

from app.sources.client.box.box import BoxCCGConfig, BoxClient, BoxRESTClientViaToken
from app.sources.client.http.read_only import (
    ReadOnlyGuard,
    SourceWriteRefused,
    _ReadOnlyTransport,
    reads_only,
)
from app.sources.client.microsoft.send_safe_middleware import (
    SendReportHandler,
    credential_graph_adapter,
)
from tests.support.read_only_census import (
    ClientCensus,
    assert_every_client_refuses_writes,
    module_level_clients,
    without_proxy_env,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

GRAPH = "https://graph.microsoft.com/v1.0"


@pytest.fixture(autouse=True)
def no_machine_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    without_proxy_env(monkeypatch)


class _Cred:
    async def get_token(self, *_a: str, **_k: object) -> AccessToken:
        return AccessToken("t", int(time.time()) + 3600)


class _Net:
    def __init__(self) -> None:
        self.seen: list[tuple[str, str, bytes]] = []
        self.answers: dict[tuple[str, str], Any] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = request.read()
        self.seen.append((request.method, str(request.url), body))
        make = self.answers.get((request.method, request.url.path))
        return make(request) if make else httpx.Response(200, json={"value": []})


@pytest.fixture
def guard() -> ReadOnlyGuard:
    return ReadOnlyGuard("probe", MagicMock())


def _graph(guard: ReadOnlyGuard, net: _Net) -> GraphServiceClient:
    adapter = credential_graph_adapter(_Cred(), read_only=guard)  # type: ignore[arg-type]
    adapter._http_client._transport.pipeline._transport._inner = httpx.MockTransport(net)
    return GraphServiceClient(request_adapter=adapter)


async def _send(client: GraphServiceClient, info: RequestInformation) -> None:
    await client.request_adapter.send_primitive_async(info, "bytes", {})


def _batch_info(body: str) -> RequestInformation:
    info = RequestInformation(M.POST, f"{GRAPH}/$batch")
    info.set_stream_content(body.encode(), "application/json")
    return info


# ---- 1. $batch keys that differ only in case ----------------------------------------------
# A case-insensitive binder (Newtonsoft by default, System.Text.Json under ASP.NET web defaults) maps "METHOD" and
# "method" to one property and keeps the last; Python's dict keeps both and reads "method".
CASE_DUPES = {
    "inner-method": '{"requests":[{"id":"1","method":"GET","METHOD":"DELETE","url":"/drives/d/items/i"}]}',
    "inner-Method": '{"requests":[{"id":"1","method":"GET","Method":"PATCH","url":"/drives/d/items/i","body":{}}]}',
    "outer-Requests": '{"requests":[{"id":"1","method":"GET","url":"/me"}],'
                      '"Requests":[{"id":"1","method":"DELETE","url":"/drives/d/items/i"}]}',
    "inner-Headers-override": '{"requests":[{"id":"1","method":"GET","url":"/drives/d/items/i",'
                              '"Headers":{"X-HTTP-Method":"DELETE"}}]}',
}


@pytest.mark.parametrize("body", CASE_DUPES.values(), ids=CASE_DUPES.keys())
def test_refused_batch_keys_that_differ_only_in_case_unit(body: str) -> None:
    assert not reads_only("POST", f"{GRAPH}/$batch", body.encode())


@pytest.mark.parametrize("body", CASE_DUPES.values(), ids=CASE_DUPES.keys())
async def test_refused_batch_keys_that_differ_only_in_case_through_graph(guard, body: str) -> None:
    net = _Net()
    with pytest.raises(SourceWriteRefused):
        await _send(_graph(guard, net), _batch_info(body))
    assert net.seen == []


def test_refused_batch_escaped_duplicate_key() -> None:
    body = '{"requests":[{"id":"1","method":"GET","metho\\u0064":"DELETE","url":"/x"}]}'
    assert not reads_only("POST", f"{GRAPH}/$batch", body.encode())


# ---- 2. HEAD / GET with a body (allowed by design; pinned) -----------------------------------------------------
def test_pins_head_and_get_with_a_body_are_reads() -> None:
    assert reads_only("HEAD", "https://api.box.com/2.0/files/1", b'{"name":"x"}')
    write_batch = json.dumps({"requests": [{"id": "1", "method": "DELETE", "url": "/drives/d/items/i"}]}).encode()
    # GET to $batch with writes in its body: the guard reads only the verb; Graph answers 405 to GET $batch.
    assert reads_only("GET", f"{GRAPH}/$batch", write_batch)


async def test_head_with_body_through_each_client_goes_out_as_head(guard) -> None:
    net = _Net()
    async with guard.httpx_client() as client:
        client._transport._inner = httpx.MockTransport(net)
        await client.request("HEAD", "https://contoso.sharepoint.com/_api/web", content=b'{"x":1}')
    assert [m for m, _, _ in net.seen] == ["HEAD"]


# ---- 3. Case-varied method names through each client ------------------------------------------------------------
@pytest.mark.parametrize("verb", ["delete", "Delete", "pAtCh", "post", "put", "merge"])
async def test_refused_case_varied_verbs_sharepoint_rest(guard, verb: str) -> None:
    net = _Net()
    async with guard.httpx_client() as client:
        client._transport._inner = httpx.MockTransport(net)
        with pytest.raises(SourceWriteRefused):
            await client.request(verb, "https://contoso.sharepoint.com/_api/web/lists")
    assert net.seen == []


class _BoxNet(HTTPAdapter):
    def __init__(self, status: int = 200, location: str | None = None, token_scope: str | None = None) -> None:
        super().__init__()
        self.sent: list[tuple[str, str]] = []
        self.status, self.location, self.token_scope = status, location, token_scope

    def send(self, request: requests.PreparedRequest, *_a: object, **_k: object) -> requests.Response:
        self.sent.append((request.method or "", request.url or ""))
        r = requests.Response()
        first = len(self.sent) == 1
        r.status_code = self.status if first else 200
        body: dict[str, Any] = {"id": "1", "type": "file", "access_token": "x", "expires_in": 3600,
                                "token_type": "bearer"}
        if self.token_scope:
            body["restricted_to"] = [{"scope": self.token_scope, "object": {"id": "0", "type": "folder"}}]
            body["scope"] = self.token_scope
        r._content = json.dumps(body).encode()
        r.headers["content-type"] = "application/json"
        if first and self.location:
            r.headers["Location"] = self.location
        r.request, r.url = request, request.url or ""
        return r


async def _box(guard: ReadOnlyGuard, net: _BoxNet) -> tuple[Any, BoxRESTClientViaToken]:
    holder = BoxRESTClientViaToken("token")
    holder.read_only = guard
    raw = await holder.create_client()
    session = holder.network_session.network_client.requests_session  # type: ignore[union-attr]
    session.adapters["https://"]._inner = net
    return raw, holder


@pytest.mark.parametrize("verb", ["delete", "Delete", "put", "options", "post"])
async def test_refused_case_varied_verbs_box_session(guard, verb: str) -> None:
    net = _BoxNet()
    _, holder = await _box(guard, net)
    session = holder.network_session.network_client.requests_session  # type: ignore[union-attr]
    with pytest.raises(SourceWriteRefused):
        session.request(verb, "https://api.box.com/2.0/files/1")
    assert net.sent == []


async def test_refused_box_raw_make_request_lowercase(guard) -> None:
    from box_sdk_gen.networking.fetch_options import FetchOptions
    net = _BoxNet()
    raw, _ = await _box(guard, net)
    with pytest.raises(SourceWriteRefused):
        raw.make_request(FetchOptions(url="https://api.box.com/2.0/files/1", method="delete"))
    assert net.sent == []


async def test_refused_case_varied_verbs_graph(guard) -> None:
    net = _Net()
    client = _graph(guard, net)
    for method in (M.DELETE, M.PATCH, M.PUT, M.POST):
        info = RequestInformation(method, f"{GRAPH}/drives/d/items/i")
        with pytest.raises(SourceWriteRefused):
            await _send(client, info)
    assert net.seen == []


# ---- 4. requests.Session vs httpx: every send form ----------------------------------------------------------------
async def test_refused_requests_session_every_form(guard) -> None:
    net = _BoxNet()
    _, holder = await _box(guard, net)
    s = holder.network_session.network_client.requests_session  # type: ignore[union-attr]
    forms = [
        lambda: s.delete("https://api.box.com/2.0/files/1"),
        lambda: s.send(s.prepare_request(requests.Request("PUT", "https://api.box.com/2.0/files/1", json={}))),
        lambda: s.adapters["https://"].send(requests.Request("POST", "https://api.box.com/2.0/folders").prepare()),
        lambda: s.get_adapter("http://api.box.com").send(requests.Request("DELETE", "http://api.box.com/2.0/files/1").prepare()),
        lambda: s.request("POST", "https://api.box.com/oauth2/token/../../2.0/files/1/copy", data=b"x"),
        lambda: s.post("https://upload.box.com/api/2.0/files/content", data=b"x"),
    ]
    for f in forms:
        with pytest.raises(SourceWriteRefused):
            f()
    assert net.sent == []


async def _agen() -> AsyncIterator[bytes]:
    yield b"x"


async def test_refused_httpx_async_every_form(guard) -> None:
    net = _Net()
    async with guard.httpx_client() as c:
        c._transport._inner = httpx.MockTransport(net)
        url = "https://contoso.sharepoint.com/_api/web/lists"
        forms = [
            lambda: c.delete(url),
            lambda: c.send(c.build_request("PATCH", url, json={})),
            lambda: c.send(c.build_request("POST", url, content=_agen()), stream=True),
        ]
        for f in forms:
            with pytest.raises(SourceWriteRefused):
                await f()
        with pytest.raises(SourceWriteRefused):
            async with c.stream("PUT", url, content=b"x"):
                pass
    assert net.seen == []


async def test_refused_streamed_batch_body_is_not_read_as_a_batch(guard) -> None:
    """A $batch body the guard cannot read (a stream) is refused, not waved through."""
    net = _Net()
    t = guard.httpx_transport(httpx.MockTransport(net))

    async def gen() -> AsyncIterator[bytes]:
        yield json.dumps({"requests": [{"id": "1", "method": "GET", "url": "/me"}]}).encode()

    req = httpx.Request("POST", f"{GRAPH}/$batch", content=gen())
    with pytest.raises(SourceWriteRefused):
        await t.handle_async_request(req)
    assert net.seen == []


# ---- 5. Redirects that keep the method (307/308) ----------------------------------------------------------------
@pytest.mark.parametrize("status", [307, 308])
async def test_refused_graph_search_redirect_to_batch_or_write(guard, status: int) -> None:
    for location in (f"{GRAPH}/$batch", f"{GRAPH}/drives/d/items/i/invite", "http://graph.microsoft.com/v1.0/search/query"):
        net = _Net()
        net.answers[("POST", "/v1.0/search/query")] = lambda r, loc=location: httpx.Response(
            status, headers={"Location": loc})
        info = RequestInformation(M.POST, f"{GRAPH}/search/query")
        info.set_stream_content(b'{"requests":[{"id":"1","method":"DELETE","url":"/drives/d/items/i"}]}',
                                "application/json")
        # Refused by the guard, or by kiota's own redirect rules (a scheme change): what reached the network decides.
        with pytest.raises(Exception):  # noqa: B017
            await _send(_graph(guard, net), info)
        assert [u for _, u, _ in net.seen if "search/query" not in u or u.startswith("http:")] == [], location


@pytest.mark.parametrize("status", [307, 308])
async def test_refused_box_token_redirect_keeps_post(guard, status: int) -> None:
    for location in ("https://api.box.com/2.0/files/1/copy", "https://upload.box.com/api/2.0/files/content",
                     "http://api.box.com/oauth2/token"):
        net = _BoxNet(status=status, location=location)
        _, holder = await _box(guard, net)
        s = holder.network_session.network_client.requests_session  # type: ignore[union-attr]
        # the http:// mount gets its own guarded adapter (no fake), so a pass there would hit the network
        with pytest.raises(SourceWriteRefused):
            s.post("https://api.box.com/oauth2/token", data={"grant_type": "client_credentials"})
        assert [u for _, u in net.sent if "token" not in u] == [], location


@pytest.mark.parametrize("status", [307, 308])
async def test_refused_sharepoint_rest_redirect_after_post(guard, status: int) -> None:
    net = _Net()
    async with guard.httpx_client(follow_redirects=True) as c:
        c._transport._inner = httpx.MockTransport(net)
        # GET redirected keeps GET: harmless; a POST never gets out to be redirected.
        net.answers[("GET", "/_api/web")] = lambda r: httpx.Response(status, headers={"Location": "/_api/web/lists"})
        await c.get("https://contoso.sharepoint.com/_api/web")
    assert [m for m, _, _ in net.seen] == ["GET", "GET"]


# ---- 6. Box SDK upload helpers, raw and chunked ----------------------------------------------------------------
async def test_refused_box_upload_helpers(guard) -> None:
    from box_sdk_gen import (
        UploadFileAttributes,
        UploadFileAttributesParentField,
        UploadFileVersionAttributes,
    )
    net = _BoxNet()
    raw, _ = await _box(guard, net)
    calls = [
        lambda: raw.chunked_uploads.upload_big_file(io.BytesIO(b"x" * 1024), "x", 1024, "0"),
        lambda: raw.uploads.upload_file_version("1", UploadFileVersionAttributes(name="x"), io.BytesIO(b"x")),
        lambda: raw.uploads.upload_file(UploadFileAttributes(name="x", parent=UploadFileAttributesParentField(id="0")),
                                        io.BytesIO(b"x")),
        lambda: raw.zip_downloads.create_zip_download([]),
        lambda: raw.files.copy_file("1", parent=__import__("box_sdk_gen").CopyFileParent(id="0")),
        lambda: raw.trashed_files.restore_file_from_trash("1"),
        lambda: raw.with_extra_headers(extra_headers={"X-HTTP-Method-Override": "DELETE"}).files.get_file_by_id("1"),
    ]
    for c in calls:
        with pytest.raises(SourceWriteRefused):
            c()
    assert net.sent == []


async def test_refused_box_writes_with_a_write_scoped_token(guard) -> None:
    """The app may hold "Write all files and folders"; the guard does not depend on the token's scope."""
    import box_sdk_gen.managers.user_collaborations as _uc
    from box_sdk_gen import CreateFolderParent
    net = _BoxNet(token_scope="root_readwrite")
    client = await BoxClient.build_with_config(
        BoxCCGConfig(client_id="c", client_secret="s", enterprise_id="1", read_only=guard))
    raw = await client.get_client().create_client()
    session = client.get_client().network_session.network_client.requests_session
    session.adapters["https://"]._inner = net
    raw.auth.retrieve_token(network_session=client.get_client().network_session)  # the token exchange goes out
    assert [m for m, _ in net.sent] == ["POST"]
    for c in (lambda: raw.files.delete_file_by_id("1"), lambda: raw.folders.create_folder("x", CreateFolderParent(id="0")),
              lambda: raw.files.update_file_by_id("1", name="y"),
              lambda: raw.shared_links_files.add_share_link_to_file("1", "shared_link"),
              lambda: raw.user_collaborations.create_collaboration(
                  _uc.CreateCollaborationItem(type=_uc.CreateCollaborationItemTypeField.FOLDER, id="0"),
                  _uc.CreateCollaborationAccessibleBy(type=_uc.CreateCollaborationAccessibleByTypeField.USER, id="9"),
                  _uc.CreateCollaborationRole.EDITOR)):
        with pytest.raises(SourceWriteRefused):
            c()
    assert [m for m, _ in net.sent] == ["POST"]


# ---- 7. Graph adapters with a custom middleware: the guard is the transport, below every handler ------------------
class _SwapToDelete(BaseMiddleware):
    async def send(self, request: httpx.Request, transport: httpx.AsyncBaseTransport) -> httpx.Response:
        request.method = "DELETE"
        return await super().send(request, transport)


class _RawSideChannel(BaseMiddleware):
    """A middleware that sends its own write on the transport kiota hands every handler."""

    async def send(self, request: httpx.Request, transport: httpx.AsyncBaseTransport) -> httpx.Response:
        await transport.handle_async_request(httpx.Request("DELETE", f"{GRAPH}/drives/d/items/i"))
        return await super().send(request, transport)


def test_the_product_adapter_sends_only_through_guarded_transports() -> None:
    adapter = credential_graph_adapter(_Cred(), read_only=ReadOnlyGuard("p", MagicMock()))  # type: ignore[arg-type]
    client = adapter._http_client
    pipelines = [client._transport, *(t for t in client._mounts.values() if t is not None)]
    assert pipelines and all(isinstance(p.pipeline._transport, _ReadOnlyTransport) for p in pipelines)
    m = client._transport.pipeline._first_middleware
    while m.next is not None:
        m = m.next
    assert type(m) is SendReportHandler


@pytest.mark.parametrize("middleware", [_RawSideChannel, _SwapToDelete], ids=["raw-transport", "method-swap"])
async def test_refused_a_middleware_anywhere_in_the_pipeline(guard, middleware: type[BaseMiddleware]) -> None:
    net = _Net()
    client = KiotaClientFactory.create_with_custom_middleware([middleware()], client=guard.httpx_client())
    client._transport.pipeline._transport._inner = httpx.MockTransport(net)
    with pytest.raises(SourceWriteRefused):
        await client.get(f"{GRAPH}/me")
    assert [m for m, _, _ in net.seen if m != "GET"] == []


# ---- 8. httpx_client kwargs that would build a transport of httpx's own ----------------------------------------
@pytest.mark.parametrize("kwargs", [{"proxy": "http://proxy.example:3128"}, {"mounts": {}},
                                    {"transport": httpx.AsyncHTTPTransport()}], ids=["proxy", "mounts", "transport"])
def test_refused_httpx_client_kwargs_that_skip_the_guard(guard, kwargs: dict[str, Any]) -> None:
    with pytest.raises(TypeError):
        guard.httpx_client(**kwargs)


# ---- 9. The census's own blind spots ----------------------------------------------------------------------------
async def test_the_census_fails_an_unguarded_per_host_mount(monkeypatch) -> None:
    """A session guarded on https:// with an unguarded mount for Box's upload host."""
    census = ClientCensus().watch(monkeypatch)
    g = ReadOnlyGuard("p", MagicMock())
    s = requests.Session()
    s.mount("https://", g.requests_adapter())
    s.mount("http://", g.requests_adapter())
    s.mount("https://upload.box.com/", HTTPAdapter())
    with pytest.raises(AssertionError):
        await assert_every_client_refuses_writes(census, monkeypatch)


async def test_the_census_fails_when_it_saw_no_client(monkeypatch) -> None:
    """A client built before ``watch`` (at import) is not seen; a census that checked nothing must not pass."""
    early = httpx.AsyncClient()
    census = ClientCensus().watch(monkeypatch)
    with pytest.raises(AssertionError, match="saw no client"):
        await assert_every_client_refuses_writes(census, monkeypatch)
    await early.aclose()


def test_no_read_only_connector_module_holds_a_client_built_at_import() -> None:
    import importlib

    for module in ("app.connectors.sources.box.connector", "app.connectors.sources.microsoft.sharepoint_online.connector",
                   "app.utils.streaming"):
        importlib.import_module(module)
    assert module_level_clients((
        "app.connectors.sources.box", "app.connectors.sources.microsoft", "app.sources.client.box",
        "app.sources.client.microsoft", "app.sources.client.http", "app.sources.external.box",
        "app.sources.external.microsoft", "app.utils.streaming", "app.ee.permission_sync",
    )) == []


def test_the_module_level_check_finds_one(monkeypatch) -> None:
    import types
    module = types.ModuleType("app.connectors.sources.box.planted")
    module.client = requests.Session()
    monkeypatch.setitem(sys.modules, module.__name__, module)
    assert module_level_clients(("app.connectors.sources.box",)) == ["app.connectors.sources.box.planted.client"]


async def test_refused_an_aiohttp_stream_session_built_on_the_guard(guard, monkeypatch) -> None:
    import aiohttp

    from app.connectors.sources.web.address_guard import create_guarded_session

    census = ClientCensus().watch(monkeypatch)
    async with create_guarded_session(middlewares=(guard.aiohttp_middleware(),),
                                      connector_class=guard.aiohttp_connector_class()):
        pass
    assert await assert_every_client_refuses_writes(census, monkeypatch) == 1
    census = ClientCensus().watch(monkeypatch)
    async with aiohttp.ClientSession():
        pass
    with pytest.raises(AssertionError):
        await assert_every_client_refuses_writes(census, monkeypatch)
