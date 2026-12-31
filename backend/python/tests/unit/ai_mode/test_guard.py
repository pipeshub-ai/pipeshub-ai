"""Locality on every request: a client built before a switch to a Private mode, a proxied route, a local name that
resolves to a public address and a client no hook can see all send nothing."""

from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
import socket
import threading
from typing import Any

import httpcore
import httpx
import pytest

from app.ai_mode import cache_params, guard, runtime
from app.ai_mode.guard import (
    EndpointNotPrivate,
    LocalityRefused,
    _PrivateOnlyAsyncBackend,
    guard_http_client,
    install_ai_mode_guards,
    refuse_unguarded,
)
from app.utils.llm import ModelNotAllowedError
from app.utils.model_egress import VettedAsyncBackend, backend_wraps
from tests.support.ai_mode_world import ModeConfig, without_deployment_secret

CLOUD = {"provider": "openAI", "configuration": {"model": "gpt-4o-mini", "apiKey": "k"}}
LOCAL = {"provider": "openAICompatible", "locality": "local",
         "configuration": {"endpoint": "http://llm.internal:8080/v1", "model": "gemma"}}


@pytest.fixture(autouse=True)
def _secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECRET_KEY", secrets.token_urlsafe(48))
    cache_params.reset_for_tests()


class Sink:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(200, json={"ok": True})


async def test_a_cached_cloud_client_is_refused_after_the_switch_and_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The client was built (and used) in cloud mode, as a long-lived service keeps it; then the org goes cpu. It is
    LangChain's cached client for the OpenAI address, so its transport is put back for later tests."""
    from app.services.llm_gateway.wire import find_http_clients
    from app.utils.aimodels import get_generator_model

    config = ModeConfig("cloud")
    runtime.remember_config_service(config)
    llm = get_generator_model("openAI", CLOUD)
    clients = [c for c in find_http_clients(llm) if isinstance(c, httpx.AsyncClient)]
    assert clients
    sink = Sink()
    client = clients[0]
    monkeypatch.setattr(client, "_transport", httpx.MockTransport(sink))
    await client.post("https://api.openai.com/v1/chat/completions", json={"messages": []})
    assert len(sink.requests) == 1
    config.set_mode("cpu")
    with pytest.raises(LocalityRefused):
        await client.post("https://api.openai.com/v1/chat/completions", json={"messages": []})
    assert len(sink.requests) == 1


async def test_a_proxied_route_to_a_local_model_is_refused_in_a_private_mode() -> None:
    config = ModeConfig("cpu")  # held: the runtime keeps only a weak reference
    runtime.remember_config_service(config)
    sink = Sink()
    client = httpx.AsyncClient(transport=httpx.MockTransport(sink), mounts={"http://": httpx.MockTransport(sink)})
    guard_http_client(client, "llm", "openAICompatible", LOCAL)
    with pytest.raises(LocalityRefused, match="proxy"):
        await client.post("http://llm.internal:8080/v1/chat/completions", json={})
    assert sink.requests == []


async def test_a_local_model_is_allowed_and_a_private_mode_without_the_secret_refuses_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = ModeConfig("cpu")
    runtime.remember_config_service(config)
    sink = Sink()
    client = httpx.AsyncClient(transport=httpx.MockTransport(sink))
    guard_http_client(client, "llm", "openAICompatible", LOCAL)
    await client.get("http://llm.internal:8080/v1/models")
    without_deployment_secret(monkeypatch)
    with pytest.raises(LocalityRefused, match="SECRET_KEY"):
        await client.get("http://llm.internal:8080/v1/models")
    assert len(sink.requests) == 1


async def test_with_no_configuration_service_the_deployment_floor_decides(monkeypatch: pytest.MonkeyPatch) -> None:
    sink = Sink()
    client = httpx.AsyncClient(transport=httpx.MockTransport(sink))
    guard_http_client(client, "llm", "openAI", CLOUD)
    await client.get("https://api.openai.com/v1/models")
    monkeypatch.setenv("PIPESHUB_AI_MODE", "cpu")
    with pytest.raises(LocalityRefused):
        await client.get("https://api.openai.com/v1/models")
    assert len(sink.requests) == 1


async def test_a_local_model_with_identity_forwarding_built_after_an_unmarked_one_still_sends() -> None:
    """Forwarding copies the shared client with its hooks: the copy must not keep the request hook of the original."""
    from app.services.llm_gateway.wire import find_http_clients
    from app.utils.aimodels import get_generator_model

    endpoint = f"http://llm-{secrets.token_hex(4)}.internal:8080/v1"
    configuration = {**LOCAL["configuration"], "endpoint": endpoint}
    get_generator_model("openAICompatible", {"provider": "openAICompatible", "configuration": configuration})
    forwarding = {**configuration, "identityForwarding": {"enabled": True}}
    local = get_generator_model("openAICompatible", dict(LOCAL, configuration=forwarding))
    config = ModeConfig("cpu")
    runtime.remember_config_service(config)
    sink = Sink()
    (client,) = [c for c in find_http_clients(local) if isinstance(c, httpx.AsyncClient)]
    client._transport = httpx.MockTransport(sink)
    await client.get(f"{endpoint}/models")
    assert len(sink.requests) == 1
    assert sum(getattr(hook, guard.GUARD_MARKER, None) is True for hook in client.event_hooks["request"]) == 1


async def test_a_blocking_client_follows_the_mode_last_resolved_for_the_org() -> None:
    config = ModeConfig("cpu")
    await runtime.resolve_for_call(config)
    sink = Sink()
    client = httpx.Client(transport=httpx.MockTransport(sink))
    guard_http_client(client, "llm", "openAI", CLOUD)
    with pytest.raises(LocalityRefused):
        client.get("https://api.openai.com/v1/models")
    assert sink.requests == []


async def test_a_blocking_client_in_a_worker_thread_is_refused_once_the_switch_is_announced() -> None:
    """Entity search awaits a read, then embeds in a worker thread: a switch announced in between must hold."""
    config = ModeConfig("cloud")
    await runtime.resolve_for_call(config)
    sink = Sink()
    client = httpx.Client(transport=httpx.MockTransport(sink))
    guard_http_client(client, "embedding", "openAI", CLOUD)
    await asyncio.to_thread(client.get, "https://api.openai.com/v1/models")
    config.set_mode("cpu")
    with pytest.raises(LocalityRefused):
        await asyncio.to_thread(client.get, "https://api.openai.com/v1/models")
    assert len(sink.requests) == 1
    config.set_mode("cloud")
    await asyncio.to_thread(client.get, "https://api.openai.com/v1/models")
    assert len(sink.requests) == 2


async def test_a_blocking_client_on_the_event_loop_refuses_a_cloud_request_once_its_mode_is_stale() -> None:
    """The loop's own thread cannot wait for a read the loop would make: an undecided mode sends nothing to the cloud."""
    config = ModeConfig("cloud")
    await runtime.resolve_for_call(config)
    sink = Sink()
    client = httpx.Client(transport=httpx.MockTransport(sink))
    guard_http_client(client, "embedding", "openAI", CLOUD)
    config.set_mode("cloud")
    with pytest.raises(LocalityRefused, match="could not be read"):
        client.get("https://api.openai.com/v1/models")
    assert sink.requests == []


class Dialled(httpcore.AsyncNetworkBackend):
    def __init__(self) -> None:
        self.hosts: list[str] = []

    async def connect_tcp(self, host: str, port: int, **_: Any) -> Any:  # noqa: ANN401
        self.hosts.append(host)
        return object()

    async def connect_unix_socket(self, path: str, **_: Any) -> Any:  # noqa: ANN401
        raise AssertionError

    async def sleep(self, seconds: float) -> None:
        return None


def _resolves_to(monkeypatch: pytest.MonkeyPatch, *addresses: str) -> None:
    async def getaddrinfo(host: str, port: int, **_: Any) -> list[Any]:  # noqa: ANN401
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port)) for a in addresses]

    monkeypatch.setattr(guard.anyio, "getaddrinfo", getaddrinfo)


@pytest.mark.parametrize("answers", [("8.8.8.8",), ("10.0.0.5", "8.8.8.8"), ("169.254.169.254",)])
async def test_a_local_name_that_resolves_outside_the_network_is_never_dialled(
    answers: tuple[str, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    _resolves_to(monkeypatch, *answers)
    inner = Dialled()
    with pytest.raises(EndpointNotPrivate):
        await _PrivateOnlyAsyncBackend(inner).connect_tcp("gpu.internal", 8080)
    assert inner.hosts == []


async def test_a_local_name_on_a_private_address_is_dialled_by_that_address(monkeypatch: pytest.MonkeyPatch) -> None:
    _resolves_to(monkeypatch, "10.0.0.5")
    inner = Dialled()
    await _PrivateOnlyAsyncBackend(inner).connect_tcp("gpu.internal", 8080)
    assert inner.hosts == ["10.0.0.5"]


def test_a_local_model_client_gets_the_dial_guard_and_a_cloud_one_does_not() -> None:
    local = httpx.AsyncClient()
    cloud = httpx.AsyncClient()
    assert guard_http_client(local, "llm", "openAICompatible", LOCAL)
    guard_http_client(cloud, "llm", "openAI", CLOUD)
    assert isinstance(local._transport._pool._network_backend, _PrivateOnlyAsyncBackend)
    assert not isinstance(cloud._transport._pool._network_backend, _PrivateOnlyAsyncBackend)
    assert guard.GUARD_MARKER in vars(local) and guard.GUARD_MARKER in vars(cloud)


async def test_a_model_no_hook_can_see_is_refused_in_a_private_mode() -> None:
    class Opaque:
        pass

    model = install_ai_mode_guards(Opaque(), "llm", "bedrock", {"provider": "bedrock", "configuration": {}})
    await refuse_unguarded(ModeConfig("cloud"), model)
    with pytest.raises(ModelNotAllowedError) as refused:
        await refuse_unguarded(ModeConfig("cpu"), model)
    # A Private mode's own refusal, so the chat answers its code (`AI_MODE_PLACEMENT_REFUSED`), not a missing model.
    from app.ai_mode.funnel import ModelNotLocalError

    assert isinstance(refused.value, ModelNotLocalError)
    assert refused.value.code == "AI_MODE_PLACEMENT_REFUSED"


async def test_a_botocore_client_is_refused_while_the_org_is_private() -> None:
    config = ModeConfig("cloud")
    await runtime.resolve_for_call(config)
    guard.refuse_cloud_request()
    config.set_mode("cpu")
    await runtime.resolve_for_call(config)
    with pytest.raises(LocalityRefused):
        guard.refuse_cloud_request()


async def test_the_embedding_server_client_is_guarded(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.utils.embedding_server_client import EmbeddingServerEmbeddings

    monkeypatch.setenv("EMBEDDING_SERVER_URL", "http://localhost:8002")
    embeddings = EmbeddingServerEmbeddings()
    for client in (embeddings._http, embeddings._http_async):
        assert vars(client)[guard.GUARD_MARKER] is True  # the built-in server at a private address is local
    config = ModeConfig("cpu")
    runtime.remember_config_service(config)
    sink = Sink()
    embeddings._http_async._transport = httpx.MockTransport(sink)
    await embeddings._http_async.get("http://localhost:8002/health")
    assert len(sink.requests) == 1


async def test_the_tokenizer_client_of_the_embedding_server_is_guarded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Long document text goes to ``/tokenize``: in a Private mode it never goes through a proxy."""
    from app.utils.embedding_server_client import EmbeddingServerEmbeddings

    monkeypatch.setenv("EMBEDDING_SERVER_URL", "http://localhost:8002")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:3128")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    config = ModeConfig("cpu")
    await runtime.resolve_for_call(config)
    embeddings = EmbeddingServerEmbeddings(max_retries=1)
    with pytest.raises(Exception) as raised:
        await asyncio.to_thread(embeddings.count_tokens, ["secret document text"])
    chain: list[BaseException] = []
    error: BaseException | None = raised.value
    while error is not None and len(chain) < 10:
        chain.append(error)
        error = error.__cause__ or error.__context__
    assert any(isinstance(e, LocalityRefused) for e in chain)


async def test_a_health_check_of_a_cloud_model_in_a_private_mode_is_refused() -> None:
    from app.api.routes import health

    private, cloud = ModeConfig("cpu"), ModeConfig("cloud")
    runtime.remember_config_service(private)
    response = await health._private_mode_refusal("llm", CLOUD)
    assert response is not None and response.status_code == 400
    assert await health._private_mode_refusal("llm", LOCAL) is None
    runtime.remember_config_service(cloud)
    assert await health._private_mode_refusal("llm", CLOUD) is None


async def test_requests_to_the_bundled_server_carry_its_key_and_others_never_do(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PIPESHUB_LOCAL_LLM_URL", "http://local-llm:8080/v1")
    monkeypatch.setenv("PIPESHUB_LOCAL_LLM_API_KEY", "bundled-key")
    sink = Sink()
    bundled = dict(LOCAL, configuration={"endpoint": "http://local-llm:8080/v1", "model": "m", "apiKey": "x"})
    client = httpx.AsyncClient(transport=httpx.MockTransport(sink))
    guard_http_client(client, "llm", "openAICompatible", bundled)
    await client.post("http://local-llm:8080/v1/chat/completions", json={}, headers={"Authorization": "Bearer x"})
    other = httpx.AsyncClient(transport=httpx.MockTransport(sink))
    guard_http_client(other, "llm", "openAICompatible", LOCAL)
    await other.post("http://llm.internal:8080/v1/chat/completions", json={})
    assert sink.requests[0].headers["authorization"] == "Bearer bundled-key"
    assert "authorization" not in sink.requests[1].headers


async def test_the_bundled_server_key_follows_its_base_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PIPESHUB_LOCAL_LLM_URL", "http://local-llm:8080/prefix/v1")
    monkeypatch.setenv("PIPESHUB_LOCAL_LLM_API_KEY", "bundled-key")
    sink = Sink()
    entry = dict(LOCAL, configuration={"endpoint": "http://local-llm:8080/prefix/v1", "model": "m"})
    client = httpx.AsyncClient(transport=httpx.MockTransport(sink))
    guard_http_client(client, "llm", "openAICompatible", entry)
    await client.post("http://local-llm:8080/prefix/v1/chat/completions", json={})
    await client.post("http://local-llm:8080/prefixed/v1/chat/completions", json={})
    await client.post("http://local-llm:8080/v1/chat/completions", json={})
    assert [r.headers.get("authorization") for r in sink.requests] == ["Bearer bundled-key", None, None]


def _unreadable_mode() -> ModeConfig:
    runtime.reset_for_tests()
    config = ModeConfig("cpu")
    config.fail_reads = True
    runtime.remember_config_service(config)
    return config


async def test_a_cloud_request_is_refused_when_the_mode_cannot_be_read() -> None:
    config = _unreadable_mode()  # held: the runtime keeps only a weak reference
    sink = Sink()
    client = httpx.AsyncClient(transport=httpx.MockTransport(sink))
    guard_http_client(client, "llm", "openAI", CLOUD)
    with pytest.raises(LocalityRefused, match="could not be read"):
        await client.post("https://api.openai.com/v1/chat/completions", json={})
    assert sink.requests == []
    assert config.reads > 0


async def test_a_proxied_route_to_a_local_model_is_refused_when_the_mode_cannot_be_read() -> None:
    """An unknown mode may be a Private one: a local model is still reached directly, never through a proxy."""
    config = _unreadable_mode()  # held: the runtime keeps only a weak reference
    sink = Sink()
    proxied = httpx.AsyncClient(transport=httpx.MockTransport(sink), mounts={"http://": httpx.MockTransport(sink)})
    guard_http_client(proxied, "llm", "openAICompatible", LOCAL)
    with pytest.raises(LocalityRefused, match="proxy"):
        await proxied.post("http://llm.internal:8080/v1/chat/completions", json={})
    assert sink.requests == []
    direct = httpx.AsyncClient(transport=httpx.MockTransport(sink))
    guard_http_client(direct, "llm", "openAICompatible", LOCAL)
    await direct.get("http://llm.internal:8080/v1/models")
    assert len(sink.requests) == 1
    assert config.reads > 0


@pytest.mark.parametrize("local_first", [True, False])
async def test_models_for_one_server_keep_their_own_locality_whichever_is_built_first(local_first: bool) -> None:
    """LangChain caches one default httpx client per base URL and timeout, so two entries for one server share it."""
    from app.services.llm_gateway.wire import find_http_clients
    from app.utils.aimodels import get_generator_model

    endpoint = f"http://llm-{secrets.token_hex(4)}.internal:8080/v1"
    local = dict(LOCAL, configuration={**LOCAL["configuration"], "endpoint": endpoint})
    unmarked = {key: value for key, value in local.items() if key != "locality"}
    order = [local, unmarked] if local_first else [unmarked, local]
    built = {id(entry): get_generator_model("openAICompatible", entry) for entry in order}
    config = ModeConfig("cpu")
    runtime.remember_config_service(config)
    sink = Sink()
    for entry, allowed in ((local, True), (unmarked, False)):
        (client,) = [c for c in find_http_clients(built[id(entry)]) if isinstance(c, httpx.AsyncClient)]
        assert backend_wraps(guard._pool(client)._network_backend, VettedAsyncBackend)  # a copy keeps the egress guard
        client._transport = httpx.MockTransport(sink)
        if allowed:
            await client.get(f"{endpoint}/models")
        else:
            with pytest.raises(LocalityRefused):
                await client.get(f"{endpoint}/models")
    assert len(sink.requests) == 1


async def test_models_for_one_server_built_at_the_same_time_keep_their_own_locality(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The model funnel builds in worker threads, and both models take LangChain's cached client for the server. The
    second build starts once the first has chosen its client and finishes choosing before the first guards it, unless
    choosing and guarding are one step (the first then holds the step until its wait runs out)."""
    from app.services.llm_gateway.wire import find_http_clients
    from app.utils.aimodels import get_generator_model

    real = guard._separate_shared_clients
    first_chose, second_chose = threading.Event(), threading.Event()
    calls: list[bool] = []

    def separate(model: Any, **kwargs: Any) -> None:  # noqa: ANN401
        first = not calls
        calls.append(kwargs["local"])
        real(model, **kwargs)
        if first:
            first_chose.set()
            second_chose.wait(0.5)
        else:
            second_chose.set()

    monkeypatch.setattr(guard, "_separate_shared_clients", separate)
    endpoint = f"http://llm-{secrets.token_hex(4)}.internal:8080/v1"
    local = dict(LOCAL, configuration={**LOCAL["configuration"], "endpoint": endpoint})
    unmarked = {key: value for key, value in local.items() if key != "locality"}

    async def second() -> Any:  # noqa: ANN401
        await asyncio.to_thread(first_chose.wait, 5)
        return await asyncio.to_thread(get_generator_model, "openAICompatible", local)

    unmarked_llm, local_llm = await asyncio.gather(
        asyncio.to_thread(get_generator_model, "openAICompatible", unmarked), second(),
    )
    assert calls == [False, True]
    config = ModeConfig("cpu")
    runtime.remember_config_service(config)
    sink = Sink()
    clients = []
    for llm, allowed in ((local_llm, True), (unmarked_llm, False)):
        (client,) = [c for c in find_http_clients(llm) if isinstance(c, httpx.AsyncClient)]
        clients.append(client)
        client._transport = httpx.MockTransport(sink)
        if allowed:
            await client.get(f"{endpoint}/models")
        else:
            with pytest.raises(LocalityRefused):
                await client.get(f"{endpoint}/models")
    assert clients[0] is not clients[1]
    assert len(sink.requests) == 1


async def test_an_unhashable_model_with_no_client_is_still_refused_in_a_private_mode() -> None:
    """Voyage's embeddings are a pydantic model (no ``__hash__``) holding no HTTP client a hook could see."""
    from app.services.llm_gateway.embed_rate import unwrap_embeddings
    from app.utils.aimodels import get_embedding_model

    model = get_embedding_model("voyage", {"provider": "voyage", "configuration": {"model": "voyage-3", "apiKey": "k"}})
    # The remote client comes wrapped by its rate adapter; the model it wraps is the unhashable one.
    with pytest.raises(TypeError):
        hash(unwrap_embeddings(model))
    assert guard.is_unguarded(model)
    await refuse_unguarded(ModeConfig("cloud"), model)
    with pytest.raises(ModelNotAllowedError):
        await refuse_unguarded(ModeConfig("cpu"), model)


async def test_a_wrapper_around_an_unguarded_model_is_refused_as_the_model_is() -> None:
    """The guards see the model beneath the rate limit and the edition's decorators; the caller holds the outer one."""

    class Forwarding:
        def __init__(self, inner: object) -> None:
            self.inner = inner

        def __getattr__(self, name: str) -> object:
            return getattr(self.inner, name)

    class NoClient:
        pass

    unguarded = install_ai_mode_guards(NoClient(), "embedding", "voyage", {"configuration": {}})
    outer = Forwarding(Forwarding(unguarded))
    assert guard.is_unguarded(outer)
    with pytest.raises(ModelNotAllowedError):
        await refuse_unguarded(ModeConfig("cpu"), outer)
    assert not guard.is_unguarded(Forwarding(NoClient()))


def test_a_refused_botocore_request_is_never_counted_as_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    """The wire's before-send handler spends the job's send allowance; it is registered before the guard (as the
    Bedrock image embedder does), and the refusal must still run first."""
    import boto3

    from app.services.llm_gateway import wire

    counted: list[str] = []
    monkeypatch.setattr(wire, "admit_request", lambda: counted.append("admit"))
    monkeypatch.setattr(wire, "note_request_sent", lambda: counted.append("sent"))
    monkeypatch.setattr(guard, "_private_now_sync", lambda: True)
    client = boto3.client("bedrock-runtime", region_name="us-east-1", aws_access_key_id="a", aws_secret_access_key="b")
    wire.install_boto_hooks(client)
    install_ai_mode_guards(client, "embedding", "bedrock", None)
    with pytest.raises(LocalityRefused):
        client.meta.events.emit("before-send.bedrock-runtime.InvokeModel", request=None)
    assert counted == []
    monkeypatch.setattr(guard, "_private_now_sync", lambda: False)
    client.meta.events.emit("before-send.bedrock-runtime.InvokeModel", request=None)
    assert counted == ["admit", "sent"]


@pytest.mark.parametrize("mode", ["cloud", "cpu"])
async def test_a_decision_model_reached_through_a_proxy_sends_only_in_cloud_mode(
    mode: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The decision client builds its own HTTP client per call, with the environment's proxy mounts."""
    from app.services.ai_models.decision import PredicateQuestion, get_decision_model
    from app.services.ai_models.decision import clients as decision_clients

    config = ModeConfig(mode)
    runtime.remember_config_service(config)
    sink = Sink()

    def proxied(endpoint: str | None, *, timeout: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(sink), mounts={"http://": httpx.MockTransport(sink)})

    monkeypatch.setattr(decision_clients, "guarded_async_client", proxied)
    entry = {**LOCAL, "configuration": {**LOCAL["configuration"], "apiKey": "k"}}
    model = get_decision_model("openAICompatible", entry)
    call = model.decide("text", [PredicateQuestion(name="q", instructions="Is it?")], max_attempts=1)
    if mode == "cloud":
        with contextlib.suppress(decision_clients.DecisionModelError):
            await call
        assert len(sink.requests) == 1
    else:
        with pytest.raises(decision_clients.DecisionModelError, match="proxy"):
            await call
        assert sink.requests == []


# An undecided mode (the AI settings cannot be read) may still reach a local model, only directly and only at a
# private address; a cloud model is refused (``test_a_cloud_request_is_refused_when_the_mode_cannot_be_read``, and
# ``test_a_blocking_client_on_the_event_loop_refuses_a_cloud_request_once_its_mode_is_stale`` for a blocking client).


class DialledSync(httpcore.NetworkBackend):
    def __init__(self) -> None:
        self.hosts: list[str] = []

    def connect_tcp(self, host: str, port: int, **_: Any) -> Any:  # noqa: ANN401
        self.hosts.append(host)
        raise httpcore.ConnectError("test backend")

    def connect_unix_socket(self, path: str, **_: Any) -> Any:  # noqa: ANN401
        raise AssertionError

    def sleep(self, seconds: float) -> None:
        return None


def test_an_undecided_mode_never_dials_a_local_name_at_a_public_address_from_a_blocking_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _unreadable_mode()  # held: the runtime keeps only a weak reference
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(guard.socket, "getaddrinfo", lambda host, port, **_: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port))])
    client = httpx.Client()
    guard_http_client(client, "llm", "openAICompatible", LOCAL)
    dialled = DialledSync()
    guard._pool(client)._network_backend._inner = dialled
    with pytest.raises(httpx.ConnectError, match="outside this network"):
        client.post("http://llm.internal:8080/v1/chat/completions", json={})
    assert dialled.hosts == []
    assert runtime.process_config_service() is config


async def test_an_undecided_mode_never_dials_a_local_name_at_a_public_address(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _unreadable_mode()  # held: the runtime keeps only a weak reference
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    _resolves_to(monkeypatch, "8.8.8.8")
    client = httpx.AsyncClient()
    guard_http_client(client, "llm", "openAICompatible", LOCAL)
    dialled = Dialled()
    guard._pool(client)._network_backend._inner = dialled
    with pytest.raises(httpx.ConnectError, match="outside this network"):
        await client.post("http://llm.internal:8080/v1/chat/completions", json={})
    assert dialled.hosts == []
    assert config.reads > 0


def test_an_undecided_mode_salts_a_blocking_call_to_a_local_model() -> None:
    """The async twin: ``test_local_wire.py::test_a_call_is_salted_when_the_mode_cannot_be_read``."""
    from app.ai_mode.local_wire import LocalRuntimeSyncTransport

    config = _unreadable_mode()  # held: the runtime keeps only a weak reference
    sink = Sink()
    client = httpx.Client(transport=LocalRuntimeSyncTransport(httpx.MockTransport(sink)))
    guard_http_client(client, "llm", "openAICompatible", LOCAL)
    client.post("http://llm.internal:8080/v1/chat/completions", json={"model": "gemma", "messages": [
        {"role": "user", "content": "q"}]})
    (sent,) = sink.requests
    assert json.loads(sent.content)["messages"][0]["content"].startswith("<conversation id=")
    assert runtime.process_config_service() is config


async def test_a_blocking_mode_read_runs_with_the_calling_threads_org() -> None:
    """The read a worker thread runs on the event loop carries that thread's org, as request child work."""
    from app.core.org_context import OrgContext, bind, bound_org_id

    loop = asyncio.get_running_loop()
    seen: list[str | None] = []

    async def read() -> str | None:
        seen.append(bound_org_id())
        return bound_org_id()

    def in_worker() -> str | None:
        ctx = OrgContext(org_id="org-7", user_id="u1", kind="user", source="jwt", request_id="r1")
        with bind(ctx):
            return runtime.run_blocking(loop, read)

    assert await asyncio.to_thread(in_worker) == "org-7"
    assert seen == ["org-7"]


@pytest.mark.parametrize("local_first", [True, False])
async def test_models_for_one_server_built_at_once_keep_their_own_locality(
    local_first: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Builds run in worker threads: both may pick LangChain's shared client before either marks it."""
    import contextlib
    import threading

    from app.services.llm_gateway.wire import find_http_clients
    from app.utils.aimodels import get_generator_model

    def entries() -> tuple[dict[str, Any], dict[str, Any]]:
        endpoint = f"http://llm-{secrets.token_hex(4)}.internal:8080/v1"
        local = dict(LOCAL, configuration={**LOCAL["configuration"], "endpoint": endpoint})
        return local, {key: value for key, value in local.items() if key != "locality"}

    local, unmarked = entries()
    first_picked = threading.Event()
    barrier = threading.Barrier(2, timeout=1)
    separate = guard._separate_shared_clients

    def both_pick_before_either_marks(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        separate(*args, **kwargs)
        first_picked.set()
        with contextlib.suppress(threading.BrokenBarrierError):  # held apart by the guard's lock
            barrier.wait()

    monkeypatch.setattr(guard, "_separate_shared_clients", both_pick_before_either_marks)
    order = [local, unmarked] if local_first else [unmarked, local]
    first = asyncio.create_task(asyncio.to_thread(get_generator_model, "openAICompatible", order[0]))
    # The second build starts once the first has picked LangChain's client, so it finds that client cached.
    assert await asyncio.to_thread(first_picked.wait, 30)
    second = await asyncio.to_thread(get_generator_model, "openAICompatible", order[1])
    models = {id(order[0]): await first, id(order[1]): second}
    runtime.remember_config_service(config := ModeConfig("cpu"))
    sink = Sink()
    endpoint = local["configuration"]["endpoint"]
    for entry, allowed in ((local, True), (unmarked, False)):
        (client,) = [c for c in find_http_clients(models[id(entry)]) if isinstance(c, httpx.AsyncClient)]
        client._transport = httpx.MockTransport(sink)
        if allowed:
            await client.get(f"{endpoint}/models")
        else:
            with pytest.raises(LocalityRefused):
                await client.get(f"{endpoint}/models")
    assert len(sink.requests) == 1
    assert config.reads > 0


VOYAGE = {"provider": "voyage", "configuration": {"model": "voyage-3", "apiKey": "k"}}


async def test_an_unhashable_model_no_hook_can_see_is_refused_in_a_private_mode() -> None:
    from app.utils.aimodels import get_embedding_model

    model = get_embedding_model("voyage", VOYAGE)
    await refuse_unguarded(ModeConfig("cloud"), model)
    with pytest.raises(ModelNotAllowedError):
        await refuse_unguarded(ModeConfig("cpu"), model)


async def test_a_voyage_batch_after_a_switch_to_a_private_mode_is_not_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.utils import custom_embeddings
    from app.utils.custom_embeddings import VoyageEmbeddings

    config = ModeConfig("cloud")
    await runtime.resolve_for_call(config)
    loop = asyncio.get_running_loop()
    sent: list[Any] = []

    class Answer:
        status_code = 200
        headers: dict[str, str] = {}
        text = ""

        def json(self) -> dict[str, Any]:
            return {"data": [{"embedding": [0.0]}]}

    def post(**kwargs: Any) -> Answer:  # noqa: ANN401
        sent.append(kwargs)
        # The org switches while the job's first batch is out.
        asyncio.run_coroutine_threadsafe(asyncio.to_thread(config.set_mode, "cpu"), loop).result()
        return Answer()

    monkeypatch.setattr(custom_embeddings.requests, "post", post)
    model = VoyageEmbeddings(voyage_api_key="k", model="voyage-3", batch_size=1, max_retries=3)
    with pytest.raises(LocalityRefused):
        await model.aembed_documents(["a", "b", "c"])
    assert len(sent) == 1


async def test_a_decision_request_to_a_cloud_model_is_refused_in_a_private_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ai_models.decision import (
        PredicateQuestion,
        clients,
        get_decision_model,
    )
    from app.services.ai_models.decision.types import DecisionModelError

    sink = Sink()
    monkeypatch.setattr(clients, "guarded_async_client",
                        lambda _url, *, timeout: httpx.AsyncClient(transport=httpx.MockTransport(sink), timeout=timeout))
    runtime.remember_config_service(config := ModeConfig("cpu"))
    question = [PredicateQuestion(name="q", instructions="Is this a greeting?")]
    cloud = get_decision_model("openAI", {"provider": "openAI", "configuration": {"model": "d", "apiKey": "k"}})
    with pytest.raises(DecisionModelError) as refused:
        await cloud.decide("hello", question, max_attempts=1)
    assert isinstance(refused.value.__cause__, LocalityRefused)
    assert sink.requests == []
    local = get_decision_model("openAICompatible", {**LOCAL, "configuration": {**LOCAL["configuration"], "apiKey": "k"}})
    await local.decide("hello", question, max_attempts=1)
    assert len(sink.requests) == 1
    assert config.reads > 0


def test_a_direct_transport_for_a_cloud_model_sends_through_the_guarded_client() -> None:
    from app.agents.agent_loop.direct_transport import build_direct_transport
    from app.utils.aimodels import get_generator_model

    llm = get_generator_model("openAI", CLOUD)
    transport = build_direct_transport(llm, "gpt-4o-mini")
    assert transport is not None
    client = transport._inner._client._client  # under the budget's counter
    assert any(getattr(hook, guard.GUARD_MARKER, None) is True for hook in client.event_hooks["request"])



def _speech_entry(provider: str, endpoint: str | None = None) -> dict[str, Any]:
    configuration: dict[str, Any] = {"model": "m", "apiKey": "k"}
    if endpoint is None:
        return {"provider": provider, "configuration": configuration}
    return {"provider": provider, "locality": "local", "configuration": {**configuration, "endpoint": endpoint}}


def _media_call(kind: str, provider: str, entry: dict[str, Any]) -> Any:  # noqa: ANN401
    from app.utils.aimodels import (
        get_image_generation_model,
        get_stt_model,
        get_tts_model,
    )

    if kind == "tts":
        return get_tts_model(provider, entry).synthesize("hello")
    if kind == "stt":
        return get_stt_model(provider, entry).transcribe(b"audio", mime="audio/wav")
    return get_image_generation_model(provider, entry).generate("a cat")


@pytest.fixture
def via_proxy(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Every send the media adapters' own httpx clients make, through the environment's proxy or directly."""
    from app.utils import aimodels

    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.setenv(name, "http://proxy.example:3128")
    for name in ("NO_PROXY", "no_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    sent: list[bool] = []

    async def record(self: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        sent.append(isinstance(self._pool, httpcore.AsyncHTTPProxy))
        return httpx.Response(500, json={}, request=request)

    async def as_wav(audio: bytes) -> bytes:
        return audio

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", record)
    monkeypatch.setattr(aimodels, "_transcode_to_wispr_wav", as_wav)
    return sent


SPEECH_SERVER = "http://speech.internal:8080"
LOCAL_MEDIA = [("tts", "gemini"), ("stt", "gemini"), ("stt", "wispr")]
CLOUD_MEDIA = [*LOCAL_MEDIA, ("stt", "openRouter"), ("image", "openRouter")]


@pytest.mark.parametrize(("kind", "provider"), LOCAL_MEDIA)
async def test_a_local_media_model_is_never_reached_through_a_proxy_in_a_private_mode(
    kind: str, provider: str, via_proxy: list[bool],
) -> None:
    runtime.remember_config_service(config := ModeConfig("cloud"))
    entry = _speech_entry(provider, SPEECH_SERVER)
    with contextlib.suppress(RuntimeError):
        await _media_call(kind, provider, entry)
    assert via_proxy == [True]  # cloud mode keeps the environment's proxy
    config.set_mode("cpu")
    with pytest.raises(LocalityRefused, match="proxy"):
        await _media_call(kind, provider, entry)
    assert via_proxy == [True]


@pytest.mark.parametrize(("kind", "provider"), LOCAL_MEDIA)
async def test_a_local_media_model_is_reached_directly_in_a_private_mode(
    kind: str, provider: str, via_proxy: list[bool], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NO_PROXY", "speech.internal")
    runtime.remember_config_service(config := ModeConfig("cpu"))  # noqa: F841 - held: the runtime keeps a weak ref
    with contextlib.suppress(RuntimeError):
        await _media_call(kind, provider, _speech_entry(provider, SPEECH_SERVER))
    assert via_proxy == [False]


@pytest.mark.parametrize(("kind", "provider"), CLOUD_MEDIA)
async def test_a_cloud_media_request_after_the_switch_to_a_private_mode_is_refused(
    kind: str, provider: str, via_proxy: list[bool],
) -> None:
    runtime.remember_config_service(config := ModeConfig("cloud"))
    entry = _speech_entry(provider)
    with contextlib.suppress(RuntimeError):
        await _media_call(kind, provider, entry)
    assert len(via_proxy) == 1
    config.set_mode("cpu")
    with pytest.raises(LocalityRefused, match="not on this network"):
        await _media_call(kind, provider, entry)
    assert len(via_proxy) == 1
