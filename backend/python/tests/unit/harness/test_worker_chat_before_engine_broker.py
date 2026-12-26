"""The worker's chat runs never wait for the coding-engine broker.

Seen on a test stack: for about 5 1/2 minutes after each app start every harness chat turn fell back to the old
loop, because ``run_worker`` waited up to ``BROKER_WAIT_S`` for the sandbox broker before it built its journal
client and started any run slot, and the broker never answered. The worker now claims chat runs at once; its
engines join when the broker answers: until then it advertises no ``executor_engine`` (Node hands it no engine run)
and refuses an engine claim as a worker without engines does. A worker whose slots are all busy when they join sends
no claim, and Node reads a worker's features from its claims (a renewal repeats its claim's): it announces them with
a claim only above the highest class, which no run ranks above.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from app import harness_main
from app.harness.engines.worker import EnginePlan, PendingEngineKernel
from harness_core.driver.kernels import ExecutorUnavailable, KernelRegistry
from harness_core.engines.durable.kernel import ENGINE
from harness_core.journal.types import Claim
from harness_core.testing.contracts.kernel_registry import ENGINE as ENGINE_EXECUTOR
from harness_core.testing.kernels import RecordingKernel
from harness_core.testing.run_spec import minimal_run_spec
from tests.support.harness_worker import (
    BROKER_URL,
    StubJournal,
    opened_provider,
    stub_worker,
)
from tests.support.log_capture import failure_line

if TYPE_CHECKING:
    from harness_core.contracts.generated.worker_capabilities import WorkerCapabilities
    from harness_core.journal.types import AttemptToken
    from harness_core.logs import HarnessLog
    from harness_core.priority import PriorityClass

EXECUTOR_ENGINE = "executor_engine"
WORKER_LOGGER = "app.harness.worker"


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
        self.announced = 0


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    """``run_worker`` with its outside services stubbed; its journal, driver and claimer record what the worker did.
    The claimer stops the worker (SIGTERM) once it has begun to claim and ``world.joined`` is set."""
    _ = stub_worker(monkeypatch)
    seen = _World()

    class _Journal(StubJournal):
        def __init__(self, *, capabilities: WorkerCapabilities, **_: object) -> None:
            super().__init__()
            seen.advertised.append(capabilities)

        def advertise(self, capabilities: WorkerCapabilities) -> None:
            seen.advertised.append(capabilities)
            seen.joined.set()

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

        def capabilities_changed(self) -> None:
            seen.announced += 1

        async def stop(self) -> None:
            return None

    def log_capabilities(_log: HarnessLog, capabilities: WorkerCapabilities) -> None:
        seen.logged.append(capabilities)

    monkeypatch.setattr(harness_main, "NodeJournal", _Journal)
    monkeypatch.setattr(harness_main, "log_capabilities", log_capabilities)
    monkeypatch.setattr(harness_main, "RunClaimer", _Claimer)
    seen.driver = _Driver
    return seen


def _serve(driver: type, seconds: float = 10) -> None:
    asyncio.run(asyncio.wait_for(harness_main.run_worker(driver_type=driver), seconds))  # pyright: ignore[reportArgumentType]


def test_chat_runs_are_claimed_while_the_broker_never_answers(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(_services: object) -> EnginePlan:
        _ = await asyncio.Event().wait()
        raise AssertionError("unreachable")

    monkeypatch.setattr(harness_main, "plan_engines", never)
    world.joined.set()  # nothing will join: stop as soon as the worker claims

    _serve(world.driver)

    assert world.claiming.is_set(), "the worker claimed nothing while it waited for the broker"
    [advertised] = world.advertised
    assert EXECUTOR_ENGINE not in _features(advertised), "no engine runs before the broker answers"
    assert "chat" in _features(advertised)
    pending = world.kernels[ENGINE]
    assert isinstance(pending, PendingEngineKernel) and not pending.available


def test_the_engines_join_once_the_broker_answers(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def answers_after_the_first_claims(_services: object) -> EnginePlan:
        _ = await world.claiming.wait()
        return EnginePlan(opened_provider(BROKER_URL), (), 0)

    monkeypatch.setattr(harness_main, "plan_engines", answers_after_the_first_claims)

    _serve(world.driver)

    first, then = world.advertised
    assert EXECUTOR_ENGINE not in _features(first)
    assert EXECUTOR_ENGINE in _features(then)
    assert world.kernels[ENGINE].available
    assert world.announced == 1, "the claimer is told: a full worker sends no claim that would name the engines"
    # The capabilities line the e2e checks read last names the engines.
    assert EXECUTOR_ENGINE in _features(world.logged[-1])


def test_a_failed_join_is_one_classified_failure_line_without_its_text(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def fails_after_the_first_claims(_services: object) -> EnginePlan:
        _ = await world.claiming.wait()
        world.joined.set()  # stops the worker after the failure is logged: nothing awaits in between
        raise RuntimeError("broker said token=sk-secret-1")

    monkeypatch.setattr(harness_main, "plan_engines", fails_after_the_first_claims)
    caplog.set_level(logging.DEBUG, logger=WORKER_LOGGER)

    _serve(world.driver)

    fields = failure_line(caplog.records, "worker.engines_unavailable", "internal", logging.ERROR, "sk-secret-1")
    assert fields["reason"] == "join_failed"
    [advertised] = world.advertised
    assert EXECUTOR_ENGINE not in _features(advertised), "the worker serves chat runs without engines"
    assert not world.kernels[ENGINE].available


def _chat_claim() -> Claim:
    return Claim(
        run_id="run-chat",
        org_id="org-1",
        session_id="ses-1",
        stream_id="ses-1",
        attempt_id="att-1",
        attempt=1,
        fence=1,
        lease_ms=60_000,
        last_seq=0,
        spec=minimal_run_spec(),
        input_text="hello",
        priority_class="interactive",
    )


def test_a_worker_whose_slots_are_all_busy_advertises_the_engines_once_the_broker_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real claimer, one slot, held by a chat run until the drain: the broker answers after that claim. Node sees
    a worker's features only in its claims; a claim above the highest class names the engines and can take no run."""
    _ = stub_worker(monkeypatch)
    claims: list[tuple[set[str], PriorityClass | None]] = []
    busy = asyncio.Event()

    class _Node(StubJournal):
        def __init__(self, *, capabilities: WorkerCapabilities, **_: object) -> None:
            super().__init__()
            self.capabilities = capabilities

        def advertise(self, capabilities: WorkerCapabilities) -> None:
            self.capabilities = capabilities

        async def claim(
            self, run_id: str | None = None, *, worker_id: str, org_id: str | None = None, above: PriorityClass | None = None
        ) -> Claim | None:
            features = _features(self.capabilities)
            claims.append((features, above))
            if not busy.is_set():
                busy.set()
                return _chat_claim()
            if EXECUTOR_ENGINE in features:
                _ = asyncio.get_running_loop().call_soon(os.kill, os.getpid(), signal.SIGTERM)
            return None

        def forget(self, token: AttemptToken) -> None:
            return None

        async def release(self, token: AttemptToken, *, reason: str) -> None:
            return None

    class _Driver:
        """The chat run holds its slot until the worker drains."""

        def __init__(self, **_: object) -> None:
            super().__init__()
            self._drained = asyncio.Event()

        async def run_claimed(self, claim: Claim, *, claim_sent_at: float) -> SimpleNamespace:
            _ = await self._drained.wait()
            return SimpleNamespace(status="yielded", reason="drain")

        def request_drain(self) -> None:
            self._drained.set()

    async def answers_once_every_slot_is_busy(_services: object) -> EnginePlan:
        _ = await busy.wait()
        return EnginePlan(opened_provider(BROKER_URL), (), 0)

    monkeypatch.setattr(harness_main, "NodeJournal", _Node)
    monkeypatch.setattr(harness_main, "plan_engines", answers_once_every_slot_is_busy)

    _serve(_Driver)

    (first, _), *announced = claims
    assert EXECUTOR_ENGINE not in first
    assert announced, "a full worker never told Node its engines joined"
    assert all(above == "interactive" for _, above in announced), "a full worker asks for no run it has no slot for"
    assert EXECUTOR_ENGINE in announced[-1][0]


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
