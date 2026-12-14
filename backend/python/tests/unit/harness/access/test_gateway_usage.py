"""An engine's model calls through the model gateway are checked and recorded beyond the run's ledger (``GatewayUsage``).

Before a call is reserved the gateway asks the build's ``GatewayUsage`` whether it may spend; once the ledger is
charged, it tells it what the call used, with the run's org, person and conversation, off the answer's path. A refusal
reaches no provider and holds no budget, on the first route as on a fallback route, and a recording that fails or
hangs never keeps the ledger from charging the call, the answer from returning or the provider slot from freeing.
"""

from __future__ import annotations

import asyncio

import pytest

from harness_core.access.types import ENGINE_MODEL_ID, PinnedRoute
from harness_core.budget.errors import BudgetRefused
from harness_core.budget.types import RunAccountRef
from harness_core.gateway import model_gateway as gateway_module
from harness_core.gateway.model_gateway import ChatCompletion
from harness_core.gateway.refusal_reports import InMemoryRefusalSink
from harness_core.kernel.core.exceptions import TransportError
from harness_core.testing.contracts.gateway_usage import GatewayUsageContract
from harness_core.testing.gateway_usage import RecordingGatewayUsage
from harness_core.testing.model_gateway import (
    GatewayRig,
    RecordedTransport,
    body_of,
    org_key_route,
    reply_events,
)
from harness_core.testing.telemetry import recording
from tests.support.settle import settle

CHAT = {"model": ENGINE_MODEL_ID, "messages": [{"role": "user", "content": "ping"}]}


class TestRecordingGatewayUsageKeepsTheContract(GatewayUsageContract):
    @pytest.fixture
    def usage(self) -> RecordingGatewayUsage:
        return RecordingGatewayUsage()


async def _spent(rig: GatewayRig) -> int:
    return (await rig.ledger.remaining(RunAccountRef("org-1", "run-1"))).committed.usd_micros


async def test_a_call_is_checked_before_it_is_sent_and_recorded_once_for_the_runs_person_and_conversation() -> None:
    usage = RecordingGatewayUsage()
    rig = GatewayRig(usage=usage)
    token = rig.token(rig.pin())

    outcome = await rig.gateway.chat(token, {}, body_of(CHAT))
    await rig.gateway.reconciled()

    assert isinstance(outcome, ChatCompletion)
    assert len(usage.admitted) == 1
    assert len(usage.recorded) == 1
    call, used, estimated = usage.recorded[0]
    assert (call.org_id, call.run_id, call.session, call.actor) == ("org-1", "run-1", "session-1", "user-1")
    assert call.route.access.model == "gpt-x"
    assert (used.input_tokens, used.output_tokens, estimated) == (10, 5, False)
    assert len(rig.transport.calls) == 1


async def test_a_refused_call_reaches_no_provider_and_holds_no_budget() -> None:
    usage = RecordingGatewayUsage(refuse=BudgetRefused("nothing left to spend"))
    rig = GatewayRig(usage=usage)
    token = rig.token(rig.pin())

    with pytest.raises(BudgetRefused):
        _ = await rig.gateway.chat(token, {}, body_of(CHAT))

    assert rig.transport.calls == []
    assert usage.recorded == []
    remaining = await rig.ledger.remaining(RunAccountRef("org-1", "run-1"))
    assert (remaining.reserved.usd_micros, remaining.committed.usd_micros) == (0, 0)


async def test_a_record_that_fails_still_leaves_the_call_charged_on_the_ledger() -> None:
    rig = GatewayRig(usage=RecordingGatewayUsage(fail=True))
    token = rig.token(rig.pin())

    outcome = await rig.gateway.chat(token, {}, body_of(CHAT))
    await rig.gateway.reconciled()

    assert isinstance(outcome, ChatCompletion)
    assert await _spent(rig) > 0


async def test_a_record_that_hangs_never_holds_the_answer_or_the_charge_and_is_given_up_after_its_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gateway_module, "_USAGE_RECORD_TIMEOUT_S", 0.05)
    stuck = asyncio.Event()
    usage = RecordingGatewayUsage(hang=stuck)
    rig = GatewayRig(usage=usage)
    token = rig.token(rig.pin())

    # The answer and the charge do not wait for the hook: settled first, recorded after, off the answer's path.
    outcome = await asyncio.wait_for(rig.gateway.chat(token, {}, body_of(CHAT)), 2)

    assert isinstance(outcome, ChatCompletion)
    left = await rig.ledger.remaining(RunAccountRef("org-1", "run-1"))
    assert left.committed.usd_micros > 0
    assert left.reserved.usd_micros == 0, "the reservation is settled while the hook still hangs"
    # The hook is given up after its deadline, never retried: the ledger keeps exactly the one charge.
    await asyncio.wait_for(rig.gateway.reconciled(), 2)
    assert usage.recorded == []
    assert await _spent(rig) == left.committed.usd_micros



async def test_a_graceful_stop_waits_for_a_record_under_way_before_the_hook_stops() -> None:
    from app.model_gateway_main import stop_serving

    slow = asyncio.Event()
    usage = RecordingGatewayUsage(hang=slow)
    rig = GatewayRig(usage=usage)
    _ = await rig.gateway.chat(rig.token(rig.pin()), {}, body_of(CHAT))
    order: list[str] = []

    class _Server:
        async def stop(self) -> None:
            order.append("server stopped")
            # The store answers only after the server stopped taking calls: the record is still under way.
            asyncio.get_running_loop().call_later(0.05, slow.set)

    class _Hook(RecordingGatewayUsage):
        async def stop(self) -> None:
            order.append(f"hook stopped with {len(usage.recorded)} record(s)")

    await asyncio.wait_for(stop_serving(_Server(), rig.gateway, _Hook()), 2)  # pyright: ignore[reportArgumentType]

    # The record of the answer already returned lands before the hook stops, not cut off by the stop.
    assert order == ["server stopped", "hook stopped with 1 record(s)"]


async def test_the_stop_gives_up_a_record_that_never_finishes_after_its_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gateway_module, "_USAGE_RECORD_TIMEOUT_S", 30.0)
    usage = RecordingGatewayUsage(hang=asyncio.Event())
    rig = GatewayRig(usage=usage)
    _ = await rig.gateway.chat(rig.token(rig.pin()), {}, body_of(CHAT))

    # Bounded: the stop is never held past its limit by a store that stopped answering.
    await asyncio.wait_for(rig.gateway.recorded(timeout_s=0.05), 2)

    assert usage.recorded == []
    await asyncio.wait_for(rig.gateway.reconciled(), 2)


async def test_the_stop_abandons_a_record_whose_cleanup_ignores_its_cancellation_within_a_short_grace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gateway_module, "_USAGE_RECORD_TIMEOUT_S", 30.0)
    monkeypatch.setattr(gateway_module, "_RECORD_CANCEL_GRACE_S", 0.05)
    released = asyncio.Event()
    cancelled = asyncio.Event()

    class _StuckStore(RecordingGatewayUsage):
        """A store whose write, once cancelled, waits on its own cleanup (a connection that never answers)."""

        async def record(self, call: object, usage: object, *, estimated: bool) -> None:  # pyright: ignore[reportIncompatibleMethodOverride]
            try:
                _ = await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                _ = await released.wait()
                raise

    rig = GatewayRig(usage=_StuckStore())
    _ = await rig.gateway.chat(rig.token(rig.pin()), {}, body_of(CHAT))
    waits: list[float | None] = []
    drops: list[dict[str, object]] = []
    wait = asyncio.wait

    async def _timed_wait(tasks: set[asyncio.Task[None]], timeout: float | None = None) -> object:
        waits.append(timeout)
        return await wait(tasks, timeout=timeout)

    class _Log:
        def warning(self, event: str, **fields: object) -> None:
            drops.append({"event": event, **fields})

    monkeypatch.setattr(asyncio, "wait", _timed_wait)
    monkeypatch.setattr(rig.gateway, "_log", _Log())
    try:
        # Cutoff, cancel, a short grace for the cleanup, then abandoned: the stop goes on to the hook.
        await settle(rig.gateway.recorded(timeout_s=0.01))
        assert cancelled.is_set()
        assert waits == [0.01, 0.05], "the cutoff, then the configured grace"
        assert drops == [{"event": "model_gateway.usage_records_dropped", "count": 1, "abandoned": 1}]
    finally:
        released.set()
        await asyncio.wait_for(rig.gateway.reconciled(), 2)

PRIMARY = PinnedRoute("openai", "gpt-x", config_key="key-1", config_model="gpt-x")
ALTERNATE = PinnedRoute(
    "anthropic", "claude-x", config_model="claude-x", by_name=True, on=frozenset({"5xx", "timeout", "429_exhausted"})
)


async def test_a_refusal_on_the_fallback_route_is_reported_and_its_span_ended_as_on_the_first_route() -> None:
    sink = InMemoryRefusalSink()
    tracer, finished = recording()
    refused = BudgetRefused("nothing left to spend")
    # The first placement is admitted; the alternate's placement, after the primary is down, is refused.
    usage = RecordingGatewayUsage(refuse=refused, refuse_after=1)
    rig = GatewayRig(usage=usage, refusal_sink=sink, tracer=tracer)
    rig.gateway._fallback = True  # pyright: ignore[reportPrivateUsage]
    primary = RecordedTransport(fail=TransportError("Error code: 503", status_code=503))
    alternate = RecordedTransport([reply_events("from the alternate")])
    binding = rig.pin(routes=(PRIMARY, ALTERNATE))
    rig.resolver.add("org-1", PRIMARY, org_key_route(PRIMARY, primary))
    rig.resolver.add("org-1", ALTERNATE, org_key_route(ALTERNATE, alternate))

    with pytest.raises(BudgetRefused):
        _ = await rig.gateway.chat(rig.token(binding), {}, body_of(CHAT))
    await rig.refusals.drain()

    assert len(usage.admitted) == 2
    assert alternate.calls == [], "a refused call reaches no provider and is not tried on another route"
    assert [r.report.reason for r in sink.records] == [refused.reason_code]
    assert [s.error_type for s in finished() if s.error_type == refused.reason_code] == [refused.reason_code]
    remaining = await rig.ledger.remaining(RunAccountRef("org-1", "run-1"))
    assert remaining.reserved.usd_micros == 0
