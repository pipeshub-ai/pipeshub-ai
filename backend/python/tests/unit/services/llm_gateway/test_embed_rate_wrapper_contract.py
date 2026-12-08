"""What the embedding rate wrapper promises its callers: arguments pass through untouched, a client with no limit costs nothing, the
client the factory returns is the one that charges, and a bad refreshed entry hurts only its own key."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from langchain_core.embeddings import Embeddings

from app.services.llm_gateway import embed_rate as er
from app.services.llm_gateway import fleet_breaker as fb
from app.services.llm_gateway import rate_bucket as rb
from app.services.llm_gateway import wire
from tests.support.embed_rate_state import (
    isolated_embed_rate_state,  # noqa: F401 - fixture
)
from tests.unit.services.llm_gateway.embed_rate_support import (
    RecordingBucket,
    World,
)


@pytest.fixture(autouse=True)
def _embed_rate_state(isolated_embed_rate_state: None) -> None:  # noqa: F811 - a fixture argument
    """The install secret, its bound flag, the registry and the refreshers are put back after each test."""



class Spy(Embeddings):
    """Records every call it gets, with the arguments as they arrived."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.model = "m"
        self.extra_attr = object()

    def embed_documents(self, texts: list[str], *a: Any, **k: Any) -> list[list[float]]:  # noqa: ANN401
        self.calls.append(("ed", (texts, *a), k))
        return [[1.0] for _ in texts]

    def embed_query(self, text: str, *a: Any, **k: Any) -> list[float]:  # noqa: ANN401
        self.calls.append(("eq", (text, *a), k))
        return [2.0]

    async def aembed_documents(self, texts: list[str], *a: Any, **k: Any) -> list[list[float]]:  # noqa: ANN401
        self.calls.append(("aed", (texts, *a), k))
        return [[3.0] for _ in texts]

    async def aembed_query(self, text: str, *a: Any, **k: Any) -> list[float]:  # noqa: ANN401
        self.calls.append(("aeq", (text, *a), k))
        return [4.0]


@pytest.fixture(autouse=True)
def _reset_refreshers() -> None:
    er._REFRESHERS.clear()
    yield
    er._REFRESHERS.clear()


# --- arguments pass through ---------------------------------------------------------------------------------------------


def test_with_no_limit_arguments_and_keywords_reach_the_client_unchanged_and_no_bucket_is_built() -> None:
    spy = Spy()
    world = World(spy, limits=None)
    sentinel = object()
    assert world.wrapper.embed_documents(["a"], 7, chunk_size=5, x=sentinel) == [[1.0]]
    assert world.wrapper.embed_query("q", 8, y=sentinel) == [2.0]
    assert asyncio.run(world.wrapper.aembed_documents(["b"], 9, z=sentinel)) == [[3.0]]
    assert asyncio.run(world.wrapper.aembed_query("r", k=sentinel)) == [4.0]
    assert spy.calls == [
        ("ed", (["a"], 7), {"chunk_size": 5, "x": sentinel}),
        ("eq", ("q", 8), {"y": sentinel}),
        ("aed", (["b"], 9), {"z": sentinel}),
        ("aeq", ("r",), {"k": sentinel}),
    ]
    assert world.builds == 0
    assert world.bucket.debits == []
    assert world.wrapper.extra_attr is spy.extra_attr


def test_with_a_limit_arguments_and_keywords_also_reach_the_client_unchanged() -> None:
    spy = Spy()
    world = World(spy, limits=rb.RateLimits(rpm=10, tpm=None))
    sentinel = object()
    world.wrapper.embed_documents(["a"], 7, chunk_size=5, x=sentinel)
    asyncio.run(world.wrapper.aembed_query("r", 1, k=sentinel))
    assert spy.calls == [("ed", (["a"], 7), {"chunk_size": 5, "x": sentinel}), ("aeq", ("r", 1), {"k": sentinel})]


# --- a client with no limit derives no key --------------------------------------------------------------------------------


class _Pbkdf2Counter:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls = 0
        real = fb.hashlib.pbkdf2_hmac

        def counting(*args: Any, **kwargs: Any) -> bytes:  # noqa: ANN401
            self.calls += 1
            return real(*args, **kwargs)

        monkeypatch.setattr(fb.hashlib, "pbkdf2_hmac", counting)


def _fresh_world(client: Embeddings, *, limits: rb.RateLimits | None, secret: str) -> World:
    fb.bind_install_secret(secret)  # a secret nothing has derived a key under: every digest below is a cold one
    fb._provider_pk.cache_clear()
    with er._KEYS_LOCK:
        er._KEYS.clear()
    return World(client, limits=limits)


def test_a_client_with_no_limit_does_no_key_derivation_at_all(monkeypatch: pytest.MonkeyPatch) -> None:
    old = fb._install_secret
    try:
        spy = Spy()
        counter = _Pbkdf2Counter(monkeypatch)
        world = _fresh_world(spy, limits=None, secret="no-limit-secret")
        world.registry.set(world.adapter.key, None)  # nothing configured in this process
        counter.calls = 0  # building the fixture's own key is not what is measured
        fb._provider_pk.cache_clear()
        with er._KEYS_LOCK:
            er._KEYS.clear()
        fresh = er.RateLimitedEmbeddings(spy, er.EmbeddingRateAdapter("openAI", {"apiKey": "k-new", "model": "m"}, "m", spy, registry=world.registry))
        for _ in range(5):
            fresh.embed_query("q")
            asyncio.run(fresh.aembed_documents(["a"]))
        assert counter.calls == 0
    finally:
        fb.bind_install_secret(old)


def test_a_key_is_derived_once_per_client_however_often_the_breakers_cache_is_evicted(monkeypatch: pytest.MonkeyPatch) -> None:
    old = fb._install_secret
    try:
        spy = Spy()
        world = _fresh_world(spy, limits=None, secret="evict-secret")
        other = rb.BucketKey("some-other-key")
        world.registry.set(other, rb.RateLimits(rpm=5, tpm=None))  # a limit exists in the process, but not for this client
        counter = _Pbkdf2Counter(monkeypatch)
        for _ in range(5):
            fb._provider_pk.cache_clear()  # what a process that sees over 1,024 provider keys does to the breaker's cache
            counter.calls = 0
            world.wrapper.embed_query("q")
            assert counter.calls == 0
    finally:
        fb.bind_install_secret(old)


def test_the_key_of_a_config_is_derived_once_per_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    old = fb._install_secret
    try:
        fb.bind_install_secret("once-secret")
        with er._KEYS_LOCK:
            er._KEYS.clear()
        counter = _Pbkdf2Counter(monkeypatch)
        cfg = {"apiKey": "k-once", "model": "m"}
        first = er.bucket_key_for("openAI", cfg)
        fb._provider_pk.cache_clear()
        assert er.bucket_key_for("openAI", cfg) == first
        assert counter.calls == 1
        fb.bind_install_secret("another-secret")
        assert er.bucket_key_for("openAI", cfg) != first  # a new install secret is a new key
    finally:
        fb.bind_install_secret(old)


# --- finding the limiter through wrappers ------------------------------------------------------------------------------------


class Wrap:
    def __init__(self, inner: object, attr: str) -> None:
        setattr(self, attr, inner)


@pytest.mark.parametrize("attr", ["inner", "_inner", "wrapped", "_wrapped"])
@pytest.mark.parametrize("depth", [0, 1, 2, 7, 8, 9, 10])
def test_the_limiter_is_found_through_up_to_eight_wrappers(depth: int, attr: str) -> None:
    world = World(Spy())
    obj: object = world.wrapper
    for _ in range(depth):
        obj = Wrap(obj, attr)
    assert er.embed_limiter_of(obj) is (world.adapter if depth <= 8 else None)


def test_a_cycle_of_wrappers_ends() -> None:
    a = Wrap(None, "inner")
    b = Wrap(a, "inner")
    a.inner = b  # type: ignore[attr-defined]
    assert er.embed_limiter_of(a) is None
    assert er.unwrap_embeddings(a) in (a, b)


# --- the client the factory returns is the one that charges --------------------------------------------------------------------


def test_a_call_through_the_decorated_remote_client_is_charged() -> None:
    from app.utils import aimodels

    spy = Spy()
    out = aimodels._decorate_embeddings(spy, "openAI", None, {"provider": "openAI", "configuration": {"apiKey": "k-attach", "model": "m"}})
    adapter = er.embed_limiter_of(out)
    assert adapter is not None
    bucket = RecordingBucket()
    er._BUCKETS[adapter.key] = bucket
    rb.limits_registry().set(adapter.key, rb.RateLimits(rpm=60, tpm=None))
    try:
        out.embed_documents(["a", "b"])
        asyncio.run(out.aembed_query("q"))
    finally:
        rb.limits_registry().set(adapter.key, None)
        er._BUCKETS.pop(adapter.key, None)
    assert [d[:2] for d in bucket.debits] == [("index", 1), ("query", 1)]


def test_the_self_hosted_request_timeout_follows_a_limit() -> None:
    from app.utils import aimodels

    plain: dict[str, Any] = {}
    limited: dict[str, Any] = {}
    aimodels._set_openai_client_limits_kwargs(plain, "litellmProxy", "http://litellm:4000")
    aimodels._set_openai_client_limits_kwargs(limited, "litellmProxy", "http://litellm:4000", aimodels.RateLimits(rpm=60, tpm=None))
    assert plain["timeout"] == aimodels.EMBEDDING_SERVER_REQUEST_TIMEOUT_SECONDS
    assert limited["timeout"] == aimodels.REMOTE_EMBEDDING_REQUEST_TIMEOUT_SECONDS


async def test_the_startup_classification_reads_the_limit_of_the_default_model(monkeypatch: pytest.MonkeyPatch) -> None:
    import logging

    import app.edition_services as services
    from app.utils.llm import is_local_cpu_embedding_configured

    configuration = {"apiKey": "k", "model": "m", "endpoint": "http://10.0.0.5:4000/v1"}
    stored: list[dict[str, Any]] = []

    async def startup_embedding_configs(_config_service: object) -> list[dict[str, Any]]:
        return stored

    monkeypatch.setattr(services, "startup_embedding_configs", startup_embedding_configs)
    stored[:] = [{"provider": "litellmProxy", "isDefault": True, "configuration": configuration}]
    assert await is_local_cpu_embedding_configured(object(), logging.getLogger("t")) is True  # a private proxy, no limit: local
    stored[:] = [{"provider": "litellmProxy", "isDefault": True, "configuration": {**configuration, "rateLimit": {"requestsPerMinute": 60}}}]
    assert await is_local_cpu_embedding_configured(object(), logging.getLogger("t")) is False  # a limit says it is a provider


# --- threads ---------------------------------------------------------------------------------------------------------------------


def test_a_bare_thread_pool_fan_out_is_charged_its_expected_cost_and_no_more() -> None:
    """A request sent from a ``ThreadPoolExecutor`` worker does not carry the contextvar, so the wire extra is not seen. The
    expected cost is still charged (this pins the documented limit of ``wire.count_requests``)."""

    class Fan(Embeddings):
        model = "m"

        def embed_documents(self, texts: list[str]) -> list[list[float]]:
            with ThreadPoolExecutor(4) as pool:
                list(pool.map(lambda _: wire.note_request_sent(), range(4)))
            return [[0.0] for _ in texts]

        def embed_query(self, text: str) -> list[float]:
            return [0.0]

    world = World(Fan(), limits=rb.RateLimits(rpm=10_000, tpm=None))
    world.wrapper.embed_documents(["a"])
    assert world.bucket.requests == 1


# --- refresh isolation and the re-read period -------------------------------------------------------------------------------------


async def test_a_malformed_refreshed_entry_affects_only_its_own_key() -> None:
    registry = rb.LimitsRegistry()

    def e(api_key: str, rpm: int) -> dict[str, Any]:
        return {"provider": "openAI", "configuration": {"apiKey": api_key, "model": "m", "rateLimit": {"requestsPerMinute": rpm}}}

    async def bad_reader() -> dict[str, Any]:
        return {"provider": "openAI", "configuration": "not-a-dict"}

    async def good_reader() -> dict[str, Any]:
        return e("g", 99)

    er.apply_embedding_limits(e("b", 10), bad_reader, registry=registry)
    good = er.apply_embedding_limits(e("g", 10), good_reader, registry=registry)
    failed = rb.METRICS["embed_rate_limits_refresh_failed_total"]
    await er.refresh_all_limits()  # raised AttributeError and stopped the periodic task
    assert registry.get(good) == rb.RateLimits(rpm=99, tpm=None)
    assert rb.METRICS["embed_rate_limits_refresh_failed_total"] >= failed


async def test_a_refresher_that_raises_does_not_stop_the_others() -> None:
    registry = rb.LimitsRegistry()
    key = er.apply_embedding_limits(
        {"provider": "openAI", "configuration": {"apiKey": "ok", "model": "m", "rateLimit": {"requestsPerMinute": 1}}},
        _reader_of({"provider": "openAI", "configuration": {"apiKey": "ok", "model": "m", "rateLimit": {"requestsPerMinute": 7}}}),
        registry=registry,
    )

    async def exploding() -> None:
        raise RuntimeError("boom")

    with er._REFRESHERS_LOCK:
        er._REFRESHERS[rb.BucketKey("zzz-first")] = exploding
        er._REFRESHERS = {rb.BucketKey("zzz-first"): exploding, **er._REFRESHERS}  # the broken one runs first
    await er.refresh_all_limits()
    assert registry.get(key) == rb.RateLimits(rpm=7, tpm=None)


def _reader_of(entry: dict[str, Any]) -> Any:  # noqa: ANN401
    async def read() -> dict[str, Any]:
        return entry

    return read


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, 60.0), ("", 60.0), ("abc", 60.0), ("nan", 60.0), ("inf", 60.0), ("-5", 5.0), ("0", 5.0), ("1", 5.0), ("5", 5.0), ("120", 120.0), ("7.5", 7.5)],
)
def test_the_reread_period_is_parsed_safely_and_never_under_five_seconds(raw: str | None, expected: float) -> None:
    assert er._reread_seconds(raw) == expected


def test_a_configuration_that_is_not_an_object_has_a_key_and_raises_nothing() -> None:
    assert er.bucket_key_for("openAI", "not-a-dict") == er.bucket_key_for("openAI", {})  # type: ignore[arg-type]
    assert er.bucket_key_for("openAI", None) == er.bucket_key_for("openAI", {})


async def test_a_refreshed_entry_that_cannot_be_read_is_a_counted_failure_for_its_own_key_only() -> None:
    from collections.abc import Mapping

    class Exploding(Mapping):  # type: ignore[type-arg]
        def __getitem__(self, key: str) -> Any:  # noqa: ANN401
            raise RuntimeError("unreadable")

        def __iter__(self) -> Any:  # noqa: ANN401
            raise RuntimeError("unreadable")

        def __len__(self) -> int:
            return 1

        def get(self, key: str, default: Any = None) -> Any:  # noqa: ANN401
            raise RuntimeError("unreadable")

    registry = rb.LimitsRegistry()
    entry = {"provider": "openAI", "configuration": {"apiKey": "x", "model": "m", "rateLimit": {"requestsPerMinute": 10}}}
    key = er.apply_embedding_limits(entry, _reader_of({"provider": "openAI", "configuration": Exploding()}), registry=registry)
    failed = rb.METRICS["embed_rate_limits_refresh_failed_total"]
    await er.refresh_all_limits()
    assert rb.METRICS["embed_rate_limits_refresh_failed_total"] == failed + 1
    assert registry.get(key) == rb.RateLimits(rpm=10, tpm=None)  # its own limit stays as it was


async def test_an_entry_whose_configuration_is_not_an_object_is_skipped_and_writes_no_limit() -> None:
    registry = rb.LimitsRegistry()
    entry = {"provider": "openAI", "configuration": {"apiKey": "x", "model": "m", "rateLimit": {"requestsPerMinute": 10}}}
    empty_key = er.bucket_key_for("openAI", {})  # where a configuration that is not an object used to be written as "no limit"
    registry.set(empty_key, rb.RateLimits(rpm=77, tpm=None))
    key = er.apply_embedding_limits(entry, _reader_of({"provider": "openAI", "configuration": "not-a-dict"}), registry=registry)
    failed = rb.METRICS["embed_rate_limits_refresh_failed_total"]
    await er.refresh_all_limits()
    assert registry.get(empty_key) == rb.RateLimits(rpm=77, tpm=None)  # untouched
    assert registry.get(key) == rb.RateLimits(rpm=10, tpm=None)  # and its own limit stays
    assert rb.METRICS["embed_rate_limits_refresh_failed_total"] == failed + 1


def test_the_key_cache_holds_no_credential_text() -> None:
    old = fb._install_secret
    try:
        fb.bind_install_secret("cache-scan-install-secret")
        with er._KEYS_LOCK:
            er._KEYS.clear()
        credentials = ("sk-plain-api-key-123", "org-plain-77", "AKIAPLAINID", "plain-aws-secret-xyz", '{"private_key": "plain-sa-json"}')
        cfg = {
            "apiKey": credentials[0], "organizationId": credentials[1], "awsAccessKeyId": credentials[2],
            "awsAccessSecretKey": credentials[3], "serviceAccountJson": credentials[4], "model": "m", "endpoint": "https://e.test/v1",
        }
        er.bucket_key_for("openAI", cfg)
        with er._KEYS_LOCK:
            held = [*er._KEYS.keys(), *er._KEYS.values()]
        assert held
        text = " ".join(repr(item) for item in held) + " ".join(repr(vars(v)) for v in held if hasattr(v, "__dict__"))
        for secret in (*credentials, "plain-sa-json", "cache-scan-install-secret"):
            assert secret not in text, secret
    finally:
        fb.bind_install_secret(old)


def test_a_wrapped_client_is_found_at_the_same_depth_as_an_unwrapped_one() -> None:
    """The wire-hook search looks through the rate wrapper at no cost in depth, so a client at the search limit stays reachable."""
    import httpx

    from app.services.llm_gateway import wire
    from app.services.llm_gateway.embed_rate import RateLimitedEmbeddings

    class Node:
        def __init__(self, child: object) -> None:
            self.child = child

    client = httpx.Client()
    inner = Node(Node(Node(Node(client))))  # the client sits at the default depth limit
    assert wire.find_http_clients(inner) == [client]
    wrapped = RateLimitedEmbeddings(inner, object())  # type: ignore[arg-type]
    assert wire.find_http_clients(wrapped) == [client]
    client.close()
