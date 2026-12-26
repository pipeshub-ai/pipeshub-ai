"""Drives a store move one step at a time: the machine (``machine.py``) says which steps there are, the stages act, and the run row
(``run.py``) records every step before its act, so the next leader can resume a run whose leader died at any point.

Each step saves ``entering`` with the position it goes to, runs its act on every stage (the document store's first), then saves the
new position. Acts are idempotent: a resumed run runs the act it was entering again. The document store's flip is the exception: a
run resumed at it, or in the online window, first asks the document store what happened (``machine.docs_decision``). A failed step
saves the step that undoes it as ``entering`` with the failure, and a thaw in place first saves the stages still to thaw
(``to_thaw``), so a run that dies at either point undoes it on resume before it goes forward. A step's last failed try also
saves ``block_after``, so a run that dies in that undo still blocks once a resumed run has finished it.
"""
from __future__ import annotations

import asyncio
import copy
import time
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol, cast

from app.migrations.store_migrate.machine import (
    PATHS,
    WINDOW,
    DocsAction,
    DocsTruth,
    Mode,
    Position,
    State,
    can_move,
    docs_decision,
    move,
    on_failure,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from app.migrations.store_migrate.run import Run, RunStore

S = State
MAX_TRIES = 3                      # a step that fails this often in a row blocks the run (needs_operator)
_THAW = "thaw"                     # the tries of a thaw in place (after a failed freeze, or on resume), counted like a step's
# How long before the cut-over's own freeze budget (``--max-freeze``) the run's window must end. The run checks its deadline just
# before the flip line, so what must fit in the margin is only what can come after that check and before the cut-over reads the
# line: the line's write and read (milliseconds), a stall of either process's event loop or garbage collector (seconds), and a step
# of the wall clock both read (seconds). The cut-over's budget starts when it froze, after the run set its deadline, so the freeze
# itself is extra slack. Too small a margin is safe, only slower: a flip that comes too late is refused, the cut-over unfreezes,
# and the run counts a try and goes round again. The window also covers the cut-over's drain before its freeze (up to its
# ``--drain-wait``, 300 s by default), which spends window time with nothing frozen yet: safe, only less time for the final steps.
FREEZE_MARGIN_S = 15.0

_VERB = {
    Mode.ONLINE: {(S.PLANNED, S.CAPTURE_ARMED): "arm", (S.CAPTURE_ARMED, S.BULK): "bulk", (S.BULK, S.FOLLOWING): "follow",
                  (S.FOLLOWING, S.VERIFIED_PRE): "verify_pre", (S.VERIFIED_PRE, S.FROZEN): "freeze", (S.FROZEN, S.FENCED): "fence",
                  (S.FENCED, S.DRAINED): "drain", (S.DRAINED, S.VERIFIED_FINAL): "verify_final", (S.THAWING, S.FOLLOWING): "follow",
                  (S.FLIPPED, S.REVERSE_FOLLOWING): "reverse", (S.REVERSE_FOLLOWING, S.RETIRED): "retire"},
    Mode.OFFLINE: {(S.PLANNED, S.FROZEN): "freeze", (S.FROZEN, S.FENCED): "fence", (S.FENCED, S.BULK): "bulk",
                   (S.BULK, S.VERIFIED_FINAL): "verify_final", (S.FLIPPED, S.RETIRED): "retire"},
}


class RunCorrupt(RuntimeError):
    """The run row holds a position no run can be in. Nothing was changed."""


class UsageError(ValueError):
    """The run was asked for something this build cannot do (exit 2)."""


class Retryable(Exception):  # a stage's answer, not a failure: try again shortly
    """Not yet, try again: for example the change feed is held back by an open transaction."""


class WindowExpired(RuntimeError):
    """The online window's deadline passed before the document store flipped."""


class _Stopped(RuntimeError):
    pass


class SwitchOutcomeUnknown(RuntimeError):
    """The graph switch failed and the run row could not be read to see whether it committed. Nothing is saved over the row:
    the next leader resumes from it."""


class Outcome(StrEnum):
    RETIRED = "retired"
    PAUSED = "paused"                      # waits for the operator's confirmation of the next step
    STOPPED = "stopped"                    # asked to stop: at a point the run can be left at
    NEEDS_OPERATOR = "needs_operator"


class Stage(Protocol):
    """One store's part of the move. A stage does nothing for a verb that is not its own."""

    name: str

    async def preflight(self, mode: Mode) -> None: ...

    async def arm(self) -> None: ...

    async def bulk(self) -> None: ...

    async def follow(self) -> None: ...

    async def verify_pre(self) -> None: ...

    async def freeze(self) -> None: ...

    async def fence(self) -> None: ...

    async def drain(self) -> None: ...

    async def verify_final(self) -> None: ...

    # Raises when a fence it set no longer holds, read from the store itself, never from this process: a resumed run's graph switch
    # relies on it, and a fence that lapsed (its session gone) sends the graph round its re-fence, drain and re-verify again.
    async def probe(self) -> None: ...

    async def thaw(self) -> None: ...

    async def reverse(self) -> None: ...

    async def retire(self) -> None: ...


class DocsStage(Stage, Protocol):
    max_freeze_s: float                         # the cut-over's freeze budget: past it, it unfreezes and refuses the flip

    async def truth(self) -> DocsTruth: ...

    async def flip(self, job: int, gen: int) -> None: ...   # returns once the flip committed

    async def finish_retire(self) -> None: ...     # idempotent: revokes the old store's write roles, reports writers left


def _entering(p: Position) -> dict[str, Any]:
    return {"state": str(p.state), "docs_flipped": p.docs_flipped, "graph_switched": p.graph_switched}


def save_position(run: Run, p: Position) -> None:
    run.progress.update(mode=str(p.mode), state=str(p.state), docs_flipped=p.docs_flipped, graph_switched=p.graph_switched,
                        blocked_at=None if p.blocked_at is None else str(p.blocked_at), entering=None)


def _flag(progress: dict[str, Any], key: str) -> bool:
    v = progress.get(key, False)
    if not isinstance(v, bool):
        raise TypeError(f"{key} is {v!r}, not true or false")
    return v


def _check_row(g: dict[str, Any], p: Position) -> None:
    """The rest of the row the orchestrator reads: the step in hand, the tries, the window's deadline and the docs epoch."""
    if p.mode is Mode.ONLINE and type(g.get("docs_epoch")) is not int:       # without it a resumed run would follow anyone's flip
        raise TypeError(f"an online run's docs_epoch is {g.get('docs_epoch')!r}, not the store epoch its flip sets")
    entering = g.get("entering")
    if entering is not None:
        if not isinstance(entering, dict):
            raise TypeError(f"entering is {entering!r}, not a position")
        to = State(entering["state"])
        if to is S.NEEDS_OPERATOR:                   # blocking is saved at once, never entered: a resume would run it as an act
            raise ValueError("entering needs_operator is not a step a run enters")
        if not can_move(p, to, docs_flipped=_flag(entering, "docs_flipped"), graph_switched=_flag(entering, "graph_switched")):
            raise ValueError(f"entering {entering!r} is not a step from {p.state}")
    tries = g.get("tries", {})
    if not isinstance(tries, dict) or any(not isinstance(k, str) or type(v) is not int or v < 0 for k, v in tries.items()):
        raise TypeError(f"tries is {tries!r}, not counts by step")
    thaw = g.get("to_thaw", [])
    if not isinstance(thaw, list) or any(not isinstance(name, str) for name in thaw):
        raise TypeError(f"to_thaw is {thaw!r}, not the names of the stages still to thaw")
    marker = g.get("block_after")
    if marker is not None:                      # the step whose last try failed: a step, with its tries spent
        src, sep, dst = marker.partition(">") if isinstance(marker, str) else ("", "", "")
        if not sep or src not in State.__members__.values() or dst not in State.__members__.values() \
                or tries.get(marker, 0) < MAX_TRIES:
            raise ValueError(f"block_after is {marker!r}, not a step whose {MAX_TRIES} tries are spent")
    until = g.get("window_until")
    if until is not None and (isinstance(until, bool) or not isinstance(until, (int, float))):
        raise TypeError(f"window_until is {until!r}, not a time")


def load_position(run: Run) -> Position:
    """The run's position, as its row saved it. A row no run can be in raises ``RunCorrupt``, which says what to do."""
    g = run.progress
    try:
        blocked, mode = g.get("blocked_at"), Mode(g["mode"])
        p = Position(mode, State(g["state"]), _flag(g, "docs_flipped"), _flag(g, "graph_switched"),
                     None if blocked is None else State(blocked))
        _check_row(g, p)
        return p
    except (KeyError, ValueError, TypeError) as e:
        saved = {k: g.get(k) for k in ("mode", "state", "docs_flipped", "graph_switched", "blocked_at", "docs_epoch", "entering",
                                       "tries", "window_until", "to_thaw", "block_after")}
        raise RunCorrupt(
            f"store move job {run.job}: its saved position {saved} is not one a run can be in ({e}); nothing was changed. "
            f"Compare the stores with `status`, then end job {run.job}, or set its position by hand to the one the stores show."
        ) from e


class Orchestrator:
    """Drives one run, led by this process (the store attached it). ``stages`` come with the document store's first."""

    def __init__(self, store: RunStore, run: Run, stages: Sequence[Stage], *, switch_graph: Callable[[Run], Awaitable[None]],
                 window_s: float | None = None, retry_every: float = 5.0, now: Callable[[], float] = time.time,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        if not stages or stages[0].name != "docs":
            raise ValueError("the document store's stage comes first: it freezes first and thaws first")
        budget = cast("DocsStage", stages[0]).max_freeze_s
        window_s = budget - FREEZE_MARGIN_S if window_s is None else window_s
        if window_s > budget - FREEZE_MARGIN_S:
            raise ValueError(f"the window ({window_s:g} s) must end {FREEZE_MARGIN_S:g} s before the cut-over's freeze budget "
                             f"({budget:g} s)")
        self._store, self._run, self._stages = store, run, list(stages)
        self._switch_graph = switch_graph       # commits the graph switch and saves the run, in one transaction
        self._window_s, self._retry_every, self._now, self._sleep = window_s, retry_every, now, sleep
        self._stopping = False
        self._flip_sent = False                 # set once the flip line went out in the step in hand

    def stop(self) -> None:
        """Stop at the next point a run can be left at: in the online window after thawing; after the docs flip, at ``flipped``."""
        self._stopping = True

    @property
    def _docs(self) -> DocsStage:
        return cast("DocsStage", self._stages[0])

    async def drive(self, *, resume: bool = False, confirm_rolled: bool = False, confirm_retire: bool = False) -> Outcome:
        p = load_position(self._run)
        if p.mode is Mode.ONLINE and any(s.name == "kv" for s in self._stages):
            raise UsageError("the key-value store moves only offline, with its writers stopped: run it with --offline")
        if p.state is S.NEEDS_OPERATOR and not resume:
            return Outcome.NEEDS_OPERATOR
        for s in self._stages:
            await s.preflight(p.mode)
        if p.state is S.NEEDS_OPERATOR:
            self._run.progress["tries"] = {}
            nxt = move(p, cast("State", p.blocked_at), resume=True)
            # Blocked after the docs flip: the graph's fence may have lapsed and come back since its last verify, which a probe
            # cannot tell. Fence, drain and verify again before the switch, entered in the resume's own save.
            refence = nxt.docs_flipped and not nxt.graph_switched and nxt.state is not S.FENCED
            p = await self._commit(p, nxt, entering=move(nxt, S.FENCED) if refence else None)
        p = await self._reconcile(p)
        if "block_after" in self._run.progress and p.state is not S.NEEDS_OPERATOR:   # the undo of a last try, now finished
            p = await self._commit(p, move(p, S.NEEDS_OPERATOR))
        while True:
            if p.state is S.NEEDS_OPERATOR:
                return Outcome.NEEDS_OPERATOR
            if p.state is S.RETIRED:
                await self._store.finish(self._run, "done")
                return Outcome.RETIRED
            if self._stopping:
                if self._in_window(p):
                    p = await self._step(p, S.THAWING, {})
                    continue
                if not (p.docs_flipped and not p.graph_switched):
                    return Outcome.STOPPED
            dst, flags = self._next(p)
            if (dst is S.REVERSE_FOLLOWING and not confirm_rolled) or (dst is S.RETIRED and not confirm_retire):
                return Outcome.PAUSED
            p = await self._step(p, dst, flags)

    @staticmethod
    def _in_window(p: Position) -> bool:
        return p.mode is Mode.ONLINE and not p.docs_flipped and p.state in WINDOW

    @staticmethod
    def _next(p: Position) -> tuple[State, dict[str, bool]]:
        if p.state is S.THAWING:
            return S.FOLLOWING, {}
        if p.state is S.VERIFIED_FINAL and not p.docs_flipped:
            return S.VERIFIED_FINAL, {"docs_flipped": True}
        if p.state is S.VERIFIED_FINAL and not p.graph_switched:
            return S.FLIPPED, {"graph_switched": True}
        if p.docs_flipped and not p.graph_switched:         # the graph alone goes round to its switch again
            return {S.FENCED: S.DRAINED if p.mode is Mode.ONLINE else S.BULK, S.DRAINED: S.VERIFIED_FINAL,
                    S.BULK: S.VERIFIED_FINAL}[p.state], {}
        path = PATHS[p.mode]
        return path[path.index(p.state) + 1], {}

    async def _commit(self, p: Position, nxt: Position, *, entering: Position | None = None) -> Position:
        if nxt.state is S.NEEDS_OPERATOR:
            self._run.progress.pop("block_after", None)
        save_position(self._run, nxt)
        if entering is not None:
            self._run.progress["entering"] = _entering(entering)
        self._run.note("transition", src=str(p.state), dst=str(nxt.state), at=self._now())
        await self._store.save(self._run)
        return nxt

    async def _step(self, p: Position, dst: State, flags: dict[str, bool]) -> Position:
        nxt = move(p, dst, **flags)
        key, g = f"{p.state}>{dst}", self._run.progress
        if dst is S.FROZEN and p.mode is Mode.ONLINE:
            g["window_until"] = self._now() + self._window_s
        g["entering"] = _entering(nxt)
        await self._store.save(self._run)
        self._flip_sent = False
        try:
            await self._act(p, nxt, key)
        except SwitchOutcomeUnknown:
            raise
        except Exception as e:  # any failed act is recorded and routed by the machine; a crash is not caught
            return await self._failed(p, nxt, key, e)
        if nxt.graph_switched and not p.graph_switched:
            return nxt                                      # saved with the switch
        g.setdefault("tries", {}).pop(key, None)
        return await self._commit(p, nxt)

    async def _act(self, p: Position, nxt: Position, key: str) -> None:
        # Online before the docs flip, from the freeze on, every act ends by the window's deadline (the cut-over's budget is later).
        bounded = p.mode is Mode.ONLINE and not p.docs_flipped and nxt.state is not S.THAWING and (
            p.state in WINDOW or nxt.state is S.FROZEN)
        # After the document store flipped, only the graph goes round again: the document store stays where it is.
        stages = self._stages[1:] if p.docs_flipped and not p.graph_switched else self._stages
        if nxt.docs_flipped and not p.docs_flipped:
            for s in self._stages:                          # every fence still held, right before the flip line
                await self._call(s.probe, bounded=bounded)
            self._check_deadline(bounded=bounded)
            if self._stopping:
                raise _Stopped("asked to stop before the flip")
            self._flip_sent = True
            await self._docs.flip(self._run.job, self._run.gen)
            return
        if nxt.graph_switched and not p.graph_switched:
            for s in stages:                                # the graph's fence still held, right before the switch
                await s.probe()
            before = copy.deepcopy(self._run.progress)
            save_position(self._run, nxt)
            self._run.progress.setdefault("tries", {}).pop(key, None)
            self._run.note("transition", src=str(p.state), dst=str(nxt.state), at=self._now())
            try:
                await self._switch_graph(self._run)
            except Exception as e:
                # The switch and its save commit together, so the row says whether it did, even when the error came after the commit.
                try:
                    saved = await self._store.load(self._run)
                except Exception as le:
                    raise SwitchOutcomeUnknown("the graph switch failed and the run row could not be read") from le
                committed = saved.get("graph_switched") is True and saved.get("gen") == self._run.gen
                self._run.progress.clear()
                self._run.progress.update(saved if committed else before)
                if not committed:
                    raise
                self._run.note("switch_reported", error=type(e).__name__, at=self._now())   # committed: kept, not undone
            return
        verb = "thaw" if nxt.state is S.THAWING else "fence" if nxt.state is S.FENCED else _VERB[p.mode][(p.state, nxt.state)]
        for s in stages:
            await self._call(getattr(s, verb), bounded=bounded)
        if nxt.state is S.VERIFIED_FINAL:                   # verified only while every fence held to the end of the verify
            for s in stages:
                await self._call(s.probe, bounded=bounded)

    def _check_deadline(self, *, bounded: bool) -> None:
        if bounded and self._now() > self._run.progress.get("window_until", float("inf")):
            raise WindowExpired("the online window's deadline passed")

    async def _call(self, act: Callable[[], Awaitable[None]], *, bounded: bool) -> None:
        until = self._run.progress.get("window_until", float("inf"))
        while True:
            try:
                if bounded and until != float("inf"):
                    # Cut at the deadline; with no time left, wait_for cancels the act before it starts.
                    await asyncio.wait_for(act(), timeout=max(0.0, until - self._now()))
                else:
                    await act()
                return
            except TimeoutError as e:
                if not bounded:
                    raise
                raise WindowExpired("an act was still running at the online window's deadline") from e
            except Retryable as e:
                if not bounded:
                    raise
                if self._now() + self._retry_every > until:
                    raise WindowExpired("the online window's deadline passed while a stage asked to wait") from e
                await self._sleep(self._retry_every)

    async def _thaw_listed(self, p: Position) -> Position:
        """Thaw in place, document store first, the stages the row lists in ``to_thaw``, then drop the list. The list is saved
        first and after each failed try, so a run that dies here thaws them on resume before anything freezes again, and its tries
        add up across leaders. The last blocks the run with the list kept."""
        g = self._run.progress
        tries = g.setdefault("tries", {})
        await self._store.save(self._run)
        while True:
            try:
                for s in self._stages:
                    if s.name in g["to_thaw"]:
                        await s.thaw()
                        g["to_thaw"].remove(s.name)
            except Exception as e:  # recorded and counted like a failed step; a crash is not caught
                n = tries[_THAW] = tries.get(_THAW, 0) + 1
                self._run.note("failure", state=str(p.state), dst=_THAW, error=type(e).__name__, at=self._now())
                if n >= MAX_TRIES:
                    return await self._commit(p, move(p, S.NEEDS_OPERATOR))
                await self._store.save(self._run)          # the try, and what is still frozen, before the wait
                await self._sleep(self._retry_every)
                continue
            del g["to_thaw"]
            tries.pop(_THAW, None)
            return p

    async def _failed(self, p: Position, nxt: Position, key: str, e: Exception) -> Position:
        g = self._run.progress
        tries = g.setdefault("tries", {})
        n = tries[key] = tries.get(key, 0) + 1
        if n >= MAX_TRIES:                                  # saved with the failure: blocks after the undo, whoever finishes it
            g["block_after"] = key
        self._run.note("failure", state=str(p.state), dst=str(nxt.state), error=type(e).__name__, at=self._now())
        save_position(self._run, p)
        at = p
        if self._flip_sent:                                 # the flip may have committed: the document store says
            await self._store.save(self._run)               # the try, before any wait on the document store
            p = await self._reconcile_docs(p)
            if p.docs_flipped or p.state is S.NEEDS_OPERATOR:
                return p
        else:
            if p.mode is Mode.ONLINE and nxt.state is S.FROZEN:   # undo what the failed freeze froze before trying again
                g["to_thaw"] = [s.name for s in self._stages]
                if (p := await self._thaw_listed(p)).state is S.NEEDS_OPERATOR:
                    return p
            target = on_failure(p)
            # Thaw in the window, or the graph's re-fence after the docs flip. When the failed step was that target itself, it is
            # retried only within its tries, so the recursion is at most MAX_TRIES deep.
            undo = target is not p.state and (target is not nxt.state or n < MAX_TRIES)
            if undo:                                        # saved with the failure: a run that dies before the undo resumes into it
                g["entering"] = _entering(move(p, target))
            await self._store.save(self._run)
            if undo:
                if target is nxt.state:
                    await self._sleep(self._retry_every)
                p = await self._step(p, target, {})
        if p.state is S.NEEDS_OPERATOR:
            return p
        if n >= MAX_TRIES:                                  # blocked only after the failure's target ran: thawed, or re-fenced
            return await self._commit(p, move(p, S.NEEDS_OPERATOR))
        if p == at:
            await self._sleep(self._retry_every)
        return p

    async def _reconcile(self, p: Position) -> Position:
        """A resumed run near the docs flip, or in the online window, first squares itself with the document store. After the docs
        flip, a step the graph was entering is run again before ``_next`` picks one: it may be the re-fence after a failed switch."""
        g = self._run.progress
        entering = g.get("entering")
        to = State(entering["state"]) if entering else None
        if p.docs_flipped:
            if to is not None and not p.graph_switched:
                return await self._step(p, to, {"graph_switched": _flag(entering, "graph_switched")})
            return p
        window = p.mode is Mode.ONLINE and (p.state in WINDOW or p.state is S.THAWING or to in WINDOW or "to_thaw" in g)
        return await self._reconcile_docs(p) if p.state is S.VERIFIED_FINAL or window else p

    async def _reconcile_docs(self, p: Position) -> Position:
        until = self._run.progress.get("window_until")
        # Waited on until the deadline plus the margin, the earliest a cut-over's budget can end. It may hold longer (its drain
        # comes before its budget, and it holds through its last freeze check). Then this run blocks and that cut-over unfreezes
        # the store itself. Only a resume while an old cut-over lives meets it, and that one sees its input close and aborts.
        limit = self._window_s if until is None else max(0.0, until + FREEZE_MARGIN_S - self._now())
        waited = 0.0
        while True:
            action = docs_decision(await self._docs.truth(), self._run.progress.get("docs_epoch"))
            if action is not DocsAction.WAIT or waited >= limit:
                break
            await self._sleep(self._retry_every)            # a cut-over still holds it: it flips, retires or thaws itself
            waited += self._retry_every
        if action in (DocsAction.SWITCH_FORWARD, DocsAction.FINISH_RETIRE) and p.state is S.VERIFIED_FINAL:
            # A retired fence does not prove the retire's cleanup (its write roles revoked, its writers reported) ran: the cut-over
            # marks the store retired first. finish_retire is idempotent, so it runs whenever a run finds the flip already made.
            try:
                await self._docs.finish_retire()
            except Exception:  # never thaw after the flip: an operator finishes the retire
                return await self._commit(p, move(p, S.NEEDS_OPERATOR))
            self._run.progress.pop("block_after", None)     # the flip committed: the step did not fail
            return await self._commit(p, move(p, S.VERIFIED_FINAL, docs_flipped=True))
        if action in (DocsAction.THAW, DocsAction.NONE):
            if self._in_window(p):
                return await self._step(p, S.THAWING, {})
            g = self._run.progress
            entering = g.get("entering") or {}
            # Frozen by a step that never committed: undo it in place. A freeze the leader died in may have reached any stage,
            # even when the document store is not frozen (its cut-over unfroze it), so all are thawed before going on or stopping.
            if p.mode is Mode.ONLINE and (action is DocsAction.THAW or entering.get("state") == S.FROZEN):
                g["to_thaw"] = [s.name for s in self._stages]
            if "to_thaw" in g:                              # a thaw left pending runs before anything freezes again
                p = await self._thaw_listed(p)
            await self._store.save(self._run)
            return p
        return await self._commit(p, move(p, S.NEEDS_OPERATOR))
