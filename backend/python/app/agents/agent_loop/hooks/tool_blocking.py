"""`ToolErrorTracker`: replaces `_get_blocked_tools`'s consecutive-failure
tracking (`app/modules/agents/qna/tool_system.py`) for the agent-loop path.

The legacy implementation blocks a tool by excluding it from the NEXT
`_load_all_tools()` call — a fresh `ToolRegistry` per planner iteration made
that natural. agent-loop builds `ToolRegistry` once per request
(`PipesHubToolLoader.load()`, Phase 3) and doesn't register toolset groups
for PipesHub tools, so `RunScope.visible_tools` (the plan's original
`ctx.scope.turn.run.visible_tools.discard(...)` sketch) is never consulted
by `agent_loop.agent.tool_loop.tool_schemas_for_turn` in that configuration
— every registered tool's schema is resent to the model every turn
regardless of `visible_tools`. A PRE_TOOL_USE `deny()` achieves the same
practical outcome (the tool stops executing and the model is told why) and
works regardless of toolset-group configuration, so that's the mechanism
used here instead.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from app.agent_loop_lib.tools.executor import MAX_LOGGED_TOOL_NAME
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from app.agent_loop_lib.hooks.middleware.context import (
        ToolCallContext,
        ToolResultContext,
    )
    from app.agent_loop_lib.hooks.middleware.pipeline import Next

logger = logging.getLogger(__name__)

_DEFAULT_ERROR_THRESHOLD = 3
# Turns a blocked tool sits out before the model may try it once more (FIX-P1-F1: the message said "temporarily"
# but nothing lifted the block). Legacy `_get_blocked_tools` lifted it the same way, once the failures slid out of
# its window of recent results.
_DEFAULT_COOLDOWN_TURNS = 2
# Failures that say the tool's service was down, not that the call was wrong: blocking the tool would not stop a
# flailing model, it would take the tool away for the rest of the run once the service is back (FIX-P1 S2: a
# sandbox broker restart disabled run_code and the task's next effect was lost).
SERVICE_DOWN = frozenset({"unavailable"})
# Outage failures keep their own, longer streak, and it only ever pauses the tool (never for the whole request): a
# service that stays down still stops the model retrying every turn (a SWE-bench run made 73 failing run_code calls
# while the sandbox was down), and a probe after each pause picks the tool back up once the service returns.
_OUTAGE_THRESHOLD_EXTRA = 2


class ToolErrorTracker:
    """Tracks consecutive failures per tool path for one request/run.

    Register `pre_tool_use` on PRE_TOOL_USE and `post_tool_use` on
    POST_TOOL_USE (same instance, both events) — see
    `app/agents/agent_loop/factory.py`.
    """

    def __init__(self, threshold: int = _DEFAULT_ERROR_THRESHOLD, cooldown_turns: int = _DEFAULT_COOLDOWN_TURNS) -> None:
        self._threshold = threshold
        self._cooldown_turns = cooldown_turns
        self._outage_threshold = threshold + _OUTAGE_THRESHOLD_EXTRA
        self._consecutive_errors: dict[str, int] = {}
        self._consecutive_outages: dict[str, int] = {}
        # Last turn_index that already contributed a failure to each streak —
        # makes `record()` turn-aware instead of call-aware. One map per streak,
        # so an ordinary failure in an outage's turn still counts (and the
        # other way round), and each pause counts from its own streak's turn.
        self._last_error_turn: dict[str, int] = {}
        self._last_outage_turn: dict[str, int] = {}

    def is_blocked(self, tool_path: str, turn_index: int | None = None) -> bool:
        return self._block(tool_path, turn_index) is not None

    def _block(self, tool_path: str, turn_index: int | None) -> tuple[int, str] | None:
        """``None``: not blocked. Otherwise ``(turns_left, kind)``, ``kind`` being the streak behind the block
        (``failures`` or ``outage``). ``turns_left`` ``0``: blocked for the rest of the request (no turn to count a
        pause by); otherwise the turns of the pause still to come, this one included: it starts after the turn of
        the failure that reached the threshold, and a failure on the first turn after it pauses the tool again
        (the streak is still over the threshold). An outage streak only pauses, so it needs a turn to count by."""
        block: tuple[int, str] | None = None
        if self._consecutive_errors.get(tool_path, 0) >= self._threshold:
            last = self._last_error_turn.get(tool_path)
            if turn_index is None or last is None:
                return 0, "failures"
            block = self._pause(last, turn_index, "failures")
        last = self._last_outage_turn.get(tool_path)
        if turn_index is not None and last is not None and self._consecutive_outages.get(tool_path, 0) >= self._outage_threshold:
            outage = self._pause(last, turn_index, "outage")
            if outage is not None and (block is None or outage[0] > block[0]):
                block = outage
        return block

    def _pause(self, last: int, turn_index: int, kind: str) -> tuple[int, str] | None:
        left = last + self._cooldown_turns - turn_index + 1
        return (left, kind) if left > 0 else None

    def record(self, tool_path: str, *, is_error: bool, turn_index: int | None = None, outage: bool = False) -> None:
        """A success resets the streak — only *consecutive* failures count,
        matching the legacy blocked-tools semantics.

        `turn_index`, when given, makes the streak count turns rather than
        calls. Parallel tool calls within one turn are gathered concurrently
        (see `Agent.step()`), so several calls to the same tool in one turn
        fail or succeed together from the model's perspective — that's one
        attempt fanned out, not `N` independent "tries in a row". Without
        this guard, a single turn issuing `threshold` parallel calls to a
        flaky tool would block it after ONE turn instead of `threshold`
        separate turns.

        `outage` counts the failure in the separate outage streak: it
        neither adds to nor breaks the streak of real failures. A real
        failure ends the outage streak: the service answered.
        """
        if is_error:
            streaks, last_turns, threshold = (
                (self._consecutive_outages, self._last_outage_turn, self._outage_threshold) if outage
                else (self._consecutive_errors, self._last_error_turn, self._threshold)
            )
            if turn_index is not None and last_turns.get(tool_path) == turn_index:
                return
            # A live run never records a denied call; a run rebuilt from its journal reads one as a failure.
            if self.is_blocked(tool_path, turn_index):
                return
            if not outage:
                # The service answered, so any outage is over: a stale outage streak must not pause the tool again.
                self._consecutive_outages.pop(tool_path, None)
                self._last_outage_turn.pop(tool_path, None)
            streaks[tool_path] = streaks.get(tool_path, 0) + 1
            if turn_index is not None:
                last_turns[tool_path] = turn_index
            if streaks[tool_path] == threshold:
                log_event(
                    logger, "tool.blocked", level=logging.WARNING,
                    tool_path=tool_path[:MAX_LOGGED_TOOL_NAME],   # an unknown tool's path holds the model's name
                    consecutive_failures=threshold, kind="outage" if outage else "failures",
                )
        else:
            self._consecutive_errors.pop(tool_path, None)
            self._consecutive_outages.pop(tool_path, None)
            self._last_error_turn.pop(tool_path, None)
            self._last_outage_turn.pop(tool_path, None)

    async def pre_tool_use(self, ctx: ToolCallContext, next_fn: Next) -> None:
        turn_index = ctx.scope.turn.turn_index if ctx.scope is not None else None
        block = self._block(ctx.tool_path, turn_index)
        if block is not None:
            left, kind = block
            if kind == "failures":
                failed = f"Tool at {ctx.tool_path!r} has failed {self._threshold}+ times in a row"
            else:
                failed = f"The service behind tool {ctx.tool_path!r} was unavailable {self._outage_threshold}+ times in a row"
            if left == 0:
                ctx.deny(
                    f"{failed} and is disabled for the rest of this request. Use a different tool or approach.",
                    code="consecutive_failures",
                )
            else:
                turns = "1 turn" if left == 1 else f"{left} turns"
                ctx.deny(
                    f"{failed}, so it is paused for {turns} (this one included). Use a different tool or "
                    "approach meanwhile; after that you may try it again, and another failure pauses it again.",
                    code="consecutive_failures",
                )
            return
        await next_fn()

    async def post_tool_use(self, ctx: ToolResultContext, next_fn: Next) -> None:
        await next_fn()
        response = ctx.tool_response
        turn_index = ctx.scope.turn.turn_index if ctx.scope is not None else None
        self.record(
            ctx.tool_path, is_error=not response.success, turn_index=turn_index,
            outage=not response.success and response.error_code in SERVICE_DOWN,
        )


__all__ = ["SERVICE_DOWN", "ToolErrorTracker"]
