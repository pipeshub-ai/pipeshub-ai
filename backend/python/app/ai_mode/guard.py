"""Locality on every request: in a Private mode a model request leaves only for a local model at a private address.

The build-time check (``app/ai_mode/funnel.py``) refuses early with a clear reason; this module is what holds when a
client outlives a mode change (a model cached by a long-lived service) or was built on a path that skipped the
funnel. Every model client PipesHub builds gets, through ``install_ai_mode_guards`` (called where every chat and
embeddings model is decorated, ``app/utils/aimodels.py``), and the embedding-server, rerank and OCR clients through
``guard_http_client``:

- **a request hook**, first in the client's hooks, that resolves the org's mode for that request and, in a Private
  mode, refuses a request to a model that is not local, a request routed through a proxy, and every Private request
  when the deployment has no secret for the conversation salt. Nothing is sent; the request never reaches the wire
  hooks that count sends;
- **for a local model, a dial guard** that resolves the name when a connection opens and refuses it unless every
  address is on this machine or a private network. A name that looks local but resolves to a public address never
  gets a connection, in any mode;
- **for a botocore client**, a ``before-send`` refusal while the org's mode is Private or cannot be decided
  (``_private_now_sync``: botocore cannot await a read). Such clients only ever serve cloud models.

A model that has no client to hook is recorded; the funnel refuses it in a Private mode (``refuse_unguarded``).
"""

from __future__ import annotations

import contextlib
import logging
import os
import socket
import threading
import weakref
from collections.abc import Callable, Mapping
from typing import Any, Final

import anyio
import httpcore
import httpx

from app.ai_mode import runtime
from app.ai_mode.provider_targets import SELF, entry_is_local, target_field

logger = logging.getLogger(__name__)

GUARD_MARKER: Final = "_pipeshub_ai_mode_guard"
# The blocking hook's mode decision for one request (True Private, False cloud, None undecided), read by the local
# model's blocking wire so both act on the same decision rather than reading the mode twice.
PRIVATE_DECISION: Final = "pipeshub_ai_mode_private"
_TWINS: Final = "_pipeshub_ai_mode_twins"
BUNDLED_URL_ENV: Final = "PIPESHUB_LOCAL_LLM_URL"
BUNDLED_KEY_ENV: Final = "PIPESHUB_LOCAL_LLM_API_KEY"
IN_PROCESS_PROVIDERS: Final = frozenset({"huggingFace", "sentenceTransformers"})
# By identity: a model can be an unhashable pydantic object (VoyageEmbeddings), which a WeakSet cannot hold.
_unguarded: dict[int, Callable[[], Any]] = {}
# Models are built in worker threads (``asyncio.to_thread``), and two built for one server share LangChain's cached
# client: choosing a model's client and guarding it for that model's locality is one step, or both models can take the
# unmarked client and the second is guarded for the first's locality.
_install_lock = threading.RLock()

NOT_LOCAL: Final = "Nothing was sent: this workspace runs in a Private AI mode and this model is not on this network."
MODE_UNKNOWN: Final = "Nothing was sent: this workspace's AI mode could not be read just now. Try again in a moment."
PROXIED: Final = "Nothing was sent: in a Private AI mode a model is never reached through a proxy."
NO_SECRET: Final = (
    "Nothing was sent: a Private AI mode needs the deployment's SECRET_KEY, and this service was started without it."
)


class LocalityRefused(httpx.TransportError):
    """A request a Private mode does not allow. Raised before anything is sent."""


class EndpointNotPrivate(httpcore.ConnectError):
    """A local model's name resolved to an address that is not on this machine or a private network."""


def _entry(provider: str, config: Mapping[str, Any] | None) -> dict[str, Any]:
    entry = dict(config) if isinstance(config, Mapping) else {}
    if not entry.get("provider"):
        entry["provider"] = provider
    return entry


def secret_available() -> bool:
    from app.utils.encryption.secret_key_ring import deployment_ring

    try:
        return deployment_ring() is not None
    except Exception:
        return False


async def check_request(client: Any, request: httpx.Request, *, local: bool) -> None:  # noqa: ANN401 - an httpx client
    """Raise ``LocalityRefused`` when this request may not leave in the org's mode."""
    from app.ai_mode.errors import AiModeUnavailable

    config_service = runtime.process_config_service()
    if config_service is None:
        # No configuration service in this process, so no stored mode can apply here: the deployment's floor does.
        if _floor_is_private():
            _refuse_private(client, request, local=local)
        return
    try:
        resolved = await runtime.resolve_for_call(config_service)
    except AiModeUnavailable as exc:
        if not local:
            raise LocalityRefused(MODE_UNKNOWN) from exc
        # The mode may be a Private one: a local model is still reached directly. Its wire adds a random salt, so
        # the deployment secret is not needed here.
        _refuse_proxied(client, request)
        return
    if not resolved.private:
        return
    _refuse_private(client, request, local=local)


def _refuse_private(client: Any, request: httpx.Request, *, local: bool) -> None:  # noqa: ANN401
    if not local:
        raise LocalityRefused(NOT_LOCAL)
    _refuse_proxied(client, request)
    if not secret_available():
        raise LocalityRefused(NO_SECRET)


def _refuse_proxied(client: Any, request: httpx.Request) -> None:  # noqa: ANN401
    transport_for_url = getattr(client, "_transport_for_url", None)
    if callable(transport_for_url) and transport_for_url(request.url) is not getattr(client, "_transport", None):
        raise LocalityRefused(PROXIED)


def _floor_is_private() -> bool:
    from app.ai_mode.contract import env_deployment_floor

    try:
        return env_deployment_floor() is not None
    except Exception:
        return True


def _private_now_sync() -> bool | None:
    """The org's mode for code that cannot await: the last read while no change was announced since, else a read
    made on the process's event loop. None when it cannot be decided; with no configuration service, the floor."""
    from app.ai_mode.errors import AiModeUnavailable

    if runtime.process_config_service() is None:
        return _floor_is_private()
    org = runtime.call_org_id()
    known = runtime.last_known_private(org)
    if known is not None:
        return known
    try:
        return runtime.resolve_blocking(org)
    except AiModeUnavailable:
        return None


def bundled_server_key(url: str) -> str | None:
    """The key of the local model server the deployment bundles (``PIPESHUB_LOCAL_LLM_URL``), for its URL or a request
    under its base path. Only the Python services hold it, so a model entry for that server needs no key of its own."""
    from app.ai_mode.caps import endpoint_key

    bundled = os.getenv(BUNDLED_URL_ENV, "").strip()
    key = os.getenv(BUNDLED_KEY_ENV, "").strip()
    if not bundled or not key:
        return None
    target, base = endpoint_key(url), endpoint_key(bundled)
    return key if target == base or target.startswith(f"{base}/") else None


def _authorize_bundled(request: httpx.Request) -> None:
    key = bundled_server_key(str(request.url.copy_with(query=None, fragment=None)))
    if key is not None:
        request.headers["authorization"] = f"Bearer {key}"


def _request_hooks(client: Any) -> Any:  # noqa: ANN401
    ref = weakref.ref(client)

    def local_now() -> bool:
        # Read per request: a shared client that cannot be copied is downgraded to not local (``_own_client``).
        return getattr(ref(), GUARD_MARKER, None) is True

    if isinstance(client, httpx.AsyncClient):
        async def hook(request: httpx.Request) -> None:
            local = local_now()
            await check_request(ref(), request, local=local)
            if local:
                _authorize_bundled(request)
        setattr(hook, GUARD_MARKER, True)
        return hook

    def sync_hook(request: httpx.Request) -> None:
        local = local_now()
        private = _private_now_sync()
        request.extensions[PRIVATE_DECISION] = private
        if private is None:
            # As ``check_request`` does for a mode it cannot read.
            if not local:
                raise LocalityRefused(MODE_UNKNOWN)
            _refuse_proxied(ref(), request)
        elif private:
            _refuse_private(ref(), request, local=local)
        if local:
            _authorize_bundled(request)
    setattr(sync_hook, GUARD_MARKER, True)
    return sync_hook


class _PrivateOnlyAsyncBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, inner: httpcore.AsyncNetworkBackend) -> None:
        self._inner = inner

    async def connect_tcp(self, host: str, port: int, timeout: float | None = None, local_address: str | None = None,
                          socket_options: Any = None) -> httpcore.AsyncNetworkStream:  # noqa: ANN401
        from app.utils.model_egress import parse_answers
        from app.utils.url_fetcher import literal_ip

        literal = literal_ip(host)
        if literal is not None:
            addresses = [literal]
        else:
            try:
                with anyio.fail_after(timeout):
                    infos = await anyio.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            except TimeoutError as exc:
                raise httpcore.ConnectTimeout("timed out looking up a local model endpoint") from exc
            except socket.gaierror as exc:
                raise httpcore.ConnectError("a local model endpoint does not resolve") from exc
            addresses = parse_answers(infos)
        checked = _private_addresses(host, addresses)
        options = {"timeout": timeout, "local_address": local_address, "socket_options": socket_options}
        *fallbacks, last = checked
        for ip in fallbacks:
            with contextlib.suppress(httpcore.ConnectError, httpcore.ConnectTimeout):
                return await self._inner.connect_tcp(str(ip), port, **options)
        return await self._inner.connect_tcp(str(last), port, **options)

    async def connect_unix_socket(self, path: str, timeout: float | None = None,
                                  socket_options: Any = None) -> httpcore.AsyncNetworkStream:  # noqa: ANN401
        raise EndpointNotPrivate("a model endpoint cannot be a unix socket")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class _PrivateOnlySyncBackend(httpcore.NetworkBackend):
    def __init__(self, inner: httpcore.NetworkBackend) -> None:
        self._inner = inner

    def connect_tcp(self, host: str, port: int, timeout: float | None = None, local_address: str | None = None,
                    socket_options: Any = None) -> httpcore.NetworkStream:  # noqa: ANN401
        from app.utils.model_egress import parse_answers
        from app.utils.url_fetcher import literal_ip

        literal = literal_ip(host)
        if literal is not None:
            addresses = [literal]
        else:
            try:
                addresses = parse_answers(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
            except socket.gaierror as exc:
                raise httpcore.ConnectError("a local model endpoint does not resolve") from exc
        checked = _private_addresses(host, addresses)
        options = {"timeout": timeout, "local_address": local_address, "socket_options": socket_options}
        *fallbacks, last = checked
        for ip in fallbacks:
            with contextlib.suppress(httpcore.ConnectError, httpcore.ConnectTimeout):
                return self._inner.connect_tcp(str(ip), port, **options)
        return self._inner.connect_tcp(str(last), port, **options)

    def connect_unix_socket(self, path: str, timeout: float | None = None,
                            socket_options: Any = None) -> httpcore.NetworkStream:  # noqa: ANN401
        raise EndpointNotPrivate("a model endpoint cannot be a unix socket")

    def sleep(self, seconds: float) -> None:
        self._inner.sleep(seconds)


def _private_addresses(host: str, addresses: list[Any]) -> list[Any]:
    from app.ai_mode.locality import _address_is_local

    if not addresses:
        raise httpcore.ConnectError("a local model endpoint does not resolve to any address")
    if not all(_address_is_local(ip) for ip in addresses):
        # Every answer must be private: the client may dial any of them. The addresses are not logged.
        logger.warning("ai_mode.local_endpoint_not_private", extra={"host_is_name": host != str(addresses[0])})
        raise EndpointNotPrivate("a local model endpoint resolves to an address outside this network")
    return addresses


def _pool(client: Any) -> Any:  # noqa: ANN401
    transport = getattr(client, "_transport", None)
    inner = getattr(transport, "inner", None)
    return getattr(inner if inner is not None else transport, "_pool", None)


def _install_dial_guard(client: Any) -> bool:  # noqa: ANN401
    from app.utils.model_egress import backend_wraps

    pool = _pool(client)
    if isinstance(pool, httpcore.AsyncConnectionPool):
        if not backend_wraps(pool._network_backend, _PrivateOnlyAsyncBackend):
            pool._network_backend = _PrivateOnlyAsyncBackend(pool._network_backend)
        return True
    if isinstance(pool, httpcore.ConnectionPool):
        if not backend_wraps(pool._network_backend, _PrivateOnlySyncBackend):
            pool._network_backend = _PrivateOnlySyncBackend(pool._network_backend)
        return True
    return False


def guard_http_client(client: Any, model_type: str, provider: str, config: Mapping[str, Any] | None) -> bool:  # noqa: ANN401
    """Install the request hook (and, for a local model, the dial guard) on one httpx client. Idempotent. False
    when ``client`` is not an httpx client or a local model's connections cannot be guarded."""
    if not isinstance(client, (httpx.Client, httpx.AsyncClient)):
        return False
    local = entry_is_local(model_type, _entry(provider, config))
    with _install_lock:
        return _guard_locked(client, model_type, local=local)


def _guard_locked(client: Any, model_type: str, *, local: bool) -> bool:  # noqa: ANN401
    if getattr(client, GUARD_MARKER, None) is None:
        hooks = client.event_hooks
        # A copy of a guarded client (``private_copy``) carries the original's hook, bound to the original's locality.
        inherited = [hook for hook in hooks.get("request", []) if getattr(hook, GUARD_MARKER, None) is not True]
        hooks["request"] = [_request_hooks(client), *inherited]
        client.event_hooks = hooks
        setattr(client, GUARD_MARKER, local)
    if local and not _install_dial_guard(client):
        logger.warning("ai_mode.local_client_unguarded", extra={"model_type": model_type})
        return False
    return True


def _own_client(client: Any, *, local: bool, endpoint: str | None) -> Any:  # noqa: ANN401
    """The client a model of this locality sends through. LangChain's OpenAI integration caches one default httpx
    client per base URL and timeout, so entries for one server share it, and the request hook sees only the request:
    a model whose locality differs from the one the client was guarded for gets a copy, one per locality, kept on the
    shared client."""
    from app.services.llm_gateway.wire import WIRE_MARKER
    from app.services.model_identity.transport.private_client import private_copy

    marked = getattr(client, GUARD_MARKER, None)
    if marked is None or marked == local:
        return client
    twins = getattr(client, _TWINS, None)
    if twins is None:
        twins = {}
        setattr(client, _TWINS, twins)
    twin = twins.get(local)
    if twin is None:
        twin = private_copy(client, endpoint)
        if twin is client:
            # Not copyable (a transport someone built for it): neither model may count as local through it.
            setattr(client, GUARD_MARKER, False)
            return client
        if getattr(client, WIRE_MARKER, False) is True:
            setattr(twin, WIRE_MARKER, True)  # the copy carries the wire hooks already
        twins[local] = twin
    return twin


def _separate_shared_clients(model: Any, *, local: bool, endpoint: str | None) -> None:  # noqa: ANN401
    from app.services.model_identity.transport.client_paths import iter_client_slots

    for slot in iter_client_slots(model):
        own = _own_client(slot.client, local=local, endpoint=endpoint)
        if own is not slot.client:
            slot.replace(own)


def refuse_cloud_request(**_: object) -> None:
    """Raise ``LocalityRefused`` while the org's mode is Private or cannot be decided: for a cloud request no httpx hook
    sees (a botocore ``before-send`` handler, a ``requests`` call)."""
    private = _private_now_sync()
    if private is None:
        raise LocalityRefused(MODE_UNKNOWN)
    if private:
        raise LocalityRefused(NOT_LOCAL)


def install_ai_mode_guards(model: Any, model_type: str, provider: str, config: Mapping[str, Any] | None) -> Any:  # noqa: ANN401
    """Guard every client of a chat or embeddings model, and wrap a local chat model's wire (``local_wire``).
    Returns ``model``."""
    from app.services.llm_gateway.wire import _boto_clients, find_http_clients

    entry = _entry(provider, config)
    configuration = entry.get("configuration")
    endpoint = configuration.get("endpoint") if isinstance(configuration, Mapping) else None
    if target_field(model_type, provider) == SELF and not endpoint and provider in IN_PROCESS_PROVIDERS:
        # The model runs in this process: nothing is sent anywhere, and its object graph holds tensors, not clients.
        return model
    with _install_lock:
        try:
            _separate_shared_clients(model, local=entry_is_local(model_type, entry), endpoint=endpoint)
            clients = find_http_clients(model)
            botos = _boto_clients(model)
        except Exception:
            clients, botos = [], []
        for client in clients:
            guard_http_client(client, model_type, provider, entry)
    for boto in botos:
        with contextlib.suppress(Exception):
            # First: the wire's own before-send handler counts the request as sent and spends the job's allowance.
            boto.meta.events.register_first("before-send", refuse_cloud_request)
    if not clients and not botos:
        _mark_unguarded(model)
    if model_type in ("llm", "slm", "reasoning", "multiModal"):
        from app.ai_mode.local_wire import install_local_runtime

        install_local_runtime(model, provider, entry)
    return model


def _mark_unguarded(model: Any) -> None:  # noqa: ANN401
    key = id(model)
    try:
        _unguarded[key] = weakref.ref(model, lambda _ref, key=key: _unguarded.pop(key, None))
    except TypeError:
        # Not weakly referenceable: held for the life of the process rather than let through unrecorded.
        _unguarded[key] = lambda model=model: model


_WRAPPER_ATTRS: Final = ("inner", "_inner", "wrapped", "_wrapped")
_MAX_WRAPPERS: Final = 8


def _wrapped_by(model: Any) -> Any:  # noqa: ANN401
    for name in _WRAPPER_ATTRS:
        with contextlib.suppress(Exception):
            # Read past ``__getattr__``: a wrapper that forwards attributes would otherwise answer for the model inside.
            inner = object.__getattribute__(model, name)
            if inner is not None:
                return inner
    return None


def is_unguarded(model: Any) -> bool:  # noqa: ANN401
    """``model``, or a model it wraps, has no client a hook can see. The guards are installed beneath the wrappers that
    come after them (the embedding rate limit, the edition's decorators), and callers hold the outermost one."""
    current = model
    for _ in range(_MAX_WRAPPERS + 1):
        if current is None:
            return False
        ref = _unguarded.get(id(current))
        if ref is not None and ref() is current:
            return True
        current = _wrapped_by(current)
    return False


def ai_mode_async_client(model: Any) -> httpx.AsyncClient | None:  # noqa: ANN401
    """The model's async client that carries the request hook, for a direct SDK transport to send through."""
    from app.services.model_identity.transport.client_paths import iter_http_clients

    for client in iter_http_clients(model):
        if isinstance(client, httpx.AsyncClient) and getattr(client, GUARD_MARKER, None) is not None:
            return client
    return None


async def refuse_unguarded(config_service: Any, model: Any, *, org_id: str | None = None) -> None:  # noqa: ANN401
    """Refuse, in a Private mode, a model whose requests no hook can see. An undecided mode raises what the funnel
    raises (``errors.for_chat`` or ``errors.for_indexing``)."""
    if not is_unguarded(model):
        return
    from app.ai_mode.errors import AiModeUnavailable, for_chat, for_indexing
    from app.ai_mode.funnel import ModelNotLocalError

    try:
        resolved = await runtime.resolve_for_call(config_service, org_id)
    except AiModeUnavailable as exc:
        raise (for_chat(exc) if runtime.call_is_interactive() else for_indexing(exc)) from exc
    if resolved.private:
        raise ModelNotLocalError(NOT_LOCAL)
