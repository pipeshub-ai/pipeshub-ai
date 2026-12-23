"""The states of a store move and the moves between them. Pure: no store is read here; the orchestrator asks before each step.

Online, the application keeps running until the window (``WINDOW``): the document store's cut-over holds it read-only, the graph
source is fenced, drained and verified, then the document store flips and the graph store is switched. Offline, every writer is
stopped first, so there is nothing to capture or follow.

The document store's flip is the run's point of no return. It is recorded the moment it commits, by the step
``verified_final -> verified_final`` that sets ``docs_flipped``, before the graph switch. Before it, a failure in the window thaws
and the run goes back to following; after it nothing thaws, and only the graph goes back to its fence until it can be switched too.
A blocked run (``needs_operator``) resumes only to the state it stopped in.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from enum import StrEnum


class State(StrEnum):
    PLANNED = "planned"
    CAPTURE_ARMED = "capture_armed"
    BULK = "bulk"
    FOLLOWING = "following"
    VERIFIED_PRE = "verified_pre"
    FROZEN = "frozen"
    FENCED = "fenced"
    DRAINED = "drained"
    VERIFIED_FINAL = "verified_final"
    FLIPPED = "flipped"
    REVERSE_FOLLOWING = "reverse_following"
    RETIRED = "retired"
    THAWING = "thawing"
    NEEDS_OPERATOR = "needs_operator"
    CANCELLED = "cancelled"


class Mode(StrEnum):
    ONLINE = "online"
    OFFLINE = "offline"


S = State
ONLINE_PATH = (S.PLANNED, S.CAPTURE_ARMED, S.BULK, S.FOLLOWING, S.VERIFIED_PRE, S.FROZEN, S.FENCED, S.DRAINED, S.VERIFIED_FINAL,
               S.FLIPPED, S.REVERSE_FOLLOWING, S.RETIRED)
OFFLINE_PATH = (S.PLANNED, S.FROZEN, S.FENCED, S.BULK, S.VERIFIED_FINAL, S.FLIPPED, S.RETIRED)
PATHS = {Mode.ONLINE: ONLINE_PATH, Mode.OFFLINE: OFFLINE_PATH}
WINDOW = frozenset({S.FROZEN, S.FENCED, S.DRAINED, S.VERIFIED_FINAL})      # online: the application is held read-only
_DONE = frozenset({S.RETIRED, S.CANCELLED})
_FORWARD = {m: frozenset(zip(p, p[1:], strict=False)) for m, p in PATHS.items()}
# After the document store flipped, the graph alone goes back to its fence: these steps take it to the switch again.
_REFENCE = {Mode.ONLINE: frozenset({(S.FENCED, S.DRAINED), (S.DRAINED, S.VERIFIED_FINAL)}),
            Mode.OFFLINE: frozenset({(S.FENCED, S.BULK), (S.BULK, S.VERIFIED_FINAL)})}
_REFENCE_STATES = {m: frozenset(s for step in steps for s in step) for m, steps in _REFENCE.items()}   # docs flipped, graph not
_SWITCHED = frozenset({S.FLIPPED, S.REVERSE_FOLLOWING, S.RETIRED})                                   # both stores moved


class IllegalTransition(RuntimeError):
    pass


@dataclass(frozen=True)
class Position:
    mode: Mode
    state: State
    docs_flipped: bool = False      # the document store's flip committed
    graph_switched: bool = False    # the graph store's switch committed
    blocked_at: State | None = None  # in needs_operator: the state the run stopped in, and the only one it resumes to

    def __post_init__(self) -> None:
        if not _consistent(self):        # e.g. a row rebuilt without blocked_at would leave a run with no way out
            raise ValueError(f"no run can be at {self}")


def _consistent(p: Position) -> bool:
    blocked = p.state is S.NEEDS_OPERATOR
    if blocked != (p.blocked_at is not None):
        return False
    s = p.blocked_at if blocked else p.state
    if s is S.NEEDS_OPERATOR or (blocked and s in _DONE):
        return False
    if s not in PATHS[p.mode] and s is not S.CANCELLED and not (s is S.THAWING and p.mode is Mode.ONLINE):
        return False
    if p.graph_switched:
        return p.docs_flipped and s in _SWITCHED
    if p.docs_flipped:
        return s in _REFENCE_STATES[p.mode]
    return s not in _SWITCHED


def _flipped_window(p: Position) -> bool:
    return p.docs_flipped and not p.graph_switched


def _may_cancel(p: Position) -> bool:
    # Offline, the graph's fence may be set from frozen on, and cancelled releases nothing. Position refuses a flag in these states.
    return p.state in (ONLINE_PATH[:ONLINE_PATH.index(S.FROZEN)] if p.mode is Mode.ONLINE else (S.PLANNED,))


def _step(p: Position, dst: State, *, docs_flipped: bool | None, graph_switched: bool | None, resume: bool) -> Position | str:
    """The position ``p`` moves to, or why it may not. Flags are judged on the step: the document store's flip is recorded only by
    ``verified_final -> verified_final``, the graph's switch only on ``-> flipped`` after it, and neither goes back."""
    src, mode = p.state, p.mode
    df = p.docs_flipped if docs_flipped is None else docs_flipped
    gs = p.graph_switched if graph_switched is None else graph_switched

    def nxt() -> Position:
        return Position(mode, dst, df, gs)

    if src in _DONE:
        return f"the run is {src}"
    if (p.docs_flipped and not df) or (p.graph_switched and not gs):
        return "a store's flip cannot be undone by a step"
    docs_set, graph_set = df and not p.docs_flipped, gs and not p.graph_switched
    if dst is S.FLIPPED and not (df and gs):
        return "flipped needs the document store flipped and the graph store switched"
    if docs_set and ((src, dst) != (S.VERIFIED_FINAL, S.VERIFIED_FINAL) or graph_set):
        return "the document store's flip is recorded only by verified_final -> verified_final, before the graph switch"
    if graph_set and dst is not S.FLIPPED:
        return "the graph's switch is recorded only on -> flipped"
    if src is S.NEEDS_OPERATOR:
        if docs_set or graph_set:
            return "a blocked run records no flip"
        if dst is S.CANCELLED and not resume and _may_cancel(replace(p, state=p.blocked_at, blocked_at=None)):
            return nxt()
        if resume and dst is p.blocked_at:
            return nxt()
        return f"a blocked run resumes only to {p.blocked_at}"
    if resume:
        return "only a blocked run resumes"
    if dst is S.NEEDS_OPERATOR:
        return replace(p, state=dst, blocked_at=src)
    if dst is S.CANCELLED:
        return nxt() if _may_cancel(p) else "a reset is allowed only before the freeze"
    if (src, dst) == (S.VERIFIED_FINAL, S.VERIFIED_FINAL):
        return nxt() if docs_set else "verified_final -> verified_final only records the document store's flip"
    if _flipped_window(p):
        ok = (dst is S.FENCED and src in (S.FENCED, S.DRAINED, S.BULK, S.VERIFIED_FINAL)) or (src, dst) in _REFENCE[mode] \
            or (src, dst) == (S.VERIFIED_FINAL, S.FLIPPED)
    elif mode is Mode.ONLINE and (dst is S.THAWING or src is S.THAWING):
        ok = src in WINDOW if dst is S.THAWING else dst is S.FOLLOWING
    else:
        ok = (src, dst) in _FORWARD[mode]
    return nxt() if ok else f"{mode} run: {src} -> {dst} is not a step"


def can_move(p: Position, dst: State, *, docs_flipped: bool | None = None, graph_switched: bool | None = None,
             resume: bool = False) -> bool:
    return isinstance(_step(p, dst, docs_flipped=docs_flipped, graph_switched=graph_switched, resume=resume), Position)


def move(p: Position, dst: State, *, docs_flipped: bool | None = None, graph_switched: bool | None = None,
         resume: bool = False) -> Position:
    """``p`` moved to ``dst``, with the flags the step committed (``None``: unchanged). ``resume``: leave ``needs_operator``."""
    nxt = _step(p, dst, docs_flipped=docs_flipped, graph_switched=graph_switched, resume=resume)
    if isinstance(nxt, str):
        raise IllegalTransition(f"{p.state} -> {dst}: {nxt}")
    return nxt


def on_failure(p: Position) -> State:
    """Where a failed step leaves the run: the same state, to be tried again, unless the window has to be undone first."""
    if p.state is S.NEEDS_OPERATOR or p.state in _DONE:
        return p.state
    if _flipped_window(p):
        return S.FENCED
    if p.mode is Mode.ONLINE and not p.docs_flipped and p.state in WINDOW:
        return S.THAWING
    return p.state


@dataclass(frozen=True)
class DocsTruth:
    """The document store as it stands: ``platform.store_epoch`` (``backend``, ``epoch``), the Mongo fence's mode, and whether a
    cut-over still holds its lock (it may be another process's)."""

    backend: str
    epoch: int
    fence: str
    hold_held: bool


class DocsAction(StrEnum):
    SWITCH_FORWARD = "switch_forward"   # the flip committed and MongoDB is retired: go on to the graph switch
    FINISH_RETIRE = "finish_retire"     # PostgreSQL is the store but MongoDB was not retired, and no cut-over is still at it: finish
    THAW = "thaw"                       # frozen and no cut-over holds it: unfreeze
    WAIT = "wait"                       # a cut-over still holds it: it flips, retires or thaws itself
    NONE = "none"                       # not frozen
    OPERATOR = "operator"               # a state the run cannot repair


def docs_decision(t: DocsTruth, expected_epoch: int | None) -> DocsAction:
    """What a resumed run does about the document store. ``expected_epoch``: the store epoch the run's flip sets (``None`` when the
    flip does not bump it, offline)."""
    if t.backend == "postgres":
        if expected_epoch not in (None, t.epoch):    # another flip's: never finish or follow it
            return DocsAction.OPERATOR
        if t.fence == "retired":
            return DocsAction.SWITCH_FORWARD
        if t.fence == "readonly":
            return DocsAction.WAIT if t.hold_held else DocsAction.FINISH_RETIRE
        return DocsAction.OPERATOR
    if t.backend == "mongo":
        if t.fence in ("readonly", "draining"):
            return DocsAction.WAIT if t.hold_held else DocsAction.THAW
        if t.fence == "active":
            return DocsAction.NONE
    return DocsAction.OPERATOR
