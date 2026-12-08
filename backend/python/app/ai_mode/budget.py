"""How much one model call may use, per AI mode, before the endpoint has been probed.

A mode's policy says what is allowed; a budget says how big a call may be. Token counts live here, never in the
contract file, because they depend on the endpoint serving the call. ``budget_for`` returns the mode's starting
values; a probe of the endpoint may only lower them. ``None`` means "keep today's behaviour", which is what cloud
gets, so a cloud org's calls are unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Final, Protocol

if TYPE_CHECKING:
    from app.ai_mode.contract import AiMode
    from app.ai_mode.resolver import ResolvedMode


@dataclass(frozen=True)
class EndpointBudget:
    # The whole prompt of one call, in tokens.
    max_prompt_tokens: int | None
    # Retrieved evidence placed in one call, in tokens.
    evidence_tokens: int | None
    # Earlier turns replayed into one call, in tokens.
    history_tokens: int | None
    # The answer's max_tokens.
    max_output_tokens: int | None
    # Seconds before one model call is abandoned.
    call_timeout_s: float | None
    # When history passes history_tokens, drop oldest turns down to this, so the prompt prefix breaks rarely.
    history_low_tokens: int | None = None

    def lowered_to(self, other: EndpointBudget) -> EndpointBudget:
        """The stricter of the two for every field; a probe can lower a budget, never raise it."""
        merged = replace(
            self,
            max_prompt_tokens=_min(self.max_prompt_tokens, other.max_prompt_tokens),
            evidence_tokens=_min(self.evidence_tokens, other.evidence_tokens),
            history_tokens=_min(self.history_tokens, other.history_tokens),
            max_output_tokens=_min(self.max_output_tokens, other.max_output_tokens),
            call_timeout_s=_min(self.call_timeout_s, other.call_timeout_s),
            history_low_tokens=_min(self.history_low_tokens, other.history_low_tokens),
        )
        # Lowering the cap alone would leave the low mark above it, and compaction would then fire on every turn.
        return replace(merged, history_low_tokens=_min(merged.history_low_tokens, merged.history_tokens))


def _min(a: float | None, b: float | None) -> float | None:  # type: ignore[misc]
    if a is None:
        return b
    if b is None:
        return a
    return min(a, b)


UNCHANGED: Final = EndpointBudget(None, None, None, None, None)

# Starting values: cpu from the measured prompt and decode rates of a 4B-class model on 16 cores, the others from
# the mode table. The probe and the evaluation tune them; they only ever go down from here.
STARTING_BUDGETS: Final[dict[str, EndpointBudget]] = {
    "cloud": UNCHANGED,
    "cpu": EndpointBudget(
        max_prompt_tokens=4_000, evidence_tokens=1_200, history_tokens=1_200, max_output_tokens=500,
        call_timeout_s=90.0, history_low_tokens=400,
    ),
    "gpu_small": EndpointBudget(
        max_prompt_tokens=16_000, evidence_tokens=6_000, history_tokens=4_000, max_output_tokens=1_000,
        call_timeout_s=120.0, history_low_tokens=1_500,
    ),
    "gpu_large": EndpointBudget(
        max_prompt_tokens=None, evidence_tokens=None, history_tokens=None, max_output_tokens=2_000,
        call_timeout_s=None,
    ),
}


class BudgetProbe(Protocol):
    async def probed(self, mode: AiMode, model_key: str | None) -> EndpointBudget | None:
        """What the endpoint serving this call can take; ``None``: not probed, so no change."""
        ...


class NoProbe:
    async def probed(self, mode: AiMode, model_key: str | None) -> EndpointBudget | None:
        return None


async def budget_for(
    resolved: ResolvedMode, model_key: str | None = None, probe: BudgetProbe | None = None
) -> EndpointBudget:
    """The budget for one call made under ``resolved``: the mode's starting values, lowered by the probe."""
    if not resolved.private:
        # Cloud keeps today's calls exactly; no probe result may add a bound to them.
        return UNCHANGED
    start = STARTING_BUDGETS.get(resolved.mode)
    if start is None:
        # A mode this build does not know: the strictest Private budget, never an unbounded one.
        start = STARTING_BUDGETS["cpu"]
    probed = await (probe or NoProbe()).probed(resolved.mode, model_key)
    return start if probed is None else start.lowered_to(probed)
