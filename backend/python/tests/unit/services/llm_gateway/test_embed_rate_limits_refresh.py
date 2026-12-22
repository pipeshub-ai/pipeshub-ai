"""Applying a model's configured limits to the process, and keeping them current.

The real ``ConfigurationService`` runs on an in-memory key-value store that fails chosen reads, so "the store could not be read"
is a real failed read and not a stub that answers for it.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import secrets
from typing import TYPE_CHECKING, Any

import pytest

from app.config.configuration_service import ConfigurationService
from app.config.constants.service import config_node_constants
from app.config.providers.in_memory_store import InMemoryKeyValueStore
from app.edition import save_config_record
from app.services.llm_gateway import embed_rate as er
from app.services.llm_gateway import rate_bucket as rb
from app.utils.encryption.encryption_service import EncryptionService
from tests.support.eventually import until
from tests.support.fresh_module import fresh_copy
from tests.support.log_capture import assert_text_free, failure_line
from tests.unit.services.llm_gateway.embed_rate_support import WireEmbeddings

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

LOG = logging.getLogger("app.test.embed_rate_limits")
AI_MODELS = config_node_constants.AI_MODELS.value


def entry(rate_limit: dict[str, Any] | None = None, *, provider: str = "openAI", api_key: str = "sk-1") -> dict[str, Any]:
    configuration: dict[str, Any] = {"apiKey": api_key, "model": "text-embedding-3-small"}
    if rate_limit is not None:
        configuration["rateLimit"] = rate_limit
    return {"provider": provider, "isDefault": True, "configuration": configuration}


class FlakyKV(InMemoryKeyValueStore):
    def __init__(self) -> None:
        super().__init__(LOG)
        self.reads = 0
        self.fail_reads: set[int] = set()

    async def get_key(self, key: str, *, raise_on_error: bool = False) -> Any:  # noqa: ANN401
        self.reads += 1
        if self.reads in self.fail_reads:
            raise ConnectionError("kv down")
        return copy.deepcopy(await super().get_key(key))

    async def create_key(self, key: str, value: Any, overwrite: bool = True, ttl: int | None = None) -> bool:  # noqa: ANN401
        return await super().create_key(key, copy.deepcopy(value), overwrite, ttl)


@pytest.fixture
async def kv(monkeypatch: pytest.MonkeyPatch) -> FlakyKV:
    monkeypatch.setenv("SECRET_KEY", secrets.token_urlsafe(32))
    monkeypatch.setattr(EncryptionService, "_instance", None)  # a cipher made from this key is dropped with it
    return FlakyKV()


@pytest.fixture
async def config(kv: FlakyKV) -> ConfigurationService:
    service = ConfigurationService(LOG, kv)
    yield service
    await service.close()


@pytest.fixture(autouse=True)
async def _clean_module_state() -> AsyncIterator[None]:
    er._REFRESHERS.clear()
    yield
    await er.stop_periodic_limits_refresh()
    er._REFRESHERS.clear()


async def save(config: ConfigurationService, *entries: dict[str, Any]) -> None:
    """Store the models document through the build's own config-record writer (``set_config`` here, ``update_config`` where the
    key is secret-bearing and ``set_config`` refuses to replace it), so the test runs unchanged on every build."""
    await save_config_record(config, AI_MODELS, {"embedding": list(entries)})


# --- apply ----------------------------------------------------------------------------------------------------------------


async def test_apply_sets_the_limits_of_the_entrys_key_and_registers_its_refresher(config: ConfigurationService) -> None:
    registry = rb.LimitsRegistry()
    e = entry({"requestsPerMinute": 3000, "tokensPerMinute": 1_000_000})
    key = er.apply_embedding_limits(e, er.entry_reader(config, er.bucket_key_for("openAI", e["configuration"])), registry=registry)
    assert key == er.bucket_key_for("openAI", e["configuration"])
    assert registry.get(key) == rb.RateLimits(rpm=3000, tpm=1_000_000)
    assert key in er._REFRESHERS
    assert registry.request_refresh(key) is True  # the registry's own 5 s mismatch refresh reaches the same reader


async def test_apply_is_idempotent_and_a_changed_limit_updates_in_place() -> None:
    registry = rb.LimitsRegistry()

    async def reader() -> None:
        return None

    client = WireEmbeddings()
    e = entry({"requestsPerMinute": 100})
    key = er.apply_embedding_limits(e, reader, registry=registry)
    adapter = er.EmbeddingRateAdapter("openAI", e["configuration"], "text-embedding-3-small", client, registry=registry)
    wrapper = er.RateLimitedEmbeddings(client, adapter)
    assert er.apply_embedding_limits(e, reader, registry=registry) == key
    assert adapter.limits == rb.RateLimits(rpm=100)
    er.apply_embedding_limits(entry({"requestsPerMinute": 50, "tokensPerMinute": 9000}), reader, registry=registry)
    assert adapter.limits == rb.RateLimits(rpm=50, tpm=9000)  # same wrapper, same adapter: nothing was rebuilt
    assert er.embed_limiter_of(wrapper) is adapter
    er.apply_embedding_limits(entry(None), reader, registry=registry)
    assert adapter.limits is None  # a limit taken away is gone


async def test_a_local_provider_has_no_key_and_nothing_is_registered() -> None:
    registry = rb.LimitsRegistry()
    assert er.apply_embedding_limits(entry({"requestsPerMinute": 5}, provider="sentenceTransformers"), _none_reader, registry=registry) is None
    assert er._REFRESHERS == {}


async def _none_reader() -> None:
    return None


async def test_a_limit_the_reader_cannot_parse_reads_as_no_limit_with_no_exception() -> None:
    registry = rb.LimitsRegistry()
    key = er.apply_embedding_limits(entry({"requestsPerMinute": "lots"}), _none_reader, registry=registry)
    assert key is not None
    assert registry.get(key) is None


# --- the refresher --------------------------------------------------------------------------------------------------------


async def test_a_refresh_reads_the_store_not_the_cache_and_applies_a_changed_limit(config: ConfigurationService, kv: FlakyKV) -> None:
    registry = rb.LimitsRegistry()
    old = entry({"requestsPerMinute": 3000})
    await save(config, old)
    await config.get_config(AI_MODELS, use_cache=True)  # warm the configuration cache with the old limit
    key = er.apply_embedding_limits(old, er.entry_reader(config, er.bucket_key_for("openAI", old["configuration"])), registry=registry)
    await save(config, entry({"requestsPerMinute": 600}))  # the admin lowers it; the cache is not told
    reads = kv.reads
    await er.refresh_all_limits()
    assert kv.reads > reads  # it reached the store
    assert registry.get(key) == rb.RateLimits(rpm=600)


async def test_failed_reads_never_clear_a_limit_and_are_counted(config: ConfigurationService, kv: FlakyKV) -> None:
    registry = rb.LimitsRegistry()
    e = entry({"requestsPerMinute": 3000})
    await save(config, e)
    key = er.apply_embedding_limits(e, er.entry_reader(config, er.bucket_key_for("openAI", e["configuration"])), registry=registry)
    failed = rb.METRICS["embed_rate_limits_refresh_failed_total"]
    kv.fail_reads = {kv.reads + 1, kv.reads + 2, kv.reads + 3}
    for _ in range(3):
        await er.refresh_all_limits()
    assert registry.get(key) == rb.RateLimits(rpm=3000)  # unchanged: waiters stay paced
    assert rb.METRICS["embed_rate_limits_refresh_failed_total"] - failed == 3


async def test_only_a_successful_read_without_a_limit_clears_it(config: ConfigurationService) -> None:
    registry = rb.LimitsRegistry()
    e = entry({"requestsPerMinute": 3000})
    await save(config, e)
    key = er.apply_embedding_limits(e, er.entry_reader(config, er.bucket_key_for("openAI", e["configuration"])), registry=registry)
    await save(config, entry(None))
    await er.refresh_all_limits()
    assert registry.get(key) is None


async def test_a_read_that_shows_no_entry_for_the_key_changes_nothing(config: ConfigurationService) -> None:
    registry = rb.LimitsRegistry()
    e = entry({"requestsPerMinute": 3000})
    await save(config, e)
    key = er.apply_embedding_limits(e, er.entry_reader(config, er.bucket_key_for("openAI", e["configuration"])), registry=registry)
    await save(config, entry({"requestsPerMinute": 7}, api_key="sk-rotated"))  # another credential: another key
    await er.refresh_all_limits()
    assert registry.get(key) == rb.RateLimits(rpm=3000)


# --- the 60 s re-read -------------------------------------------------------------------------------------------------------


def test_the_reread_interval_is_sixty_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EMBEDDING_RATE_LIMITS_REREAD_S", raising=False)  # a supported override in the runner's environment is not the default
    assert fresh_copy(er).REREAD_EVERY_S == 60.0


async def test_a_process_that_applied_limits_re_reads_them_with_no_event(
    config: ConfigurationService, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(er, "REREAD_EVERY_S", 0.01)
    registry = rb.LimitsRegistry()
    e = entry({"requestsPerMinute": 3000})
    await save(config, e)
    key = er.apply_embedding_limits(e, er.entry_reader(config, er.bucket_key_for("openAI", e["configuration"])), registry=registry)
    await save(config, entry({"requestsPerMinute": 12}))
    assert await until(lambda: registry.get(key) == rb.RateLimits(rpm=12))  # no record, no change event, only the timer


async def test_the_reread_task_is_one_per_process_and_survives_a_failing_refresher(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(er, "REREAD_EVERY_S", 0.01)
    registry = rb.LimitsRegistry()
    calls: list[int] = []

    async def reader() -> None:
        calls.append(1)
        raise ConnectionError("down")

    er.apply_embedding_limits(entry({"requestsPerMinute": 1}), reader, registry=registry)
    first = er._periodic
    er.apply_embedding_limits(entry({"requestsPerMinute": 2}, api_key="sk-2"), reader, registry=registry)
    assert er._periodic is first  # one task for the process
    assert await until(lambda: len(calls) >= 4)  # it keeps going after a failed read
    assert not first.done()


# --- the selected model of a legacy entry, and ordering of reads ----------------------------------------------------------------


def _two_model_entry(rate_limit: dict[str, Any]) -> dict[str, Any]:
    e = entry(rate_limit)
    e["configuration"]["model"] = "model-a, model-b"
    return e


async def test_limits_are_registered_for_the_model_the_caller_selected(config: ConfigurationService) -> None:
    """A saved entry that lists ``a,b`` can build ``b``: the adapter looks up the key of ``b``, so that is the key whose limits
    are registered and refreshed (the first model's key when the caller names none)."""
    registry = rb.LimitsRegistry()
    e = _two_model_entry({"requestsPerMinute": 90})
    key_b = er.bucket_key_for("openAI", e["configuration"], "model-b")
    await save(config, e)
    key = er.apply_embedding_limits(e, er.entry_reader(config, key_b, "model-b"), registry=registry, model_name="model-b")
    assert key == key_b and key != er.bucket_key_for("openAI", e["configuration"])
    assert registry.get(key_b) == rb.RateLimits(rpm=90)
    await save(config, _two_model_entry({"requestsPerMinute": 45}))
    await er.refresh_all_limits()
    assert registry.get(key_b) == rb.RateLimits(rpm=45)  # the refresher found the entry for the selected model's key
    first = er.apply_embedding_limits(e, er.entry_reader(config, er.bucket_key_for("openAI", e["configuration"])), registry=registry)
    assert first == er.bucket_key_for("openAI", e["configuration"])  # no model named: the first model, as before


async def test_an_older_read_finishing_late_does_not_put_its_limit_back() -> None:
    """The periodic read starts before a change and finishes after the on-demand read that saw it: its stale answer is dropped."""
    registry = rb.LimitsRegistry()
    gates = [asyncio.Event(), asyncio.Event()]
    answers = [entry({"requestsPerMinute": 100}), entry({"requestsPerMinute": 7})]
    calls = 0

    async def reader() -> dict[str, Any]:
        nonlocal calls
        i = calls
        calls += 1
        await gates[i].wait()
        return answers[i]

    key = er.apply_embedding_limits(entry({"requestsPerMinute": 500}), reader, registry=registry)
    old = asyncio.create_task(er._REFRESHERS[key]())  # starts first, finishes last
    await until(lambda: calls == 1)
    new = asyncio.create_task(er._REFRESHERS[key]())
    await until(lambda: calls == 2)
    gates[1].set()
    await new
    assert registry.get(key) == rb.RateLimits(rpm=7)
    gates[0].set()
    await old
    assert registry.get(key) == rb.RateLimits(rpm=7)  # not 100: the older read does not overwrite the newer one


async def test_a_replaced_refresher_finishing_late_does_not_restore_a_superseded_limit() -> None:
    """A registered refresher reads 600 RPM and suspends; a foreground settings read then applies 60 RPM and registers a new
    refresher. The old one resumes: its answer is older than the applied one and is dropped. Mutation: the order is private to each
    refresher, so the old one writes 600 RPM back."""
    registry = rb.LimitsRegistry()
    gate = asyncio.Event()
    started = asyncio.Event()

    async def slow_reader() -> dict[str, Any]:
        started.set()
        await gate.wait()
        return entry({"requestsPerMinute": 600})

    key = er.apply_embedding_limits(entry({"requestsPerMinute": 600}), slow_reader, registry=registry)
    old = asyncio.create_task(er._REFRESHERS[key]())
    await started.wait()
    assert er.apply_embedding_limits(entry({"requestsPerMinute": 60}), _none_reader, registry=registry) == key
    assert registry.get(key) == rb.RateLimits(rpm=60)
    gate.set()
    await old
    assert registry.get(key) == rb.RateLimits(rpm=60)


EXPECTED_CLASS = "unavailable"


async def test_a_failing_reader_is_logged_with_the_failure_fields_and_no_error_text(caplog: pytest.LogCaptureFixture) -> None:
    async def reader() -> None:
        raise ConnectionError("secret-host.internal:5432 refused")

    key = er.apply_embedding_limits(entry({"requestsPerMinute": 5}), reader, registry=rb.LimitsRegistry())
    with caplog.at_level(logging.DEBUG, logger=er.logger.name):
        await er._REFRESHERS[key]()
    line = failure_line(caplog.records, "embed_rate.limits_refresh_failed", EXPECTED_CLASS, logging.WARNING, "secret-host")
    assert line["outcome"] == "failure"
    assert_text_free(caplog.records, "secret-host")  # in no record at all: not in a message, a field, or a traceback


async def test_the_reader_tells_two_models_of_one_credential_apart_whatever_their_order() -> None:
    """Entries with one credential and endpoint but different models: the reader for ``model-b`` returns b's entry even when a
    entry for ``model-a`` comes first, so b's refresh never takes a's limit."""

    def model_entry(name: str, rpm: int) -> dict[str, Any]:
        e = entry({"requestsPerMinute": rpm})
        e["configuration"]["model"] = name
        e["isDefault"] = False
        return e

    class Store:
        async def get_config(self, *_a: Any, **_k: Any) -> Any:  # noqa: ANN401
            return None

    registry = rb.LimitsRegistry()
    entries = [model_entry("model-a", 90), model_entry("model-b", 7)]
    b_key = er._key_of_entry(entries[1], "model-b")
    assert b_key is not None
    import app.utils.llm as llm_mod

    async def fake_load(*_a: Any, **_k: Any) -> dict[str, Any]:  # noqa: ANN401
        return {"embedding": entries}

    mp = pytest.MonkeyPatch()
    mp.setattr(llm_mod, "load_ai_models", fake_load)
    try:
        reader = er.entry_reader(Store(), b_key, "model-b")
        key = er.apply_embedding_limits(model_entry("model-b", 500), reader, registry=registry, model_name="model-b")
        assert key == b_key
        await er._REFRESHERS[key]()
        assert registry.get(key) == rb.RateLimits(rpm=7)  # not 90, a's limit
    finally:
        mp.undo()
