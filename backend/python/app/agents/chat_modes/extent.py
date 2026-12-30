"""The extent seam of a Private chat turn: one bounded step after the whole-read decision and before the evidence is
placed, in which judges may promote a turn the lexical rules did not mark whole (``READ``), veto a decided read
(``NO_READ_PART``: an ordinary turn; ``NO_READ_SEVERAL``: no read, the whole-document hint kept), or keep it.

The step has one absolute deadline (``EndpointBudget.extent_deadline_s`` from its start; None turns it off). Judges
run one after another inside it, applied judges first, then shadow judges, whose verdicts are only logged. Each runs
under the shared deadline in a wrapper that turns a timeout, an error or a busy model into an abstention, so no
verdict is lost to another judge's timeout and no judge outlives the step. Once the deadline has passed no further
judge starts: it is logged as timed out. Any abstention leaves today's turn.

Judges register here by name (``JUDGES``), in the order they run. ``PIPESHUB_PRIVATE_EXTENT_JUDGES`` and
``PIPESHUB_PRIVATE_EXTENT_SHADOW`` name the applied and the shadow judges (comma lists, empty by default).

``PIPESHUB_PRIVATE_EXTENT_AB=1`` is for an evaluation run only: each turn's arm is read from the configuration store
under the asker and the run id their client chose (``/services/extentAb/arms/<userId>/<runId>``, the enum ``A`` or
``B``), so a run id reused by anybody else reads no arm. Arm A runs no
extent judge, arm B runs the applied list, and the shadow list runs in both; a turn without a readable arm runs no
judge at all.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol, TypeVar

from app.utils.logging_fields import log_event, log_once

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger(__name__)

APPLIED_ENV: Final = "PIPESHUB_PRIVATE_EXTENT_JUDGES"
SHADOW_ENV: Final = "PIPESHUB_PRIVATE_EXTENT_SHADOW"
AB_ENV: Final = "PIPESHUB_PRIVATE_EXTENT_AB"
# The extent side call: an evaluation's arm A never runs it, applied or shadow.
EXTENT_JUDGE: Final = "extent"
# Outside the judges' deadline: a slow store costs this turn at most this much, then the turn runs no judge.
ARM_READ_TIMEOUT_S: Final = 0.5
ARMS: Final = frozenset({"A", "B"})
# One segment of the arm's key.
_USER_ID: Final = re.compile(r"[A-Za-z0-9_-]{1,64}")

Kind = Literal["none", "decided", "candidate"]


@dataclass(frozen=True)
class Verdict:
    kind: Literal["keep", "abstain", "read", "no_read"]
    # abstain: timeout, error or busy; no_read: part or several.
    detail: str | None = None

    def applies_to(self, kind: Kind) -> bool:
        return (self.kind == "read" and kind == "candidate") or (self.kind == "no_read" and kind == "decided")

    @property
    def name(self) -> str:
        return f"{self.kind}_{self.detail}" if self.kind == "no_read" else self.kind


KEEP: Final = Verdict("keep")
READ: Final = Verdict("read")
NO_READ_PART: Final = Verdict("no_read", "part")
NO_READ_SEVERAL: Final = Verdict("no_read", "several")


class JudgeBusy(Exception):
    """The judge found no free model slot (or thread) for its work."""


@dataclass(frozen=True)
class ExtentRequest:
    """What a judge sees: the turn, and the whole-read decision its own rules made."""

    context: Any
    goal: Any
    kind: Kind
    target: str | None
    reason: str | None


class ExtentJudge(Protocol):
    async def __call__(self, request: ExtentRequest) -> Verdict: ...


# The judges this build has, in the order they run (applied before shadow, each list in this order).
JUDGES: dict[str, ExtentJudge] = {}


@dataclass(frozen=True)
class Flags:
    applied: tuple[str, ...] = ()
    shadow: tuple[str, ...] = ()
    ab: bool = False


def _names(env: str) -> list[str]:
    return [name.strip() for name in os.environ.get(env, "").split(",") if name.strip()]


def flags() -> Flags:
    """The judge lists as configured. A name in both lists turns every judge off (logged once); a name this build has
    no judge for is ignored (logged once). Counts only: the values are configuration."""
    applied, shadow = _names(APPLIED_ENV), _names(SHADOW_ENV)
    ab = os.environ.get(AB_ENV, "").strip() == "1"
    both = set(applied) & set(shadow)
    if both:
        if log_once("chat_modes.extent.judge_in_both_lists"):
            log_event(logger, "private.extent_misconfigured", level=logging.ERROR, names_in_both=len(both))
        return Flags(ab=ab)
    unknown = [name for name in (*applied, *shadow) if name not in JUDGES]
    if unknown and log_once("chat_modes.extent.unknown_judges"):
        log_event(logger, "private.extent_unknown_judges", level=logging.WARNING, unknown=len(unknown))
    return Flags(tuple(n for n in JUDGES if n in applied), tuple(n for n in JUDGES if n in shadow), ab)


def deadline_s(context: Any) -> float | None:  # noqa: ANN401 - an AgentContext or a stand-in
    from app.agents.agent_loop.private_turn import turn_profile

    profile = turn_profile(context)
    return profile.budget.extent_deadline_s if profile.private else None


def enabled(context: Any) -> bool:  # noqa: ANN401
    """Whether this turn goes through the seam: a Private turn with a deadline, and a judge or an evaluation arm."""
    if deadline_s(context) is None:
        return False
    configured = flags()
    return bool(configured.applied or configured.shadow or configured.ab)


def _canonical_run_id(run_id: object) -> bool:
    try:
        return isinstance(run_id, str) and str(uuid.UUID(run_id)) == run_id
    except ValueError:
        return False


async def read_arm(config_service: Any, user_id: object, run_id: object) -> tuple[str, str]:  # noqa: ANN401
    """(arm, source): the arm registered for this run of this person, ``A`` or ``B``, else ``none``; the source is ``registered``,
    ``missing`` (no key) or ``error`` (an outage, a timeout or a value that is not an arm)."""
    if config_service is None:
        return "none", "error"
    if not _canonical_run_id(run_id) or not isinstance(user_id, str) or not _USER_ID.fullmatch(user_id):
        return "none", "missing"
    try:
        async with asyncio.timeout(ARM_READ_TIMEOUT_S):
            value = await config_service.get_config(
                f"/services/extentAb/arms/{user_id}/{run_id}", use_cache=False, raise_on_error=True, keep_in_cache=False,
            )
    except Exception:  # an arm that cannot be read runs no judge; the turn goes ahead
        return "none", "error"
    except asyncio.CancelledError:
        if _turn_cancelled():
            raise
        return "none", "error"
    if value is None:
        return "none", "missing"
    return (value, "registered") if isinstance(value, str) and value in ARMS else ("none", "error")


def lineup(configured: Flags, arm: str | None) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(applied, shadow) judges for this turn's arm; outside an evaluation, the lists as configured."""
    if not configured.ab:
        return configured.applied, configured.shadow
    if arm == "B":
        return configured.applied, configured.shadow
    if arm == "A":
        return (), tuple(name for name in configured.shadow if name != EXTENT_JUDGE)
    return (), ()


@dataclass(frozen=True)
class JudgeEntry:
    name: str
    role: Literal["applied", "shadow"]
    verdict: Verdict
    ms: int


@dataclass
class Settled:
    """What the seam decided: the applied verdict that changes the turn (with its judge), and every judge's entry."""

    arm: str | None = None
    arm_source: str | None = None
    chosen: tuple[str, Verdict] | None = None
    entries: list[JudgeEntry] = field(default_factory=list)


def _turn_cancelled() -> bool:
    """Whether the turn itself is being cancelled. A ``CancelledError`` raised while it is not came from inside a
    judge or a store client (one that cancels a task of its own): that is a failure of the judge, not a cancel."""
    task = asyncio.current_task()
    return task is None or task.cancelling() > 0


async def _judged(judge: ExtentJudge, request: ExtentRequest, at: float) -> Verdict:
    from app.utils.error_class import provider_code

    if asyncio.get_running_loop().time() >= at:
        # ``timeout_at`` only cancels at the next suspension: a judge that never suspends would still answer.
        return Verdict("abstain", "timeout")
    try:
        async with asyncio.timeout_at(at):
            verdict = await judge(request)
    except TimeoutError:
        return Verdict("abstain", "timeout")
    except JudgeBusy:
        return Verdict("abstain", "busy")
    except Exception as exc:  # a judge that fails leaves today's turn
        return Verdict("abstain", "busy" if provider_code(exc) == "model_busy" else "error")
    except asyncio.CancelledError:
        if _turn_cancelled():
            raise
        return Verdict("abstain", "error")
    return verdict if isinstance(verdict, Verdict) else Verdict("abstain", "error")


async def settle(request: ExtentRequest, context: Any) -> Settled:  # noqa: ANN401
    """Runs this turn's judges, one after another, each under the one deadline from now."""
    configured = flags()
    settled = Settled()
    if configured.ab:
        settled.arm, settled.arm_source = await read_arm(
            getattr(context, "config_service", None), getattr(context, "user_id", None), context.run_id,
        )
    applied, shadow = lineup(configured, settled.arm)
    seconds = deadline_s(context)
    if request.kind == "none" or seconds is None:
        return settled
    loop = asyncio.get_running_loop()
    at = loop.time() + seconds
    for role, names in (("applied", applied), ("shadow", shadow)):
        for name in names:
            # On the loop's clock, the one the deadline is on.
            started = loop.time()
            verdict = await _judged(JUDGES[name], request, at)
            settled.entries.append(JudgeEntry(name, role, verdict, round((loop.time() - started) * 1000)))
            if role == "applied" and settled.chosen is None and verdict.applies_to(request.kind):
                settled.chosen = (name, verdict)
    return settled


def log_turn(context: Any, request: ExtentRequest, settled: Settled, *, read: bool) -> None:  # noqa: ANN401
    """``private.extent``, on every turn of an evaluation run and every turn a judge ran: ids, enums, counts and ms."""
    if settled.arm is None and not settled.entries:
        return
    chosen = settled.chosen
    log_event(
        logger, "private.extent", arm=settled.arm or "none", arm_source=settled.arm_source,
        run_id=context.run_id, conversation_id=getattr(context, "conversation_id", None), kind=request.kind,
        final_reason=f"{chosen[0]}.{chosen[1].name}" if chosen else request.reason, read=read,
        judges=len(settled.entries),
        verdicts=",".join(
            f"{e.name}/{e.role}/{e.verdict.kind}/{e.verdict.detail or ''}/{e.ms}" for e in settled.entries
        ) or None,
    )


_T = TypeVar("_T")
# The extent thread slot: one judge's thread work at a time in this process, so work a judge leaves behind after its
# deadline is at most one thread beside the chat model.
_thread_slot = threading.Lock()


async def run_in_extent_thread(work: Callable[[], _T]) -> _T:
    """``work()`` in a worker thread if the extent thread slot is free; ``JudgeBusy`` at once if it is not. The slot
    is released by the thread itself when ``work`` ends, never by a judge cancelled at its deadline."""
    if not _thread_slot.acquire(blocking=False):
        raise JudgeBusy
    # Whoever takes this releases the slot: the thread once it starts, or this coroutine if it ends first.
    owner = threading.Lock()

    def run() -> _T:
        if not owner.acquire(blocking=False):
            raise JudgeBusy  # the judge gave up before the thread began
        try:
            return work()
        finally:
            _thread_slot.release()

    try:
        return await asyncio.to_thread(run)
    except BaseException:
        if owner.acquire(blocking=False):
            _thread_slot.release()
        raise
