"""Building a chat model for every turn must not grow the client it shares with earlier turns.

ChatOpenAI with no client of its own reuses one cached httpx client per base URL. Each build guards that client
again, so every guard must install once. Before the fix the egress guard and the local dial guard each wrapped the
other's backend on every build, so a new connection went through two more layers per turn, until a call raised
``RecursionError`` (seen live after about 460 turns).
"""

from __future__ import annotations

import json
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any

import httpcore
import httpx
import pytest

from app.ai_mode import cache_params, runtime
from app.ai_mode import guard as guard_mod
from app.services.llm_gateway.wire import find_http_clients
from app.utils import model_egress
from app.utils.aimodels import get_generator_model
from tests.support.ai_mode_world import ModeConfig

if TYPE_CHECKING:
    from collections.abc import Iterator

BUILDS = 1000
BUNDLED_KEY = "bundled-test-key"


class FakeOpenAI(BaseHTTPRequestHandler):
    """An OpenAI-compatible chat endpoint that closes every connection, so every call dials anew."""

    seen_auth: list[str | None] = []

    def log_message(self, *_: Any) -> None:  # noqa: ANN401
        return None

    def _reply(self, status: int, body: dict[str, Any]) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.send_header("connection", "close")
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True

    def do_GET(self) -> None:
        self._reply(404, {"error": "not found"})

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers.get("content-length") or 0))
        if not self.path.endswith("/chat/completions"):
            self._reply(404, {"error": "not found"})
            return
        type(self).seen_auth.append(self.headers.get("authorization"))
        self._reply(200, {
            "id": "c", "object": "chat.completion", "created": 0, "model": "m",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })


@pytest.fixture
def server() -> Iterator[str]:
    FakeOpenAI.seen_auth = []
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), FakeOpenAI)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}/v1"
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.fixture(autouse=True)
def _secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECRET_KEY", secrets.token_urlsafe(48))
    cache_params.reset_for_tests()


def _backend_depth(model: Any) -> int:  # noqa: ANN401
    """How many network-backend wrappers a new connection of the model's async client goes through."""
    (client,) = [c for c in find_http_clients(model) if isinstance(c, httpx.AsyncClient)]
    transport = client._transport
    pool = getattr(transport, "inner", transport)._pool
    backend, depth = pool._network_backend, 0
    while hasattr(backend, "_inner"):
        backend, depth = backend._inner, depth + 1
    return depth


def _entry(endpoint: str, *, local: bool) -> dict[str, Any]:
    entry: dict[str, Any] = {"provider": "openAICompatible",
                             "configuration": {"endpoint": endpoint, "model": "m", "apiKey": "entry-key"}}
    if local:
        entry["locality"] = "local"
    return entry


@pytest.mark.timeout(120)
@pytest.mark.parametrize(("mode", "local", "bundled"), [
    ("cpu", True, True),       # Private mode, the bundled local model
    ("cloud", True, True),     # Cloud mode, the same local model
    ("cloud", False, False),   # Cloud mode, a model that is not local
])
async def test_a_thousand_chat_turns_keep_the_shared_client_the_same_depth_and_working(
    server: str, mode: str, local: bool, bundled: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if bundled:
        monkeypatch.setenv("PIPESHUB_LOCAL_LLM_URL", server)
        monkeypatch.setenv("PIPESHUB_LOCAL_LLM_API_KEY", BUNDLED_KEY)
    else:
        monkeypatch.delenv("PIPESHUB_LOCAL_LLM_URL", raising=False)
        monkeypatch.delenv("PIPESHUB_LOCAL_LLM_API_KEY", raising=False)
    config = ModeConfig(mode)  # held: the runtime keeps only a weak reference
    runtime.remember_config_service(config)
    entry = _entry(server, local=local)

    depths = set()
    for turn in range(BUILDS):
        model = get_generator_model("openAICompatible", entry, "m")
        depths.add(_backend_depth(model))
        if turn % 100 == 0 or turn == BUILDS - 1:
            # A new connection each call (the server closes it) walks the whole backend chain.
            reply = await model.ainvoke("hi")
            assert reply.content == "ok"
    assert len(depths) == 1, f"the shared client grew a wrapper per build: depths {sorted(depths)[:3]}..."
    expected = f"Bearer {BUNDLED_KEY}" if bundled else "Bearer entry-key"
    assert FakeOpenAI.seen_auth and set(FakeOpenAI.seen_auth) == {expected}


@pytest.mark.parametrize("client_type", [httpx.Client, httpx.AsyncClient])
def test_both_dial_guards_wrap_a_shared_client_once_however_often_they_run(client_type: type) -> None:
    from app.ai_mode.guard import guard_http_client
    from app.utils.model_egress import guard_httpx_client

    client = client_type()
    entry = _entry("http://127.0.0.1:8099/v1", local=True)
    for _ in range(5):
        guard_httpx_client(client, entry["configuration"]["endpoint"])
        assert guard_http_client(client, "llm", "openAICompatible", entry)
    backend, kinds = client._transport._pool._network_backend, []
    while hasattr(backend, "_inner"):
        kinds.append(type(backend).__name__)
        backend = backend._inner
    assert sorted(kinds) == sorted({*kinds}) and len(kinds) == 2


async def test_the_bundled_key_never_goes_to_another_endpoint_after_many_builds(
    server: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bundled server is somewhere else: a local model on this server keeps its own key, build after build."""
    monkeypatch.setenv("PIPESHUB_LOCAL_LLM_URL", "http://127.0.0.2:9/v1")
    monkeypatch.setenv("PIPESHUB_LOCAL_LLM_API_KEY", BUNDLED_KEY)
    config = ModeConfig("cpu")
    runtime.remember_config_service(config)
    for _ in range(50):
        model = get_generator_model("openAICompatible", _entry(server, local=True), "m")
    assert (await model.ainvoke("hi")).content == "ok"
    assert FakeOpenAI.seen_auth == ["Bearer entry-key"]


GUARDS = {"VettedAsyncBackend", "_PrivateOnlyAsyncBackend"}


def _pool(client: Any) -> Any:  # noqa: ANN401
    transport = client._transport
    return getattr(transport, "inner", transport)._pool


def _kinds(client: Any) -> list[str]:  # noqa: ANN401
    """Every layer of the pool's network backend, through ``_inner`` and ``_backend`` links."""
    backend, out = _pool(client)._network_backend, []
    while backend is not None:
        out.append(type(backend).__name__)
        backend = getattr(backend, "_inner", None) or getattr(backend, "_backend", None)
    return out


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Records, in dial order, each guard's address check."""
    calls: list[str] = []
    vetted, private = model_egress._vetted, guard_mod._private_addresses

    def egress(host: str, addresses: list[Any], *, allow_private: bool) -> list[Any]:
        calls.append("egress")
        return vetted(host, addresses, allow_private=allow_private)

    def local(host: str, addresses: list[Any]) -> list[Any]:
        calls.append("local")
        return private(host, addresses)

    monkeypatch.setattr(model_egress, "_vetted", egress)
    monkeypatch.setattr(guard_mod, "_private_addresses", local)
    return calls


class _ForeignInner(httpcore.AsyncNetworkBackend):
    """Another library's backend wrapper that links its inner backend as ``_inner``, like ours."""

    def __init__(self, inner: Any) -> None:  # noqa: ANN401
        self._inner = inner

    async def connect_tcp(self, *a: Any, **k: Any) -> Any:  # noqa: ANN401
        return await self._inner.connect_tcp(*a, **k)

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class _ForeignOther(httpcore.AsyncNetworkBackend):
    """One that links it under another name, so the walk cannot see past it."""

    def __init__(self, inner: Any) -> None:  # noqa: ANN401
        self._backend = inner

    async def connect_tcp(self, *a: Any, **k: Any) -> Any:  # noqa: ANN401
        return await self._backend.connect_tcp(*a, **k)

    async def sleep(self, seconds: float) -> None:
        await self._backend.sleep(seconds)


@pytest.mark.timeout(120)
@pytest.mark.parametrize("foreign", [_ForeignInner, _ForeignOther])
async def test_a_foreign_wrapper_on_top_neither_skips_a_guard_nor_grows_the_chain(
    server: str, foreign: type, recorder: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each guard must look down the whole chain: another wrapper on top must not make either re-wrap on every build."""
    monkeypatch.delenv("PIPESHUB_LOCAL_LLM_URL", raising=False)
    monkeypatch.delenv("PIPESHUB_LOCAL_LLM_API_KEY", raising=False)
    config = ModeConfig("cpu")  # held: the runtime keeps only a weak reference
    runtime.remember_config_service(config)
    model = get_generator_model("openAICompatible", _entry(server, local=True), "m")
    (client,) = [c for c in find_http_clients(model) if isinstance(c, httpx.AsyncClient)]
    pool = _pool(client)
    pool._network_backend = foreign(pool._network_backend)
    depths = set()
    for _ in range(300):
        model = get_generator_model("openAICompatible", _entry(server, local=True), "m")
        depths.add(len(_kinds(client)))
    assert max(depths) <= 6, depths
    assert len(depths) <= 2, depths  # at most one settling step, then constant
    recorder.clear()
    assert (await model.ainvoke("hi")).content == "ok"
    assert "local" in recorder and "egress" in recorder, recorder
    if foreign is _ForeignInner:  # the walk sees through it: each guard stays exactly once, local first
        assert [k for k in _kinds(client) if k in GUARDS] == ["_PrivateOnlyAsyncBackend", "VettedAsyncBackend"]
        # A Private-mode call may open several connections (endpoint probes); each passes each guard once.
        assert recorder == ["local", "egress"] * (len(recorder) // 2), recorder
    with pytest.raises(guard_mod.EndpointNotPrivate):
        await pool._network_backend.connect_tcp("8.8.8.8", 443, timeout=0.5)
