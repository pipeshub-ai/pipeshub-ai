"""An engine's model calls through the model gateway are checked and recorded beyond the run's ledger (``GatewayUsage``).

Before a call is reserved the gateway asks the build's ``GatewayUsage`` whether it may spend; once it ends, it tells it
what the call used, with the run's org, person and conversation. A refusal reaches no provider and holds no budget, and
a failing record never keeps the ledger from charging the call.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, override

import pytest

from harness_core.access.types import ENGINE_MODEL_ID
from harness_core.budget.errors import BudgetRefused
from harness_core.budget.types import RunAccountRef
from harness_core.gateway.model_gateway import ChatCompletion
from harness_core.gateway.usage import GatewayCall, GatewayUsage
from harness_core.testing.model_gateway import GatewayRig, body_of

if TYPE_CHECKING:
    from harness_core.kernel.core.responses import TokenUsage

CHAT = {"model": ENGINE_MODEL_ID, "messages": [{"role": "user", "content": "ping"}]}


class _Usage(GatewayUsage):
    def __init__(self, *, refuse: BudgetRefused | None = None, fail: bool = False) -> None:
        self.refuse = refuse
        self.fail = fail
        self.admitted: list[GatewayCall] = []
        self.recorded: list[tuple[GatewayCall, TokenUsage, bool]] = []

    @override
    async def admit(self, call: GatewayCall) -> None:
        self.admitted.append(call)
        if self.refuse is not None:
            raise self.refuse

    @override
    async def record(self, call: GatewayCall, usage: TokenUsage, *, estimated: bool) -> None:
        if self.fail:
            raise RuntimeError("the usage store is down")
        self.recorded.append((call, usage, estimated))


async def _spent(rig: GatewayRig) -> int:
    return (await rig.ledger.remaining(RunAccountRef("org-1", "run-1"))).committed.usd_micros


async def test_a_call_is_checked_before_it_is_sent_and_recorded_once_for_the_runs_person_and_conversation() -> None:
    usage = _Usage()
    rig = GatewayRig(usage=usage)
    token = rig.token(rig.pin())

    outcome = await rig.gateway.chat(token, {}, body_of(CHAT))

    assert isinstance(outcome, ChatCompletion)
    assert len(usage.admitted) == 1
    assert len(usage.recorded) == 1
    call, used, estimated = usage.recorded[0]
    assert (call.org_id, call.run_id, call.session, call.actor) == ("org-1", "run-1", "session-1", "user-1")
    assert call.route.access.model == "gpt-x"
    assert (used.input_tokens, used.output_tokens, estimated) == (10, 5, False)
    assert len(rig.transport.calls) == 1


async def test_a_refused_call_reaches_no_provider_and_holds_no_budget() -> None:
    usage = _Usage(refuse=BudgetRefused("nothing left to spend"))
    rig = GatewayRig(usage=usage)
    token = rig.token(rig.pin())

    with pytest.raises(BudgetRefused):
        _ = await rig.gateway.chat(token, {}, body_of(CHAT))

    assert rig.transport.calls == []
    assert usage.recorded == []
    remaining = await rig.ledger.remaining(RunAccountRef("org-1", "run-1"))
    assert (remaining.reserved.usd_micros, remaining.committed.usd_micros) == (0, 0)


async def test_a_record_that_fails_still_leaves_the_call_charged_on_the_ledger() -> None:
    rig = GatewayRig(usage=_Usage(fail=True))
    token = rig.token(rig.pin())

    outcome = await rig.gateway.chat(token, {}, body_of(CHAT))

    assert isinstance(outcome, ChatCompletion)
    assert await _spent(rig) > 0
