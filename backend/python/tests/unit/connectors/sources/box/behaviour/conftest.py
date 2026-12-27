"""Fixtures for the Box connector behaviour tests (fakes live in box_behaviour_fakes)."""

from types import SimpleNamespace

import pytest
from box_behaviour_fakes import (
    FakeBoxApi,
    FakeBoxRecordsDb,
    FakeCheckpointStore,
    VirtualClock,
)
from box_sdk_gen.networking import box_network_client

from app.connectors.sources.box import governor
from app.sources.client.box import box as box_client


@pytest.fixture
def box_api(monkeypatch: pytest.MonkeyPatch) -> FakeBoxApi:
    """Every Box SDK client built during the test talks to this fake instead of the network.

    The client's own requests session stays real; the fake takes the place of the pooled adapter it mounts.
    """
    api = FakeBoxApi()

    def adapter(**pool: int) -> FakeBoxApi:
        api.pool_settings.append(pool)
        return api

    monkeypatch.setattr(box_client, "HTTPAdapter", adapter)
    return api


@pytest.fixture(autouse=True)
def governor_clock(monkeypatch: pytest.MonkeyPatch) -> VirtualClock:
    """Every governor built during the test runs on this clock: its waits take no real time, and a pause or backoff
    lasts exactly its Retry-After or backoff step (no jitter), so tests can assert them."""
    clock = VirtualClock()
    monkeypatch.setattr(governor, "default_clock", lambda: clock)
    monkeypatch.setattr(governor, "PAUSE_JITTER", 0.0)
    monkeypatch.setattr(governor, "BACKOFF_JITTER", 0.0)
    return clock


@pytest.fixture(autouse=True)
def sdk_sleeps(monkeypatch: pytest.MonkeyPatch, governor_clock: VirtualClock) -> list[float]:
    """Retry waits are recorded instead of slept, so retries stay fast and assertable: the SDK's (in its
    thread) and the governor's (on the event loop, for 429 and 5xx; its pacing is not recorded)."""
    slept: list[float] = []

    async def wait(clock: object, seconds: float, why: str) -> None:
        if why != "pace":
            slept.append(round(seconds, 6))
        await clock.sleep(seconds)  # type: ignore[attr-defined]

    monkeypatch.setattr(box_network_client, "time", SimpleNamespace(sleep=slept.append))
    monkeypatch.setattr(governor, "_sleep", wait)
    return slept


@pytest.fixture
def db() -> FakeBoxRecordsDb:
    return FakeBoxRecordsDb()


@pytest.fixture
def checkpoints() -> FakeCheckpointStore:
    return FakeCheckpointStore()
