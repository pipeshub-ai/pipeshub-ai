"""The states of a store move and the moves between them. Pure: no store is read here; the orchestrator asks before each step.

Online, the application keeps running until the window (``WINDOW``): the document store's cut-over holds it read-only, the graph
source is fenced, drained and verified, then the document store flips and the graph store is switched. Offline, every writer is
stopped first, so there is nothing to capture or follow.

The document store's flip is the run's point of no return. Before it, a failure in the window thaws and the run goes back to
following; after it nothing thaws, and only the graph goes back to its fence until it can be switched too.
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


class IllegalTransition(RuntimeError):
    pass


@dataclass(frozen=True)
class Position:
    mode: Mode
    state: State
    docs_flipped: bool = False      # the document store's flip committed
    graph_switched: bool = False    # the graph store's switch committed


def _flipped_window(p: Position) -> bool:
    return p.docs_flipped and not p.graph_switched


def can_move(p: Position, dst: State, *, resume: bool = False) -> bool:
    src, mode = p.state, p.mode
    if src in _DONE:
        return False
    if src is S.NEEDS_OPERATOR:
        return resume and dst in PATHS[mode] and dst not in _DONE
    if dst is S.NEEDS_OPERATOR:
        return True
    if dst is S.CANCELLED:
        if p.docs_flipped:
            return False
        return src in ONLINE_PATH[:ONLINE_PATH.index(S.FROZEN)] if mode is Mode.ONLINE else src in OFFLINE_PATH[:-2]
    if _flipped_window(p):
        return (dst is S.FENCED and src in (S.FENCED, S.DRAINED, S.BULK, S.VERIFIED_FINAL)) or (src, dst) in _REFENCE[mode] \
            or (src, dst) == (S.VERIFIED_FINAL, S.FLIPPED)
    if mode is Mode.ONLINE and not p.docs_flipped:
        if dst is S.THAWING:
            return src in WINDOW
        if src is S.THAWING:
            return dst is S.FOLLOWING
    return (src, dst) in _FORWARD[mode]


def move(p: Position, dst: State, *, docs_flipped: bool | None = None, graph_switched: bool | None = None,
         resume: bool = False) -> Position:
    """``p`` moved to ``dst``, with the flags the step committed. A flag never goes back to false, and ``flipped`` needs both."""
    if not can_move(p, dst, resume=resume):
        raise IllegalTransition(f"{p.mode} run: {p.state} -> {dst} is not a step")
    nxt = replace(p, state=dst, docs_flipped=p.docs_flipped if docs_flipped is None else docs_flipped,
                  graph_switched=p.graph_switched if graph_switched is None else graph_switched)
    if (p.docs_flipped and not nxt.docs_flipped) or (p.graph_switched and not nxt.graph_switched):
        raise IllegalTransition("a store's flip cannot be undone by a step")
    if dst is S.FLIPPED and not (nxt.docs_flipped and nxt.graph_switched):
        raise IllegalTransition("flipped needs the document store flipped and the graph store switched")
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
    FINISH_RETIRE = "finish_retire"     # PostgreSQL is the store but MongoDB was not retired: finish that, never thaw
    THAW = "thaw"                       # frozen and no cut-over holds it: unfreeze
    WAIT = "wait"                       # a cut-over still holds it: it flips or thaws itself
    NONE = "none"                       # not frozen
    OPERATOR = "operator"               # a state the run cannot repair


def docs_decision(t: DocsTruth, expected_epoch: int | None) -> DocsAction:
    """What a resumed run does about the document store. ``expected_epoch``: the store epoch the run's flip sets (``None`` when the
    flip does not bump it, offline)."""
    if t.backend == "postgres":
        if t.fence == "retired":
            return DocsAction.SWITCH_FORWARD if expected_epoch in (None, t.epoch) else DocsAction.OPERATOR
        return DocsAction.FINISH_RETIRE if t.fence == "readonly" else DocsAction.OPERATOR
    if t.backend == "mongo":
        if t.fence in ("readonly", "draining"):
            return DocsAction.WAIT if t.hold_held else DocsAction.THAW
        if t.fence == "active":
            return DocsAction.NONE
    return DocsAction.OPERATOR
