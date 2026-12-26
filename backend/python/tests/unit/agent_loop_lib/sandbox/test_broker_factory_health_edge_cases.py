"""Edge cases of ``BrokerCodingSandboxFactory.health_check`` and the ``run_code`` gate that consumes it."""

from __future__ import annotations

import asyncio
import gc
import logging
import warnings
from types import SimpleNamespace
from typing import Any

import pytest

from app.agent_loop_lib.sandbox.coding.factories import broker as broker_factory
from app.agent_loop_lib.sandbox.coding.factories.broker import (
    BrokerCodingSandboxFactory,
    BrokerFactoryConfig,
)
from app.agent_loop_lib.sandbox.coding.settings import SandboxUnavailableError
from app.agent_loop_lib.sandbox.governor import reset_default_governor
from app.agents.agent_loop import sandbox_bridge
from app.harness.sandbox import client as client_mod
from harness_core.sandbox.errors import BrokerUnavailable
from harness_core.sandbox.failover import FailoverSandboxBroker, SandboxProvider
from harness_core.sandbox.remote import wire
from harness_core.sandbox.types import BrokerHealth, RuntimeMode
from tests.support.log_capture import assert_text_free, failure_line

SECRET = "http://svc:hunter2@sandbox-broker:8095 token=sk-live-abc"
EVENT = "coding_sandbox.broker_health_failed"
LOGGER = broker_factory.__name__


class _Broker:
    """A broker whose ``health`` answers, raises, or hangs on an event; counts calls."""

    def __init__(self, answer: Any) -> None:  # noqa: ANN401
        self.answer = answer
        self.calls = 0
        self.release = asyncio.Event()
        self.cancelled = 0
        self.entered = asyncio.Event()

    async def health(self) -> BrokerHealth:
        self.calls += 1
        self.entered.set()
        if self.answer == "hang":
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.cancelled += 1
                raise
            return BrokerHealth(ok=True, modes=frozenset({RuntimeMode.DOCKER_HARDENED}))
        if isinstance(self.answer, BaseException):
            raise self.answer
        if isinstance(self.answer, dict):
            return wire.HEALTH_BODY.validate_python(self.answer)
        return self.answer


def _use(monkeypatch: pytest.MonkeyPatch, broker: object) -> None:
    async def get() -> object:
        return broker

    monkeypatch.setattr(client_mod.process_broker_client, "get", get)


def _factory(mode: str = "docker") -> BrokerCodingSandboxFactory:
    return BrokerCodingSandboxFactory(BrokerFactoryConfig(runtime_mode=mode))


def _ok(*modes: RuntimeMode, ok: bool = True) -> BrokerHealth:
    return BrokerHealth(ok=ok, modes=frozenset(modes))


class TestWireHealthShapes:
    """Every health answer the broker can give maps to available or unavailable, never an exception."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("body", "available"),
        [
            ({"ok": True, "modes": ["docker"]}, True),
            ({"ok": "false", "modes": ["docker"]}, False),  # lax bool from the wire
            ({"ok": 0, "modes": ["docker"]}, False),
            ({"ok": None, "modes": ["docker"]}, False),
            ({"modes": ["docker"]}, False),  # ok missing
            ({"ok": True}, False),  # modes missing
            ({"ok": True, "modes": None}, False),
            ({"ok": True, "modes": []}, False),
            ({"ok": True, "modes": ["DOCKER"]}, False),  # unknown case → validation error, unavailable
            ({"ok": True, "modes": ["gvisor"]}, False),
            ("not json object", False),
        ],
    )
    async def test_every_wire_health_shape_maps_to_availability(
        self,
        monkeypatch: pytest.MonkeyPatch, body: object, available: bool,
    ) -> None:
        """Every malformed or negative wire health body is unavailable, never an exception out of health_check."""
        _use(monkeypatch, _Broker(body if isinstance(body, dict) else ValueError(body)))
        health = await _factory().health_check()
        assert health.available is available
        assert health.available or health.reason

    @pytest.mark.asyncio
    @pytest.mark.parametrize("modes", [["docker"], {"docker"}, ("docker",), frozenset({RuntimeMode.DOCKER_HARDENED})])
    async def test_the_container_kind_of_modes_does_not_matter(self, monkeypatch: pytest.MonkeyPatch, modes: Any) -> None:  # noqa: ANN401
        """A list, set, tuple or frozenset of plain strings or enums all offer docker."""
        _use(monkeypatch, _Broker(BrokerHealth(ok=True, modes=modes)))
        assert (await _factory().health_check()).available

    @pytest.mark.asyncio
    async def test_the_default_runtime_mode_is_docker(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """With no runtime_mode configured the default (docker) is what must be offered."""
        _use(monkeypatch, _Broker(_ok(RuntimeMode.GVISOR)))
        health = await BrokerCodingSandboxFactory(BrokerFactoryConfig()).health_check()
        assert not health.available
        assert health.reason == "sandbox broker does not offer docker"

    def test_a_runtime_mode_of_none_or_the_wrong_case_is_rejected_at_config(self) -> None:
        """runtime_mode None / 'Docker' / 'microvm' cannot be configured, so health never compares against them."""
        for bad in (None, "Docker", "microvm"):
            with pytest.raises(ValueError):
                BrokerFactoryConfig(runtime_mode=bad)


def _failover(primary: object, fallback: object) -> FailoverSandboxBroker:
    return FailoverSandboxBroker([SandboxProvider("primary", primary), SandboxProvider("fallback", fallback)])  # type: ignore[arg-type]


class TestFailoverHealth:
    """Health through ``FailoverSandboxBroker``: one healthy provider is enough, and providers' answers are not merged."""

    @pytest.mark.asyncio
    async def test_a_refused_primary_with_a_healthy_fallback_is_available(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A refused primary with a healthy fallback still offers run_code."""
        _use(monkeypatch, _failover(_Broker(BrokerUnavailable("refused")), _Broker(_ok(RuntimeMode.DOCKER_HARDENED))))
        assert (await _factory().health_check()).available

    @pytest.mark.asyncio
    async def test_both_providers_down_is_unreachable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Both providers refused: unavailable with the static reason."""
        _use(monkeypatch, _failover(_Broker(BrokerUnavailable(SECRET)), _Broker(BrokerUnavailable(SECRET))))
        health = await _factory().health_check()
        assert (health.available, health.reason) == (False, "sandbox broker unreachable")

    @pytest.mark.asyncio
    async def test_a_hung_primary_does_not_hide_a_healthy_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A hung primary (not refused) does not eat the whole 3 s budget, so a healthy fallback still reads as available."""
        monkeypatch.setattr(broker_factory, "_HEALTH_TIMEOUT_S", 0.05)
        _use(monkeypatch, _failover(_Broker("hang"), _Broker(_ok(RuntimeMode.DOCKER_HARDENED))))
        assert (await _factory().health_check()).available

    @pytest.mark.asyncio
    async def test_a_malformed_primary_body_does_not_hide_a_healthy_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A primary whose health body fails validation (not BrokerUnavailable) does not fail the whole failover probe."""
        _use(monkeypatch, _failover(_Broker({"ok": True, "modes": ["firecracker"]}), _Broker(_ok(RuntimeMode.DOCKER_HARDENED))))
        assert (await _factory().health_check()).available

    @pytest.mark.asyncio
    async def test_ok_and_modes_are_not_merged_across_providers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """gvisor offered only by a not-ok provider, ok only from a docker-only one → not available for gvisor."""
        _use(monkeypatch, _failover(_Broker(_ok(RuntimeMode.GVISOR, ok=False)), _Broker(_ok(RuntimeMode.DOCKER_HARDENED))))
        assert not (await _factory("gvisor").health_check()).available

    @pytest.mark.asyncio
    async def test_a_docker_only_primary_answering_first_does_not_hide_a_gvisor_fallback(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """gvisor runtime: the docker-only primary answers ok first; the probe waits for the gvisor fallback."""
        primary = _Broker(_ok(RuntimeMode.DOCKER_HARDENED))
        fallback = _Broker("hang")

        async def fallback_health() -> BrokerHealth:
            await primary.entered.wait()
            for _ in range(5):  # let failover see the primary's answer before this one
                await asyncio.sleep(0)
            return _ok(RuntimeMode.GVISOR)

        fallback.health = fallback_health  # type: ignore[method-assign]
        _use(monkeypatch, _failover(primary, fallback))
        assert (await _factory("gvisor").health_check()).available

    @pytest.mark.asyncio
    async def test_a_hung_provider_without_the_mode_does_not_hold_the_probe(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """docker runtime: a hung fallback that offers only gvisor is not waited for once the primary offers docker."""
        monkeypatch.setattr(broker_factory, "_HEALTH_TIMEOUT_S", 0.05)
        fallback = _Broker("hang")
        _use(monkeypatch, _failover(_Broker(_ok(RuntimeMode.DOCKER_HARDENED)), fallback))
        assert (await _factory().health_check()).available
        assert fallback.cancelled == 1


class TestProbeTimeoutsAndCancellation:
    """Failed and hung opens, timeouts and cancellation: no stray tasks, and the next probe recovers."""

    @pytest.mark.asyncio
    async def test_a_failed_open_is_unreachable_and_retried_next_time(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A failed open is not cached: once the broker is back the next probe opens and reports available."""
        state = {"up": False}

        async def opener(_cfg: object) -> object:
            if not state["up"]:
                raise ConnectionError(SECRET)
            return _Broker(_ok(RuntimeMode.DOCKER_HARDENED))

        monkeypatch.setattr(client_mod, "open_sandbox_provider", opener)
        monkeypatch.setattr("app.harness.assembly.services.HarnessServices.config_service", lambda self: None)
        pbc = client_mod.ProcessBrokerClient()
        monkeypatch.setattr(client_mod, "process_broker_client", pbc)
        assert not (await _factory().health_check()).available
        state["up"] = True
        assert (await _factory().health_check()).available

    @pytest.mark.asyncio
    async def test_a_hang_past_the_timeout_cancels_the_probe_and_leaves_no_tasks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A hung health GET is cancelled at the bound; no extra task is left pending."""
        monkeypatch.setattr(broker_factory, "_HEALTH_TIMEOUT_S", 0.02)
        broker = _Broker("hang")
        _use(monkeypatch, broker)
        before = asyncio.all_tasks()
        health = await _factory().health_check()
        assert (health.available, health.reason) == (False, "sandbox broker unreachable")
        assert broker.cancelled == 1
        assert asyncio.all_tasks() == before

    @pytest.mark.asyncio
    async def test_a_hung_open_keeps_running_and_a_later_probe_reuses_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A hung open times the probe out but keeps going; once it finishes the next probe is available, one open total."""
        monkeypatch.setattr(broker_factory, "_HEALTH_TIMEOUT_S", 0.02)
        gate = asyncio.Event()
        opens: list[int] = []

        async def opener(_cfg: object) -> object:
            opens.append(1)
            await gate.wait()
            return _Broker(_ok(RuntimeMode.DOCKER_HARDENED))

        monkeypatch.setattr(client_mod, "open_sandbox_provider", opener)
        monkeypatch.setattr("app.harness.assembly.services.HarnessServices.config_service", lambda self: None)
        pbc = client_mod.ProcessBrokerClient()
        monkeypatch.setattr(client_mod, "process_broker_client", pbc)
        for _ in range(3):
            assert not (await _factory().health_check()).available
        gate.set()
        assert (await _factory().health_check()).available
        assert len(opens) == 1

    @pytest.mark.asyncio
    async def test_outer_cancellation_propagates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Cancelling the caller (gate's wait_for, shutdown) raises CancelledError, not a swallowed 'unavailable'."""
        broker = _Broker("hang")
        _use(monkeypatch, broker)
        task = asyncio.create_task(_factory().health_check())
        await broker.entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert broker.cancelled == 1

    @pytest.mark.asyncio
    async def test_a_timeout_during_the_fallback_open_does_not_drop_the_primary(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A probe that gives up while the fallback open hangs does not abandon the opened primary: the open finishes."""
        monkeypatch.setattr(broker_factory, "_HEALTH_TIMEOUT_S", 0.02)
        closed: list[str] = []
        release = asyncio.Event()

        class _Remote(_Broker):
            def __init__(self, name: str) -> None:
                super().__init__(_ok(RuntimeMode.DOCKER_HARDENED))
                self.name = name

            def modes(self) -> frozenset[RuntimeMode]:
                return frozenset({RuntimeMode.DOCKER_HARDENED})

            async def aclose(self) -> None:
                closed.append(self.name)

        async def open_primary(_cfg: object) -> _Remote:
            return _Remote("primary")

        async def endpoint(_cfg: object, _svc: str, key: str = "endpoint", *, raise_on_error: bool) -> str:
            return "http://fallback:1" if key == "fallbackEndpoint" else "http://primary:1"

        async def slow_fallback_open(*_a: object, **_k: object) -> _Remote:
            await release.wait()
            raise BrokerUnavailable(SECRET)

        monkeypatch.setattr(client_mod, "open_broker_client", open_primary)
        monkeypatch.setattr(client_mod, "configured_endpoint", endpoint)
        monkeypatch.setattr(client_mod, "worker_client_auth", lambda _cfg: None)
        monkeypatch.setattr(client_mod.RemoteSandboxBroker, "open", slow_fallback_open)
        monkeypatch.setattr("app.harness.assembly.services.HarnessServices.config_service", lambda self: None)
        pbc = client_mod.ProcessBrokerClient()
        monkeypatch.setattr(client_mod, "process_broker_client", pbc)
        monkeypatch.delenv("SANDBOX_PROVIDER", raising=False)
        assert not (await _factory().health_check()).available
        release.set()
        assert (await _factory().health_check()).available
        assert closed == []
        assert pbc._client is not None

    @pytest.mark.asyncio
    async def test_timed_out_probes_leave_no_pending_task_destroyed_warning(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Timed-out probes leave no 'Task was destroyed but it is pending' after GC."""
        monkeypatch.setattr(broker_factory, "_HEALTH_TIMEOUT_S", 0.01)
        _use(monkeypatch, _Broker("hang"))
        loop = asyncio.get_running_loop()
        seen: list[dict[str, Any]] = []
        loop.set_exception_handler(lambda _l, ctx: seen.append(ctx))
        with warnings.catch_warnings(record=True):
            for _ in range(5):
                await _factory().health_check()
            gc.collect()
            await asyncio.sleep(0)
        loop.set_exception_handler(None)
        assert not seen

    @pytest.mark.asyncio
    async def test_probes_during_a_hung_open_share_it_and_it_drains_after(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """While an open hangs, every probe waits on the one shared open (no get() piles up on the lock); it drains after."""
        monkeypatch.setattr(broker_factory, "_HEALTH_TIMEOUT_S", 0.01)
        gate = asyncio.Event()
        opens: list[int] = []

        async def opener(_cfg: object) -> object:
            opens.append(1)
            await gate.wait()
            return _Broker(_ok(RuntimeMode.DOCKER_HARDENED))

        monkeypatch.setattr(client_mod, "open_sandbox_provider", opener)
        monkeypatch.setattr("app.harness.assembly.services.HarnessServices.config_service", lambda self: None)
        monkeypatch.setattr(client_mod, "process_broker_client", client_mod.ProcessBrokerClient())
        before = asyncio.all_tasks()
        for _ in range(5):
            await _factory().health_check()
        assert len(asyncio.all_tasks() - before) == 1
        gate.set()
        for _ in range(20):
            await asyncio.sleep(0)
        assert asyncio.all_tasks() == before
        assert len(opens) == 1 and broker_factory._opening is None


class TestFailureLogs:
    """A failed probe logs one static, text-free event at the level its cause deserves."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("exc", "error_class"),
        [(BrokerUnavailable(SECRET), "unavailable"), (ConnectionError(SECRET), "unavailable"), (TimeoutError(SECRET), "timeout")],
    )
    async def test_the_failure_log_is_static_and_text_free(
        self,
        monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, exc: BaseException, error_class: str,
    ) -> None:
        """One static WARNING failure event per outage, no error text or secret, reason static too."""
        _use(monkeypatch, _Broker(exc))
        with caplog.at_level(logging.DEBUG, logger=LOGGER):
            health = await _factory().health_check()
        failure_line(caplog.records, EVENT, error_class, logging.WARNING, "hunter2", "sk-live-abc", SECRET)
        assert "hunter2" not in (health.reason or "")

    @pytest.mark.asyncio
    async def test_a_timeout_log_is_text_free(self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
        """A timed-out probe logs the static event without exc_info or error text."""
        monkeypatch.setattr(broker_factory, "_HEALTH_TIMEOUT_S", 0.01)
        _use(monkeypatch, _Broker("hang"))
        with caplog.at_level(logging.DEBUG, logger=LOGGER):
            await _factory().health_check()
        lines = [r for r in caplog.records if r.getMessage() == EVENT]
        assert len(lines) == 1
        assert lines[0].exc_info is None
        assert_text_free(lines)

    @pytest.mark.asyncio
    async def test_our_own_bug_is_not_logged_as_an_outage(
        self,
        monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """An AttributeError from our own code is logged as 'internal' at ERROR, not relabelled an 'unavailable' outage."""
        _use(monkeypatch, _Broker(AttributeError("'NoneType' object has no attribute 'health'")))
        with caplog.at_level(logging.DEBUG, logger=LOGGER):
            await _factory().health_check()
        failure_line(caplog.records, EVENT, "internal", logging.ERROR)


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch) -> dict[str, float]:
    """SANDBOX_MODE=broker, empty gate cache, and a fake monotonic clock under the test's control."""
    reset_default_governor()
    monkeypatch.setenv("SANDBOX_MODE", "broker")
    monkeypatch.setattr(sandbox_bridge, "_health_cache", {})
    clock = {"t": 1000.0}
    # Only the gate's clock: patching time.monotonic itself would freeze the event loop's timers.
    monkeypatch.setattr(sandbox_bridge, "time", SimpleNamespace(monotonic=lambda: clock["t"]))
    yield clock
    reset_default_governor()


class TestRunCodeGate:
    """The ``run_code`` gate (``sandbox_bridge``) on top of ``health_check``: cache, recovery and docker mode."""

    @pytest.mark.asyncio
    async def test_concurrent_turns_on_a_cold_cache_each_probe(self, monkeypatch: pytest.MonkeyPatch, gate: dict[str, float]) -> None:
        """25 turns starting together on a cold cache send 25 broker GETs (no single-flight); all agree."""
        broker = _Broker("hang")
        _use(monkeypatch, broker)
        factory = _factory()
        tasks = [asyncio.create_task(sandbox_bridge._backend_health(factory)) for _ in range(25)]
        await asyncio.sleep(0)
        broker.release.set()
        results = await asyncio.gather(*tasks)
        assert all(r.available for r in results)
        assert broker.calls == 25  # documents the stampede; one call would need a single-flight in _backend_health

    @pytest.mark.asyncio
    async def test_run_code_is_withheld_while_down_and_returns_after_the_ttl(
        self,
        monkeypatch: pytest.MonkeyPatch, gate: dict[str, float],
    ) -> None:
        """Broker down → run_code withheld (cached); back within TTL → still withheld; after TTL → manager builds."""
        broker = _Broker(BrokerUnavailable(SECRET))
        _use(monkeypatch, broker)
        for _ in range(3):
            with pytest.raises(SandboxUnavailableError, match="sandbox broker unreachable"):
                await sandbox_bridge.build_coding_sandbox_manager(require_healthy=True)
        assert broker.calls == 1
        broker.answer = _ok(RuntimeMode.DOCKER_HARDENED)
        gate["t"] += 29.0
        with pytest.raises(SandboxUnavailableError):
            await sandbox_bridge.build_coding_sandbox_manager(require_healthy=True)
        gate["t"] += 2.0
        manager = await sandbox_bridge.build_coding_sandbox_manager(require_healthy=True)
        assert manager is not None
        assert broker.calls == 2

    @pytest.mark.asyncio
    async def test_the_gate_and_factory_timeouts_racing_still_give_unavailable(
        self,
        monkeypatch: pytest.MonkeyPatch, gate: dict[str, float],
    ) -> None:
        """Gate and factory share the 3 s bound; whichever fires first, the turn sees unavailable and nothing raises."""
        monkeypatch.setattr(sandbox_bridge, "_HEALTH_TIMEOUT_S", 0.02)
        monkeypatch.setattr(broker_factory, "_HEALTH_TIMEOUT_S", 0.02)
        _use(monkeypatch, _Broker("hang"))
        health = await sandbox_bridge._backend_health(_factory())
        assert not health.available

    @pytest.mark.asyncio
    async def test_docker_mode_never_touches_the_broker(self, monkeypatch: pytest.MonkeyPatch, gate: dict[str, float]) -> None:
        """SANDBOX_MODE=docker uses the daemon ping; the broker client is never opened."""
        from unittest.mock import AsyncMock, MagicMock

        async def boom() -> object:
            raise AssertionError("broker client opened in docker mode")

        monkeypatch.setattr(client_mod.process_broker_client, "get", boom)
        monkeypatch.setenv("SANDBOX_MODE", "docker")
        provider = MagicMock(ping=AsyncMock(return_value=True), ensure_image=AsyncMock(return_value=True))
        monkeypatch.setattr("app.agent_loop_lib.sandbox.coding.docker_client.get_default_provider", lambda: provider)
        assert await sandbox_bridge.build_coding_sandbox_manager(require_healthy=True) is not None
