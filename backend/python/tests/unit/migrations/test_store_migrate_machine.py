"""The store move's states: which moves each mode allows, where a failure goes, and what a resumed run does about the document store."""
from itertools import product

import pytest

from app.migrations.store_migrate.machine import (
    OFFLINE_PATH,
    ONLINE_PATH,
    PATHS,
    WINDOW,
    DocsAction,
    DocsTruth,
    IllegalTransition,
    Mode,
    Position,
    State,
    can_move,
    docs_decision,
    move,
    on_failure,
)

S = State


def _forward(path: tuple[State, ...]) -> set[tuple[State, State]]:
    return set(zip(path, path[1:], strict=False))


def test_each_mode_walks_its_own_path() -> None:
    for mode, path in ((Mode.ONLINE, ONLINE_PATH), (Mode.OFFLINE, OFFLINE_PATH)):
        p = Position(mode, path[0])
        for dst in path[1:]:
            if dst is S.FLIPPED:
                p = move(p, S.VERIFIED_FINAL, docs_flipped=True)      # the document store's flip, recorded before the graph switch
                p = move(p, dst, graph_switched=True)
            else:
                p = move(p, dst)
        assert (p.state, p.docs_flipped, p.graph_switched) == (S.RETIRED, True, True)


@pytest.mark.parametrize("mode", list(Mode))
def test_a_graph_switch_that_fails_after_the_recorded_docs_flip_re_fences_the_graph_from_planned(mode) -> None:
    """No hand-built position: every step from ``planned`` is a legal one."""
    path = PATHS[mode]
    p = Position(mode, S.PLANNED)
    for dst in path[1:path.index(S.VERIFIED_FINAL) + 1]:
        p = move(p, dst)
    p = move(p, S.VERIFIED_FINAL, docs_flipped=True)
    assert on_failure(p) is S.FENCED                    # never thawing: the document store already moved
    p = move(p, S.FENCED)
    for dst in ((S.DRAINED,) if mode is Mode.ONLINE else (S.BULK,)):
        p = move(p, dst)
    p = move(p, S.VERIFIED_FINAL)
    p = move(p, S.FLIPPED, graph_switched=True)
    assert (p.state, p.docs_flipped, p.graph_switched) == (S.FLIPPED, True, True)


def test_the_docs_flip_is_recorded_once_and_only_at_verified_final() -> None:
    vf = Position(Mode.ONLINE, S.VERIFIED_FINAL)
    assert not can_move(vf, S.VERIFIED_FINAL)                                       # a self-step records the flip, nothing else
    assert not can_move(move(vf, S.VERIFIED_FINAL, docs_flipped=True), S.VERIFIED_FINAL, docs_flipped=True)
    assert not can_move(Position(Mode.ONLINE, S.DRAINED), S.VERIFIED_FINAL, docs_flipped=True)
    assert not can_move(vf, S.VERIFIED_FINAL, docs_flipped=True, graph_switched=True)


@pytest.mark.parametrize("mode,path", [(Mode.ONLINE, ONLINE_PATH), (Mode.OFFLINE, OFFLINE_PATH)])
def test_no_step_is_skipped_or_taken_backwards(mode, path) -> None:
    ok = _forward(path)
    for src in path:
        for dst in path:
            if (src, dst) in ok:
                continue
            moved = src in (S.FLIPPED, S.REVERSE_FOLLOWING, S.RETIRED)       # a position past the switch carries both flags
            assert not can_move(Position(mode, src, docs_flipped=moved, graph_switched=moved), dst), (src, dst)


def test_the_offline_path_has_no_capture_and_no_follow() -> None:
    assert not {S.CAPTURE_ARMED, S.FOLLOWING, S.VERIFIED_PRE, S.DRAINED, S.REVERSE_FOLLOWING} & set(OFFLINE_PATH)


@pytest.mark.parametrize("mode", list(Mode))
def test_flipped_needs_the_docs_flip_recorded_first_and_then_the_graph_switch(mode) -> None:
    p = _walk_to(mode, S.VERIFIED_FINAL)
    for flags in ({}, {"docs_flipped": True}, {"graph_switched": True}, {"docs_flipped": True, "graph_switched": True}):
        with pytest.raises(IllegalTransition):     # the one-step form never records the commit point
            move(p, S.FLIPPED, **flags)
    p = move(p, S.VERIFIED_FINAL, docs_flipped=True)
    with pytest.raises(IllegalTransition):
        move(p, S.FLIPPED)
    assert move(p, S.FLIPPED, graph_switched=True).state is S.FLIPPED


def test_a_flag_once_set_stays_set() -> None:
    p = move(_docs_flipped(Mode.ONLINE), S.FLIPPED, graph_switched=True)
    with pytest.raises(IllegalTransition):
        move(p, S.REVERSE_FOLLOWING, docs_flipped=False)


@pytest.mark.parametrize("state", sorted(WINDOW))
def test_an_online_failure_in_the_window_thaws_and_goes_back_to_following(state) -> None:
    p = Position(Mode.ONLINE, state)
    assert on_failure(p) is S.THAWING
    p = move(p, S.THAWING)
    assert move(p, S.FOLLOWING).state is S.FOLLOWING


def _docs_flipped(mode: Mode) -> Position:
    """Verified, then the document store's flip recorded: reached by legal steps only."""
    path = PATHS[mode]
    p = Position(mode, S.PLANNED)
    for dst in path[1:path.index(S.VERIFIED_FINAL) + 1]:
        p = move(p, dst)
    return move(p, S.VERIFIED_FINAL, docs_flipped=True)


@pytest.mark.parametrize("state", [S.VERIFIED_FINAL, S.FENCED, S.DRAINED])
def test_after_the_document_store_flipped_nothing_thaws(state) -> None:
    p = _docs_flipped(Mode.ONLINE)
    if state is S.FENCED:
        p = move(p, S.FENCED)
    elif state is S.DRAINED:
        p = move(move(p, S.FENCED), S.DRAINED)
    for dst in (S.THAWING, S.FOLLOWING, S.CANCELLED, S.PLANNED):
        assert not can_move(p, dst), (state, dst)
    assert on_failure(p) is S.FENCED


@pytest.mark.parametrize("mode", list(Mode))
def test_a_failure_after_the_document_store_flipped_re_fences_the_graph_only(mode) -> None:
    p = _docs_flipped(mode)
    assert on_failure(p) is S.FENCED
    p = move(p, S.FENCED)
    assert p.docs_flipped and not p.graph_switched
    if mode is Mode.ONLINE:
        p = move(p, S.DRAINED)
    else:
        assert not can_move(p, S.DRAINED)
    p = move(p, S.VERIFIED_FINAL) if mode is Mode.ONLINE else move(move(p, S.BULK), S.VERIFIED_FINAL)
    assert move(p, S.FLIPPED, graph_switched=True).state is S.FLIPPED


def test_the_graph_only_re_fence_needs_the_document_store_flipped() -> None:
    assert not can_move(Position(Mode.ONLINE, S.VERIFIED_FINAL), S.FENCED)
    with pytest.raises(ValueError, match="no run can be"):              # both stores moved: no run is back at verified_final
        Position(Mode.ONLINE, S.VERIFIED_FINAL, docs_flipped=True, graph_switched=True)


@pytest.mark.parametrize("state", [s for s in OFFLINE_PATH if s not in (S.FLIPPED, S.RETIRED)])
def test_an_offline_failure_before_the_flip_stays_and_is_retried(state) -> None:
    assert on_failure(Position(Mode.OFFLINE, state)) is state
    assert not can_move(Position(Mode.OFFLINE, state), S.THAWING)


@pytest.mark.parametrize("state", [S.PLANNED, S.CAPTURE_ARMED, S.BULK, S.FOLLOWING, S.VERIFIED_PRE])
def test_an_online_failure_before_the_freeze_is_retried_in_place(state) -> None:
    assert on_failure(Position(Mode.ONLINE, state)) is state


def test_a_failure_after_both_flips_only_moves_forward() -> None:
    p = move(_docs_flipped(Mode.ONLINE), S.FLIPPED, graph_switched=True)
    p = move(p, S.REVERSE_FOLLOWING)
    assert on_failure(p) is S.REVERSE_FOLLOWING


def test_reset_is_allowed_only_before_anything_froze() -> None:
    for s in (S.PLANNED, S.CAPTURE_ARMED, S.BULK, S.FOLLOWING, S.VERIFIED_PRE):
        assert can_move(Position(Mode.ONLINE, s), S.CANCELLED)
    for s in (*sorted(WINDOW), S.THAWING):
        assert not can_move(Position(Mode.ONLINE, s), S.CANCELLED), s
    assert can_move(Position(Mode.OFFLINE, S.PLANNED), S.CANCELLED)
    for s in (S.FROZEN, S.FENCED, S.BULK, S.VERIFIED_FINAL):    # offline, the graph's fence may be set from here on
        assert not can_move(Position(Mode.OFFLINE, s), S.CANCELLED), s


def test_needs_operator_holds_until_resumed_to_the_recorded_state() -> None:
    p = move(Position(Mode.ONLINE, S.DRAINED), S.NEEDS_OPERATOR)
    assert (p.blocked_at, on_failure(p)) == (S.DRAINED, S.NEEDS_OPERATOR)
    assert not can_move(p, S.DRAINED)                                  # only a resume leaves it
    assert not can_move(p, S.VERIFIED_FINAL, resume=True)
    assert move(p, S.DRAINED, resume=True) == Position(Mode.ONLINE, S.DRAINED)
    t = move(move(Position(Mode.ONLINE, S.FROZEN), S.THAWING), S.NEEDS_OPERATOR)
    assert move(t, S.THAWING, resume=True).state is S.THAWING          # a blocked thaw resumes as a thaw
    for done in (Position(Mode.ONLINE, S.RETIRED, docs_flipped=True, graph_switched=True), Position(Mode.ONLINE, S.CANCELLED)):
        assert not can_move(done, S.NEEDS_OPERATOR)


def test_a_blocked_run_is_reset_only_where_reset_is_allowed() -> None:
    assert move(move(Position(Mode.ONLINE, S.BULK), S.NEEDS_OPERATOR), S.CANCELLED).state is S.CANCELLED
    assert not can_move(move(Position(Mode.ONLINE, S.FENCED), S.NEEDS_OPERATOR), S.CANCELLED)
    assert not can_move(move(_docs_flipped(Mode.OFFLINE), S.NEEDS_OPERATOR), S.CANCELLED)


def _walk_to(mode: Mode, dst: State) -> Position:
    path = PATHS[mode]
    p = Position(mode, S.PLANNED)
    for d in path[1:path.index(dst) + 1]:
        p = move(p, d)
    return p


def _blocked(p: Position) -> Position:
    return move(p, S.NEEDS_OPERATOR)


# The paths the review probed, each from a position reached by legal steps only.
_FORBIDDEN = {
    "never flipped -> resumed past the flip": (lambda: _blocked(_walk_to(Mode.ONLINE, S.PLANNED)), S.REVERSE_FOLLOWING, {"resume": True}),
    "docs flipped -> blocked -> following": (lambda: _blocked(_docs_flipped(Mode.ONLINE)), S.FOLLOWING, {"resume": True}),
    "docs flipped -> blocked -> planned": (lambda: _blocked(_docs_flipped(Mode.ONLINE)), S.PLANNED, {"resume": True}),
    "thawing -> blocked -> verified_final": (lambda: _blocked(move(_walk_to(Mode.ONLINE, S.FROZEN), S.THAWING)), S.VERIFIED_FINAL,
                                             {"resume": True}),
    "verified_final -> thawing setting docs_flipped": (lambda: _walk_to(Mode.ONLINE, S.VERIFIED_FINAL), S.THAWING, {"docs_flipped": True}),
    "drained -> verified_final setting docs_flipped": (lambda: _walk_to(Mode.ONLINE, S.DRAINED), S.VERIFIED_FINAL, {"docs_flipped": True}),
    "planned -> capture_armed setting graph_switched": (lambda: _walk_to(Mode.ONLINE, S.PLANNED), S.CAPTURE_ARMED, {"graph_switched": True}),
    "planned -> cancelled setting docs_flipped": (lambda: _walk_to(Mode.ONLINE, S.PLANNED), S.CANCELLED, {"docs_flipped": True}),
    "offline fenced -> cancelled": (lambda: _walk_to(Mode.OFFLINE, S.FENCED), S.CANCELLED, {}),
    "verified_final -> flipped setting both flags": (lambda: _walk_to(Mode.ONLINE, S.VERIFIED_FINAL), S.FLIPPED,
                                                     {"docs_flipped": True, "graph_switched": True}),
}


# Positions no run can be in: a row rebuilt into one is refused at once, not left as a run with no way out.
_INCONSISTENT = {
    "blocked without the state it stopped in": {"mode": Mode.ONLINE, "state": S.NEEDS_OPERATOR},
    "blocked_at outside needs_operator": {"mode": Mode.ONLINE, "state": S.BULK, "blocked_at": S.BULK},
    "blocked at a terminal state": {"mode": Mode.ONLINE, "state": S.NEEDS_OPERATOR, "blocked_at": S.CANCELLED},
    "docs flipped before the window": {"mode": Mode.ONLINE, "state": S.BULK, "docs_flipped": True},
    "blocked before the window with docs flipped": {"mode": Mode.ONLINE, "state": S.NEEDS_OPERATOR, "blocked_at": S.BULK, "docs_flipped": True},
    "graph switched without the docs flip": {"mode": Mode.ONLINE, "state": S.FLIPPED, "graph_switched": True},
    "flipped without the flags": {"mode": Mode.ONLINE, "state": S.FLIPPED},
    "retired without the flags": {"mode": Mode.OFFLINE, "state": S.RETIRED},
    "graph switched in the window": {"mode": Mode.ONLINE, "state": S.FENCED, "docs_flipped": True, "graph_switched": True},
    "cancelled after the docs flip": {"mode": Mode.OFFLINE, "state": S.CANCELLED, "docs_flipped": True},
    "a state of the other mode": {"mode": Mode.OFFLINE, "state": S.DRAINED},
    "offline thawing": {"mode": Mode.OFFLINE, "state": S.THAWING},
}


@pytest.mark.parametrize("label", sorted(_INCONSISTENT))
def test_a_position_no_run_can_be_in_is_refused_when_built(label) -> None:
    with pytest.raises(ValueError, match="no run can be"):
        Position(**_INCONSISTENT[label])


@pytest.mark.parametrize("label", sorted(_FORBIDDEN))
def test_the_paths_the_plan_forbids_are_refused(label) -> None:
    start, dst, kw = _FORBIDDEN[label]
    with pytest.raises(IllegalTransition):
        move(start(), dst, **kw)


# Every step from every position a run can reach, written out: "src => dst", positions as state[/D docs flipped][G graph switched].
_STEPS = {
    Mode.ONLINE: """
        planned => capture_armed;  capture_armed => bulk;  bulk => following;  following => verified_pre;  verified_pre => frozen
        frozen => fenced;  fenced => drained;  drained => verified_final
        verified_final => verified_final/D
        frozen => thawing;  fenced => thawing;  drained => thawing;  verified_final => thawing;  thawing => following
        planned => cancelled;  capture_armed => cancelled;  bulk => cancelled;  following => cancelled;  verified_pre => cancelled
        verified_final/D => fenced/D;  fenced/D => fenced/D;  drained/D => fenced/D
        fenced/D => drained/D;  drained/D => verified_final/D;  verified_final/D => flipped/DG
        flipped/DG => reverse_following/DG;  reverse_following/DG => retired/DG""",
    Mode.OFFLINE: """
        planned => frozen;  frozen => fenced;  fenced => bulk;  bulk => verified_final
        verified_final => verified_final/D
        planned => cancelled
        verified_final/D => fenced/D;  fenced/D => fenced/D;  bulk/D => fenced/D
        fenced/D => bulk/D;  bulk/D => verified_final/D;  verified_final/D => flipped/DG
        flipped/DG => retired/DG""",
}


def _label(p: Position) -> str:
    flags = ("D" if p.docs_flipped else "") + ("G" if p.graph_switched else "")
    own = p.state + (f"/{flags}" if flags else "")
    if p.state is S.NEEDS_OPERATOR:
        return f"needs_operator@{_label(Position(p.mode, p.blocked_at, p.docs_flipped, p.graph_switched))}"
    return own


def _expected(mode: Mode) -> set[tuple[str, str, bool]]:
    steps = {(a.strip(), b.strip(), False) for a, b in (e.split("=>") for e in _STEPS[mode].replace("\n", ";").split(";") if e.strip())}
    positions = {a for a, _, _ in steps} | {b for _, b, _ in steps}
    for x in positions - {"retired/DG", "cancelled"}:          # blocked anywhere; resumed only where it stopped; reset where allowed
        blocked = f"needs_operator@{x}"
        steps |= {(x, blocked, False), (blocked, x, True)}
        if (x, "cancelled", False) in steps:
            steps.add((blocked, "cancelled", False))
    return steps


@pytest.mark.parametrize("mode", list(Mode))
def test_every_step_from_every_reachable_position_is_the_plans(mode) -> None:
    """Breadth-first from ``planned`` over every destination, every flag argument and resume or not: the steps the machine allows are
    exactly the listed ones, and ``move`` agrees with ``can_move`` on each."""
    seen, todo, got = set(), [Position(mode, S.PLANNED)], set()
    while todo:
        p = todo.pop()
        if p in seen:
            continue
        seen.add(p)
        for dst, df, gs, resume in product(State, (None, False, True), (None, False, True), (False, True)):
            kw = {"docs_flipped": df, "graph_switched": gs, "resume": resume}
            if can_move(p, dst, **kw):
                nxt = move(p, dst, **kw)
                got.add((_label(p), _label(nxt), resume))
                todo.append(nxt)
            else:
                with pytest.raises(IllegalTransition):
                    move(p, dst, **kw)
    assert got == _expected(mode)


@pytest.mark.parametrize("truth,expected,action", [
    (DocsTruth("postgres", 4, "retired", hold_held=False), 4, DocsAction.SWITCH_FORWARD),
    (DocsTruth("postgres", 4, "retired", hold_held=False), None, DocsAction.SWITCH_FORWARD),     # offline flips without a bump
    (DocsTruth("postgres", 5, "retired", hold_held=False), 4, DocsAction.OPERATOR),              # flipped by someone else
    (DocsTruth("postgres", 4, "readonly", hold_held=False), 4, DocsAction.FINISH_RETIRE),        # F8 updated, did not retire
    (DocsTruth("postgres", 4, "readonly", hold_held=True), 4, DocsAction.WAIT),                  # a child may still be retiring
    (DocsTruth("postgres", 9, "readonly", hold_held=False), 4, DocsAction.OPERATOR),             # another flip's retire: not ours
    (DocsTruth("postgres", 9, "readonly", hold_held=False), None, DocsAction.FINISH_RETIRE),
    (DocsTruth("mongo", 3, "readonly", hold_held=False), 4, DocsAction.THAW),
    (DocsTruth("mongo", 3, "draining", hold_held=False), 4, DocsAction.THAW),
    (DocsTruth("mongo", 3, "readonly", hold_held=True), 4, DocsAction.WAIT),                     # a cut-over still holds it
    (DocsTruth("mongo", 3, "active", hold_held=False), 4, DocsAction.NONE),
    (DocsTruth("mongo", 3, "retired", hold_held=False), 4, DocsAction.OPERATOR),
    (DocsTruth("postgres", 4, "active", hold_held=False), 4, DocsAction.OPERATOR),
])
def test_what_a_resumed_run_does_about_the_document_store(truth, expected, action) -> None:
    assert docs_decision(truth, expected) is action
