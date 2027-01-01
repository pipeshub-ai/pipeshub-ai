"""CH-16: a sandbox provider that is slow or erroring on create is retried with backoff, then the next provider the
deployment configured serves the run; a refusal is never retried; each sandbox goes back to the provider that made it.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from typing import TYPE_CHECKING

import pytest

from harness_core.sandbox.errors import (
    BrokerUnavailable,
    ImageNotAllowed,
    SandboxReleaseIncomplete,
)
from harness_core.sandbox.failover import (
    CREATE_BACKOFF_S,
    FailoverSandboxBroker,
    SandboxProvider,
)
from harness_core.sandbox.types import BrokerHealth, LeaseRef, RuntimeMode
from harness_core.testing.clock import ManualClock
from harness_core.testing.sandbox import (
    FakeContractEnv,
    FakeEgressContractEnv,
    FakeSandboxBroker,
    SandboxBrokerContract,
)
from tests.support.log_capture import logged_line

if TYPE_CHECKING:
    from harness_core.sandbox.types import SandboxSpec
    from harness_core.testing.sandbox.fake import FakeSandboxHandle

LEASE = LeaseRef("worker-1", 1)


class _Flaky(FakeSandboxBroker):
    """A provider whose first ``failures`` creates fail as an outage, or whose creates all refuse with ``refusal``."""

    def __init__(self, clock: ManualClock, *, failures: int = 0, refusal: Exception | None = None) -> None:
        super().__init__(clock=clock)
        self.failures = failures
        self.refusal = refusal
        self.creates = 0
        self.healthy = True

    async def acquire(self, spec: SandboxSpec, *, lease: LeaseRef, idempotency_key: str) -> FakeSandboxHandle:
        self.creates += 1
        if self.refusal is not None:
            raise self.refusal
        if self.failures > 0:
            self.failures -= 1
            raise BrokerUnavailable("provider answered 503")
        return await super().acquire(spec, lease=lease, idempotency_key=idempotency_key)

    async def health(self) -> BrokerHealth:
        if not self.healthy:
            raise BrokerUnavailable("provider unreachable")
        return await super().health()


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
def env(clock: ManualClock) -> FakeContractEnv:
    return FakeContractEnv(clock)


def _failover(*brokers: FakeSandboxBroker, slept: list[float]) -> FailoverSandboxBroker:
    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    return FailoverSandboxBroker(
        [SandboxProvider(f"p{i}", b) for i, b in enumerate(brokers)], sleep=sleep
    )


async def test_ch16_a_create_that_errors_is_retried_with_backoff_on_the_same_provider(
    clock: ManualClock, env: FakeContractEnv
) -> None:
    primary, slept = _Flaky(clock, failures=2), []
    broker = _failover(primary, slept=slept)
    handle = await broker.acquire(env.spec(), lease=LEASE, idempotency_key="k1")
    assert primary.creates == 3 and slept == list(CREATE_BACKOFF_S)
    assert handle.id in primary.sandboxes


async def test_ch16_a_provider_that_stays_down_fails_over_to_the_next_one(
    clock: ManualClock, env: FakeContractEnv
) -> None:
    primary, fallback, slept = _Flaky(clock, failures=99), _Flaky(clock), []
    broker = _failover(primary, fallback, slept=slept)
    handle = await broker.acquire(env.spec(), lease=LEASE, idempotency_key="k1")
    assert primary.creates == len(CREATE_BACKOFF_S) + 1 and fallback.creates == 1
    assert handle.id in fallback.sandboxes and handle.id not in primary.sandboxes
    await broker.release(handle)
    assert handle.id not in fallback.sandboxes


async def test_ch16_every_provider_down_is_an_outage_the_run_waits_out(
    clock: ManualClock, env: FakeContractEnv
) -> None:
    broker = _failover(_Flaky(clock, failures=99), _Flaky(clock, failures=99), slept=[])
    with pytest.raises(BrokerUnavailable):
        await broker.acquire(env.spec(), lease=LEASE, idempotency_key="k1")


async def test_ch16_a_refusal_is_raised_at_once_and_never_tried_elsewhere(
    clock: ManualClock, env: FakeContractEnv
) -> None:
    primary = _Flaky(clock, refusal=ImageNotAllowed("not on the allowlist", reason="image_not_allowed"))
    fallback, slept = _Flaky(clock), []
    broker = _failover(primary, fallback, slept=slept)
    with pytest.raises(ImageNotAllowed):
        await broker.acquire(env.spec(), lease=LEASE, idempotency_key="k1")
    assert (primary.creates, fallback.creates, slept) == (1, 0, [])


async def test_ch16_a_kept_sandbox_with_unsaved_changes_is_retried_on_its_provider_never_failed_over(
    clock: ManualClock, env: FakeContractEnv
) -> None:
    """A provider that keeps a sandbox whose changes it could not copy out yet: a sandbox elsewhere would start without
    them, so the create is retried there with the backoff and then raised, and the next provider is never asked."""
    primary = _Flaky(clock, refusal=SandboxReleaseIncomplete("sandbox kept: changes not copied out yet"))
    fallback, slept = _Flaky(clock), []
    broker = _failover(primary, fallback, slept=slept)
    with pytest.raises(SandboxReleaseIncomplete):
        await broker.acquire(env.spec(), lease=LEASE, idempotency_key="k1")
    assert (primary.creates, fallback.creates, slept) == (len(CREATE_BACKOFF_S) + 1, 0, list(CREATE_BACKOFF_S))


async def test_ch16_a_retried_create_is_one_sandbox_and_health_reports_the_providers_that_answer(
    clock: ManualClock, env: FakeContractEnv
) -> None:
    primary, fallback = _Flaky(clock), _Flaky(clock)
    broker = _failover(primary, fallback, slept=[])
    first = await broker.acquire(env.spec(), lease=LEASE, idempotency_key="k1")
    again = await broker.acquire(env.spec(), lease=LEASE, idempotency_key="k1")
    assert first.id == again.id and len(primary.sandboxes) == 1
    primary.healthy = False
    health = await broker.health()
    assert health.ok and health.modes == fallback.modes()


class _Late(FakeSandboxBroker):
    """A provider whose health answers a few loop turns after the others'."""

    async def health(self) -> BrokerHealth:
        for _ in range(5):
            await asyncio.sleep(0)
        return await super().health()


async def test_ch16_health_for_a_mode_waits_past_an_ok_provider_without_it(clock: ManualClock) -> None:
    """A docker-only provider answering ok first does not end a gvisor probe: the later gvisor provider is heard."""
    broker = _failover(FakeSandboxBroker(clock=clock), _Late(clock=clock, modes=frozenset({RuntimeMode.GVISOR})), slept=[])
    assert RuntimeMode.GVISOR in (await broker.health(required_mode=RuntimeMode.GVISOR)).modes


async def test_ch16_health_without_a_mode_hears_every_provider_so_a_new_runtime_is_found(clock: ManualClock) -> None:
    """The controller's turn check asks no mode: a fast docker-only provider does not cut off the later gvisor one."""
    broker = _failover(FakeSandboxBroker(clock=clock), _Late(clock=clock, modes=frozenset({RuntimeMode.GVISOR})), slept=[])
    assert RuntimeMode.GVISOR in (await broker.health()).modes


class _Tagged(FakeSandboxBroker):
    """A provider whose health detail names it, answering after ``turns`` loop turns."""

    def __init__(self, clock: ManualClock, tag: str, *, turns: int = 0) -> None:
        super().__init__(clock=clock)
        self.tag, self.turns = tag, turns

    async def health(self) -> BrokerHealth:
        for _ in range(self.turns):
            await asyncio.sleep(0)
        return dataclasses.replace(await super().health(), detail={"provider": self.tag})


async def test_ch16_health_detail_is_the_primarys_even_when_the_fallback_answers_first(clock: ManualClock) -> None:
    """Image digests in the detail are the primary's (the provider acquire tries first), not the quickest answer's."""
    broker = _failover(_Tagged(clock, "primary", turns=5), _Tagged(clock, "fallback"), slept=[])
    assert (await broker.health()).detail == {"provider": "primary"}


async def test_ch16_health_detail_skips_a_primary_that_is_down(clock: ManualClock) -> None:
    primary, fallback = _Flaky(clock), _Tagged(clock, "fallback", turns=5)
    primary.healthy = False
    assert (await _failover(primary, fallback, slept=[]).health()).detail == {"provider": "fallback"}


@pytest.mark.parametrize(
    ("cause", "said"),
    [(ConnectionRefusedError("host"), " causeType=ConnectionRefusedError "), (TimeoutError(), " causeType=TimeoutError ")],
)
async def test_ch16_a_provider_whose_health_fails_is_logged_with_what_it_failed_from(
    clock: ManualClock, caplog: pytest.LogCaptureFixture, cause: Exception, said: str
) -> None:
    primary = _Flaky(clock)

    async def unreachable() -> BrokerHealth:
        raise BrokerUnavailable("broker unreachable") from cause

    primary.health = unreachable  # type: ignore[method-assign]
    assert (await _failover(primary, _Flaky(clock), slept=[]).health()).ok
    logged_line(caplog.records, logging.WARNING, "sandbox.health_unavailable", said, "errorType=BrokerUnavailable")


class TestFailoverSandboxBroker(SandboxBrokerContract):
    """SB-1..SB-30 through the failover broker over the in-memory one: a provider wrapped in it is still a broker."""

    @pytest.fixture
    def broker(self, clock: ManualClock) -> FailoverSandboxBroker:
        return FailoverSandboxBroker([SandboxProvider("fake", FakeSandboxBroker(clock=clock))])

    @pytest.fixture
    def sandbox_env(self, clock: ManualClock) -> FakeContractEnv:
        return FakeContractEnv(clock)

    @pytest.fixture
    def egress_env(self, clock: ManualClock) -> FakeEgressContractEnv:
        return FakeEgressContractEnv(clock)

    @pytest.fixture
    def egress_broker(self, clock: ManualClock, egress_env: FakeEgressContractEnv) -> FailoverSandboxBroker:
        fake = FakeSandboxBroker(clock=clock, egress_proxy=egress_env.proxy)
        return FailoverSandboxBroker([SandboxProvider("fake", fake)])
