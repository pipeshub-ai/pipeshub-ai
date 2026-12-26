"""How the durable loop wraps up: what it says as its limits near, and the step it is given to save a file.

A run that reaches a limit used to be told to stop calling tools, and a file the request asked for was lost with the
rounds that would have saved it. Nothing is refused before the limit: the last rounds (``turn_limit.wrap_window``)
say how many are left. A run cut by a limit, and a run about to end after its latest attempt to save failed, gets a
closing step in which only saving and run-ending calls are run (the tool list stays as it was). If it calls anything there it gets one more such
step, to save what is still missing or wrong, and after calls in that one an answer-only turn. A reply without a tool
call ends it at any of these. Nothing here reads the request. The closing steps are journaled, so a resumed attempt
decides as the first one did.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, cast

from harness_core.access.spend import usage_spend
from harness_core.contracts.generated.enums import CUT_SHORT_REASONS
from harness_core.kernel.core.turn_limit import wrap_up_note, wrap_window

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

    from pydantic import JsonValue

    from harness_core.kernel.core.responses import TokenUsage
    from harness_core.kernel.core.turn_limit import CutShort

# Slots: the window as a working round saw it, the run's closing steps (``Closing``), and the notes it put on tool
# results, by call id, so later requests send those results with the same bytes.
WRAP_WINDOW_SLOT: Final = "wrap_window"
CLOSING_SLOT: Final = "closing"
NOTES_ON_RESULTS_SLOT: Final = "wrap_notes"
# The limits a closing step follows; after any other cut the model is not asked for another step.
SAVE_ROUND_REASONS: Final = frozenset({"turns", "budget", "time", "stall"})
SAVE_REFUSED: Final = "wrap_up_refused"


@dataclass(frozen=True, slots=True)
class Closing:
    """The turns given to saving a file, and the limit that cut the run (``None``: the run was ending by itself).
    ``held``: the ref of the answer it was ending on, when a tool gave it and not the turn's text."""

    turns: tuple[int, ...]
    reason: CutShort | None
    held: Mapping[str, JsonValue] | None = None

    @staticmethod
    def of(slot: object) -> Closing | None:
        if not isinstance(slot, dict):
            return None
        held = cast("dict[str, object]", slot)
        turns = held.get("turns")
        if not isinstance(turns, list) or not turns:
            return None
        reason = held.get("reason")
        answer = held.get("held")
        return Closing(
            tuple(int(t) for t in cast("list[int]", turns)),
            cast("CutShort", reason) if reason in CUT_SHORT_REASONS else None,
            cast("dict[str, JsonValue]", answer) if isinstance(answer, dict) else None,
        )

    def slot(self) -> dict[str, JsonValue]:
        slot: dict[str, JsonValue] = {"turns": list(self.turns), "reason": self.reason}
        if self.held is not None:
            slot["held"] = dict(self.held)
        return slot


@dataclass(frozen=True, slots=True)
class SaveAttempt:
    """One completed call that tried to save. ``saved``: every file it meant to save is registered; ``files``: the
    names of those this call registered, which may be some of them when ``saved`` is false."""

    saved: bool
    files: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class WrapRules:
    """What the host knows that the wrap-up needs. ``saves``: whether a tool saves a file. ``attempt``: what a
    completed call (name, arguments, status, result) did about saving, from what its own result says was
    registered; ``None`` when it neither registered a file nor failed to. ``can_save``: the run has a tool that
    saves files."""

    saves: Callable[[str], bool]
    attempt: Callable[[str, Mapping[str, object], str, str], SaveAttempt | None]
    can_save: bool = True
    pricing_model: str = ""


def rounds_by_spend(
    usages: Iterable[TokenUsage], *, model: str, max_tokens: int, max_cost_usd: float, held_tokens: int, held_micros: int
) -> int | None:
    """How many more rounds like the last one the run's token and dollar caps pay for, less what is held for its
    closing calls, from the journaled provider usage of its own responses (children and helper calls are not in it: a
    run they exhaust is cut by the ledger, and still gets its save round). ``None``: nothing to judge by."""
    spent = [usage_spend(usage, model, charges_usd=True) for usage in usages]
    if not spent:
        return None
    last = spent[-1]
    left = [
        (cap - held - sum(values)) // each
        for cap, held, values, each in (
            (max_tokens, held_tokens, [s.tokens for s in spent], last.tokens),
            (int(max_cost_usd * 1_000_000), held_micros, [s.usd_micros for s in spent], last.usd_micros),
        )
        if cap > 0 and each > 0
    ]
    return max(1, min(left)) if left else None


def window_slot(
    turn: int, *, max_turns: int, by_turns: int, by_spend: int | None, short_of_time: bool, can_save: bool
) -> dict[str, JsonValue] | None:
    """The wrap-up window ``turn`` is in, as journaled; ``None`` outside it. The nearest limit names it."""
    size = wrap_window(max_turns)
    left: int | None = by_turns
    limit: CutShort = "turns"
    if by_spend is not None and by_spend < by_turns:
        left, limit = by_spend, "budget"
    if left > size:
        if not short_of_time:
            return None
        left, limit = None, "time"
    return {"turn": turn, "left": left, "limit": limit, "save": can_save}


def _whole_lines(part: str, text: str) -> bool:
    """Whether ``part`` stands in ``text`` on lines of its own: "No." is not a repeat of a line that holds "No."."""
    return f"\n{part}\n" in f"\n{text}\n"


def with_addition(earlier: str, reply: str) -> str:
    """``earlier``, the answer a run had already given, and ``reply``, what it said after being asked to save it and
    saving nothing: both, so nothing is lost; one of them alone only when it holds the other word for word. A
    reworded repeat is shown twice, which is better than losing a line of it."""
    kept, added = earlier.strip(), reply.strip()
    if not kept or _whole_lines(kept, added):
        return reply
    if not added or _whole_lines(added, kept):
        return earlier
    return f"{kept}\n\n{added}"


def note_of(window: object, turn: int) -> str | None:
    """The note of ``turn``'s journaled window; ``None`` when it had none."""
    if not isinstance(window, dict):
        return None
    held = cast("dict[str, object]", window)
    if held.get("turn") != turn:
        return None
    left = held.get("left")
    return wrap_up_note(
        left if isinstance(left, int) else None,
        cast("CutShort", held.get("limit", "turns")),
        can_save=bool(held.get("save")),
    )


def refused_in_save_round() -> str:
    return json.dumps(
        {"error": "Not run: only saving a file runs in this step.", "error_type": SAVE_REFUSED}
    )


__all__ = [
    "CLOSING_SLOT",
    "NOTES_ON_RESULTS_SLOT",
    "SAVE_REFUSED",
    "SAVE_ROUND_REASONS",
    "WRAP_WINDOW_SLOT",
    "Closing",
    "SaveAttempt",
    "WrapRules",
    "note_of",
    "refused_in_save_round",
    "rounds_by_spend",
    "window_slot",
    "with_addition",
]
