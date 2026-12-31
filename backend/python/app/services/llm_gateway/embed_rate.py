"""Embedding clients under a provider's rate limit: the adapter that prices a request, the wrapper every remote client gets, and
the code that applies a configured limit.

* ``EmbeddingRateAdapter`` turns texts into a ``Cost`` (expected HTTP requests by the configured provider, input tokens) for the
  provider key's ``RateBucket``.
* ``RateLimitedEmbeddings`` wraps every remote embeddings client. With no limit configured for its key it is a pass-through. With
  one, a call made **inside an admission** (``admission_scope``, set by the indexing path for one attempt) goes straight through and
  the wire hooks count each request into the ticket. A call made **outside** one is charged to the bucket (a debit: it never
  waits, never raises): its expected cost before the call, then any request the wire counted beyond that. That is the wire floor.
* ``apply_embedding_limits`` writes the configured limits into the process's registry and registers the reader that refreshes them.
  A failed read never clears a limit.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import math
import os
import threading
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from langchain_core.embeddings import Embeddings

from app.core.org_context import spawn_detached
from app.services.llm_gateway import fleet_breaker, wire
from app.services.llm_gateway.embed_call_sites import DEBIT_KIND_BY_METHOD
from app.services.llm_gateway.rate_bucket import (
    METRICS,
    BucketKey,
    Cost,
    RateBucket,
    RateBucketStoreError,
    RateLimits,
    Ticket,
    debits_blocked,
    default_engine,
    home_loop,
    limits_registry,
)
from app.utils.aimodels import (
    LOCAL_CPU_EMBEDDING_PROVIDERS,
    EmbeddingProvider,
    iter_model_names,
    rate_limit_of,
)
from app.utils.aimodels import RateLimits as ConfiguredLimits
from app.utils.error_class import log_failure

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

    from app.services.llm_gateway.rate_bucket import LimitsRegistry

logger = logging.getLogger(__name__)

_MAX_UNWRAP = 8
_UNWRAP_ATTRS = ("inner", "_inner", "wrapped", "_wrapped")
_OPENAI_CHUNK_DEFAULT = 1000
_AZURE_CHUNK_DEFAULT = 2048
# Providers that send one request per ``chunk_size`` texts (the OpenAI protocol clients), and the ones that send one per text.
_CHUNKED = frozenset({
    EmbeddingProvider.OPENAI.value, EmbeddingProvider.AZURE_OPENAI.value, EmbeddingProvider.OPENAI_COMPATIBLE.value,
    EmbeddingProvider.LITELLM_PROXY.value,
})
_PER_TEXT = frozenset({EmbeddingProvider.AWS_BEDROCK.value})
_REREAD_DEFAULT_S = 60.0
_REREAD_FLOOR_S = 5.0


def _reread_seconds(raw: str | None) -> float:
    """The limits re-read period from ``EMBEDDING_RATE_LIMITS_REREAD_S``: 60 s unless set to a finite number, and never under 5 s (a
    smaller value would read the configuration store in a tight loop). A value that is not a number is ignored, with a warning."""
    if raw is None or not raw.strip():
        return _REREAD_DEFAULT_S
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value):
        logger.warning("Ignoring EMBEDDING_RATE_LIMITS_REREAD_S: not a finite number")
        return _REREAD_DEFAULT_S
    return max(value, _REREAD_FLOOR_S)


REREAD_EVERY_S = _reread_seconds(os.getenv("EMBEDDING_RATE_LIMITS_REREAD_S"))

# -- the key ----------------------------------------------------------------------------------------------------------


_KEYS: dict[str, BucketKey] = {}  # SHA-256 of (install secret, key parts) -> key: no credential text is held here
_KEYS_LOCK = threading.Lock()
_KEYS_MAX = 4096


def key_parts(provider: str, configuration: object, model_name: str | None = None) -> tuple[str, ...]:
    """What a model's provider counts its calls by: provider, credential, model, endpoint, deployment, project, region."""
    cfg = configuration if isinstance(configuration, Mapping) else {}
    credential = "|".join(
        f"{name}={value}"
        for name in ("apiKey", "organizationId", "awsAccessKeyId", "awsAccessSecretKey", "serviceAccountJson")
        if isinstance(value := cfg.get(name), str) and value.strip()
    )
    return (
        provider, credential, model_name or next(iter(iter_model_names(cfg)), ""), str(cfg.get("endpoint") or "").strip().rstrip("/"),
        str(cfg.get("deploymentName") or ""), str(cfg.get("project") or ""), str(cfg.get("region") or cfg.get("location") or ""),
    )


def bucket_key_for(provider: str, configuration: Mapping[str, Any] | None, model_name: str | None = None) -> BucketKey:
    """The bucket of the provider key a stored configuration describes: provider, selected model, endpoint, deployment, project,
    region (or location) and credential. A pure function of the configuration, so every process and every path (indexing,
    search, entity store) reaches the same key. The credential is mixed into a keyed digest (the key) and is not stored by the cache
    that saves the derivation, which is keyed by a SHA-256 of the key's parts, never by their text."""
    parts = key_parts(provider, configuration, model_name)
    _, credential, model, endpoint, *_ = parts
    # The digest is a 100,000-round PBKDF2. It is cached here, per install secret and per key, and not left to the breaker's
    # shared cache (a process that sees many provider keys evicts from that one, and every embedding call would pay again).
    secret = fleet_breaker._install_secret
    cache_key = hashlib.sha256("\x1f".join((secret.hex() if isinstance(secret, bytes) else str(secret), *parts)).encode()).hexdigest()
    with _KEYS_LOCK:
        key = _KEYS.get(cache_key)
    if key is None:
        key = BucketKey.for_provider(
            provider, credential, model=model, endpoint=endpoint, deployment=parts[4], project=parts[5], region=parts[6],
        )
        with _KEYS_LOCK:
            if len(_KEYS) >= _KEYS_MAX:
                _KEYS.clear()
            _KEYS[cache_key] = key
    return key


# -- buckets (one per key per process) ------------------------------------------------------------------------------------

_BUCKETS: dict[BucketKey, RateBucket] = {}
_BUCKETS_LOCK = threading.Lock()


def _bucket_for(key: BucketKey) -> RateBucket:
    """The process's bucket for ``key``, built on first use. Building does no I/O and touches no loop. Raises
    ``RateBucketStoreError`` when the process has no store to run it on."""
    with _BUCKETS_LOCK:
        bucket = _BUCKETS.get(key)
        if bucket is None:
            bucket = _BUCKETS[key] = RateBucket(key, default_engine())
        return bucket


# -- the adapter ----------------------------------------------------------------------------------------------------------


def _token_estimate(text: str) -> int:
    """The indexing path's own token count for a text (exact with tiktoken, else a guaranteed upper bound)."""
    try:
        from app.modules.transformers.vectorstore import _token_len
    except Exception:  # the estimator is an optimisation of the count, never a reason to fail a call
        return len(text.encode("utf-8"))
    return _token_len(text)


def _unwrapped(obj: object) -> object:
    for _ in range(_MAX_UNWRAP):
        nxt = next((getattr(obj, a) for a in _UNWRAP_ATTRS if _plain_attr(obj, a) is not None), None)
        if nxt is None:
            return obj
        obj = nxt
    return obj


def _plain_attr(obj: object, name: str) -> object | None:
    """An attribute read without ``__getattr__`` delegation, so a wrapper's pass-through does not look like a field."""
    with contextlib.suppress(Exception):
        return object.__getattribute__(obj, name)
    return None


class EmbeddingRateAdapter:
    """Prices embedding requests for one provider key."""

    def __init__(
        self, provider: str, configuration: Mapping[str, Any] | None, model_id: str | None, client: object, *,
        registry: LimitsRegistry | None = None, bucket_factory: Callable[[BucketKey], RateBucket] | None = None,
    ) -> None:  # fmt: skip
        self.provider = provider
        self.model_id = model_id or ""
        self._configuration = dict(configuration or {})
        self._client = client
        self._registry = registry
        self._bucket_factory = bucket_factory or _bucket_for

    @property
    def key(self) -> BucketKey:
        """The provider key of this client. Derived once per install secret and kept in ``bucket_key_for``'s own cache."""
        return bucket_key_for(self.provider, self._configuration, self.model_id or None)

    @property
    def registry(self) -> LimitsRegistry:
        return self._registry or limits_registry()

    @property
    def limits(self) -> RateLimits | None:
        return self.registry.get(self.key)

    @property
    def bucket(self) -> RateBucket:
        return self._bucket_factory(self.key)

    def chunk_size(self) -> int:
        configured = getattr(self._client, "chunk_size", None)
        if isinstance(configured, int) and not isinstance(configured, bool) and configured > 0:
            return configured
        return _AZURE_CHUNK_DEFAULT if self.provider == EmbeddingProvider.AZURE_OPENAI.value else _OPENAI_CHUNK_DEFAULT

    def expected_requests(self, n: int) -> int:
        """HTTP requests ``n`` texts cost, by the configured provider (the wire count trues it up)."""
        n = max(0, int(n))
        if self.provider in _CHUNKED:
            return max(1, math.ceil(n / self.chunk_size())) if n else 1
        if self.provider in _PER_TEXT:
            return max(1, n)
        return 1

    def input_tokens(self, texts: list[str], exact: int | None = None) -> int:
        if exact is not None and exact >= 0:
            return int(exact)
        return sum(_token_estimate(t) for t in texts)

    def cost(self, texts: list[str], exact_tokens: int | None = None) -> Cost:
        return Cost(requests=self.expected_requests(len(texts)), input_tokens=self.input_tokens(texts, exact_tokens))


# -- admission and the wire floor ----------------------------------------------------------------------------------------

_ADMISSION: ContextVar[Ticket | None] = ContextVar("embed_rate_admission", default=None)


@contextlib.contextmanager
def admission_scope(ticket: Ticket) -> Iterator[Ticket]:
    """Mark the request(s) made inside this block as sent under ``ticket``: the wrapper calls straight through and the wire hooks
    add each request to ``ticket.wire_requests``."""
    token = _ADMISSION.set(ticket)
    try:
        with wire.count_requests(ticket):
            yield ticket
    finally:
        _ADMISSION.reset(token)


def current_admission() -> Ticket | None:
    return _ADMISSION.get()


@dataclass
class _FloorCount:
    wire_requests: int = 0


def _skip(cause: str) -> None:
    METRICS["embed_rate_debits_skipped_total"] += 1
    logger.debug("embed_rate.debit_skipped", extra={"cause": cause})


def _debit_threadsafe(adapter: EmbeddingRateAdapter, cost: Cost, kind: Literal["index", "query"]) -> None:
    """Charge ``cost`` from any thread or loop. Never waits, never raises; a process with no store or no home loop counts a skip."""
    try:
        if debits_blocked():  # checked before the bucket is looked up: with no store there is no bucket to ask
            return
        adapter.bucket.debit_threadsafe(cost, kind=kind)
    except RateBucketStoreError:
        _skip("no_store")
    except RuntimeError:
        _skip("no_home_loop")
    except Exception as e:  # a debit is a courtesy to the other callers; it never fails the caller's call
        _skip(type(e).__name__)


async def _debit(adapter: EmbeddingRateAdapter, cost: Cost, kind: Literal["index", "query"]) -> None:
    try:
        if debits_blocked():
            return
        bucket = adapter.bucket
        running = asyncio.get_running_loop()
        if home_loop() is running:
            await bucket.debit(cost, kind=kind)
        else:  # the store clients live on the home loop
            bucket.debit_threadsafe(cost, kind=kind)
    except RateBucketStoreError:
        _skip("no_store")
    except RuntimeError:
        _skip("no_home_loop")
    except Exception as e:
        _skip(type(e).__name__)


def _extra(floor: _FloorCount, cost: Cost) -> Cost | None:
    extra = floor.wire_requests - cost.requests
    return Cost(requests=extra, input_tokens=0) if extra > 0 else None


class RateLimitedEmbeddings(Embeddings):
    """An embeddings client that charges what it sends to its provider key's bucket (see the module text)."""

    wire_transparent = True  # the wire-hook search looks through it at no cost in depth (``wire.find_http_clients``)

    def __init__(self, inner: Embeddings, adapter: EmbeddingRateAdapter) -> None:
        self._inner = inner
        self._pipeshub_rate_adapter = adapter

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401 - whatever the wrapped client has
        if name in ("_inner", "_pipeshub_rate_adapter"):
            raise AttributeError(name)
        return getattr(self._inner, name)

    def _floor(self, texts: list[str]) -> tuple[EmbeddingRateAdapter, Cost] | None:
        adapter = self._pipeshub_rate_adapter
        # With no limit anywhere in the process nothing is looked up, so a client that is not limited never derives a key.
        if _ADMISSION.get() is not None or not adapter.registry.has_limits() or adapter.limits is None:
            return None
        return adapter, adapter.cost(texts)

    def embed_documents(self, texts: list[str], *args: Any, **kwargs: Any) -> list[list[float]]:  # noqa: ANN401
        floor = self._floor(texts)
        if floor is None:
            return self._inner.embed_documents(texts, *args, **kwargs)
        adapter, cost = floor
        _debit_threadsafe(adapter, cost, DEBIT_KIND_BY_METHOD["embed_documents"])
        counted = _FloorCount()
        try:
            with wire.count_requests(counted):
                return self._inner.embed_documents(texts, *args, **kwargs)
        finally:
            if (extra := _extra(counted, cost)) is not None:
                _debit_threadsafe(adapter, extra, DEBIT_KIND_BY_METHOD["embed_documents"])

    def embed_query(self, text: str, *args: Any, **kwargs: Any) -> list[float]:  # noqa: ANN401
        floor = self._floor([text])
        if floor is None:
            return self._inner.embed_query(text, *args, **kwargs)
        adapter, cost = floor
        _debit_threadsafe(adapter, cost, DEBIT_KIND_BY_METHOD["embed_query"])
        counted = _FloorCount()
        try:
            with wire.count_requests(counted):
                return self._inner.embed_query(text, *args, **kwargs)
        finally:
            if (extra := _extra(counted, cost)) is not None:
                _debit_threadsafe(adapter, extra, DEBIT_KIND_BY_METHOD["embed_query"])

    async def aembed_documents(self, texts: list[str], *args: Any, **kwargs: Any) -> list[list[float]]:  # noqa: ANN401
        floor = self._floor(texts)
        if floor is None:
            return await self._inner.aembed_documents(texts, *args, **kwargs)
        adapter, cost = floor
        await _debit(adapter, cost, DEBIT_KIND_BY_METHOD["aembed_documents"])
        counted = _FloorCount()
        try:
            with wire.count_requests(counted):
                return await self._inner.aembed_documents(texts, *args, **kwargs)
        finally:
            if (extra := _extra(counted, cost)) is not None:
                await _debit(adapter, extra, DEBIT_KIND_BY_METHOD["aembed_documents"])

    async def aembed_query(self, text: str, *args: Any, **kwargs: Any) -> list[float]:  # noqa: ANN401
        floor = self._floor([text])
        if floor is None:
            return await self._inner.aembed_query(text, *args, **kwargs)
        adapter, cost = floor
        await _debit(adapter, cost, DEBIT_KIND_BY_METHOD["aembed_query"])
        counted = _FloorCount()
        try:
            with wire.count_requests(counted):
                return await self._inner.aembed_query(text, *args, **kwargs)
        finally:
            if (extra := _extra(counted, cost)) is not None:
                await _debit(adapter, extra, DEBIT_KIND_BY_METHOD["aembed_query"])


def mark_rate_adapter(outer: object, limited: RateLimitedEmbeddings) -> None:
    """Make ``embed_limiter_of(outer)`` find ``limited``'s adapter even when another decorating wrapper sits in between."""
    if outer is limited:
        return
    with contextlib.suppress(Exception):  # a client that refuses attributes is still found by unwrapping
        object.__setattr__(outer, "_pipeshub_rate_adapter", limited._pipeshub_rate_adapter)


def embed_limiter_of(obj: object) -> EmbeddingRateAdapter | None:
    """The adapter attached to an embeddings client, or None for a local client (never limited)."""
    current: object | None = obj
    for _ in range(_MAX_UNWRAP + 1):
        if current is None:
            return None
        adapter = _plain_attr(current, "_pipeshub_rate_adapter")
        if isinstance(adapter, EmbeddingRateAdapter):
            return adapter
        current = next((v for a in _UNWRAP_ATTRS if (v := _plain_attr(current, a)) is not None), None)
    return None


def unwrap_embeddings(obj: object) -> object:
    """The client beneath this module's wrapper (and any ``inner`` chain): what a caller that names the client class or reads its
    credentials should look at."""
    return _unwrapped(obj)


def attach(inner: Embeddings, provider: str, config: Mapping[str, Any], model_name: str | None) -> RateLimitedEmbeddings:
    configuration = config.get("configuration") or {}
    selected = model_name or next(iter(iter_model_names(configuration)), "")
    return RateLimitedEmbeddings(inner, EmbeddingRateAdapter(provider, configuration, selected, inner))


# -- applying the configured limits -----------------------------------------------------------------------------------------

_REFRESHERS: dict[BucketKey, Callable[[], Awaitable[None]]] = {}
_GENERATIONS: dict[tuple[int, BucketKey], int] = {}  # per registry and key: how many times limits were applied (see ``apply_embedding_limits``)
_REFRESHERS_LOCK = threading.Lock()


def _convert(limits: ConfiguredLimits | None) -> RateLimits | None:
    return None if limits is None else RateLimits(rpm=limits.rpm, tpm=limits.tpm)


def _key_of_entry(entry: Mapping[str, Any], model_name: str | None = None) -> BucketKey | None:
    """The key of the model a caller selected from ``entry`` (the entry's first model when none is named, as ``attach`` does)."""
    provider = entry.get("provider")
    if not isinstance(provider, str) or provider in LOCAL_CPU_EMBEDDING_PROVIDERS:
        return None
    return bucket_key_for(provider, entry.get("configuration"), model_name)


def _write(entry: Mapping[str, Any], registry: LimitsRegistry, model_name: str | None = None) -> BucketKey | None:
    key = _key_of_entry(entry, model_name)
    if key is None:
        return None
    registry.set(key, _convert(rate_limit_of(entry.get("configuration"))))
    return key


def apply_embedding_limits(
    entry: Mapping[str, Any], reader: Callable[[], Awaitable[Mapping[str, Any] | None]],
    *, registry: LimitsRegistry | None = None, model_name: str | None = None,
) -> BucketKey | None:
    """Set this process's limits for the key ``entry`` describes (for ``model_name`` when the entry lists several, else its first), and register ``reader`` as that key's refresher.

    ``reader()`` returns the key's current embedding entry from a read that bypasses the configuration cache and raises when the
    store cannot be read; ``None`` means the read worked but showed no entry for the key. Idempotent, no I/O, and it never rebuilds a
    client. Local CPU providers have no key (None). Every process that applies limits also re-reads them every
    ``EMBEDDING_RATE_LIMITS_REREAD_S`` (60 s) once an event loop is available."""
    registry = registry or limits_registry()
    key = _write(entry, registry, model_name)
    if key is None:
        return None
    reads = {"started": 0, "applied": 0}  # a read applies only if no read that began after it has been applied
    with _REFRESHERS_LOCK:
        generation = _GENERATIONS[(id(registry), key)] = _GENERATIONS.get((id(registry), key), 0) + 1

    async def refresh() -> None:
        reads["started"] += 1
        mine = reads["started"]
        try:
            fresh = await reader()
        except Exception as e:  # an unreadable store is not "no limit": the registry stays as it is
            METRICS["embed_rate_limits_refresh_failed_total"] += 1
            log_failure(logger, "embed_rate.limits_refresh_failed", e, include_error_text=False)
            return
        if fresh is None:
            return
        if not isinstance(fresh, Mapping) or not isinstance(fresh.get("configuration"), Mapping):
            # Not an entry we can read a limit from: say so and keep what we have (writing "no limit" for the provider's
            # empty configuration would be a guess about a key that is not this one).
            METRICS["embed_rate_limits_refresh_failed_total"] += 1
            logger.warning("embed_rate.limits_refresh_skipped", extra={"cause": "configuration_not_an_object"})
            return
        if _GENERATIONS.get((id(registry), key)) != generation:
            return  # a later application of this key's limits replaced this one: a read that began before it must not put its limit back
        if mine < reads["applied"]:
            return  # a read that began later has already been applied: this older answer must not put its limit back
        reads["applied"] = mine
        _write(fresh, registry, model_name)  # an entry that raises here is counted by ``refresh_all_limits`` for this key only

    with _REFRESHERS_LOCK:
        _REFRESHERS[key] = refresh
    registry.register_refresher(key, refresh)
    _ensure_periodic(registry)
    return key


def entry_reader(config_service: Any, key: BucketKey, model_name: str | None = None) -> Callable[[], Awaitable[Mapping[str, Any] | None]]:  # noqa: ANN401
    """A reader for ``apply_embedding_limits``: the embedding entry of ``key`` from the configuration store, never from the
    configuration cache, raising when the store cannot be read."""

    async def read() -> Mapping[str, Any] | None:
        from app.utils.llm import load_ai_models

        ai_models = await load_ai_models(config_service, raise_on_error=True)
        candidates = [c for c in ai_models.get("embedding") or [] if isinstance(c, dict)]
        if model_name:
            # An entry that lists the selected model is that model's entry: two entries with one credential and endpoint but
            # different models are told apart by it, whatever their order. A name no entry lists is an override of the
            # default entry's model, and falls through to the key match below.
            for candidate in candidates:
                if model_name in iter_model_names(candidate.get("configuration")) and _key_of_entry(candidate, model_name) == key:
                    return candidate
        for candidate in candidates:
            if _key_of_entry(candidate, model_name) == key:
                return candidate
        return None

    return read


async def refresh_all_limits() -> None:
    """Run every registered refresher once (the periodic task's body, and what a test calls)."""
    with _REFRESHERS_LOCK:
        refreshers = list(_REFRESHERS.values())
    for fn in refreshers:
        try:
            await fn()
        except Exception as e:  # one key's refresher never stops the others, or the periodic task
            METRICS["embed_rate_limits_refresh_failed_total"] += 1
            log_failure(logger, "embed_rate.limits_refresh_failed", e, include_error_text=False)


_periodic: asyncio.Task[None] | None = None
_periodic_loop: asyncio.AbstractEventLoop | None = None


async def _periodic_body(every_s: float) -> None:
    while True:
        await asyncio.sleep(every_s)
        await refresh_all_limits()


def _ensure_periodic(registry: LimitsRegistry | None = None) -> None:
    global _periodic, _periodic_loop  # noqa: PLW0603 - one re-read task per process
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return  # started by the next apply that runs on a loop, or by start_periodic_limits_refresh
    if _periodic is not None and not _periodic.done() and _periodic_loop is loop:
        return
    _periodic = spawn_detached(_periodic_body(REREAD_EVERY_S), name="embed_rate.reread")
    _periodic_loop = loop


def start_periodic_limits_refresh() -> None:
    """Start the process's 60 s limits re-read on the running loop (a no-op when it already runs)."""
    _ensure_periodic()


async def stop_periodic_limits_refresh() -> None:
    global _periodic, _periodic_loop
    task, _periodic, _periodic_loop = _periodic, None, None
    if task is not None and not task.done():
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
