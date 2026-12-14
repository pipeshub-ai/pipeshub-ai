"""``GatewayUsage`` in memory (``harness_core.gateway.usage``): what a gateway asked and told it, kept for a test to read.

``RecordingGatewayUsage`` admits and records by default. ``refuse`` makes ``admit`` raise that refusal, ``fail`` makes
``record`` raise (a deployment's hook that breaks its own promise, so the gateway's guard is tested), and ``hang`` makes
``record`` wait on that event (a store that stops answering). ``harness_core.testing.contracts.gateway_usage`` is the
port's contract suite; this adapter passes it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, override

from harness_core.gateway.usage import GatewayUsage

if TYPE_CHECKING:
    import asyncio

    from harness_core.gateway.usage import GatewayCall
    from harness_core.kernel.core.responses import TokenUsage
    from harness_core.refusals import HarnessRefusal


class RecordingGatewayUsage(GatewayUsage):
    def __init__(
        self,
        *,
        refuse: HarnessRefusal | None = None,
        refuse_after: int = 0,
        fail: bool = False,
        hang: asyncio.Event | None = None,
    ) -> None:
        super().__init__()
        self.refuse = refuse
        # How many calls are admitted before ``refuse`` applies (0: from the first).
        self.refuse_after = refuse_after
        self.fail = fail
        self.hang = hang
        self.started = 0
        self.stopped = 0
        self.admitted: list[GatewayCall] = []
        self.recorded: list[tuple[GatewayCall, TokenUsage, bool]] = []

    @override
    async def start(self, config_service: object) -> None:
        del config_service
        self.started += 1

    @override
    async def stop(self) -> None:
        self.stopped += 1

    @override
    async def admit(self, call: GatewayCall) -> None:
        self.admitted.append(call)
        if self.refuse is not None and len(self.admitted) > self.refuse_after:
            raise self.refuse

    @override
    async def record(self, call: GatewayCall, usage: TokenUsage, *, estimated: bool) -> None:
        if self.hang is not None:
            _ = await self.hang.wait()
        if self.fail:
            raise RuntimeError("the usage store is down")
        self.recorded.append((call, usage, estimated))


__all__ = ["RecordingGatewayUsage"]
