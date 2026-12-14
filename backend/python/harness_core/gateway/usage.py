"""What a gateway call is recorded and checked as beyond the run's ledger account: an extension point, ``GatewayUsage``.

The run's budget ledger bounds the run by its own budget. An engine reaches its model only through this gateway, so
a build that also records every model call where the rest of the product's usage is recorded, or checks a balance the
person or the org draws on before the call spends, supplies a ``GatewayUsage`` (the app's
``RunUsagePort.gateway_usage``). The gateway asks it before it reserves a call (``admit``, which may refuse), tells it
what a call used once it is committed (``record``), and tells it of a call that ended before any output or was never
sent (``release``).

``NO_GATEWAY_USAGE`` does nothing: a call's spend is its ledger account's alone.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from harness_core.budget.errors import BudgetRefused

if TYPE_CHECKING:
    from collections.abc import Mapping

    from harness_core.kernel.core.responses import TokenUsage


@dataclass(frozen=True, slots=True)
class GatewayCall:
    """One model call, as a usage hook sees it."""

    org_id: str
    run_id: str
    session_id: str
    actor_id: str | None
    completion_id: str
    # The model name on the wire and the provider as the route's configuration names it.
    model: str
    provider: str
    # The gateway's estimate of the prompt, in tokens.
    prompt_tokens: int
    # The grant's other string fields, for an edition's own use (``RunModelGrant.carried``).
    carried: tuple[tuple[str, str], ...] = ()
    # The route's configured entry without its secrets (``ResolvedRoute.metering``); empty: the route has none.
    metering: Mapping[str, object] = field(default_factory=dict[str, object])


class UsageRefused(BudgetRefused):
    """The usage check refused the call: the person or org it is charged to has nothing left to spend (402, not retried)."""

    reason_code = "usage_refused"


class GatewayUsage:
    """Records and checks a gateway call's spend beyond the run's ledger account. This class is the no-op default."""

    async def admit(self, call: GatewayCall) -> None:
        """Before anything is reserved or sent. Raises ``UsageRefused`` when the call must not spend."""
        del call

    async def record(self, call: GatewayCall, usage: TokenUsage, *, estimated: bool) -> None:
        """The call was served, once per admitted call: ``usage`` is the provider's counts, or the gateway's estimate.
        Recorded whether or not the run's ledger kept the charge (the provider served it either way); a cut call the
        provider can be asked about is recorded after that lookup, at what it billed when it says. Never raises."""
        del call, usage, estimated

    async def release(self, call: GatewayCall) -> None:
        """The call ended before any output, or was never sent: nothing to record. Never raises."""
        del call


NO_GATEWAY_USAGE: Final = GatewayUsage()

__all__ = ["NO_GATEWAY_USAGE", "GatewayCall", "GatewayUsage", "UsageRefused"]
