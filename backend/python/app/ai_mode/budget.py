"""How much one model call may use, per AI mode, before the endpoint has been probed.

A mode's policy says what is allowed; a budget says how big a call may be. Token counts live here, never in the
contract file, because they depend on the endpoint serving the call. ``budget_for`` returns the mode's starting
values; a probe of the endpoint may only lower them. ``None`` means "keep today's behaviour", which is what cloud
gets, so a cloud org's calls are unchanged.
"""

from __future__ import annotations

import json
import logging
import math
import os
from dataclasses import dataclass, fields, replace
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
    # Readable passages retrieval keeps before rerank and the cut: more candidates, never a bigger prompt.
    first_stage_k: int | None = None
    # One fetch_record result, in tokens, within what the turn's evidence has left.
    fetch_tokens: int | None = None
    # The most seconds a rerank may add before the first word; the passages not scored by then keep retrieval order.
    rerank_timeout_s: float | None = None
    # One fetch_record result of a whole-record read (mode "full", or a request judged to need the whole document), in
    # tokens, within what the prompt leaves after the system prompt, history, the request and the evidence. A turn
    # that needs whole documents shrinks its evidence to make this room, never its history. None: fetch_tokens.
    full_fetch_tokens: int | None = None
    # Thinking one call may do before its answer, in tokens, and only when the asker chose a reasoning effort. On top
    # of max_output_tokens, so the answer keeps its own room. None: the chosen effort's budget.
    thinking_tokens: int | None = None
    # The most seconds the extent seam's judges may take together, from its start, before the evidence is placed; past
    # it the turn keeps the whole-read decision its own rules made. None: the seam is off.
    extent_deadline_s: float | None = None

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
            first_stage_k=_min(self.first_stage_k, other.first_stage_k),
            fetch_tokens=_min(self.fetch_tokens, other.fetch_tokens, other.evidence_tokens),
            full_fetch_tokens=_min(self.full_fetch_tokens, other.full_fetch_tokens, other.evidence_tokens),
            rerank_timeout_s=_min(self.rerank_timeout_s, other.rerank_timeout_s),
            thinking_tokens=_min(self.thinking_tokens, other.thinking_tokens),
            extent_deadline_s=_min(self.extent_deadline_s, other.extent_deadline_s),
        )
        # Lowering the cap alone would leave the low mark above it, and compaction would then fire on every turn.
        return replace(merged, history_low_tokens=_min(merged.history_low_tokens, merged.history_tokens))


def _min(*values: float | None) -> float | None:  # type: ignore[misc]
    known = [v for v in values if v is not None]
    return min(known) if known else None


UNCHANGED: Final = EndpointBudget(None, None, None, None, None)

# Starting values: cpu from the measured prompt and decode rates of a 4B-class model on 16 cores, the others from
# the mode table. The probe and the evaluation tune them; they only ever go down from here.
STARTING_BUDGETS: Final[dict[str, EndpointBudget]] = {
    "cloud": UNCHANGED,
    "cpu": EndpointBudget(
        max_prompt_tokens=4_000, evidence_tokens=1_200, history_tokens=1_200, max_output_tokens=500,
        call_timeout_s=90.0, history_low_tokens=400, first_stage_k=50, fetch_tokens=600, thinking_tokens=256,
        # A whole-record read's own size: what it shows of a long list grew from 600 to 1,800 tokens and no further
        # (the prompt's low-water room holds about 1,600 rendered on a first turn), at about 4 s more prefill on a
        # dedicated box (170 tokens a second).
        full_fetch_tokens=1_800,
        # The model's first word takes about 7.8 s p95 on a dedicated box at one request and the search's other stages
        # under 0.5 s; the rerank gets at most 2.5 s, so a busy host keeps its reranked order at the cost of the 10 s.
        rerank_timeout_s=2.5,
        extent_deadline_s=1.5,
    ),
    "gpu_small": EndpointBudget(
        max_prompt_tokens=16_000, evidence_tokens=6_000, history_tokens=4_000, max_output_tokens=1_000,
        call_timeout_s=120.0, history_low_tokens=1_500, first_stage_k=50, fetch_tokens=3_000, full_fetch_tokens=3_000,
        thinking_tokens=1_024, extent_deadline_s=1.0,
    ),
    "gpu_large": EndpointBudget(
        max_prompt_tokens=None, evidence_tokens=None, history_tokens=None, max_output_tokens=2_000,
        call_timeout_s=None, first_stage_k=100, extent_deadline_s=1.0,
    ),
}

# A chosen reasoning effort's thinking budget: the token budgets the Bedrock Claude effort mapping uses (aimodels).
THINKING_TOKENS_BY_EFFORT: Final[dict[str, int]] = {
    "low": 1_024, "medium": 2_048, "high": 4_096, "xhigh": 4_096, "max": 4_096,
}
# A thinking call gets this much more time per thinking token: the measured cpu decode rate of a 4B-class model on
# 16 threads (about 13 tokens a second), the slowest a Private mode runs.
THINKING_DECODE_TOKENS_PER_S: Final = 13.0
# Once an answer is streaming, its call may take as long as its output limit needs at this rate: a model writing slower
# than this has stalled. Below the slowest cpu rate measured on a shared host (about 6 tokens a second).
ANSWER_FLOOR_TOKENS_PER_S: Final = 4.0


def thinking_tokens_for(budget: EndpointBudget, effort: object) -> int | None:
    """The thinking cap of one call that asks for ``effort``; None: no thinking. No effort, or ``none``, is off. An
    effort this build does not know gets the smallest budget, never an unbounded one."""
    if not isinstance(effort, str) or effort in ("", "none", "off"):
        return None
    by_effort = THINKING_TOKENS_BY_EFFORT.get(effort, min(THINKING_TOKENS_BY_EFFORT.values()))
    cap = _min(budget.thinking_tokens, by_effort)
    return int(cap) if cap else None


logger = logging.getLogger(__name__)

# The deployment's tuning of a Private mode's starting budget, e.g. for an evaluation sweep (restart to apply):
# {"cpu": {"evidence_tokens": 1600, "first_stage_k": 100, "fetch_tokens": 1200}}. A probe still lowers the result.
TUNING_ENV: Final = "PIPESHUB_PRIVATE_AI_BUDGET"
_TUNABLE: Final = frozenset(f.name for f in fields(EndpointBudget))


def _tuned(mode: str, start: EndpointBudget) -> EndpointBudget:
    raw = os.environ.get(TUNING_ENV, "").strip()
    if not raw:
        return start
    try:
        tuning = json.loads(raw)
        values = tuning.get(mode, {}) if isinstance(tuning, dict) else None
        if not isinstance(values, dict) or any(
            key not in _TUNABLE or isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or value <= 0
            for key, value in values.items()
        ):
            raise ValueError("unreadable tuning")
    except ValueError:
        # Field counts only: the value is configuration, and a typo in it is not worth echoing to the log.
        logger.warning("ai_mode.budget_tuning_ignored", extra={"mode": mode, "env_chars": len(raw)})
        return start
    return replace(start, **values) if values else start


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
    start = _tuned(resolved.mode, start)
    probed = await (probe or NoProbe()).probed(resolved.mode, model_key)
    return start if probed is None else start.lowered_to(probed)
