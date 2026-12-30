"""The gateway's usage hook (``GatewayUsage``): each engine call is checked before anything is reserved or sent,
recorded once it is committed, and released when it ends before any output. An engine reaches its model only through
the gateway, so this is where a build records and checks an engine's model spend beyond the run's ledger."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from harness_core.access.types import ENGINE_MODEL_ID, PinnedRoute, RunBudget
from harness_core.budget.errors import BudgetExhausted
from harness_core.budget.types import Amount, RunAccountRef
from harness_core.gateway.cut_calls import CutCalls
from harness_core.gateway.model_gateway import (
    ChatStream,
    ProviderCallFailed,
    refusal_status,
)
from harness_core.gateway.refusal_reports import InMemoryRefusalSink
from harness_core.gateway.usage import (
    NO_GATEWAY_USAGE,
    GatewayCall,
    GatewayUsage,
    UsageRefused,
)
from harness_core.kernel.core.exceptions import TransportError
from harness_core.kernel.core.responses import TokenUsage
from harness_core.kernel.core.streaming import TextDeltaEvent
from harness_core.testing.model_gateway import (
    GatewayRig,
    RecordedTransport,
    StoringTransport,
    body_of,
    org_key_route,
    reply_events,
)

ACCOUNT = RunAccountRef("org-1", "run-1")


class _Recording(GatewayUsage):
    def __init__(self, *, refuse: BaseException | None = None) -> None:
        self.seen: list[tuple[str, GatewayCall, Any]] = []
        self.refuse = refuse

    async def admit(self, call: GatewayCall) -> None:
        self.seen.append(("admit", call, None))
        if self.refuse is not None:
            raise self.refuse

    async def record(self, call: GatewayCall, usage: TokenUsage, *, estimated: bool) -> None:
        self.seen.append(("record", call, (usage, estimated)))

    async def release(self, call: GatewayCall) -> None:
        self.seen.append(("release", call, None))


def _body(**extra: object) -> object:
    return body_of({"model": ENGINE_MODEL_ID, "messages": [{"role": "user", "content": "hi"}], **extra})


@pytest.mark.parametrize("stream", [False, True])
async def test_a_call_is_admitted_before_it_spends_and_recorded_once_with_the_providers_usage(stream: bool) -> None:
    usage = _Recording()
    rig = GatewayRig(usage=usage)
    reported = TokenUsage(input_tokens=100, output_tokens=10)
    rig.transport.events = [reply_events("x", usage=reported)]
    binding = rig.pin(actor="user-7", carried={"agentKey": "agent-1"})

    outcome = await rig.gateway.chat(rig.token(binding), {}, _body(stream=stream))
    if isinstance(outcome, ChatStream):
        _ = [chunk async for chunk in outcome.chunks]

    assert [kind for kind, _, _ in usage.seen] == ["admit", "record"]
    call = usage.seen[0][1]
    assert (call.org_id, call.run_id, call.session_id, call.actor_id) == ("org-1", "run-1", binding.scope, "user-7")
    assert call.carried == (("agentKey", "agent-1"),)
    assert call.prompt_tokens > 0 and call.completion_id
    assert usage.seen[1][1] is call
    assert usage.seen[1][2] == (reported, False)


async def test_a_refused_call_reserves_nothing_and_reaches_no_provider() -> None:
    usage = _Recording(refuse=UsageRefused("nothing left to spend"))
    rig = GatewayRig(usage=usage)
    binding = rig.pin()

    with pytest.raises(UsageRefused) as refused:
        await rig.gateway.chat(rig.token(binding), {}, _body())

    assert refusal_status(refused.value) == 402
    assert rig.transport.calls == []
    assert (await rig.ledger.remaining(ACCOUNT)).reserved == Amount(0, 0)
    assert [kind for kind, _, _ in usage.seen] == ["admit"]


async def test_a_hook_that_fails_does_not_stop_the_call() -> None:
    usage = _Recording(refuse=RuntimeError("store down"))
    rig = GatewayRig(usage=usage)
    rig.transport.events = [reply_events("x", usage=TokenUsage(input_tokens=5, output_tokens=1))]

    await rig.gateway.chat(rig.token(rig.pin()), {}, _body())

    assert len(rig.transport.calls) == 1
    assert [kind for kind, _, _ in usage.seen] == ["admit", "record"]


@pytest.mark.parametrize("stream", [False, True])
async def test_a_provider_failure_before_any_output_releases_and_records_nothing(stream: bool) -> None:
    usage = _Recording()
    rig = GatewayRig(usage=usage)
    rig.transport.fail = TransportError("down", status_code=503)

    with pytest.raises(ProviderCallFailed):
        await rig.gateway.chat(rig.token(rig.pin()), {}, _body(stream=stream))

    assert [kind for kind, _, _ in usage.seen] == ["admit", "release"]


async def test_a_call_the_runs_budget_refuses_releases_what_the_hook_admitted() -> None:
    usage = _Recording()
    rig = GatewayRig(usage=usage)
    binding = rig.pin(budget=RunBudget(max_cost_usd=1.0, max_tokens=None))
    held = await rig.ledger.reserve(ACCOUNT, "earlier", Amount(1_000_000, 10), minimum=Amount(0, 0), ttl_s=60)
    _ = await rig.ledger.commit(held, Amount(1_000_000, 10))

    with pytest.raises(BudgetExhausted):
        await rig.gateway.chat(rig.token(binding), {}, _body())

    assert [kind for kind, _, _ in usage.seen] == ["admit", "release"]


def test_the_default_hook_does_nothing() -> None:
    assert type(NO_GATEWAY_USAGE) is GatewayUsage


async def test_a_caller_that_leaves_during_the_check_releases_what_it_held() -> None:
    usage = _Recording(refuse=asyncio.CancelledError())
    rig = GatewayRig(usage=usage)
    with pytest.raises(asyncio.CancelledError):
        await rig.gateway.chat(rig.token(rig.pin()), {}, _body())
    assert [kind for kind, _, _ in usage.seen] == ["admit", "release"]
    assert rig.transport.calls == []


async def test_a_refusal_on_the_fallback_route_is_reported_to_the_run() -> None:
    primary = PinnedRoute("openai", "gpt-x", config_key="key-1", config_model="gpt-x")
    on = frozenset({"5xx", "timeout", "429_exhausted"})
    alternate = PinnedRoute("anthropic", "claude-x", config_model="claude-x", by_name=True, on=on)
    sink = InMemoryRefusalSink()
    usage = _Recording()
    rig = GatewayRig(usage=usage, refusal_sink=sink)
    rig.gateway._fallback = True  # pyright: ignore[reportPrivateUsage]
    binding = rig.pin(routes=(primary, alternate))
    rig.resolver.add("org-1", primary, org_key_route(primary, RecordedTransport(fail=TransportError("503", status_code=503))))
    rig.resolver.add("org-1", alternate, org_key_route(alternate, RecordedTransport([reply_events("never")])))

    async def refuse_the_second(call: GatewayCall) -> None:
        usage.seen.append(("admit", call, None))
        if len([kind for kind, _, _ in usage.seen if kind == "admit"]) == 2:
            raise UsageRefused("nothing left to spend")

    usage.admit = refuse_the_second  # type: ignore[method-assign]
    with pytest.raises(UsageRefused):
        await rig.gateway.chat(rig.token(binding), {}, _body())
    await rig.refusals.drain()
    assert [r.report.reason for r in sink.records] == ["usage_refused"]
    assert [kind for kind, _, _ in usage.seen] == ["admit", "release", "admit"]


async def test_a_call_the_ledger_did_not_keep_is_still_recorded_once() -> None:
    """The provider served it, so what it cost is recorded whatever the run's own ledger kept."""
    usage = _Recording()
    rig = GatewayRig(usage=usage)
    reported = TokenUsage(input_tokens=5, output_tokens=2)
    rig.transport.events = [reply_events("x", usage=reported)]

    async def commit_lost(*_args: object, **_kwargs: object) -> object:
        raise ConnectionError("ledger unreachable")

    rig.gateway._budget.commit = commit_lost  # type: ignore[method-assign]  # pyright: ignore[reportPrivateUsage]
    _ = await rig.gateway.chat(rig.token(rig.pin()), {}, _body())
    assert [(kind, extra) for kind, _, extra in usage.seen if kind != "admit"] == [("record", (reported, False))]


@pytest.mark.parametrize("provider_says", [True, False])
async def test_a_cut_call_is_recorded_once_at_what_the_provider_billed_or_else_the_estimate(provider_says: bool) -> None:
    usage = _Recording()
    rig = GatewayRig(usage=usage, cut_calls=CutCalls(reconcile_delay_s=0, lookup_timeout_s=0.05))
    provider = StoringTransport(credential="org-1-key", events=[TextDeltaEvent(delta="partial " * 20), reply_events("never")])
    billed = TokenUsage(input_tokens=40, output_tokens=1_234)
    if provider_says:
        provider.billed["resp_1"] = billed
    outcome = await rig.gateway.chat(rig.token(rig.pin(transport=provider)), {}, _body(stream=True))
    assert isinstance(outcome, ChatStream)
    _ = await anext(outcome.chunks)
    await outcome.chunks.aclose()  # pyright: ignore[reportAttributeAccessIssue]
    assert [kind for kind, _, _ in usage.seen] == ["admit"], "not before the provider is asked"

    await rig.gateway.reconciled()
    [(kind, _, (recorded, estimated))] = [entry for entry in usage.seen if entry[0] != "admit"]
    assert kind == "record"
    if provider_says:
        assert (recorded, estimated) == (billed, False)
    else:
        assert estimated and recorded.input_tokens > 0  # the gateway's own estimate of the prompt


async def test_a_cut_call_the_ledger_did_not_keep_is_recorded_at_what_the_provider_billed_and_never_settled() -> None:
    usage = _Recording()
    rig = GatewayRig(usage=usage, cut_calls=CutCalls(reconcile_delay_s=0, lookup_timeout_s=0.05))
    provider = StoringTransport(credential="org-1-key", events=[TextDeltaEvent(delta="partial " * 20), reply_events("never")])
    billed = TokenUsage(input_tokens=40, output_tokens=1_234)
    provider.billed["resp_1"] = billed
    settled: list[str] = []

    async def commit_lost(*_args: object, **_kwargs: object) -> object:
        raise ConnectionError("ledger unreachable")

    async def reconcile(*_args: object, **_kwargs: object) -> object:
        settled.append("reconcile")
        raise AssertionError("a commit that was not kept is never reconciled")

    rig.gateway._budget.commit = commit_lost  # type: ignore[method-assign]  # pyright: ignore[reportPrivateUsage]
    rig.gateway._budget.reconcile = reconcile  # type: ignore[method-assign]  # pyright: ignore[reportPrivateUsage]
    outcome = await rig.gateway.chat(rig.token(rig.pin(transport=provider)), {}, _body(stream=True))
    assert isinstance(outcome, ChatStream)
    _ = await anext(outcome.chunks)
    await outcome.chunks.aclose()  # pyright: ignore[reportAttributeAccessIssue]
    await rig.gateway.reconciled()

    assert [(kind, extra) for kind, _, extra in usage.seen if kind != "admit"] == [("record", (billed, False))]
    assert settled == []


async def test_a_stop_waits_for_a_call_still_settling_after_its_caller_left() -> None:
    usage = _Recording()
    rig = GatewayRig(usage=usage)
    rig.transport.events = [reply_events("x", usage=TokenUsage(input_tokens=5, output_tokens=2))]
    committing, release_commit = asyncio.Event(), asyncio.Event()
    commit = rig.gateway._budget.commit  # pyright: ignore[reportPrivateUsage]

    async def slow_commit(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        committing.set()
        await release_commit.wait()
        return await commit(*args, **kwargs)

    rig.gateway._budget.commit = slow_commit  # type: ignore[method-assign]  # pyright: ignore[reportPrivateUsage]
    caller = asyncio.create_task(rig.gateway.chat(rig.token(rig.pin()), {}, _body()))
    await committing.wait()
    _ = caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller

    stopping = asyncio.create_task(rig.gateway.reconciled())
    await asyncio.sleep(0)
    assert not stopping.done(), "the settling call is waited for"
    release_commit.set()
    await stopping
    assert [kind for kind, _, _ in usage.seen] == ["admit", "record"]


async def test_a_stop_waits_for_a_release_still_running_after_its_caller_left() -> None:
    releasing, finish = asyncio.Event(), asyncio.Event()

    class _SlowRelease(_Recording):
        async def release(self, call: GatewayCall) -> None:
            releasing.set()
            await finish.wait()
            await super().release(call)

    usage = _SlowRelease()
    rig = GatewayRig(usage=usage)
    rig.transport.fail = TransportError("down", status_code=503)
    caller = asyncio.create_task(rig.gateway.chat(rig.token(rig.pin()), {}, _body()))
    await releasing.wait()
    _ = caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller

    stopping = asyncio.create_task(rig.gateway.reconciled())
    await asyncio.sleep(0)
    assert not stopping.done(), "the release is waited for"
    finish.set()
    await stopping
    assert [kind for kind, _, _ in usage.seen] == ["admit", "release"]
