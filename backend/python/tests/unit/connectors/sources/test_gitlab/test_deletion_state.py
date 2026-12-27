"""The deleted-item check's stored state: the document shape, reading it back, and compare-and-set with a merge."""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest

from app.connectors.sources.gitlab.deletion_state import (
    _DEFAULTS,
    FRESH_AFTER_MS,
    MAX_STATE_BYTES,
    DeletionStateStore,
    StateTooLarge,
    decode_state,
    default_state,
    encode_state,
    merge_states,
)

NOW = 1_800_000_000_000


def _fresh() -> dict[str, Any]:
    """The state a run starts from: the defaults, with both passes started now."""
    return {**default_state(), "d_start": NOW, "r_start": NOW}


class FakeSyncPoint:
    """A stored point with the semantics of the real compare-and-set: ``None`` matches a missing field."""

    def __init__(self, doc: dict[str, Any] | None = None) -> None:
        self.doc = doc
        self.before_write: list = []       # callables run before each compare-and-set, to let "another run" write first

    async def read_sync_point(self, key: str) -> dict[str, Any]:
        return dict(self.doc or {})

    async def update_sync_point(self, key: str, data: dict[str, Any]) -> None:
        self.doc = {**(self.doc or {}), **{k: v for k, v in data.items() if v is not None}}
        for k, v in data.items():
            if v is None:
                self.doc.pop(k, None)

    async def update_sync_point_if(self, key: str, expected: dict[str, Any], data: dict[str, Any]) -> bool:
        if self.before_write:
            self.before_write.pop(0)()
        if self.doc is None or any(self.doc.get(k) != v for k, v in expected.items()):
            return False
        await self.update_sync_point(key, data)
        return True


def _store(doc: dict[str, Any] | None = None) -> tuple[FakeSyncPoint, DeletionStateStore]:
    sp = FakeSyncPoint(doc)
    return sp, DeletionStateStore(sp, "k", lambda: NOW)  # type: ignore[arg-type]


def _stored(s: dict[str, Any], rev: int = 3, **extra: object) -> dict[str, Any]:
    return {"v": 2, "rev": rev, "s": encode_state({**s, "v2_at": NOW - 1000}), **extra}


async def test_the_document_has_scalar_properties_only_and_is_kept_on_full_sync() -> None:
    sp, store = _store()
    loaded = await store.load()
    assert (loaded.exists, loaded.fresh, loaded.rev) == (False, True, None)

    await store.save(loaded, {**default_state(), "bad": [[4201, 2]], "cr": [-1, 5], "retry": [3]})

    assert set(sp.doc) == {"v", "rev", "s", "keepOnFullSync"}
    assert sp.doc["keepOnFullSync"] is True              # a full sync's prep keeps it: a first 404 outlives the sync
    assert sp.doc["v"] == 2 and sp.doc["rev"] == 1 and isinstance(sp.doc["s"], str)
    assert all(not isinstance(v, (dict, list, type(None))) for v in sp.doc.values())


async def test_a_state_reads_back_as_written_and_a_missing_key_reads_as_its_default() -> None:
    sp, store = _store()
    await store.save(await store.load(), {"dcur": 4201, "bad": [[4201, 2]]})
    loaded = await store.load()
    assert (loaded.fresh, loaded.rev) == (False, 1)
    assert loaded.s["dcur"] == 4201 and loaded.s["bad"] == [[4201, 2]]
    assert loaded.s["rcur"] == "" and loaded.s["retry"] == [] and loaded.s["cr"] == [-1, -1]


@pytest.mark.parametrize("doc", [
    {"v": 1, "rev": 4, "s": "{}"},                                                   # another version
    {"v": 2, "rev": 4, "s": "not json"},                                            # unparsable
    {"v": 2, "rev": 4, "s": "[1]"},                                                 # not an object
    {"v": 2, "rev": 4},                                                             # no state
    {"total": 10, "checked_at": 5},                                                 # the v1 document
    {"v": 2, "rev": 4, "s": json.dumps({"v2_at": NOW - FRESH_AFTER_MS - 1}), "sweep_pending": True},   # an older build wrote beside ours
    {"v": 2, "rev": 4, "s": json.dumps({"v2_at": NOW - FRESH_AFTER_MS - 1})},       # left for over a week
])
def test_a_state_ours_cannot_trust_is_fresh_and_keeps_its_rev(doc: dict) -> None:
    loaded = decode_state(doc, NOW)
    assert loaded.fresh and loaded.exists and loaded.s == _fresh()
    assert loaded.rev == doc.get("rev")


async def test_a_second_write_moves_the_rev_by_one_and_clears_the_old_build_fields() -> None:
    sp, store = _store({"total": 10, "checked_at": 5, "sweep_pending": False})
    loaded = await store.load()
    assert loaded.fresh and loaded.exists and loaded.rev is None

    first = await store.save(loaded, {"dcur": 1})
    second = await store.save(first, {"dcur": 2})

    assert (first.rev, second.rev) == (1, 2)
    assert "total" not in sp.doc and "checked_at" not in sp.doc and "sweep_pending" not in sp.doc
    assert (await store.load()).s["dcur"] == 2


async def test_a_run_that_lost_the_race_merges_and_writes_again() -> None:
    sp, store = _store(_stored({"dcur": 10, "passes": 1, "retry": [1], "bad": [[100, 1]]}, rev=3))
    loaded = await store.load()
    other = DeletionStateStore(sp, "k", lambda: NOW + 5)      # type: ignore[arg-type]
    sp.before_write.append(lambda: _write_other(sp, other))

    saved = await store.save(loaded, {**loaded.s, "dcur": 20, "passes": 1, "retry": [2], "bad": [[100, 2]], "last": NOW})

    assert saved is not None and saved.rev == 5
    s = (await store.load()).s
    assert s["dcur"] == 20 and sorted(s["retry"]) == [2, 7] and s["bad"] == [[100, 2], [300, 1]]


def _write_other(sp: FakeSyncPoint, _other: DeletionStateStore) -> None:
    sp.doc = _stored({"dcur": 15, "passes": 1, "retry": [7], "bad": [[300, 1]], "last": NOW - 1}, rev=4)


async def test_a_run_that_loses_twice_gives_the_write_up_and_nothing_is_overwritten() -> None:
    sp, store = _store(_stored({"dcur": 10}, rev=3))
    loaded = await store.load()
    sp.before_write += [lambda: _bump(sp, 4), lambda: _bump(sp, 5)]

    assert await store.save(loaded, {"dcur": 99}) is None
    assert (await store.load()).s["dcur"] == 10 and sp.doc["rev"] == 5


def _bump(sp: FakeSyncPoint, rev: int) -> None:
    sp.doc = {**sp.doc, "rev": rev}


async def test_a_failed_read_raises_instead_of_reading_as_empty() -> None:
    class Broken(FakeSyncPoint):
        async def read_sync_point(self, key: str) -> dict[str, Any]:
            raise ConnectionError("store down")

    with pytest.raises(ConnectionError):
        await DeletionStateStore(Broken(), "k", lambda: NOW).load()   # type: ignore[arg-type]


def test_a_state_over_the_size_limit_is_refused_not_trimmed() -> None:
    with pytest.raises(StateTooLarge):
        encode_state({**default_state(), "retry": list(range(MAX_STATE_BYTES))})


def test_merging_keeps_the_further_cursor_the_union_of_lists_and_the_larger_counters() -> None:
    a = {**default_state(), "dcur": 50, "passes": 2, "rcur": "ra", "rfb": 0, "rpasses": 1, "retry": [1, 2], "confirm": [[9, 5]],
         "bad": [[10, 1], [20, 3]], "cfail": 2, "bday": 5, "bused": 40, "last": 100, "gap": 1}
    b = {**default_state(), "dcur": 70, "passes": 2, "rcur": "rb", "rfb": 0, "rpasses": 2, "retry": [2, 3], "confirm": [[9, 7], [4, 8]],
         "bad": [[10, 2]], "cfail": 1, "bday": 5, "bused": 30, "last": 200, "gap": 8}

    out = merge_states(a, b, default_state())

    assert out["dcur"] == 70 and (out["rcur"], out["rpasses"]) == ("rb", 2) and out["passes"] == 2
    assert out["retry"] == [1, 2, 3] and out["confirm"] == [[4, 8], [9, 5]] and out["bad"] == [[10, 2], [20, 3]]
    assert out["cfail"] == 2 and out["bused"] == 70   # theirs 30 + the 40 we spent (base: none)
    assert out["gap"] == 8                          # the later writer's hint
    assert merge_states(b, a, default_state())["gap"] == 8           # whichever side is "mine"


def test_a_later_pass_beats_a_larger_iid_of_an_earlier_one() -> None:
    a = {**default_state(), "dcur": 900, "passes": 1}
    b = {**default_state(), "dcur": 5, "passes": 2}
    assert merge_states(a, b, default_state())["dcur"] == 5


def test_a_boost_allowance_of_another_day_is_not_added() -> None:
    a = {**default_state(), "bday": 1, "bused": 100, "last": 1}
    b = {**default_state(), "bday": 2, "bused": 5, "last": 2}
    assert merge_states(a, b, default_state())["bused"] == 5


# --------------------------------------------------------------------------------------------- rules of the merge and the load

async def test_a_document_removed_while_the_run_held_it_is_not_created_again() -> None:
    """Removing the project or switching its feature off deletes the document; a run that lost the race must not
    bring it back."""
    sp, store = _store(_stored({"dcur": 10}, rev=3))
    loaded = await store.load()
    sp.before_write.append(lambda: setattr(sp, "doc", None))

    assert await store.save(loaded, {**loaded.s, "dcur": 20}) is None
    assert sp.doc is None


def test_sweep_pending_alone_makes_a_recent_state_fresh() -> None:
    doc = {"v": 2, "rev": 4, "s": json.dumps({"dcur": 9, "v2_at": NOW - 1000}), "sweep_pending": False}
    loaded = decode_state(doc, NOW)
    assert loaded.fresh and loaded.s["dcur"] == 0 and loaded.rev == 4


# --------------------------------------------------------------------------------------------- ill-typed values

_WRONG: dict[str, Any] = {"cr": [1], "rpos": [1, "x"], "retry": "ab", "confirm": [1, 2], "bad": [[1]]}


@pytest.mark.parametrize("key", sorted(_DEFAULTS))
def test_a_value_of_the_wrong_type_reads_as_its_default(key: str) -> None:
    wrong = _WRONG.get(key, {"not": "right"})
    loaded = decode_state({"v": 2, "rev": 1, "s": json.dumps({"dcur": 77, "v2_at": NOW - 1, key: wrong})}, NOW)
    if key == "v2_at":
        assert loaded.fresh                                  # no usable stamp: the state is not trusted
        return
    assert not loaded.fresh and loaded.s["dcur"] == (0 if key == "dcur" else 77)
    expected = _DEFAULTS[key]
    assert loaded.s[key] == (NOW if key in ("d_start", "r_start") else expected)
    # Merging a state that carries it, and writing it, does not raise either.
    merge_states({**default_state(), key: wrong}, default_state(), default_state())
    merge_states(default_state(), {**default_state(), key: wrong}, {**default_state(), key: wrong})


@pytest.mark.parametrize("key,wrong", [("dcur", True), ("passes", "7"), ("rss", 1), ("rcur", None), ("bad", [[1, "x"]]), ("cr", [1, 2, 3]),
                                       ("rpos", [5, [1, "x"]]), ("v2_at", [1]), ("v2_at", "x"), ("retry", [1.5])])
def test_the_ill_typed_values_that_look_right_are_refused_too(key: str, wrong: Any) -> None:  # noqa: ANN401
    s = json.dumps({"v2_at": NOW - 1, key: wrong})
    loaded = decode_state({"v": 2, "rev": 1, "s": s}, NOW)
    assert loaded.s[key] == (_DEFAULTS[key] if key != "v2_at" else 0) or loaded.fresh


# --------------------------------------------------------------------------------------------- fresh states

def test_a_state_new_to_this_build_has_both_passes_started_now() -> None:
    for doc in (None, {"v": 2, "rev": 1, "s": json.dumps({"v2_at": NOW - 5})}, {"total": 3}):
        s = decode_state(doc, NOW).s
        assert (s["d_start"], s["r_start"]) == (NOW, NOW), doc
    kept = decode_state({"v": 2, "rev": 1, "s": json.dumps({"v2_at": NOW - 5, "d_start": 11, "r_start": 22})}, NOW).s
    assert (kept["d_start"], kept["r_start"]) == (11, 22)


# --------------------------------------------------------------------------------------------- a raising compare-and-set

class _Raising(FakeSyncPoint):
    """Raises ``errors`` (one per compare-and-set) before it would have decided, then behaves."""

    def __init__(self, doc: dict[str, Any] | None, errors: list[BaseException], *, commit_first: bool = False) -> None:
        super().__init__(doc)
        self.errors, self.commit_first, self.if_calls = errors, commit_first, 0

    async def update_sync_point_if(self, key: str, expected: dict[str, Any], data: dict[str, Any]) -> bool:
        self.if_calls += 1
        if self.errors:
            exc = self.errors.pop(0)
            if self.commit_first and await super().update_sync_point_if(key, expected, data):
                raise exc                                    # the write committed, then the reply was lost
            raise exc
        return await super().update_sync_point_if(key, expected, data)


async def test_a_compare_and_set_that_raises_is_a_lost_race() -> None:
    sp = _Raising(_stored({"dcur": 10, "retry": [1]}, rev=3), [ConnectionError("reset")])
    store = DeletionStateStore(sp, "k", lambda: NOW)  # type: ignore[arg-type]
    loaded = await store.load()
    # While we failed, another run wrote rev 4.
    sp.doc = _stored({"dcur": 15, "retry": [7], "last": NOW - 1}, rev=4)

    saved = await store.save(loaded, {**loaded.s, "dcur": 20, "retry": [2], "last": NOW})

    assert saved is not None and saved.rev == 5 and sp.if_calls == 2
    s = (await store.load()).s
    assert s["dcur"] == 20 and s["retry"] == [2, 7]


async def test_a_second_raise_or_a_raising_re_read_skips_the_write_and_nothing_escapes() -> None:
    sp = _Raising(_stored({"dcur": 10}, rev=3), [ConnectionError("a"), TimeoutError("b")])
    store = DeletionStateStore(sp, "k", lambda: NOW)  # type: ignore[arg-type]
    assert await store.save(await store.load(), {"dcur": 99}) is None
    assert (await store.load()).s["dcur"] == 10 and sp.doc["rev"] == 3

    sp2 = _Raising(_stored({"dcur": 10}, rev=3), [ConnectionError("a")])
    store2 = DeletionStateStore(sp2, "k", lambda: NOW)  # type: ignore[arg-type]
    loaded = await store2.load()
    sp2.read_sync_point = _raise_connection_error          # type: ignore[method-assign]
    assert await store2.save(loaded, {"dcur": 99}) is None


async def _raise_connection_error(_key: str) -> dict[str, Any]:
    raise ConnectionError("down")


async def test_a_neo4j_driver_that_cannot_reconnect_is_a_lost_race_logged_once_without_its_text(caplog) -> None:
    from app.exceptions.graph_db_exceptions import Neo4jUnavailableError
    from app.utils.error_class import classify_error
    from tests.support.log_capture import failure_line

    down = Neo4jUnavailableError("secret-host:7687 unreachable")
    sp = _Raising(_stored({"dcur": 10}, rev=3), [down])
    store = DeletionStateStore(sp, "k", lambda: NOW)  # type: ignore[arg-type]
    loaded = await store.load()
    sp.read_sync_point = _raise_connection_error          # type: ignore[method-assign]
    with caplog.at_level(logging.WARNING):
        assert await store.save(loaded, {"dcur": 99}) is None
    reread = ConnectionError("down")
    failure_line(caplog.records, "gitlab.deletion_state.reread_failed", classify_error(reread), logging.WARNING,
                 "secret-host", "down")

    class Down(FakeSyncPoint):
        async def update_sync_point(self, key: str, data: dict[str, Any]) -> None:
            raise Neo4jUnavailableError("secret-host:7687 unreachable")

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert await DeletionStateStore(Down(None), "k", lambda: NOW).save(  # type: ignore[arg-type]
            await DeletionStateStore(Down(None), "k", lambda: NOW).load(), {"dcur": 1}) is None  # type: ignore[arg-type]
    failure_line(caplog.records, "gitlab.deletion_state.write_failed", classify_error(down), logging.WARNING, "secret-host")


async def test_a_programming_error_is_not_a_lost_race() -> None:
    sp = _Raising(_stored({"dcur": 10}, rev=3), [KeyError("bug")])
    store = DeletionStateStore(sp, "k", lambda: NOW)  # type: ignore[arg-type]
    with pytest.raises(KeyError):
        await store.save(await store.load(), {"dcur": 99})


async def test_a_state_that_is_too_large_escapes_save_even_when_the_first_try_raised() -> None:
    sp, store = _store(_stored({"dcur": 10}, rev=3))
    loaded = await store.load()
    with pytest.raises(StateTooLarge):
        await store.save(loaded, {**loaded.s, "retry": list(range(MAX_STATE_BYTES))})
    sp2 = _Raising(_stored({"dcur": 10}, rev=3), [ConnectionError("a")])
    store2 = DeletionStateStore(sp2, "k", lambda: NOW)  # type: ignore[arg-type]
    loaded2 = await store2.load()
    # The merge makes ours too big: their R place (a long cursor) joins our full queues; each fits alone.
    sp2.doc = _stored({"rcur": "c" * (MAX_STATE_BYTES - 2500), "rpasses": 9}, rev=4)
    ours = {**loaded2.s, "retry": list(range(10**6, 10**6 + 200)),
            "confirm": [[10**6 + i, NOW - i] for i in range(100)]}
    with pytest.raises(StateTooLarge):
        await store2.save(loaded2, ours)


async def test_an_error_after_the_write_committed_is_a_success_not_a_second_write() -> None:
    sp = _Raising(_stored({"dcur": 10, "bused": 5, "bday": 9}, rev=3), [ConnectionError("lost reply")], commit_first=True)
    store = DeletionStateStore(sp, "k", lambda: NOW)  # type: ignore[arg-type]
    loaded = await store.load()

    saved = await store.save(loaded, {**loaded.s, "dcur": 20, "bused": 15})

    assert saved is not None and saved.rev == 4 and sp.if_calls == 1
    assert (await store.load()).s["bused"] == 15              # not merged with our own write (that would add it twice)


async def test_the_first_write_of_a_new_document_survives_a_store_error() -> None:
    class Down(FakeSyncPoint):
        async def update_sync_point(self, key: str, data: dict[str, Any]) -> None:
            raise ConnectionError("down")

    store = DeletionStateStore(Down(None), "k", lambda: NOW)  # type: ignore[arg-type]
    assert await store.save(await store.load(), {"dcur": 1}) is None


# --------------------------------------------------------------------------------------------- the merge

def _s(**kw: Any) -> dict[str, Any]:  # noqa: ANN401
    return {**default_state(), **kw}


def test_a_lost_race_merges_by_pass_and_position() -> None:
    base = _s()
    # D: A completed a pass (dcur 0, passes 3); B reached 4,000 in the old one.
    out = merge_states(_s(passes=3, dcur=0, d_start=900, d_wd=5, last=1), _s(passes=2, dcur=4000, d_start=100, last=2), base)
    assert (out["passes"], out["dcur"], out["d_start"], out["d_wd"]) == (3, 0, 900, 5)
    # same pass: the further iid, with its own start and watchdog time
    out = merge_states(_s(passes=2, dcur=10, d_start=1), _s(passes=2, dcur=40, d_start=2, d_wd=7), base)
    assert (out["dcur"], out["d_start"], out["d_wd"]) == (40, 2, 7)


def test_the_r_fields_move_together_and_rest_mode_follows_graphql_mode() -> None:
    gql = _s(rpasses=1, rcur="c9", rpos=[900, [3]], rafter=5, rfail=1, rskips=2, r_start=10, r_wd=11, last=9, rfb=0)
    rest = _s(rpasses=1, rcur="", rpos=[100, [1]], rafter=0, rfail=0, rskips=3, r_start=20, r_wd=0, last=1, rfb=300)
    for a, b in ((gql, rest), (rest, gql)):
        out = merge_states(a, b, _s())
        assert (out["rfb"], out["rcur"], out["rpos"], out["rafter"], out["rskips"], out["r_start"]) == (300, "", [100, [1]], 0, 3, 20)
    far = _s(rpasses=1, rcur="c20", rpos=[2000, [9]], last=1)
    out = merge_states(gql, far, _s())
    assert (out["rcur"], out["rpos"]) == ("c20", [2000, [9]])
    # a later pass beats a further position of the earlier pass; in REST mode the further window wins
    assert merge_states(_s(rpasses=2, rpos=[1, []]), gql, _s())["rpasses"] == 2
    out = merge_states(_s(rpasses=1, rfb=300, rskips=1), _s(rpasses=1, rfb=500, rskips=2), _s())
    assert (out["rfb"], out["rskips"]) == (500, 2)


def test_rss_is_or_ed_and_the_lists_are_unions_with_the_larger_bad_count() -> None:
    out = merge_states(_s(rss=True, retry=[3], confirm=[[1, 9]], bad=[[10, 3], [20, 1]]), _s(rss=False, retry=[2], bad=[[10, 1], [30, 2]]), _s())
    assert out["rss"] is True and out["retry"] == [2, 3] and out["confirm"] == [[1, 9]] and out["bad"] == [[10, 3], [20, 1], [30, 2]]
    assert merge_states(_s(), _s(rss=True), _s())["rss"] is True


def test_the_boost_calls_of_both_runs_count_against_the_base_each_try_was_built_on() -> None:
    day = 7
    base = _s(bday=day, bused=100)
    mine = _s(bday=day, bused=160, last=2)        # we spent 60 since the base we read
    theirs = _s(bday=day, bused=140, last=1)      # another run spent 40 from the same base
    assert merge_states(mine, theirs, base)["bused"] == 140 + 60
    # a second try builds on what the first try's re-read found: its delta is only what is new since
    again = merge_states(_s(bday=day, bused=200, last=3), _s(bday=day, bused=230, last=4), _s(bday=day, bused=140))
    assert again["bused"] == 230 + 60


def test_a_boost_day_rollover_takes_the_later_day_and_never_a_negative_delta() -> None:
    # We rolled the day: our 5 calls are of the new day; their 900 are of the old one.
    out = merge_states(_s(bday=8, bused=5, last=2), _s(bday=7, bused=900, last=1), _s(bday=7, bused=800))
    assert (out["bday"], out["bused"]) == (8, 5)
    # They rolled the day, we did not.
    out = merge_states(_s(bday=7, bused=900, last=2), _s(bday=8, bused=5, last=1), _s(bday=7, bused=800))
    assert (out["bday"], out["bused"]) == (8, 5)
    # Same day now, but the base was the previous day: nothing of the base is subtracted.
    out = merge_states(_s(bday=8, bused=5, last=2), _s(bday=8, bused=40, last=1), _s(bday=7, bused=800))
    assert out["bused"] == 45


async def test_save_builds_the_second_try_on_the_state_the_first_re_read_found() -> None:
    """Two lost races in a row (the second one a win after a merge): ``bused`` adds each run's own spending once."""
    sp, store = _store(_stored({"bday": 7, "bused": 100, "last": 1}, rev=3))
    loaded = await store.load()
    sp.before_write.append(lambda: setattr(sp, "doc", _stored({"bday": 7, "bused": 140, "last": 2}, rev=4)))

    saved = await store.save(loaded, {**loaded.s, "bused": 160, "last": 3})

    assert saved is not None
    assert (await store.load()).s["bused"] == 200


def test_the_newer_keys_have_their_defaults_and_a_document_without_them_reads_as_those() -> None:
    wanted = {"rafter": 0, "rpos": [0, []], "rfail": 0, "rskips": 0, "d_wd": 0, "r_wd": 0, "rss": False, "ivl": 0}
    assert {k: default_state()[k] for k in wanted} == wanted
    assert (default_state()["d_start"], default_state()["r_start"]) == (0, 0)       # the clock fills these in on read
    old = decode_state({"v": 2, "rev": 1, "s": json.dumps({"dcur": 5, "v2_at": NOW - 1})}, NOW)
    assert not old.fresh and {k: old.s[k] for k in wanted} == wanted and old.s["dcur"] == 5
    s = {**default_state(), "rafter": 1_700_000_000_123, "rpos": [1_700_000_000_000, [4, 5]], "rss": True, "ivl": 3_600_000}
    assert decode_state({"v": 2, "rev": 1, "s": encode_state({**s, "v2_at": NOW - 1})}, NOW).s["rpos"] == [1_700_000_000_000, [4, 5]]


# --------------------------------------------------------------------------------------------- first 404s (``confirm``)

def test_a_first_404_either_run_dropped_since_the_base_stays_dropped() -> None:
    """The item was seen again (or removed) by one run: the other run's copy of the old entry must not bring it back,
    and a newer first 404 of the same item (seen, then missing again) is kept with its own time."""
    base = _s(confirm=[[1, 100], [2, 100], [3, 100]])
    mine = _s(confirm=[[2, 100], [3, 100], [5, 300]], last=2)           # we saw 1 again; 5 is new
    theirs = _s(confirm=[[1, 100], [3, 400]], last=1)                    # they saw 2 again, and 3 was seen then missed again
    out = merge_states(mine, theirs, base)
    assert out["confirm"] == [[3, 400], [5, 300]]
    assert merge_states(theirs, mine, base)["confirm"] == [[3, 400], [5, 300]]


def test_a_state_with_every_list_at_its_bound_fits_the_document() -> None:
    """``confirm`` stores a time per entry: the state must still fit 8 KB with every list full, so a write is never
    refused for size (the check would then never store a first 404, and never remove)."""
    from app.connectors.sources.gitlab import constants as k

    big = 9_999_999
    s = {**default_state(), "dcur": big, "passes": big, "rpasses": big, "rcur": "x" * 400, "rafter": NOW, "rfb": big,
         "rpos": [NOW, list(range(big, big + k.DELETION_RPOS_MAX))], "cr": [NOW, NOW], "bday": NOW, "bused": big,
         "last": NOW, "v2_at": NOW, "d_start": NOW, "r_start": NOW, "d_wd": NOW, "r_wd": NOW, "cskip": NOW, "ivl": NOW,
         "gap": -big, "delta": -big, "susp": big, "cfail": big, "rfail": big, "rskips": big, "gqf": big,
         "retry": list(range(big, big + k.DELETION_RETRY_MAX)),
         "confirm": [[i, NOW] for i in range(big, big + k.DELETION_CONFIRM_MAX)],
         "bad": [[i, k.DELETION_BAD_RUNS] for i in range(big, big + 50)]}
    assert len(encode_state(s).encode()) < MAX_STATE_BYTES


def test_a_merge_keeps_at_most_100_first_404s_the_earliest_first() -> None:
    """Two runs racing from one base each record 100 first 404s; the merge keeps the 100 earliest, so the next
    run removes at most 100."""
    base = default_state()
    a = {**base, "confirm": [[i, NOW + 2 * i] for i in range(1, 101)]}           # even times
    b = {**base, "confirm": [[i, NOW + 2 * (i - 100) - 1] for i in range(101, 201)]}  # odd times, interleaved
    out = merge_states(a, b, base)["confirm"]
    assert len(out) == 100 and out == sorted(out)
    assert {iid for iid, _ in out} == {*range(1, 51), *range(101, 151)}
    assert merge_states(b, a, base)["confirm"] == out


async def test_after_a_merge_of_200_first_404s_one_run_removes_at_most_100() -> None:
    """Two runs racing, then a run: it removes at most 100."""
    from .deletion_world import T0, Harness

    base = default_state()
    merged = merge_states({**base, "confirm": [[i, T0] for i in range(1, 101)]},
                          {**base, "confirm": [[i, T0] for i in range(101, 201)]}, base)
    h = Harness()
    h.world.add(*range(1, 401))
    h.sync_all()
    h.world.delete(*range(1, 201))
    h.edit_state(confirm=merged["confirm"], last=T0 - 3_600_000, v2_at=T0)
    h.clock.advance(15 * 60)
    await h.run()
    assert len(h.store.removed) == 100


def test_a_state_from_before_the_zero_clock_loads_with_no_clock() -> None:
    """A state saved before the zero-count clock has no ``z0``. It is not fresh (its first 404s are kept) and reads ``z0`` as 0; a ``z0`` of
    the wrong type reads as 0 too."""
    old = {"confirm": [[5, NOW - 60_000]], "v2_at": NOW - 1}
    loaded = decode_state({"v": 2, "rev": 3, "s": json.dumps(old)}, NOW)
    assert not loaded.fresh and loaded.s["z0"] == 0 and loaded.s["confirm"] == [[5, NOW - 60_000]]
    assert decode_state({"v": 2, "rev": 3, "s": json.dumps({**old, "z0": "x"})}, NOW).s["z0"] == 0
    assert decode_state({"v": 2, "rev": 3, "s": json.dumps({**old, "z0": NOW - 9})}, NOW).s["z0"] == NOW - 9
