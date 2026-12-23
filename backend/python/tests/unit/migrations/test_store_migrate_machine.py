"""The store move's states: which moves each mode allows, where a failure goes, and what a resumed run does about the document store."""
import pytest

from app.migrations.store_migrate.machine import (
    OFFLINE_PATH,
    ONLINE_PATH,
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
            flags = {"docs_flipped": True, "graph_switched": True} if dst is S.FLIPPED else {}
            p = move(p, dst, **flags)
        assert p.state is S.RETIRED


@pytest.mark.parametrize("mode,path", [(Mode.ONLINE, ONLINE_PATH), (Mode.OFFLINE, OFFLINE_PATH)])
def test_no_step_is_skipped_or_taken_backwards(mode, path) -> None:
    ok = _forward(path)
    for src in path:
        for dst in path:
            if (src, dst) in ok:
                continue
            assert not can_move(Position(mode, src), dst), (src, dst)


def test_the_offline_path_has_no_capture_and_no_follow() -> None:
    assert not {S.CAPTURE_ARMED, S.FOLLOWING, S.VERIFIED_PRE, S.DRAINED, S.REVERSE_FOLLOWING} & set(OFFLINE_PATH)


def test_flipped_needs_both_stores_switched() -> None:
    p = Position(Mode.ONLINE, S.VERIFIED_FINAL)
    for flags in ({}, {"docs_flipped": True}, {"graph_switched": True}):
        with pytest.raises(IllegalTransition):
            move(p, S.FLIPPED, **flags)
    assert move(p, S.FLIPPED, docs_flipped=True, graph_switched=True).state is S.FLIPPED


def test_a_flag_once_set_stays_set() -> None:
    p = move(Position(Mode.ONLINE, S.VERIFIED_FINAL), S.FLIPPED, docs_flipped=True, graph_switched=True)
    with pytest.raises(IllegalTransition):
        move(p, S.REVERSE_FOLLOWING, docs_flipped=False)


@pytest.mark.parametrize("state", sorted(WINDOW))
def test_an_online_failure_in_the_window_thaws_and_goes_back_to_following(state) -> None:
    p = Position(Mode.ONLINE, state)
    assert on_failure(p) is S.THAWING
    p = move(p, S.THAWING)
    assert move(p, S.FOLLOWING).state is S.FOLLOWING


@pytest.mark.parametrize("state", sorted(WINDOW | {S.THAWING}))
def test_after_the_document_store_flipped_nothing_thaws(state) -> None:
    p = Position(Mode.ONLINE, state, docs_flipped=True)
    assert not can_move(p, S.THAWING)
    assert not can_move(p, S.FOLLOWING)
    if state is not S.THAWING:
        assert on_failure(p) is S.FENCED


@pytest.mark.parametrize("mode", list(Mode))
def test_a_failure_after_the_document_store_flipped_re_fences_the_graph_only(mode) -> None:
    p = Position(mode, S.VERIFIED_FINAL, docs_flipped=True)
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
    assert not can_move(Position(Mode.ONLINE, S.VERIFIED_FINAL, docs_flipped=True, graph_switched=True), S.FENCED)


@pytest.mark.parametrize("state", [s for s in OFFLINE_PATH if s not in (S.FLIPPED, S.RETIRED)])
def test_an_offline_failure_before_the_flip_stays_and_is_retried(state) -> None:
    assert on_failure(Position(Mode.OFFLINE, state)) is state
    assert not can_move(Position(Mode.OFFLINE, state), S.THAWING)


@pytest.mark.parametrize("state", [S.PLANNED, S.CAPTURE_ARMED, S.BULK, S.FOLLOWING, S.VERIFIED_PRE])
def test_an_online_failure_before_the_freeze_is_retried_in_place(state) -> None:
    assert on_failure(Position(Mode.ONLINE, state)) is state


def test_a_failure_after_both_flips_only_moves_forward() -> None:
    p = Position(Mode.ONLINE, S.REVERSE_FOLLOWING, docs_flipped=True, graph_switched=True)
    assert on_failure(p) is S.REVERSE_FOLLOWING


def test_reset_is_allowed_only_before_anything_froze_online_or_flipped_offline() -> None:
    for s in (S.PLANNED, S.CAPTURE_ARMED, S.BULK, S.FOLLOWING, S.VERIFIED_PRE):
        assert can_move(Position(Mode.ONLINE, s), S.CANCELLED)
    for s in (*sorted(WINDOW), S.THAWING, S.FLIPPED, S.REVERSE_FOLLOWING):
        assert not can_move(Position(Mode.ONLINE, s), S.CANCELLED), s
    for s in (S.PLANNED, S.FROZEN, S.FENCED, S.BULK, S.VERIFIED_FINAL):
        assert can_move(Position(Mode.OFFLINE, s), S.CANCELLED)
    assert not can_move(Position(Mode.OFFLINE, S.VERIFIED_FINAL, docs_flipped=True), S.CANCELLED)
    assert not can_move(Position(Mode.OFFLINE, S.FLIPPED, docs_flipped=True, graph_switched=True), S.CANCELLED)


def test_needs_operator_holds_until_resumed_to_the_recorded_state() -> None:
    p = move(Position(Mode.ONLINE, S.DRAINED), S.NEEDS_OPERATOR)
    assert on_failure(p) is S.NEEDS_OPERATOR
    assert move(p, S.DRAINED, resume=True).state is S.DRAINED
    assert not can_move(p, S.FLIPPED)
    for done in (S.RETIRED, S.CANCELLED):
        assert not can_move(Position(Mode.ONLINE, done), S.NEEDS_OPERATOR)


@pytest.mark.parametrize("truth,expected,action", [
    (DocsTruth("postgres", 4, "retired", hold_held=False), 4, DocsAction.SWITCH_FORWARD),
    (DocsTruth("postgres", 4, "retired", hold_held=False), None, DocsAction.SWITCH_FORWARD),     # offline flips without a bump
    (DocsTruth("postgres", 5, "retired", hold_held=False), 4, DocsAction.OPERATOR),              # flipped by someone else
    (DocsTruth("postgres", 4, "readonly", hold_held=False), 4, DocsAction.FINISH_RETIRE),        # F8 updated, did not retire
    (DocsTruth("postgres", 4, "readonly", hold_held=True), 4, DocsAction.FINISH_RETIRE),
    (DocsTruth("mongo", 3, "readonly", hold_held=False), 4, DocsAction.THAW),
    (DocsTruth("mongo", 3, "draining", hold_held=False), 4, DocsAction.THAW),
    (DocsTruth("mongo", 3, "readonly", hold_held=True), 4, DocsAction.WAIT),                     # a cut-over still holds it
    (DocsTruth("mongo", 3, "active", hold_held=False), 4, DocsAction.NONE),
    (DocsTruth("mongo", 3, "retired", hold_held=False), 4, DocsAction.OPERATOR),
    (DocsTruth("postgres", 4, "active", hold_held=False), 4, DocsAction.OPERATOR),
])
def test_what_a_resumed_run_does_about_the_document_store(truth, expected, action) -> None:
    assert docs_decision(truth, expected) is action
