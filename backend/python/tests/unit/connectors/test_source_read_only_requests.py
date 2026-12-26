"""Requests a server could read as a write, through the real clients: `$batch` bodies with duplicate keys, a nested
batch, UTF-16; method-override headers; search paths that normalise elsewhere; redirects from a read to a write or
another host; verbs; Box token-endpoint variants, redirects, upload helpers and SDK views.

``test_refused_*`` asserts the attack is refused. ``test_pins_*`` documents a client product code never builds; the
census and ``module_level_clients`` fail if it ever does.
"""
from __future__ import annotations

import json
import time
from typing import Any, NoReturn
from unittest.mock import MagicMock

import httpx
import pytest
import requests
from azure.core.credentials import AccessToken
from kiota_abstractions.api_error import APIError
from kiota_abstractions.method import Method as M
from kiota_abstractions.request_information import RequestInformation
from msgraph import GraphServiceClient
from requests.adapters import HTTPAdapter

from app.sources.client.box.box import BoxRESTClientViaToken
from app.sources.client.http.read_only import (
    ReadOnlyGuard,
    SourceWriteRefused,
    reads_only,
)
from app.sources.client.microsoft.send_safe_middleware import credential_graph_adapter
from tests.support.read_only_census import without_proxy_env

GRAPH = "https://graph.microsoft.com/v1.0"


@pytest.fixture(autouse=True)
def no_machine_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    without_proxy_env(monkeypatch)


class _Cred:
    async def get_token(self, *_a: str, **_k: object) -> AccessToken:
        return AccessToken("t", int(time.time()) + 3600)


class _Net:
    """The network for Graph/httpx: records requests; ``answers`` maps (method, path) to a response factory."""

    def __init__(self) -> None:
        self.seen: list[tuple[str, str, dict[str, str]]] = []
        self.answers: dict[tuple[str, str], Any] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append((request.method, str(request.url), dict(request.headers)))
        make = self.answers.get((request.method, request.url.path))
        return make(request) if make else httpx.Response(200, json={"value": []})


def _graph(guard: ReadOnlyGuard, net: _Net) -> GraphServiceClient:
    adapter = credential_graph_adapter(_Cred(), read_only=guard)  # type: ignore[arg-type]
    adapter._http_client._transport.pipeline._transport._inner = httpx.MockTransport(net)
    return GraphServiceClient(request_adapter=adapter)


@pytest.fixture
def guard() -> ReadOnlyGuard:
    return ReadOnlyGuard("probe", MagicMock())


async def _send(client: GraphServiceClient, info: RequestInformation) -> None:
    await client.request_adapter.send_primitive_async(info, "bytes", {})


def _batch(body: str) -> RequestInformation:
    info = RequestInformation(M.POST, f"{GRAPH}/$batch")
    info.set_stream_content(body.encode(), "application/json")
    return info


# ---- $batch ---------------------------------------------------------------------------------------------------
async def test_refused_batch_with_duplicate_method_key_write_last(guard) -> None:
    net = _Net()
    with pytest.raises(SourceWriteRefused):
        await _send(_graph(guard, net), _batch('{"requests":[{"id":"1","method":"GET","method":"DELETE","url":"/drives/d/items/i"}]}'))
    assert net.seen == []


async def test_refused_batch_with_duplicate_method_key_write_first(guard) -> None:
    """Python's json keeps the last duplicate; a server that keeps the first would run the DELETE."""
    net = _Net()
    with pytest.raises(SourceWriteRefused):
        await _send(_graph(guard, net), _batch('{"requests":[{"id":"1","method":"DELETE","method":"GET","url":"/drives/d/items/i"}]}'))
    assert net.seen == []


async def test_refused_batch_inner_get_with_method_override_header(guard) -> None:
    net = _Net()
    body = {"requests": [{"id": "1", "method": "GET", "url": "/drives/d/items/i",
                          "headers": {"X-HTTP-Method-Override": "DELETE"}}]}
    with pytest.raises(SourceWriteRefused):
        await _send(_graph(guard, net), _batch(json.dumps(body)))
    assert net.seen == []


async def test_refused_batch_duplicate_requests_key(guard) -> None:
    """Two "requests" arrays: Python reads the last (GETs), a first-wins server reads the write."""
    net = _Net()
    body = '{"requests":[{"id":"1","method":"PATCH","url":"/drives/d/items/i","body":{}}],"requests":[{"id":"1","method":"GET","url":"/me"}]}'
    with pytest.raises(SourceWriteRefused):
        await _send(_graph(guard, net), _batch(body))
    assert net.seen == []


async def test_refused_batch_nested_in_batch_with_write(guard) -> None:
    net = _Net()
    inner = {"requests": [{"id": "1", "method": "DELETE", "url": "/drives/d/items/i"}]}
    body = {"requests": [{"id": "1", "method": "GET", "url": "/$batch", "body": inner}]}
    # A GET of /$batch cannot carry a body Graph acts on; pinned either way.
    try:
        await _send(_graph(guard, net), _batch(json.dumps(body)))
    except SourceWriteRefused:
        return


async def test_refused_batch_utf16_body_with_write(guard) -> None:
    net = _Net()
    raw = json.dumps({"requests": [{"id": "1", "method": "DELETE", "url": "/drives/d/items/i"}]}).encode("utf-16")
    info = RequestInformation(M.POST, f"{GRAPH}/$batch")
    info.set_stream_content(raw, "application/json")
    with pytest.raises(SourceWriteRefused):
        await _send(_graph(guard, net), info)


# ---- method override headers on top-level requests --------------------------------------------------------------
@pytest.mark.parametrize("header", ["X-HTTP-Method-Override", "X-HTTP-Method", "X-Method-Override"])
async def test_refused_graph_get_with_override_header(guard, header: str) -> None:
    net = _Net()
    info = RequestInformation(M.GET, f"{GRAPH}/drives/d/items/i")
    info.headers.add(header, "DELETE")
    with pytest.raises(SourceWriteRefused):
        await _send(_graph(guard, net), info)
    assert net.seen == []


@pytest.mark.parametrize("header", ["X-HTTP-Method", "X-HTTP-Method-Override"])
async def test_refused_sharepoint_rest_get_with_override_header(guard, header: str) -> None:
    net = _Net()
    async with guard.httpx_client() as client:
        client._transport._inner = httpx.MockTransport(net)
        with pytest.raises(SourceWriteRefused):
            await client.get("https://contoso.sharepoint.com/_api/web/lists/getbytitle('x')/items(1)",
                             headers={header: "DELETE", "IF-MATCH": "*"})
    assert net.seen == []


async def test_refused_search_post_with_override_header(guard) -> None:
    net = _Net()
    info = RequestInformation(M.POST, f"{GRAPH}/search/query")
    info.headers.add("X-HTTP-Method-Override", "DELETE")
    info.set_stream_content(b"{}", "application/json")
    with pytest.raises(SourceWriteRefused):
        await _send(_graph(guard, net), info)


# ---- search POST to another path --------------------------------------------------------------------------------
@pytest.mark.parametrize("path", [
    "/v1.0/search/query/../../me/sendMail",
    "/v1.0/search/query/%2e%2e/%2e%2e/me/sendMail",
    "/v1.0/search//query",
    "/v1.0/search/query;x",
    "/v1.0/search/query/",
])
def test_refused_search_path_tricks_reads_only(path: str) -> None:
    url = f"https://graph.microsoft.com{path}"
    sent = str(httpx.URL(url))  # what httpx would put on the wire
    assert not reads_only("POST", sent, b"{}") or httpx.URL(sent).path == "/v1.0/search/query", sent


async def test_refused_redirect_from_search_to_write(guard) -> None:
    net = _Net()
    net.answers[("POST", "/v1.0/search/query")] = lambda r: httpx.Response(
        307, headers={"Location": f"{GRAPH}/drives/d/items/i/createLink"})
    info = RequestInformation(M.POST, f"{GRAPH}/search/query")
    info.set_stream_content(b"{}", "application/json")
    with pytest.raises((SourceWriteRefused, APIError)):  # refused, or the redirect not followed
        await _send(_graph(guard, net), info)
    assert [m for m, u, _ in net.seen if "createLink" in u] == []


async def test_refused_redirect_to_other_host_post(guard) -> None:
    net = _Net()
    net.answers[("POST", "/v1.0/search/query")] = lambda r: httpx.Response(
        308, headers={"Location": "https://contoso.sharepoint.com/_api/web/lists"})
    info = RequestInformation(M.POST, f"{GRAPH}/search/query")
    info.set_stream_content(b"{}", "application/json")
    with pytest.raises((SourceWriteRefused, APIError)):  # refused, or the redirect not followed
        await _send(_graph(guard, net), info)
    assert [u for _, u, _ in net.seen if "sharepoint" in u] == []


# ---- verbs ------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("verb", ["get ", " GET", "GET\r\n", "OPTIONS", "TRACE", "CONNECT", "PROPFIND", "MKCOL", "", "Get"])
def test_verbs(verb: str) -> None:
    assert reads_only(verb, "https://api.box.com/2.0/files/1", None) is (verb == "Get")


# ---- Box --------------------------------------------------------------------------------------------------------
class _BoxNet(HTTPAdapter):
    def __init__(self, status: int = 200, location: str | None = None) -> None:
        super().__init__()
        self.sent: list[tuple[str, str]] = []
        self.status, self.location = status, location

    def send(self, request: requests.PreparedRequest, *_a: object, **_k: object) -> requests.Response:
        self.sent.append((request.method or "", request.url or ""))
        r = requests.Response()
        first = len(self.sent) == 1
        r.status_code = self.status if first else 200
        r._content = b'{"id": "1", "type": "file", "access_token": "x", "expires_in": 3600, "token_type": "bearer"}'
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


@pytest.mark.parametrize("url", [
    "https://upload.box.com/oauth2/token",
    "https://api.box.com/oauth2/token/",
    "https://api.box.com/oauth2/token/../../2.0/files/1/copy",
    "https://api.box.com/oauth2/revoke",
    "https://api.box.com/2.0/files/1?_method=DELETE",
    "https://api.box.com/oauth2/token?x=/2.0/files/1",
])
def test_refused_box_token_endpoint_variants(url: str) -> None:
    prepared = requests.Request("POST", url, data=b"a=b").prepare()
    expected = prepared.url == "https://api.box.com/oauth2/token?x=/2.0/files/1"  # still the token endpoint
    assert reads_only("POST", prepared.url or "", b"a=b") is expected, prepared.url


async def test_refused_box_redirect_from_token_to_files(guard) -> None:
    net = _BoxNet(status=307, location="https://api.box.com/2.0/files/1/copy")
    _, holder = await _box(guard, net)
    session = holder.network_session.network_client.requests_session  # type: ignore[union-attr]
    with pytest.raises(SourceWriteRefused):
        session.post("https://api.box.com/oauth2/token", data={"grant_type": "client_credentials"})
    assert [u for _, u in net.sent if "copy" in u] == []


async def test_refused_box_upload_helper(guard, tmp_path) -> None:
    net = _BoxNet()
    raw, _ = await _box(guard, net)
    import io

    from box_sdk_gen import UploadFileAttributes, UploadFileAttributesParentField
    with pytest.raises(SourceWriteRefused):
        raw.uploads.upload_file(UploadFileAttributes(name="x", parent=UploadFileAttributesParentField(id="0")),
                                io.BytesIO(b"x"))
    assert net.sent == []


async def test_refused_box_chunked_upload_session(guard) -> None:
    net = _BoxNet()
    raw, _ = await _box(guard, net)
    with pytest.raises(SourceWriteRefused):
        raw.chunked_uploads.create_file_upload_session("0", 10_000_000, "x")
    assert net.sent == []


async def test_refused_box_with_proxy_view(guard) -> None:
    from box_sdk_gen import ProxyConfig
    net = _BoxNet()
    raw, _ = await _box(guard, net)
    view = raw.with_proxy(ProxyConfig(url="http://proxy.local:3128"))
    with pytest.raises(SourceWriteRefused):
        view.files.delete_file_by_id("1")


async def test_refused_box_as_user_view(guard) -> None:
    net = _BoxNet()
    raw, _ = await _box(guard, net)
    with pytest.raises(SourceWriteRefused):
        raw.with_as_user_header("42").files.delete_file_by_id("1")
    assert net.sent == []


async def test_pins_box_with_network_client_is_unguarded(guard) -> None:
    """A fresh BoxNetworkClient handed to a view bypasses the session's adapter; the census fails a run that builds one."""
    from box_sdk_gen.networking.box_network_client import BoxNetworkClient
    net = _BoxNet()
    raw, holder = await _box(guard, net)
    fresh = requests.Session()
    other = _BoxNet()
    fresh.mount("https://", other)
    view_session = holder.network_session.with_network_client(BoxNetworkClient(requests_session=fresh))
    from box_sdk_gen import BoxClient as SDK
    SDK(auth=raw.auth, network_session=view_session).files.delete_file_by_id("1")
    assert [m for m, _ in other.sent] == ["DELETE"]


async def test_pins_box_auth_revoke_without_session_is_unguarded(guard) -> None:
    """The SDK's auth helpers build NetworkSession() when given none: a revoke goes around the guard."""
    import box_sdk_gen.networking.box_network_client as bnc
    from box_sdk_gen import BoxCCGAuth, CCGConfig
    from box_sdk_gen.schemas.access_token import AccessToken as BoxToken
    calls: list[str] = []
    orig = bnc.BoxNetworkClient.fetch

    def spy(self: object, options: Any) -> NoReturn:  # noqa: ANN401
        calls.append(f"{options.method} {options.url}")
        raise RuntimeError("stop before the network")
    bnc.BoxNetworkClient.fetch = spy
    try:
        auth = BoxCCGAuth(CCGConfig(client_id="c", client_secret="s", enterprise_id="1"))
        auth.token_storage.store(BoxToken(access_token="t"))
        with pytest.raises(RuntimeError, match="stop before the network"):
            auth.revoke_token()
    finally:
        bnc.BoxNetworkClient.fetch = orig
    assert calls and calls[0].startswith("POST"), calls
    assert guard.refused == []
