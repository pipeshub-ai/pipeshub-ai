"""What an engine's model call through the gateway is recorded and checked as beyond the run's ledger: ``GatewayUsage``.

The run's budget ledger bounds the run by its own budget (``ModelGateway``'s reserve and commit). A build that also
records every model call where the rest of the product's usage is recorded, or checks a balance the person or the org
draws on before a call spends, supplies ``GatewayUsage`` (as ``RunUsagePort`` does for a run's in-process calls). The
gateway asks it before a call is reserved (``admit``) and tells it what a call used once the call ends (``record``).

``NO_GATEWAY_USAGE`` does nothing: a call's spend is its ledger account's alone.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from harness_core.access.ports import ResolvedRoute
    from harness_core.kernel.core.responses import TokenUsage


@dataclass(frozen=True, slots=True)
class GatewayCall:
    """Whose run one gateway call serves, and the route it reaches."""

    org_id: str
    run_id: str
    # The run's session: the conversation the run answers in.
    session: str
    # The person the run acts for; ``None``: the grant names none.
    actor: str | None
    route: ResolvedRoute


class GatewayUsage:
    """Records and checks a gateway call's spend beyond its ledger account. This class is the no-op default."""

    async def start(self, config_service: object) -> None:
        """The gateway process is about to serve calls. Never raises."""
        del config_service

    async def stop(self) -> None:
        """The gateway process is shutting down. Never raises."""

    async def admit(self, call: GatewayCall) -> None:
        """Before anything is reserved or sent. May raise a ``HarnessRefusal`` when the call must not spend."""
        del call

    async def record(self, call: GatewayCall, usage: TokenUsage, *, estimated: bool) -> None:
        """What the call used: the provider's report, or the gateway's estimate (``estimated``). Never raises."""
        del call, usage, estimated


NO_GATEWAY_USAGE: Final = GatewayUsage()


__all__ = ["NO_GATEWAY_USAGE", "GatewayCall", "GatewayUsage"]
