"""The AI-mode resolver: the read ladder, the deployment floor, the clamp, and the fallback that never leads to cloud.

Every world here is a Private org whose settings read fails, or races a change, at the worst moment: the answer must
be the org's Private mode (or a refusal), never cloud.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable

    from app.config.configuration_service import ConfigurationService

from app.ai_mode.caps import NullCapsReader
from app.ai_mode.contract import InvalidAiModeEnv, load_contract
from app.ai_mode.errors import AiModeUnavailable
from app.ai_mode.resolver import (
    CHANGE_FEED_LIVE_WITHIN_S,
    CLOUD_FALLBACK_MAX_AGE_S,
    MAX_AGE_WITH_CHANGE_FEED_S,
    MAX_AGE_WITHOUT_CHANGE_FEED_S,
    AiModeResolver,
)

AI_MODELS = "/services/aiModels"
ORG = "org-1"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class FakeConfig:
    """The resolver's view of ConfigurationService: a programmable document, failures, and the change feed."""

    def __init__(self, clock: Clock, document: dict[str, Any] | None = None, *, feed_live: bool = True) -> None:
        self.clock = clock
        self.document = document
        self.fail: Exception | None = None
        self.listeners: list[Any] = []
        self.max_ages: list[float | None] = []
        self.feed_live = feed_live
        self.heartbeats = 0
        self.gate: asyncio.Event | None = None
        # Set once a gated read has captured the document and failure it will answer, before it waits on the gate.
        self.held = asyncio.Event()

    def add_change_listener(self, listener: Callable[..., object]) -> None:
        self.listeners.append(listener)

    def change_feed_seen_at(self) -> float | None:
        return self.clock.now if self.feed_live else None

    async def publish_change_heartbeat(self) -> None:
        self.heartbeats += 1

    async def get_config(self, key: str, **kwargs: object) -> object:
        assert key == AI_MODELS
        assert kwargs["raise_on_error"] is True and kwargs["use_cache"] is True
        self.max_ages.append(kwargs.get("max_age_seconds"))
        document, fail = self.document, self.fail
        if self.gate is not None:
            gate, self.gate = self.gate, None
            self.held.set()
            await gate.wait()
        if fail is not None:
            raise fail
        return document

    def announce(self, key: str = AI_MODELS) -> None:
        for listener in self.listeners:
            listener(key)


def doc(mode: str | None, **overrides: object) -> dict[str, Any]:
    document: dict[str, Any] = {"llm": [], "embedding": [], "modelRoles": {}}
    if mode is not None:
        document["aiMode"] = {"mode": mode, "overrides": overrides, "contractVersion": 1}
    return document


def resolver(config: FakeConfig, clock: Clock, *, env_mode: str | None = None, caps: NullCapsReader | None = None) -> AiModeResolver:
    return AiModeResolver(config, env_mode=env_mode, clock=clock, caps=caps)  # type: ignore[arg-type]


@pytest.fixture
def clock() -> Clock:
    return Clock()


# --- the success ladder --------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_stored_mode_and_no_floor_is_cloud_by_default(clock: Clock) -> None:
    resolved = await resolver(FakeConfig(clock, doc(None)), clock).resolve(ORG)
    assert (resolved.mode, resolved.source, resolved.degraded, resolved.private) == ("cloud", "default", False, False)


@pytest.mark.asyncio
async def test_nothing_saved_at_all_is_cloud_by_default(clock: Clock) -> None:
    resolved = await resolver(FakeConfig(clock, None), clock).resolve(ORG)
    assert (resolved.mode, resolved.source) == ("cloud", "default")


@pytest.mark.asyncio
async def test_no_stored_mode_with_a_floor_is_the_floor(clock: Clock) -> None:
    resolved = await resolver(FakeConfig(clock, doc(None)), clock, env_mode="gpu_small").resolve(ORG)
    assert (resolved.mode, resolved.source, resolved.private) == ("gpu_small", "env", True)


@pytest.mark.asyncio
async def test_the_floor_beats_a_stored_cloud(clock: Clock) -> None:
    resolved = await resolver(FakeConfig(clock, doc("cloud", webSearch=True)), clock, env_mode="cpu").resolve(ORG)
    assert (resolved.mode, resolved.source, resolved.private) == ("cpu", "env", True)
    assert resolved.policy.web_search_default is False  # the cloud document's overrides do not come along


@pytest.mark.asyncio
@pytest.mark.parametrize(("stored", "floor"), [("gpu_large", "cpu"), ("cpu", "gpu_large"), ("gpu_small", "gpu_small")])
async def test_a_stored_private_mode_is_kept_whatever_the_floor(clock: Clock, stored: str, floor: str) -> None:
    """The floor only keeps the deployment off cloud: a stored Private mode below or above it is the org's choice."""
    resolved = await resolver(FakeConfig(clock, doc(stored, keepMax=6)), clock, env_mode=floor).resolve(ORG)
    assert (resolved.mode, resolved.source, resolved.overrides) == (stored, "stored", {"keepMax": 6})


@pytest.mark.asyncio
async def test_a_stored_private_mode_stays_private_whatever_the_release_switch_says(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PIPESHUB_PRIVATE_AI_MODES", "false")
    resolved = await resolver(FakeConfig(clock, doc("cpu")), clock).resolve(ORG)
    assert (resolved.mode, resolved.private) == ("cpu", True)


@pytest.mark.asyncio
async def test_stored_overrides_apply_and_unknown_ones_are_dropped(clock: Clock) -> None:
    resolved = await resolver(
        FakeConfig(clock, doc("cpu", webSearch=True, rerankTopN=999, notAKey=1, keepMax=5)), clock
    ).resolve(ORG)
    assert resolved.policy.web_search_default is True
    assert resolved.policy.retrieval.keep_max == 5
    assert resolved.policy.retrieval.rerank_top_n == 16  # out of range: the mode's own value stays


@pytest.mark.asyncio
async def test_unknown_stored_mode_is_refused_never_read_as_cloud(clock: Clock) -> None:
    with pytest.raises(AiModeUnavailable) as caught:
        await resolver(FakeConfig(clock, doc("tpu_huge")), clock).resolve(ORG)
    assert caught.value.kind == "unknown_mode"


@pytest.mark.asyncio
async def test_a_malformed_stored_mode_is_refused(clock: Clock) -> None:
    config = FakeConfig(clock, {"aiMode": "cpu"})
    with pytest.raises(AiModeUnavailable) as caught:
        await resolver(config, clock).resolve(ORG)
    assert caught.value.kind == "unknown_mode"


def test_an_invalid_floor_stops_the_resolver_from_being_built(clock: Clock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PIPESHUB_AI_MODE", "cpuu")
    with pytest.raises(InvalidAiModeEnv):
        AiModeResolver(FakeConfig(clock, doc(None)), clock=clock)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_the_floor_is_read_from_the_environment(clock: Clock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PIPESHUB_AI_MODE", "gpu_small")
    resolved = await AiModeResolver(FakeConfig(clock, doc("cloud")), clock=clock).resolve(ORG)  # type: ignore[arg-type]
    assert resolved.mode == "gpu_small"


# --- the clamp -----------------------------------------------------------------------------------------------------


class Caps(NullCapsReader):
    def __init__(self, ceiling: str | None) -> None:
        self.ceiling = ceiling

    async def max_private_mode(self) -> str | None:
        return self.ceiling


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored", "ceiling", "expected", "clamped_from"),
    [
        ("gpu_large", "cpu", "cpu", "gpu_large"),
        ("gpu_large", "gpu_small", "gpu_small", "gpu_large"),
        ("cpu", "gpu_large", "cpu", None),
        ("gpu_small", None, "gpu_small", None),
        # A ceiling of cloud (no local endpoint can serve) never turns a Private org into a cloud one.
        ("cpu", "cloud", "cpu", None),
        ("gpu_large", "cloud", "gpu_large", None),
        ("cloud", "cpu", "cloud", None),
    ],
)
async def test_the_clamp_only_lowers_a_private_mode_and_never_yields_cloud(
    clock: Clock, stored: str, ceiling: str | None, expected: str, clamped_from: str | None
) -> None:
    resolved = await resolver(FakeConfig(clock, doc(stored)), clock, caps=Caps(ceiling)).resolve(ORG)
    assert (resolved.mode, resolved.clamped_from) == (expected, clamped_from)
    if stored != "cloud":
        assert resolved.private


# --- failures: never toward cloud ----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_switch_to_cpu_then_a_failed_read_is_never_cloud(clock: Clock) -> None:
    config = FakeConfig(clock, doc("cloud"))
    modes = resolver(config, clock)
    assert (await modes.resolve(ORG)).mode == "cloud"
    clock.now += 1
    config.document = doc("cpu")
    config.announce()
    clock.now += 1
    assert (await modes.resolve(ORG)).mode == "cpu"
    clock.now += 1
    config.fail = ConnectionError("kv down")
    resolved = await modes.resolve(ORG)
    assert (resolved.mode, resolved.degraded, resolved.source) == ("cpu", True, "lkg")


@pytest.mark.asyncio
async def test_a_failed_read_with_a_floor_answers_the_floor(clock: Clock) -> None:
    config = FakeConfig(clock, None)
    config.fail = ConnectionError("kv down")
    resolved = await resolver(config, clock, env_mode="gpu_large").resolve(ORG)
    assert (resolved.mode, resolved.degraded, resolved.source) == ("gpu_large", True, "env")


@pytest.mark.asyncio
async def test_a_failed_read_with_nothing_known_refuses(clock: Clock) -> None:
    config = FakeConfig(clock, None)
    config.fail = ConnectionError("kv down")
    with pytest.raises(AiModeUnavailable) as caught:
        await resolver(config, clock).resolve(ORG)
    assert caught.value.kind == "transient"
    assert isinstance(caught.value.__cause__, ConnectionError)


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", [[], [{"aiMode": {"mode": "cpu"}}], "cpu", 7])
async def test_a_document_that_is_not_an_object_is_a_failed_read_never_nothing_saved(clock: Clock, stored: object) -> None:
    with pytest.raises(AiModeUnavailable) as caught:
        await resolver(FakeConfig(clock, stored), clock).resolve(ORG)  # type: ignore[arg-type]
    assert caught.value.kind == "transient"
    config = FakeConfig(clock, doc("gpu_small"))
    modes = resolver(config, clock)
    await modes.resolve(ORG)
    clock.now += 1
    config.document = stored  # type: ignore[assignment]
    resolved = await modes.resolve(ORG)
    assert (resolved.mode, resolved.degraded) == ("gpu_small", True)


@pytest.mark.asyncio
async def test_reads_finishing_out_of_order_never_install_the_older_value(clock: Clock) -> None:
    config = FakeConfig(clock, doc("cpu"))
    modes = resolver(config, clock)
    # Read A starts first and sees the old (cloud) document, but finishes last.
    config.document, config.gate = doc("cloud"), asyncio.Event()
    gate = config.gate
    slow = asyncio.ensure_future(modes.resolve(ORG))
    await config.held.wait()
    clock.now += 1
    config.document = doc("cpu")
    assert (await modes.resolve(ORG)).mode == "cpu"  # read B, started later, finishes first
    gate.set()
    await slow
    clock.now += 1
    config.fail = ConnectionError("kv down")
    assert (await modes.resolve(ORG)).mode == "cpu"


@pytest.mark.asyncio
async def test_a_read_started_before_an_invalidation_is_not_used_as_an_observation(clock: Clock) -> None:
    config = FakeConfig(clock, doc("cloud"))
    modes = resolver(config, clock)
    config.gate = asyncio.Event()
    gate = config.gate
    in_flight = asyncio.ensure_future(modes.resolve(ORG))
    await config.held.wait()
    clock.now += 1
    config.document = doc("cpu")
    config.announce()  # the PUT lands while the read that saw cloud is still in flight
    gate.set()
    assert (await in_flight).mode == "cloud"  # that caller gets what it read...
    clock.now += 1
    config.fail = ConnectionError("kv down")
    # ...but it is not an observation: a cloud org never observed after the change has nothing to fall back to.
    with pytest.raises(AiModeUnavailable):
        await modes.resolve(ORG)


@pytest.mark.asyncio
async def test_a_stale_read_finishing_late_never_replaces_the_orgs_private_mode(clock: Clock) -> None:
    """An org on gpu_large briefly switched to cloud and back. A read that saw the brief cloud and finished after the
    switch back is not an observation: a failed read then answers a Private mode, never cloud. The gpu_large
    observation predates both announced changes, so it is the strictest one, not gpu_large."""
    config = FakeConfig(clock, doc("gpu_large"))
    modes = resolver(config, clock)
    assert (await modes.resolve(ORG)).mode == "gpu_large"
    clock.now += 1
    config.document = doc("cloud")
    config.announce()
    clock.now += 1
    config.gate = asyncio.Event()
    gate = config.gate
    in_flight = asyncio.ensure_future(modes.resolve(ORG))
    await config.held.wait()
    clock.now += 1
    config.document = doc("gpu_large")
    config.announce()
    gate.set()
    assert (await in_flight).mode == "cloud"
    clock.now += 1
    config.fail = ConnectionError("kv down")
    resolved = await modes.resolve(ORG)
    assert (resolved.mode, resolved.degraded) == ("cpu", True)


@pytest.mark.asyncio
async def test_a_failed_read_after_an_announced_change_never_answers_the_replaced_private_mode(clock: Clock) -> None:
    """The org was gpu_large with web search on, then saved gpu_small: the gpu_large observation predates the change,
    so a failed read answers the strictest Private mode with no overrides, not the replaced policy."""
    config = FakeConfig(clock, doc("gpu_large", webSearch=True))
    modes = resolver(config, clock)
    assert (await modes.resolve(ORG)).mode == "gpu_large"
    clock.now += 1
    config.document = doc("gpu_small")
    config.announce()
    clock.now += 1
    config.fail = ConnectionError("kv down")
    resolved = await modes.resolve(ORG)
    assert (resolved.mode, resolved.degraded, resolved.source) == ("cpu", True, "lkg")
    assert resolved.policy.web_search_default is False


@pytest.mark.asyncio
async def test_clear_all_also_invalidates_observations(clock: Clock) -> None:
    config = FakeConfig(clock, doc("cloud"))
    modes = resolver(config, clock)
    await modes.resolve(ORG)
    clock.now += 1
    config.announce("__CLEAR_ALL__")
    config.fail = ConnectionError("kv down")
    with pytest.raises(AiModeUnavailable):
        await modes.resolve(ORG)


@pytest.mark.asyncio
async def test_without_a_delivering_change_feed_reads_are_fresher_and_cloud_is_never_a_fallback(clock: Clock) -> None:
    config = FakeConfig(clock, doc("cloud"), feed_live=False)
    modes = resolver(config, clock)
    assert (await modes.resolve(ORG)).mode == "cloud"
    assert config.max_ages == [MAX_AGE_WITHOUT_CHANGE_FEED_S]
    clock.now += 1
    config.fail = ConnectionError("kv down")
    with pytest.raises(AiModeUnavailable):
        await modes.resolve(ORG)


@pytest.mark.asyncio
async def test_a_delivering_change_feed_reads_with_the_longer_bound(clock: Clock) -> None:
    config = FakeConfig(clock, doc("cloud"))
    await resolver(config, clock).resolve(ORG)
    assert config.max_ages == [MAX_AGE_WITH_CHANGE_FEED_S]


@pytest.mark.asyncio
async def test_a_change_feed_silent_for_too_long_counts_as_dead(clock: Clock) -> None:
    config = FakeConfig(clock, doc("cloud"))
    seen = clock.now
    config.change_feed_seen_at = lambda: seen  # type: ignore[method-assign]
    modes = resolver(config, clock)
    await modes.resolve(ORG)
    clock.now += CHANGE_FEED_LIVE_WITHIN_S + 1
    config.fail = ConnectionError("kv down")
    with pytest.raises(AiModeUnavailable):
        await modes.resolve(ORG)


@pytest.mark.asyncio
@pytest.mark.parametrize(("fails_at", "cloud"), [(29.0, True), (31.0, False)])
async def test_the_change_feed_is_judged_live_when_the_read_fails_not_when_it_began(
    clock: Clock, fails_at: float, cloud: bool
) -> None:
    """The feed last delivered with the cloud observation; the resolve begins 29 s later, while it still counts as
    live, and its read fails at ``fails_at``: past 30 s the feed is dead, and cloud is no longer a fallback."""
    config = FakeConfig(clock, doc("cloud"))
    seen = clock.now
    config.change_feed_seen_at = lambda: seen  # type: ignore[method-assign]
    modes = resolver(config, clock)
    assert (await modes.resolve(ORG)).mode == "cloud"
    clock.now = seen + 29
    config.fail, config.gate = ConnectionError("kv down"), asyncio.Event()
    gate = config.gate
    in_flight = asyncio.ensure_future(modes.resolve(ORG))
    await config.held.wait()
    clock.now = seen + fails_at
    gate.set()
    if cloud:
        assert ((await in_flight).mode, (await in_flight).degraded) == ("cloud", True)
    else:
        with pytest.raises(AiModeUnavailable):
            await in_flight


@pytest.mark.asyncio
async def test_a_cloud_org_that_once_was_cpu_stays_cloud_on_a_blip_with_a_fresh_valid_observation(clock: Clock) -> None:
    config = FakeConfig(clock, doc("cpu"))
    modes = resolver(config, clock)
    assert (await modes.resolve(ORG)).mode == "cpu"
    clock.now += 1
    config.document = doc("cloud")
    config.announce()
    clock.now += 1
    assert (await modes.resolve(ORG)).mode == "cloud"
    clock.now += 5
    config.fail = ConnectionError("kv down")
    resolved = await modes.resolve(ORG)
    assert (resolved.mode, resolved.degraded) == ("cloud", True)


@pytest.mark.asyncio
async def test_a_cloud_observation_too_old_falls_to_the_strictest_private_mode_if_ever_private(clock: Clock) -> None:
    config = FakeConfig(clock, doc("gpu_large"))
    modes = resolver(config, clock)
    await modes.resolve(ORG)
    clock.now += 1
    config.document = doc("cloud")
    config.announce()
    clock.now += 1
    await modes.resolve(ORG)
    clock.now += CLOUD_FALLBACK_MAX_AGE_S + 1
    config.fail = ConnectionError("kv down")
    resolved = await modes.resolve(ORG)
    assert (resolved.mode, resolved.degraded) == ("cpu", True)


@pytest.mark.asyncio
async def test_a_cloud_org_never_private_with_an_old_observation_is_refused(clock: Clock) -> None:
    config = FakeConfig(clock, doc("cloud"))
    modes = resolver(config, clock)
    await modes.resolve(ORG)
    clock.now += CLOUD_FALLBACK_MAX_AGE_S + 1
    config.fail = ConnectionError("kv down")
    with pytest.raises(AiModeUnavailable):
        await modes.resolve(ORG)


@pytest.mark.asyncio
async def test_orgs_do_not_share_observations(clock: Clock) -> None:
    config = FakeConfig(clock, doc("cpu"))
    modes = resolver(config, clock)
    await modes.resolve(ORG)
    config.fail = ConnectionError("kv down")
    with pytest.raises(AiModeUnavailable):
        await modes.resolve("org-2")


@pytest.mark.asyncio
async def test_a_heartbeat_is_published_at_most_every_ten_seconds(clock: Clock) -> None:
    config = FakeConfig(clock, doc("cloud"))
    modes = resolver(config, clock)
    for _ in range(5):
        await modes.resolve(ORG)
    clock.now += 11
    await modes.resolve(ORG)
    assert config.heartbeats == 2


# --- the real ConfigurationService cache under the resolver ---------------------------------------------------------


def _config_service(store: AsyncMock) -> ConfigurationService:
    with (
        patch("app.config.configuration_service.os.getenv") as getenv,
        patch("app.config.configuration_service.EncryptionService.get_instance") as enc,
    ):
        getenv.side_effect = lambda key, default=None: {"SECRET_KEY": "test-secret", "KV_STORE_TYPE": "redis"}.get(
            key, default
        )
        enc.return_value = MagicMock()
        from app.config.configuration_service import ConfigurationService

        with patch.object(ConfigurationService, "_start_watch"):
            return ConfigurationService(logger=logging.getLogger("test-ai-mode"), key_value_store=store)


@pytest.mark.asyncio
async def test_a_slow_read_across_a_switch_to_cpu_never_makes_later_resolves_cloud(clock: Clock) -> None:
    """The base cache case: a read that started before the PUT and finished after it must not re-cache cloud, or
    every resolve for the next 30 s (and a fallback after it) would answer cloud for a cpu org."""
    stored = {"value": doc("cloud")}
    release = asyncio.Event()
    started = asyncio.Event()
    slow_reads = {"left": 1}

    async def get_key(key: str, **_: object) -> object:
        value = stored["value"]
        if slow_reads["left"]:
            slow_reads["left"] -= 1
            started.set()
            await release.wait()
        return value

    store = AsyncMock()
    store.get_key = get_key
    service = _config_service(store)
    service._change_seen_at = None
    modes = AiModeResolver(service, env_mode=None, clock=clock)
    in_flight = asyncio.ensure_future(modes.resolve(ORG))
    await started.wait()
    clock.now += 1
    stored["value"] = doc("cpu")
    service._invalidation_callback(AI_MODELS)
    release.set()
    assert (await in_flight).mode == "cloud"
    for step in (4, 26):
        clock.now += step
        assert (await modes.resolve(ORG)).mode == "cpu"
    clock.now += 25
    store.get_key = AsyncMock(side_effect=ConnectionError("kv down"))
    service._invalidation_callback(AI_MODELS)  # drop the cached cpu so the read reaches the failing store
    resolved = await modes.resolve(ORG)
    assert resolved.mode == "cpu" and resolved.degraded


def test_the_contract_cloud_policy_is_what_cloud_resolves_to() -> None:
    contract = load_contract()
    assert contract.policy("cloud").locality == "any"


@pytest.mark.asyncio
async def test_a_heartbeat_that_hangs_or_fails_never_fails_the_resolve(clock: Clock) -> None:
    config = FakeConfig(clock, doc("cpu"))

    async def hangs() -> None:
        await asyncio.Event().wait()

    config.publish_change_heartbeat = hangs  # type: ignore[method-assign]
    modes = resolver(config, clock)
    with patch("app.ai_mode.resolver.HEARTBEAT_TIMEOUT_S", 0):
        assert (await modes.resolve(ORG)).mode == "cpu"

    async def fails() -> None:
        raise ConnectionError("down")

    config.publish_change_heartbeat = fails  # type: ignore[method-assign]
    clock.now += 11
    assert (await modes.resolve(ORG)).mode == "cpu"


class CachingConfig(FakeConfig):
    """``FakeConfig`` with the configuration service's cache: a read within its max age answers the copy fetched
    earlier, and ``cached_at`` says when that copy was fetched."""

    def __init__(self, clock: Clock, document: dict[str, Any] | None = None, **kwargs: Any) -> None:  # noqa: ANN401
        super().__init__(clock, document, **kwargs)
        self.fetched: tuple[float, dict[str, Any] | None] | None = None

    async def get_config(self, key: str, **kwargs: object) -> object:
        max_age = kwargs.get("max_age_seconds")
        if self.fetched is not None and isinstance(max_age, float) and self.clock.now - self.fetched[0] <= max_age:
            return self.fetched[1]
        document = await super().get_config(key, **kwargs)
        self.fetched = (self.clock.now, document)  # type: ignore[assignment]
        return document

    def cached_at(self, key: str) -> float | None:
        # The one document under whatever prefix the edition reads it; nothing else is cached.
        return self.fetched[0] if key.endswith(AI_MODELS) and self.fetched is not None else None


async def test_a_cloud_reading_expires_with_the_document_it_came_from(clock: Clock) -> None:
    """No live change feed (documents kept 5 s). A cloud document fetched at 0 s is a cache hit at 4 s; the admin
    switches at 5 s without an announcement. At 6 s the blocking path must not still read cloud."""
    config = CachingConfig(clock, doc("cloud"), feed_live=False)
    modes = resolver(config, clock)
    start = clock.now
    assert not (await modes.resolve(ORG)).private
    clock.now = start + 4
    assert not (await modes.resolve(ORG)).private  # the copy fetched at 0 s
    config.document = doc("cpu")
    clock.now = start + 6
    assert modes.last_private(ORG) is None
    assert (await modes.resolve(ORG)).private
    assert modes.last_private(ORG) is True


async def test_the_age_kept_is_the_one_the_edition_reports_for_the_org_resolved(
    clock: Clock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An edition that keeps a document per org knows the age of the one it read for this org, not of another's."""
    from app import edition_services

    config = CachingConfig(clock, doc("cloud"), feed_live=False)
    modes = resolver(config, clock)
    start = clock.now
    ages = AsyncMock(return_value=start - 4)
    monkeypatch.setattr(edition_services, "effective_ai_models_cached_at", ages)

    assert not (await modes.resolve("org-2")).private

    ages.assert_awaited_once_with(config, "org-2")
    clock.now = start + 1.5
    assert modes.last_private("org-2") is None


async def test_a_reading_of_unknown_age_is_read_again_before_a_blocking_send(clock: Clock) -> None:
    """A configuration service that does not say when it fetched the document: its copy may be as old as allowed."""
    modes = resolver(FakeConfig(clock, doc("cloud"), feed_live=False), clock)
    assert not (await modes.resolve(ORG)).private
    clock.now += 0.5
    assert modes.last_private(ORG) is None
