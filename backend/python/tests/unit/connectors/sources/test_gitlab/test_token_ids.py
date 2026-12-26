"""The GitLab ids a connector's token signed in as, kept with their addresses in the KV config.

The config is the real in-memory key-value store behind the ``ConfigurationService`` calls the module makes. The fake
compares the stored value itself, as ``compare_and_set_config`` does, so it does not depend on what a store's own
compare-and-set takes as its expected value.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest

from app.config.providers.in_memory_store import InMemoryKeyValueStore
from app.connectors.sources.gitlab import token_ids
from app.connectors.sources.gitlab.token_ids import (
    TOKEN_IDS_KEY,
    read_token_ids,
    remember_token_id,
)
from tests.support.log_capture import assert_not_logged, failure_line, logged_line

CONNECTOR = "conn-1"
KEY = f"{TOKEN_IDS_KEY.format(connector_id=CONNECTOR)}7"
LOG = logging.getLogger("tests.gitlab.token_ids")


class StoreConfig:
    """The ``ConfigurationService`` calls the module makes, over an in-memory store. ``rival`` values are written by
    another process between this one's read and its compare-and-set; ``failing`` keys cannot be read."""

    def __init__(self) -> None:
        self.store: InMemoryKeyValueStore[Any] = InMemoryKeyValueStore(LOG)
        self.rival: list[Any] = []
        self.failing: set[str] = set()
        self.swaps = 0

    async def get_config(self, key: str, *, use_cache: bool = True, raise_on_error: bool = False) -> Any:  # noqa: ANN401
        assert use_cache is False and raise_on_error is True, "a read-modify-write reads the store, loudly"
        if key in self.failing:
            raise ConnectionError("config store unavailable")
        return await self.store.get_key(key)

    async def compare_and_set_config(self, key: str, expected: Any, new: Any) -> bool:  # noqa: ANN401
        self.swaps += 1
        if self.rival:
            await self.store.create_key(key, self.rival.pop(0))
        if await self.store.get_key(key) != expected:
            return False
        return await self.store.create_key(key, new)

    async def list_keys_in_directory(self, directory: str) -> list[str]:
        return await self.store.list_keys_in_directory(directory)


@pytest.fixture
def config() -> StoreConfig:
    return StoreConfig()


@pytest.fixture(autouse=True)
def pauses(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The pauses a writer asks for between attempts, which a test does not wait for."""
    seen: list[float] = []

    async def record(seconds: float) -> None:
        seen.append(seconds)

    monkeypatch.setattr(token_ids.asyncio, "sleep", record)
    return seen


async def test_the_first_write_keeps_the_folded_addresses(config: StoreConfig) -> None:
    await remember_token_id(config, LOG, CONNECTOR, "7", [" Alice@Example.com ", None, "", "alice@example.com"])

    assert await config.store.get_key(KEY) == ["alice@example.com"]
    assert await read_token_ids(config, CONNECTOR) == {"7": {"alice@example.com"}}


async def test_new_addresses_are_merged_with_the_stored_ones(config: StoreConfig) -> None:
    await config.store.create_key(KEY, ["alice@example.com"])

    await remember_token_id(config, LOG, CONNECTOR, "7", ["alice@corp.example"])

    assert await config.store.get_key(KEY) == ["alice@corp.example", "alice@example.com"]


async def test_a_value_kept_before_addresses_were_names_no_address(config: StoreConfig) -> None:
    await config.store.create_key(KEY, True)

    assert await read_token_ids(config, CONNECTOR) == {"7": set()}

    await remember_token_id(config, LOG, CONNECTOR, "7", ["alice@example.com"])
    assert await config.store.get_key(KEY) == ["alice@example.com"]


async def test_a_write_lost_to_another_run_keeps_both_runs_addresses(config: StoreConfig) -> None:
    await config.store.create_key(KEY, ["alice@example.com"])
    config.rival = [["alice@example.com", "alice@other.example"]]

    await remember_token_id(config, LOG, CONNECTOR, "7", ["alice@corp.example"])

    assert await config.store.get_key(KEY) == ["alice@corp.example", "alice@example.com", "alice@other.example"]
    assert config.swaps == 2, "the lost write is read and merged again"


async def test_a_write_lost_every_time_is_logged_and_does_not_raise(config: StoreConfig,
                                                                     caplog: pytest.LogCaptureFixture) -> None:
    config.rival = [[f"rival{n}@example.com"] for n in range(5)]

    with caplog.at_level(logging.WARNING, logger=LOG.name):
        await remember_token_id(config, LOG, CONNECTOR, "7", ["alice@example.com"])

    assert config.swaps == token_ids._ATTEMPTS
    assert "alice@example.com" not in (await config.store.get_key(KEY) or [])
    line = logged_line(caplog.records, logging.WARNING, "gitlab.token_ids.remember_failed")
    assert (line.connector_id, line.outcome) == (CONNECTOR, "contention")
    assert_not_logged(caplog.records, "alice", "rival0")


async def test_a_writer_that_keeps_losing_waits_a_growing_random_pause_between_attempts(
        config: StoreConfig, pauses: list[float], monkeypatch: pytest.MonkeyPatch) -> None:
    config.rival = [[f"rival{n}@example.com"] for n in range(token_ids._ATTEMPTS)]
    ranges: list[tuple[float, float]] = []
    monkeypatch.setattr(token_ids.random, "uniform", lambda lo, hi: ranges.append((lo, hi)) or hi)

    assert await remember_token_id(config, LOG, CONNECTOR, "7", ["alice@example.com"]) is False

    bounds = [token_ids._PAUSE * 2 ** attempt for attempt in range(1, token_ids._ATTEMPTS)]
    assert ranges == [(0, bound) for bound in bounds], "a random part of a bound that doubles up to the last attempt"
    assert pauses == bounds, "no pause before the first attempt"


async def test_a_write_lost_several_times_still_lands_and_a_clean_write_never_waits(
        config: StoreConfig, pauses: list[float]) -> None:
    config.rival = [[f"rival{n}@example.com"] for n in range(3)]

    assert await remember_token_id(config, LOG, CONNECTOR, "7", ["alice@example.com"]) is True
    assert "alice@example.com" in await config.store.get_key(KEY)
    assert len(pauses) == 3

    pauses.clear()
    assert await remember_token_id(config, LOG, CONNECTOR, "8", ["bob@example.com"]) is True
    assert pauses == []


async def test_an_unreadable_store_is_logged_and_does_not_raise(config: StoreConfig,
                                                                caplog: pytest.LogCaptureFixture) -> None:
    config.failing.add(KEY)

    with caplog.at_level(logging.WARNING, logger=LOG.name):
        await remember_token_id(config, LOG, CONNECTOR, "7", ["alice@example.com"])

    assert config.swaps == 0
    fields = failure_line(caplog.records, "gitlab.token_ids.remember_failed", "unavailable", logging.WARNING,
                          "alice", "config store unavailable")
    assert (fields["connector_id"], fields["error_type"]) == (CONNECTOR, "ConnectionError")


async def test_a_store_that_fails_once_is_tried_again_and_the_write_lands(config: StoreConfig,
                                                                         pauses: list[float]) -> None:
    config.failing.add(KEY)
    real = config.get_config

    async def fails_once(key: str, **kw: Any) -> Any:  # noqa: ANN401
        try:
            return await real(key, **kw)
        finally:
            config.failing.discard(key)

    config.get_config = fails_once

    assert await remember_token_id(config, LOG, CONNECTOR, "7", ["alice@example.com"]) is True
    assert await read_token_ids(config, CONNECTOR) == {"7": {"alice@example.com"}}
    assert len(pauses) == 1


async def test_an_unchanged_value_is_not_written_again(config: StoreConfig) -> None:
    await config.store.create_key(KEY, ["alice@example.com"])

    await remember_token_id(config, LOG, CONNECTOR, "7", ["ALICE@example.com"])

    assert config.swaps == 0


async def test_an_id_without_addresses_is_still_remembered(config: StoreConfig) -> None:
    await remember_token_id(config, LOG, CONNECTOR, "7")

    assert await read_token_ids(config, CONNECTOR) == {"7": set()}


@pytest.mark.parametrize("gitlab_id", ["", "7/8"])
async def test_a_blank_or_nested_id_is_never_written(config: StoreConfig, gitlab_id: str) -> None:
    await remember_token_id(config, LOG, CONNECTOR, gitlab_id, ["alice@example.com"])

    assert await config.store.list_keys_in_directory(TOKEN_IDS_KEY.format(connector_id=CONNECTOR)) == []


async def test_a_failed_address_read_fails_the_whole_read(config: StoreConfig) -> None:
    await config.store.create_key(KEY, ["alice@example.com"])
    await config.store.create_key(f"{TOKEN_IDS_KEY.format(connector_id=CONNECTOR)}8", ["bob@example.com"])
    config.failing.add(KEY)

    with pytest.raises(ConnectionError):
        await read_token_ids(config, CONNECTOR)


async def test_another_connectors_ids_are_not_read(config: StoreConfig) -> None:
    await config.store.create_key(KEY, ["alice@example.com"])
    await config.store.create_key(f"{TOKEN_IDS_KEY.format(connector_id='conn-2')}9", ["bob@example.com"])

    assert await read_token_ids(config, CONNECTOR) == {"7": {"alice@example.com"}}
