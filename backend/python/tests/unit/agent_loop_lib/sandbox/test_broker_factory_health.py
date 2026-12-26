"""``BrokerCodingSandboxFactory.health_check`` asks the broker instead of always answering available."""

from __future__ import annotations

import asyncio

import pytest

from app.agent_loop_lib.sandbox.coding.factories import broker as broker_factory
from app.agent_loop_lib.sandbox.coding.factories.broker import (
    BrokerCodingSandboxFactory,
    BrokerFactoryConfig,
)
from harness_core.sandbox.types import BrokerHealth, RuntimeMode

SECRET = "http://user:hunter2@broker:8095 refused"


class _Client:
    def __init__(self, answer: BrokerHealth | BaseException | None) -> None:
        self.answer = answer

    async def health(self) -> BrokerHealth:
        if isinstance(self.answer, BaseException):
            raise self.answer
        if self.answer is None:
            await asyncio.sleep(60)
        assert isinstance(self.answer, BrokerHealth)
        return self.answer


def _factory(monkeypatch: pytest.MonkeyPatch, answer: BrokerHealth | BaseException | None, mode: str = "docker") -> BrokerCodingSandboxFactory:
    from app.harness.sandbox import client as client_mod

    async def get() -> _Client:
        return _Client(answer)

    monkeypatch.setattr(client_mod.process_broker_client, "get", get)
    return BrokerCodingSandboxFactory(BrokerFactoryConfig(runtime_mode=mode))


def _health(ok: bool, *modes: RuntimeMode) -> BrokerHealth:
    return BrokerHealth(ok=ok, modes=frozenset(modes))


@pytest.mark.asyncio
async def test_ok_with_mode_is_available(monkeypatch: pytest.MonkeyPatch) -> None:
    health = await _factory(monkeypatch, _health(True, RuntimeMode.DOCKER_HARDENED)).health_check()
    assert health.available


@pytest.mark.asyncio
async def test_ok_without_configured_mode_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    health = await _factory(monkeypatch, _health(True, RuntimeMode.DOCKER_HARDENED), mode="gvisor").health_check()
    assert not health.available
    assert health.reason == "sandbox broker does not offer gvisor"


@pytest.mark.asyncio
async def test_not_ok_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    health = await _factory(monkeypatch, _health(False, RuntimeMode.DOCKER_HARDENED)).health_check()
    assert not health.available
    assert health.reason == "sandbox broker not ready"


@pytest.mark.asyncio
async def test_client_error_is_unavailable_without_exception_text(monkeypatch: pytest.MonkeyPatch) -> None:
    health = await _factory(monkeypatch, ConnectionError(SECRET)).health_check()
    assert not health.available
    assert health.reason == "sandbox broker unreachable"


@pytest.mark.asyncio
async def test_open_error_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.harness.sandbox import client as client_mod

    async def get() -> _Client:
        raise RuntimeError(SECRET)

    monkeypatch.setattr(client_mod.process_broker_client, "get", get)
    health = await BrokerCodingSandboxFactory(BrokerFactoryConfig()).health_check()
    assert not health.available
    assert "hunter2" not in (health.reason or "")


@pytest.mark.asyncio
async def test_hung_broker_times_out_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(broker_factory, "_HEALTH_TIMEOUT_S", 0.05)
    health = await _factory(monkeypatch, None).health_check()
    assert not health.available
    assert health.reason == "sandbox broker unreachable"


@pytest.mark.asyncio
async def test_slow_open_finishes_in_background_and_a_later_probe_is_available(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.harness.sandbox import client as client_mod

    opened = asyncio.Event()
    calls: list[asyncio.Task[object] | None] = []

    async def get() -> _Client:
        calls.append(asyncio.current_task())
        await opened.wait()
        return _Client(_health(True, RuntimeMode.DOCKER_HARDENED))

    monkeypatch.setattr(client_mod.process_broker_client, "get", get)
    monkeypatch.setattr(broker_factory, "_HEALTH_TIMEOUT_S", 0.01)
    factory = BrokerCodingSandboxFactory(BrokerFactoryConfig())
    assert not (await factory.health_check()).available
    first_open = calls[0]
    assert first_open is not None and not first_open.done()  # the probe gave up; the open was not cancelled
    opened.set()
    await first_open
    assert (await factory.health_check()).available
    assert asyncio.all_tasks() == {asyncio.current_task()}


@pytest.mark.asyncio
async def test_slow_open_that_fails_later_leaves_no_unretrieved_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    import gc

    from app.harness.sandbox import client as client_mod

    fail = asyncio.Event()
    calls: list[asyncio.Task[object] | None] = []

    async def get() -> _Client:
        calls.append(asyncio.current_task())
        await fail.wait()
        raise ConnectionError(SECRET)

    loop = asyncio.get_running_loop()
    unhandled: list[dict[str, object]] = []
    loop.set_exception_handler(lambda _loop, context: unhandled.append(context))
    monkeypatch.setattr(client_mod.process_broker_client, "get", get)
    monkeypatch.setattr(broker_factory, "_HEALTH_TIMEOUT_S", 0.01)
    assert not (await BrokerCodingSandboxFactory(BrokerFactoryConfig()).health_check()).available
    fail.set()
    task = calls[0]
    assert task is not None
    await asyncio.wait({task})
    del task
    calls.clear()
    gc.collect()
    loop.set_exception_handler(None)
    assert unhandled == []


@pytest.mark.asyncio
async def test_broker_unavailable_is_one_warning_without_stack(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    from harness_core.sandbox.errors import BrokerUnavailable
    from tests.support.log_capture import failure_line

    with caplog.at_level(logging.DEBUG, logger=broker_factory.logger.name):
        health = await _factory(monkeypatch, BrokerUnavailable(SECRET)).health_check()
    assert not health.available
    fields = failure_line(
        caplog.records, "coding_sandbox.broker_health_failed", "unavailable", logging.WARNING, SECRET, "hunter2",
    )
    assert fields["error_type"] == "BrokerUnavailable"
    assert not any(r.exc_text for r in caplog.records)
