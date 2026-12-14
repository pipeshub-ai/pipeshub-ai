"""Contract suite for ``GatewayUsage`` (``harness_core.gateway.usage``): what any build's hook must keep true for the
model gateway that asks it.

Provide a ``usage`` fixture: the hook under test, set up to admit the call (``RecordingGatewayUsage`` in memory, or a
deployment's own over its stores). Each test serves the call through a ``GatewayRig`` gateway over in-memory ports.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from harness_core.access.types import ENGINE_MODEL_ID
from harness_core.budget.types import RunAccountRef
from harness_core.gateway.model_gateway import ChatCompletion
from harness_core.testing.model_gateway import GatewayRig, body_of

if TYPE_CHECKING:
    from harness_core.gateway.usage import GatewayUsage

CHAT = {"model": ENGINE_MODEL_ID, "messages": [{"role": "user", "content": "ping"}]}


class GatewayUsageContract:
    @pytest.fixture
    def usage(self) -> GatewayUsage:
        raise NotImplementedError("provide a usage fixture: a hook that admits the call")

    async def test_gu1_starting_and_stopping_never_raise(self, usage: GatewayUsage) -> None:
        await usage.start(object())
        await usage.stop()
        await usage.stop()

    async def test_gu2_an_admitted_call_is_served_and_charged_once_on_the_ledger(self, usage: GatewayUsage) -> None:
        rig = GatewayRig(usage=usage)
        outcome = await rig.gateway.chat(rig.token(rig.pin()), {}, body_of(CHAT))
        await rig.gateway.reconciled()
        assert isinstance(outcome, ChatCompletion)
        assert len(rig.transport.calls) == 1
        left = await rig.ledger.remaining(RunAccountRef("org-1", "run-1"))
        assert left.committed.usd_micros > 0
        assert left.reserved.usd_micros == 0, "the call's reservation is settled, none left open"

    async def test_gu3_each_call_of_a_run_is_served_whatever_the_hook_records(self, usage: GatewayUsage) -> None:
        rig = GatewayRig(usage=usage)
        token = rig.token(rig.pin())
        for _ in range(2):
            _ = await rig.gateway.chat(token, {}, body_of(CHAT))
        await rig.gateway.reconciled()
        assert len(rig.transport.calls) == 2


__all__ = ["GatewayUsageContract"]
