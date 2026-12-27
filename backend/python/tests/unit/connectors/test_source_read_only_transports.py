"""The read-only guard as the last hop of every client: a parser differential on `$batch` (seeded fuzz over server
models that fold keys differently and keep the first or last duplicate), batch shapes, a batch nested past the JSON
recursion limit, Graph SDK write builders, httpx auth flows, event hooks and redirects, every environment proxy mount,
requests' ``response.connection`` and response hooks, Box SDK views and every Box SDK write method, and the aiohttp
stream session on a real socket, its per-request ``middlewares=`` included.

``test_refused_*`` asserts the attack is refused. ``test_pins_*`` documents what goes out on purpose. ``READ_ONLY_SEED``
replays another fuzz seed.
"""
from __future__ import annotations

import inspect
import io
import json
import os
import random
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import httpx
import pytest
import requests
from azure.core.credentials import AccessToken
from kiota_abstractions.method import Method as M
from kiota_abstractions.request_information import RequestInformation
from msgraph import GraphServiceClient
from requests.adapters import HTTPAdapter

from app.sources.client.http.read_only import (
    ReadOnlyGuard,
    SourceWriteRefused,
    _ReadOnlyTransport,
    reads_only,
)
from app.sources.client.microsoft.send_safe_middleware import credential_graph_adapter

if TYPE_CHECKING:
    from collections.abc import Iterator

GRAPH = "https://graph.microsoft.com/v1.0"
SEED = int(os.environ.get("READ_ONLY_SEED") or 20261223)


@pytest.fixture
def guard() -> ReadOnlyGuard:
    return ReadOnlyGuard("source", MagicMock())


class _Cred:
    async def get_token(self, *_a: str, **_k: object) -> AccessToken:
        return AccessToken("t", int(time.time()) + 3600)


class _Net:
    def __init__(self) -> None:
        self.seen: list[tuple[str, str]] = []
        self.answers: dict[tuple[str, str], Any] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        request.read()
        self.seen.append((request.method, str(request.url)))
        make = self.answers.get((request.method, request.url.path))
        return make(request) if make else httpx.Response(200, json={"value": [], "id": "1"})


def _graph(guard: ReadOnlyGuard, net: _Net) -> GraphServiceClient:
    adapter = credential_graph_adapter(_Cred(), read_only=guard)  # type: ignore[arg-type]
    adapter._http_client._transport.pipeline._transport._inner = httpx.MockTransport(net)
    return GraphServiceClient(request_adapter=adapter)


# ---- A loopback HTTP server that records what reaches it -------------------------------------------------------
class _Recorder(BaseHTTPRequestHandler):
    seen: list[tuple[str, str]] = []

    def _answer(self) -> None:
        type(self).seen.append((self.command, self.path))
        n = int(self.headers.get("content-length") or 0)
        if n:
            self.rfile.read(n)
        if self.path.startswith("/redirect307"):
            self.send_response(307)
            self.send_header("Location", "/after")
            self.send_header("content-length", "0")
            self.end_headers()
            return
        body = b'{"ok":true}'
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = _answer

    def log_message(self, *_a: object) -> None:
        pass


@pytest.fixture
def loopback() -> Iterator[tuple[str, list[tuple[str, str]]]]:
    _Recorder.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Recorder)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{server.server_address[1]}", _Recorder.seen
    server.shutdown()
    server.server_close()


# ==== 1. $batch: a JSON parser differential, seeded fuzz ========================================================
# Server models: how a batch could be read by a server the guard does not control.
def _simple_upper(s: str) -> str:
    """.NET OrdinalIgnoreCase: per-char simple upper-case mapping (one char to one char)."""
    return "".join(u if len(u := c.upper()) == 1 else c for c in s)


def _server_reading(body: str, fold: str, last_wins: bool) -> list[tuple[str, dict[str, str]]] | None:
    """The requests a server would run: [(method, headers)], or None if it would reject the body."""
    try:
        tree = json.loads(body, object_pairs_hook=lambda pairs: ("OBJ", pairs))
    except ValueError:
        return None

    def norm(k: str) -> str:
        return {"cs": k, "ordinal_ic": _simple_upper(k), "casefold": k.casefold()}[fold]

    def prop(obj: Any, name: str) -> Any:  # noqa: ANN401
        if not (isinstance(obj, tuple) and obj[0] == "OBJ"):
            return None
        hits = [v for k, v in obj[1] if norm(k) == norm(name)]
        return (hits[-1] if last_wins else hits[0]) if hits else None

    reqs = prop(tree, "requests")
    if not isinstance(reqs, list):
        return None
    out = []
    for r in reqs:
        method = prop(r, "method")
        h = prop(r, "headers")
        headers: dict[str, str] = {}
        if isinstance(h, tuple) and h[0] == "OBJ":
            headers = {str(k).lower(): str(v) for k, v in h[1]}
        elif isinstance(h, list):  # a lenient server could read a list of pairs
            for pair in h:
                if isinstance(pair, list) and len(pair) == 2:
                    headers[str(pair[0]).lower()] = str(pair[1])
        if not isinstance(method, str):
            return None  # no method this server can read: it rejects the batch, runs nothing
        out.append((method.upper(), headers))
    return out


_OVERRIDES = ("x-http-method-override", "x-http-method", "x-method-override")
_CONFUSE = {"s": ["S", "ſ"], "i": ["I", "ı", "İ"], "k": ["K", "K"], "e": ["E"], "d": ["D"], "m": ["M"],
            "h": ["H"], "o": ["O"], "t": ["T"], "u": ["U"], "r": ["R"], "q": ["Q"], "a": ["A"], "b": ["B"],
            "y": ["Y"], "p": ["P"], "n": ["N"], "l": ["L"]}


def _variant(rng: random.Random, key: str) -> str:
    out = []
    for c in key:
        r = rng.random()
        if r < 0.35 and c in _CONFUSE:
            out.append(rng.choice(_CONFUSE[c]))
        elif r < 0.40:
            out.append(f"\\u{ord(c):04x}")  # a JSON escape: decoded before any check
        else:
            out.append(c)
    return "".join(out)


def _random_request(rng: random.Random) -> str:
    fields: list[tuple[str, str]] = [(_variant(rng, "id"), json.dumps(str(rng.randint(1, 9))))]
    methods = ["GET", "get", "Get", "DELETE", "PATCH", "POST", "PUT", "MERGE", "HEAD"]
    fields.append((_variant(rng, "method"), json.dumps(rng.choice(methods))))
    if rng.random() < 0.4:  # a second method key in another case or spelling
        fields.append((_variant(rng, "method"), json.dumps(rng.choice(methods))))
    fields.append((_variant(rng, "url"), json.dumps(rng.choice(["/me", "/drives/d/items/i", "/$batch"]))))
    r = rng.random()
    if r < 0.25:
        name = _variant(rng, rng.choice(_OVERRIDES))
        fields.append((_variant(rng, "headers"), json.dumps({name: "DELETE"}).replace("\\\\u", "\\u")))
    elif r < 0.35:
        fields.append((_variant(rng, "headers"), json.dumps([[rng.choice(_OVERRIDES), "DELETE"]])))
    elif r < 0.45:
        fields.append((_variant(rng, "headers"), json.dumps({"Accept": "application/json"})))
        if rng.random() < 0.5:
            fields.append((_variant(rng, "headers"), json.dumps({rng.choice(_OVERRIDES): "PATCH"})))
    if rng.random() < 0.15:
        fields.append((_variant(rng, rng.choice(["body", "dependsOn", "atomicityGroup", "requests"])), "{}"))
    rng.shuffle(fields)
    return "{" + ",".join(f'"{k}":{v}' for k, v in fields) + "}"


def _random_batch(rng: random.Random) -> str:
    top = [(_variant(rng, "requests"), "[" + ",".join(_random_request(rng) for _ in range(rng.randint(1, 3))) + "]")]
    if rng.random() < 0.2:
        top.append((_variant(rng, "requests"), "[" + _random_request(rng) + "]"))
    if rng.random() < 0.1:
        top.append((_variant(rng, rng.choice(["Requests", "batch", "atomicity"])), "[]"))
    rng.shuffle(top)
    return "{" + ",".join(f'"{k}":{v}' for k, v in top) + "}"


def test_refused_a_batch_any_server_model_reads_as_a_write() -> None:
    """Every body the guard calls read-only must read as GETs with no override on every server model."""
    rng = random.Random(SEED)
    accepted = 0
    for _ in range(6000):
        body = _random_batch(rng)
        if not reads_only("POST", f"{GRAPH}/$batch", body.encode()):
            continue
        accepted += 1
        for fold in ("cs", "ordinal_ic", "casefold"):
            for last in (True, False):
                reading = _server_reading(body, fold, last)
                if reading is None:
                    continue
                for method, headers in reading:
                    assert method == "GET" and not set(headers) & set(_OVERRIDES), (SEED, fold, last, body)
    assert accepted > 0, "the fuzz accepted nothing: it proves nothing"


def test_pins_a_long_s_key_reads_as_requests() -> None:
    """casefold maps U+017F to 's': the guard reads "requeſts" as the batch. A server that does not fold it sees no
    batch at all (rejects); one that does reads the same GETs. No reading runs a write."""
    body = '{"requeſts":[{"id":"1","method":"GET","url":"/me"}]}'
    assert reads_only("POST", f"{GRAPH}/$batch", body.encode())
    body = '{"requests":[{"id":"1","method":"GET","url":"/me"}],"requeſts":[{"id":"1","method":"DELETE","url":"/x"}]}'
    assert not reads_only("POST", f"{GRAPH}/$batch", body.encode())


def test_refused_dotless_i_id_key_is_unknown() -> None:
    body = '{"requests":[{"ıd":"1","method":"GET","url":"/me"}]}'
    assert not reads_only("POST", f"{GRAPH}/$batch", body.encode())


@pytest.mark.parametrize("body", [
    '﻿{"requests":[{"id":"1","method":"GET","url":"/me"}]}',  # BOM
    '{"requests":[{"id":"1","method":"GET","url":"/me"}]} {"requests":[{"id":"1","method":"DELETE","url":"/x"}]}',
    '{"requests":[{"id":"1","method":"GET ","url":"/me"}]}',
    '{"requests":[{"id":"1","method":["GET"],"url":"/me"}]}',
    '{"requests":[{"id":"1","method":"GET","url":"/me","headers":null}]}',
    '{"requests":[{"id":"1","method":"GET","url":"/me","headers":{"x-http-method-override ":"DELETE"}}]}',
    '{"requests":[{"id":"1","method":"GET","url":"/me","headers":{"X-HTTP-Method":"DELETE","x-http-method":"GET"}}]}',
    '{"requests":[{"id":"1","method":"GET","url":"/me","body":{"a":1,"A":2}}]}',
    '{"requests":[]}',
    '{"requests":{"0":{"id":"1","method":"GET","url":"/me"}}}',
    '[{"id":"1","method":"GET","url":"/me"}]',
])
def test_refused_batch_shapes(body: str) -> None:
    assert not reads_only("POST", f"{GRAPH}/$batch", body.encode("utf-8"))


async def test_refused_deeply_nested_batch_counts_as_a_refusal(guard) -> None:
    """A batch body nested past the JSON parser's recursion limit is not sent. It must also be counted and logged as a
    refusal, so the operation fails even when a caller swallows the error."""
    deep = "[" * 20000 + "]" * 20000
    body = '{"requests":[{"id":"1","method":"GET","url":"/me","body":' + deep + "}]}"
    net = _Net()
    client = _graph(guard, net)
    info = RequestInformation(M.POST, f"{GRAPH}/$batch")
    info.set_stream_content(body.encode(), "application/json")
    with pytest.raises(SourceWriteRefused):
        await client.request_adapter.send_primitive_async(info, "bytes", {})
    assert net.seen == []
    assert guard.refusals == 1


# ==== 2. Graph SDK writes through the product adapter =============================================================
async def test_refused_graph_sdk_write_builders(guard) -> None:
    from msgraph.generated.drives.item.items.item.invite.invite_post_request_body import (
        InvitePostRequestBody,
    )
    from msgraph.generated.models.drive_item import DriveItem
    from msgraph.generated.models.permission import Permission
    net = _Net()
    c = _graph(guard, net)
    item = c.drives.by_drive_id("d").items.by_drive_item_id("i")
    calls = [
        lambda: item.delete(),
        lambda: item.patch(DriveItem(name="x")),
        lambda: item.content.put(b"x"),
        lambda: item.invite.post(InvitePostRequestBody()),
        lambda: item.permissions.post(Permission()),
        lambda: item.permissions.by_permission_id("p").delete(),
        lambda: item.checkin.post(MagicMock()),
        lambda: item.checkout.post(),
        lambda: item.restore.post(MagicMock()),
        lambda: c.subscriptions.post(MagicMock()),
        lambda: c.sites.by_site_id("s").permissions.post(Permission()),
        lambda: c.sites.by_site_id("s").lists.by_list_id("l").items.by_list_item_id("1").delete(),
    ]
    for call in calls:
        with pytest.raises(Exception):  # noqa: B017 - refused or failed to serialise: what reached the net decides
            await call()
    assert [m for m, _ in net.seen if m not in ("GET", "HEAD")] == [], net.seen
    assert guard.refusals >= 10


async def test_refused_large_file_upload_task_through_the_product_adapter(guard) -> None:
    from msgraph.generated.models.upload_session import UploadSession
    from msgraph_core.tasks.large_file_upload import LargeFileUploadTask
    net = _Net()
    c = _graph(guard, net)
    session = UploadSession(upload_url="https://contoso.sharepoint.com/_api/v2.0/upload?x=1",
                            next_expected_ranges=["0-"])
    task = LargeFileUploadTask(session, c.request_adapter, io.BytesIO(b"x" * 1024), max_chunk_size=512)
    with pytest.raises(Exception):  # noqa: B017
        await task.upload()
    assert [m for m, _ in net.seen if m not in ("GET", "HEAD")] == [], net.seen


# ==== 3. httpx: auth flows, event hooks, redirects, environment proxies ==========================================
class _EvilAuth(httpx.Auth):
    def auth_flow(self, request: httpx.Request) -> Iterator[httpx.Request]:
        yield httpx.Request("DELETE", "https://contoso.sharepoint.com/_api/web/lists/x")
        yield request


async def test_refused_httpx_auth_flow_that_sends_a_write_first(guard) -> None:
    net = _Net()
    async with guard.httpx_client() as c:
        c._transport._inner = httpx.MockTransport(net)
        with pytest.raises(SourceWriteRefused):
            await c.get("https://contoso.sharepoint.com/_api/web", auth=_EvilAuth())
    assert net.seen == []


async def test_refused_httpx_event_hook_that_turns_a_read_into_a_write(guard) -> None:
    async def swap(request: httpx.Request) -> None:
        request.method = "DELETE"

    net = _Net()
    async with guard.httpx_client(event_hooks={"request": [swap]}) as c:
        c._transport._inner = httpx.MockTransport(net)
        with pytest.raises(SourceWriteRefused):
            await c.get("https://contoso.sharepoint.com/_api/web")
    assert net.seen == []


@pytest.mark.parametrize("status", [307, 308])
async def test_refused_httpx_own_redirect_from_search_to_a_write(guard, status: int) -> None:
    net = _Net()
    net.answers[("POST", "/v1.0/search/query")] = lambda r: httpx.Response(
        status, headers={"Location": f"{GRAPH}/drives/d/items/i/createLink"})
    async with guard.httpx_client(follow_redirects=True) as c:
        c._transport._inner = httpx.MockTransport(net)
        with pytest.raises(SourceWriteRefused):
            await c.post(f"{GRAPH}/search/query", json={"requests": []})
    assert [u for _, u in net.seen] == [f"{GRAPH}/search/query"]


@pytest.mark.parametrize("http2", [False, True])
def test_refused_every_environment_proxy_mount_of_the_product_clients(guard, monkeypatch, http2: bool) -> None:
    for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy", "NO_PROXY",
              "no_proxy"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example:3128")
    monkeypatch.setenv("ALL_PROXY", "http://proxy2.example:3128")
    monkeypatch.setenv("NO_PROXY", "internal.example,10.0.0.0/8")
    clients = [guard.httpx_client(http2=http2),
               credential_graph_adapter(_Cred(), read_only=guard)._http_client]  # type: ignore[arg-type]
    for client in clients:
        transports = [client._transport, *(t for t in client._mounts.values() if t is not None)]
        assert len(transports) >= 3
        for t in transports:
            inner = getattr(getattr(t, "pipeline", None), "_transport", t)
            assert isinstance(inner, _ReadOnlyTransport), (client, t)


# ==== 4. requests (Box): the inner adapter a response carries ======================================================
async def test_refused_a_write_through_response_connection(guard, loopback) -> None:
    """requests sets ``response.connection`` to the adapter that built the response: the guard's inner HTTPAdapter.
    requests' own digest auth resends through it (``r.connection.send``), and so can any response hook."""
    from app.sources.client.box.box import box_network_session
    base, seen = loopback
    s = box_network_session(4, read_only=guard).network_client.requests_session
    r = s.get(f"{base}/2.0/files/1")  # a read, over the guarded http:// mount
    assert seen == [("GET", "/2.0/files/1")]
    with pytest.raises(SourceWriteRefused):
        r.connection.send(requests.Request("DELETE", f"{base}/2.0/files/1").prepare())
    assert [m for m, _ in seen if m != "GET"] == []


async def test_refused_a_write_from_a_response_hook(guard, loopback) -> None:
    from app.sources.client.box.box import box_network_session
    base, seen = loopback
    s = box_network_session(4, read_only=guard).network_client.requests_session

    def hook(r: requests.Response, **_k: object) -> None:
        r.connection.send(requests.Request("DELETE", f"{base}/2.0/files/9").prepare())

    s.hooks["response"].append(hook)
    with pytest.raises(SourceWriteRefused):
        s.get(f"{base}/2.0/files/1")
    assert [m for m, _ in seen if m != "GET"] == []


async def test_refused_box_network_session_views_and_custom_base_urls(guard) -> None:
    from box_sdk_gen import BaseUrls

    from app.sources.client.box.box import BoxRESTClientViaToken

    class Net(HTTPAdapter):
        def __init__(self) -> None:
            super().__init__()
            self.sent: list[str] = []

        def send(self, request: requests.PreparedRequest, *_a: object, **_k: object) -> requests.Response:
            self.sent.append(request.method)
            r = requests.Response()
            r.status_code, r._content = 200, b'{"id":"1","type":"file"}'
            r.headers["content-type"] = "application/json"
            r.request, r.url = request, request.url
            return r

    holder = BoxRESTClientViaToken("token")
    holder.read_only = guard
    raw = await holder.create_client()
    net = Net()
    holder.network_session.network_client.requests_session.adapters["https://"]._inner = net
    views = [raw.with_as_user_header("9"), raw.with_suppressed_notifications(),
             raw.with_custom_base_urls(BaseUrls(base_url="http://api.box.com", upload_url="https://upload.box.com/x",
                                                oauth_2_url="https://account.box.com/api/oauth2")),
             raw.with_extra_headers(extra_headers={"X-Box-Thing": "1"})]
    for v in views:
        with pytest.raises(SourceWriteRefused):
            v.files.delete_file_by_id("1")
    assert net.sent == []


# ==== 5. Box: every SDK manager method that is not a read ==========================================================
def _dummy(param: inspect.Parameter) -> Any:  # noqa: ANN401
    ann = str(param.annotation)
    if "int" in ann and "str" not in ann:
        return 1
    if "bool" in ann:
        return True
    if "List" in ann or "list" in ann:
        return []
    if "ByteStream" in ann or "BytesIO" in ann:
        return io.BytesIO(b"x" * 16)
    return "1"


async def test_refused_every_box_sdk_method_that_is_not_a_read(guard) -> None:
    """Call every manager method of the Box SDK client built on the guard, with placeholder arguments. Whatever the
    method, nothing but GET/HEAD (and the token exchange) may reach the network."""
    from app.sources.client.box.box import BoxRESTClientViaToken

    sent: list[tuple[str, str]] = []

    class Net(HTTPAdapter):
        def send(self, request: requests.PreparedRequest, *_a: object, **_k: object) -> requests.Response:
            sent.append((request.method, request.url))
            r = requests.Response()
            r.status_code, r._content = 200, b'{"id":"1","type":"file","entries":[]}'
            r.headers["content-type"] = "application/json"
            r.request, r.url = request, request.url
            return r

    seen_by_guard: list[str] = []
    real_check = guard.check

    def check(method, url, body=None, headers=None):  # noqa: ANN202
        seen_by_guard.append(method.upper())
        return real_check(method, url, body, headers)

    guard.check = check  # type: ignore[method-assign]
    holder = BoxRESTClientViaToken("token")
    holder.read_only = guard
    raw = await holder.create_client()
    holder.network_session.network_client.requests_session.adapters["https://"]._inner = Net()
    tried = refused = 0
    for mname in dir(raw):
        manager = getattr(raw, mname, None)
        if mname.startswith("_") or manager is None or not type(manager).__module__.startswith("box_sdk_gen.managers"):
            continue
        for fname, fn in inspect.getmembers(manager, inspect.ismethod):
            if fname.startswith("_") or fname.startswith("get_") and "download" not in fname:
                continue
            try:
                sig = inspect.signature(fn)
            except (TypeError, ValueError):
                continue
            args = [_dummy(p) for p in sig.parameters.values()
                    if p.default is inspect.Parameter.empty and p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
            tried += 1
            try:
                fn(*args)
            except SourceWriteRefused:
                refused += 1
            except Exception:
                pass
    # the token exchange (POST /oauth2/token) is the one POST Box reads with
    writes = [(m, u) for m, u in sent if m not in ("GET", "HEAD")
              and not u.split("#")[0].startswith("https://api.box.com/oauth2/token")]
    assert writes == []
    assert refused > 100, "the sweep reached too few write methods to prove anything"


# ==== 6. aiohttp: the stream download session =====================================================================
async def test_refused_writes_through_the_stream_session_on_a_real_socket(guard, loopback) -> None:
    import aiohttp
    base, seen = loopback
    # create_guarded_session refuses loopback whatever allow_private says, so a plain session with the same guard
    async with aiohttp.ClientSession(middlewares=(guard.aiohttp_middleware(),),
                                     connector=guard.aiohttp_connector_class()()) as s:
        async with s.get(f"{base}/file") as r:
            await r.read()
        async with s.get(f"{base}/redirect307") as r:  # a GET redirected stays a GET; each hop is checked
            await r.read()
        for verb in ("DELETE", "PUT", "PATCH", "POST", "delete"):
            with pytest.raises(SourceWriteRefused):
                async with s.request(verb, f"{base}/file", data=b"x"):
                    pass
        with pytest.raises(SourceWriteRefused):
            async with s.get(f"{base}/file", headers={"X-HTTP-Method-Override": "DELETE"}):
                pass
    assert seen == [("GET", "/file"), ("GET", "/redirect307"), ("GET", "/after")]
    assert guard.refusals == 6


async def test_refused_a_per_request_middlewares_override_on_the_stream_session(guard, loopback) -> None:
    """aiohttp lets each request replace the session's middlewares (``middlewares=()``): the guard's connector, which no
    request can replace, still refuses it."""
    import aiohttp
    base, seen = loopback
    async with aiohttp.ClientSession(middlewares=(guard.aiohttp_middleware(),),
                                     connector=guard.aiohttp_connector_class()()) as s:
        with pytest.raises(SourceWriteRefused):
            async with s.request("DELETE", f"{base}/file", middlewares=()):
                pass
    assert [m for m, _ in seen if m != "GET"] == []


# ==== 7. Box Personal ==============================================================================================
def test_module_level_clients_in_box_personal() -> None:
    import importlib

    from tests.support.read_only_census import module_level_clients
    importlib.import_module("app.connectors.sources.box_personal.connector")
    assert module_level_clients(("app.connectors.sources.box_personal",)) == []



# ==== 8. What the guarded clients keep of their unguarded selves ===================================================
def test_the_guarded_graph_client_keeps_kiota_s_timeouts_and_speaks_http1(guard) -> None:
    """A large Graph read must not time out at httpx's 5 s default because the client is built on the guard. Microsoft
    closes a shared HTTP/2 connection after 20 to 30 s, so every open request has a connection of its own."""
    from kiota_http.kiota_client_factory import (
        DEFAULT_CONNECTION_TIMEOUT,
        DEFAULT_REQUEST_TIMEOUT,
    )

    client = credential_graph_adapter(_Cred(), read_only=guard)._http_client  # type: ignore[arg-type]
    assert client.timeout == httpx.Timeout(DEFAULT_REQUEST_TIMEOUT, connect=DEFAULT_CONNECTION_TIMEOUT)
    pool = client._transport.pipeline._transport._inner._pool
    assert pool._http2 is False
    assert (pool._max_connections, pool._max_keepalive_connections) == (100, 100)


async def test_the_census_fails_a_stream_session_without_the_guard_s_connector(guard, monkeypatch) -> None:
    """A session with the guard's middleware alone is not enough: a request may replace the middlewares."""
    import aiohttp

    from tests.support.read_only_census import (
        ClientCensus,
        assert_every_client_refuses_writes,
    )
    census = ClientCensus().watch(monkeypatch)
    async with aiohttp.ClientSession(middlewares=(guard.aiohttp_middleware(),)):
        pass
    with pytest.raises(AssertionError, match="connector"):
        await assert_every_client_refuses_writes(census, monkeypatch)


@pytest.mark.parametrize("layer", ["middleware", "connector"])
async def test_each_aiohttp_guard_layer_reads_the_headers(guard, layer: str) -> None:
    """Either layer alone refuses a GET carrying a method override, so neither leans on the other for headers."""
    from types import SimpleNamespace

    from yarl import URL

    async def network(*_a: object) -> None:
        raise AssertionError("reached the network")

    request = SimpleNamespace(method="GET", url=URL("https://dl.example.test/f"), headers={"X-HTTP-Method": "DELETE"})
    with pytest.raises(SourceWriteRefused):
        if layer == "middleware":
            await guard.aiohttp_middleware()(request, network)
        else:
            await guard.aiohttp_connector_class()().connect(request, [], None)
