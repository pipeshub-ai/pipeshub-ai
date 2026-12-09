"""The worker's chat runs never wait for the coding-engine broker.

Seen on a test stack: for about 5 1/2 minutes after each app start every harness chat turn fell back to the old
loop, because ``run_worker`` waited up to ``BROKER_WAIT_S`` for the sandbox broker before it built its journal
client and started any run slot, and the broker never answered. The worker now claims chat runs at once; its
engines join when the broker answers: until then it advertises no ``executor_engine`` (Node hands it no engine run)
and refuses an engine claim as a worker without engines does.
"""

from __future__ import annotations

import asyncio
import os
import signal
from typing import TYPE_CHECKING, Any

import pytest

from app import harness_main
from app.harness.engines.worker import EnginePlan, PendingEngineKernel
from harness_core.driver.kernels import ExecutorUnavailable, KernelRegistry
from harness_core.engines.durable.kernel import ENGINE
from harness_core.testing.contracts.kernel_registry import ENGINE as ENGINE_EXECUTOR
from harness_core.testing.kernels import RecordingKernel
from harness_core.testing.run_spec import minimal_run_spec
from tests.unit.harness.test_r46lane_fu3_worker_closes_sessions import (
    _opened_provider,  # pyright: ignore[reportPrivateUsage]
    stubbed_worker,  # noqa: F401 # pyright: ignore[reportUnusedImport] - the fixture, used by name below
)

if TYPE_CHECKING:
    from harness_core.contracts.generated.worker_capabilities import WorkerCapabilities
    from harness_core.logs import HarnessLog

EXECUTOR_ENGINE = "executor_engine"


def _features(capabilities: WorkerCapabilities) -> set[str]:
    return {f.root for f in capabilities.features}


class _World:
    """What the stubbed worker did: its advertisements, its driver's kernels, when it began to claim."""

    def __init__(self) -> None:
        super().__init__()
        self.claiming = asyncio.Event()
        self.joined = asyncio.Event()
        self.advertised: list[WorkerCapabilities] = []
        self.logged: list[WorkerCapabilities] = []
        self.kernels: dict[str, Any] = {}
        self.driver: type = object


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, stubbed_worker: None) -> _World:  # noqa: F811
    """``run_worker`` stubbed as in R46LANE-FU-3; its journal, driver and claimer record what the worker did. The
    claimer stops the worker (SIGTERM) once it has begun to claim and ``world.joined`` is set."""
    seen = _World()

    class _Journal:
        def __init__(self, *, capabilities: WorkerCapabilities, **_: object) -> None:
            super().__init__()
            seen.advertised.append(capabilities)

        def advertise(self, capabilities: WorkerCapabilities) -> None:
            seen.advertised.append(capabilities)
            seen.joined.set()

        def attempt_route(self, *_: object) -> Any:  # noqa: ANN401
            raise AssertionError("no run is claimed")

        async def aclose(self) -> None:
            return None

    class _Driver:
        def __init__(self, *, kernels: dict[str, Any], **_: object) -> None:
            super().__init__()
            seen.kernels = kernels

    class _Claimer:
        def __init__(self, **_: object) -> None:
            super().__init__()

        def start(self) -> None:
            seen.claiming.set()
            _ = asyncio.get_running_loop().create_task(self._serve())

        async def _serve(self) -> None:
            _ = await seen.joined.wait()
            os.kill(os.getpid(), signal.SIGTERM)

        async def stop(self) -> None:
            return None

    def log_capabilities(_log: HarnessLog, capabilities: WorkerCapabilities) -> None:
        seen.logged.append(capabilities)

    monkeypatch.setattr(harness_main, "NodeJournal", _Journal)
    monkeypatch.setattr(harness_main, "log_capabilities", log_capabilities)
    monkeypatch.setattr(harness_main, "RunClaimer", _Claimer)
    seen.driver = _Driver
    return seen


def _serve(seen: _World, seconds: float = 10) -> None:
    asyncio.run(asyncio.wait_for(harness_main.run_worker(driver_type=seen.driver), seconds))  # pyright: ignore[reportArgumentType]


def test_chat_runs_are_claimed_while_the_broker_never_answers(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(_services: object) -> EnginePlan:
        _ = await asyncio.Event().wait()
        raise AssertionError("unreachable")

    monkeypatch.setattr(harness_main, "plan_engines", never)
    world.joined.set()  # nothing will join: stop as soon as the worker claims

    _serve(world)

    assert world.claiming.is_set(), "the worker claimed nothing while it waited for the broker"
    [advertised] = world.advertised
    assert EXECUTOR_ENGINE not in _features(advertised), "no engine runs before the broker answers"
    assert "chat" in _features(advertised)
    pending = world.kernels[ENGINE]
    assert isinstance(pending, PendingEngineKernel) and not pending.available


def test_the_engines_join_once_the_broker_answers(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def answers_after_the_first_claims(_services: object) -> EnginePlan:
        _ = await world.claiming.wait()
        return EnginePlan(_opened_provider("http://broker.invalid"), (), 0)

    monkeypatch.setattr(harness_main, "plan_engines", answers_after_the_first_claims)

    _serve(world)

    first, then = world.advertised
    assert EXECUTOR_ENGINE not in _features(first)
    assert EXECUTOR_ENGINE in _features(then)
    assert world.kernels[ENGINE].available
    # The capabilities line the e2e checks read last names the engines.
    assert EXECUTOR_ENGINE in _features(world.logged[-1])


def test_an_engine_claim_before_the_broker_answers_is_refused_as_on_a_worker_without_engines() -> None:
    loop = RecordingKernel()
    pending = PendingEngineKernel()
    registry = KernelRegistry([("loop", loop), (ENGINE, pending)])
    engine_spec = minimal_run_spec(executor=ENGINE_EXECUTOR)

    with pytest.raises(ExecutorUnavailable):
        _ = registry.kernel_for(engine_spec)
    assert registry.kernel_for(minimal_run_spec()) is loop

    pending.request_drain()
    engine = RecordingKernel()
    pending.attach(engine)  # type: ignore[arg-type] - any claimed kernel
    assert registry.kernel_for(engine_spec) is pending
    assert engine.drains == 1, "a drain asked before the engines joined reaches them"
