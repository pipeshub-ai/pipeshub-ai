"""What a tile claims, for every combination of what it depends on. ``ROWS`` is the table the design was agreed on, read
from the top: the first row that fits decides. The rules are held to it here, and to the reference the generated worlds
are read by."""

from __future__ import annotations

import itertools
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

import pytest

from app.connectors.core.base.data_processor.record_people import PARTIAL_ROLE_NOTES
from app.modules.dashboards.result import (
    LINE_MONTHS,
    RunOutcome,
    ViewerFacts,
    tile_result,
)
from app.modules.retrieval.record_query.model import Group, RecordQueryResult
from app.modules.retrieval.record_query.policy import (
    CHAT_AUTHORS_NOT_ALL_READ,
    CHAT_AUTHORS_NOT_ALL_READ_NO_BOUND,
    COMMENTERS_NOT_ALL_READ,
    NO_LOWER_BOUND,
    ROLES_STILL_CHECKED,
    STALE_MEMBERSHIP,
    UNDECLARED_ZERO,
)
from tests.unit.modules.retrieval.record_query_reference import tiles as reference

if TYPE_CHECKING:
    from collections.abc import Callable

TILES: dict[str, dict[str, Any]] = {
    "count": {"type": "number"},
    "bar": {"type": "bar", "group_by": {"field": "status"}},
    "line": {"type": "line", "group_by": {"month": "due"}},
    "table": {"type": "table", "columns": ["title"], "sort": "newest", "rows": 25},
    **{op: {"type": "number", "measure": {"op": op, "field": "points"}} for op in ("sum", "avg", "min", "max")},
}
COUNTS = ("count", "bar", "table")
MEASURES = ("sum", "avg", "min", "max")
TOTAL = 3
NO_RESULT = {"timed_out": "too_slow", "failed": "unavailable", "too_broad": "too_broad"}


@dataclass(frozen=True)
class Seen:
    """One combination of everything a tile's result depends on."""

    tile: str
    refused: str | None = None  # the reason code of what this answer cannot do at all
    access_unread: bool = False
    keys: str = "none"
    ended: str = "finished"
    reach_cut: bool = False
    total: int = TOTAL
    left: bool = False
    unjudged: int = 0
    settled: bool = True
    # A source does not tell everybody who holds a role, so a record may be missing from what was found.
    may_be_more: bool = False
    needs_me: bool = False
    role: str = "yes"
    holds_number: bool = True
    # More groups were met than can be held.
    capped: bool = False
    # A source they may open records in was not read.
    left_out: bool = False
    # A record that was found may turn out not to match, so what was found is no least number.
    no_bound: bool = False

    @property
    def nothing(self) -> bool:
        return self.ended != "finished" or not self.total

    @property
    def unread(self) -> bool:
        return self.left or self.reach_cut or self.left_out

    @property
    def not_judged(self) -> bool:
        return bool(self.unjudged) or self.may_be_more


@dataclass(frozen=True)
class Row:
    name: str
    fits: Callable[[Seen], bool]
    status: str
    reason: Callable[[Seen], str | None]
    # What is carried: a value, "no values" beside a finished count, only how many were found, or nothing.
    carries: Callable[[Seen], str]


def _always(what: str | None) -> Callable[[Seen], Any]:
    return lambda _: what


VALUE, NO_VALUES, LOWER_BOUND, NOTHING = "value", "no values", "lower bound", "nothing"
ROWS = (
    Row("1 cannot be done", lambda s: s.refused is not None, "unsupported", lambda s: s.refused, _always(NOTHING)),
    Row("2 access unread", lambda s: s.access_unread, "failed", _always("unavailable"), _always(NOTHING)),
    Row("3 what they may open was not all read", lambda s: s.keys == "others" and s.nothing and (s.reach_cut or s.left_out),
        "partial", _always("unfinished"), _always(NOTHING)),
    Row("3 names what they were not shown", lambda s: s.keys == "others" and s.nothing,
        "partial", _always("nothing_visible"), _always(NOTHING)),
    Row("4 no result", lambda s: s.ended != "finished", "failed", lambda s: NO_RESULT[s.ended], _always(NOTHING)),
    Row("5 zero, not all decided", lambda s: not s.total and s.unread, "partial", _always("unfinished"), _always(NOTHING)),
    Row("6 zero, not judged", lambda s: not s.total and (s.not_judged or not s.settled),
        "partial", _always("undecided"), _always(NOTHING)),
    Row("7 zero, me on nothing", lambda s: not s.total and s.needs_me and s.role == "no",
        "partial", _always("no_account_matched"), _always(NOTHING)),
    Row("7a zero, me not known", lambda s: not s.total and s.needs_me and s.role != "yes",
        "partial", _always("unfinished"), _always(NOTHING)),
    Row("8 zero", lambda s: not s.total, "ok", _always(None),
        lambda s: NO_VALUES if s.tile in ("avg", "min", "max") else VALUE),
    Row("8a no least number, not all known", lambda s: s.no_bound and (s.unread or s.not_judged), "partial",
        lambda s: "undecided" if s.tile in MEASURES and not s.unread else "unfinished", _always(NOTHING)),
    Row("9a line, not all known", lambda s: s.tile == "line" and (s.unread or s.not_judged),
        "partial", _always("unfinished"), _always(LOWER_BOUND)),
    Row("9b line, months not all held", lambda s: s.tile == "line" and s.capped,
        "partial", _always("unfinished"), lambda s: LOWER_BOUND if s.settled else NOTHING),
    Row("9 count, not all known", lambda s: s.tile in COUNTS and (s.unread or s.not_judged),
        "partial", _always("at_least"), _always(VALUE)),
    Row("10 measure, not all decided", lambda s: s.tile in MEASURES and s.unread,
        "partial", _always("unfinished"), _always(LOWER_BOUND)),
    Row("11 measure, not judged", lambda s: s.tile in MEASURES and s.not_judged,
        "partial", _always("undecided"), _always(LOWER_BOUND)),
    Row("12 not settled, no number", lambda s: not s.settled and s.tile in MEASURES and not s.holds_number,
        "partial", _always("undecided"), _always(NOTHING)),
    Row("12 not settled", lambda s: not s.settled, "partial", _always("source_unsettled"), _always(VALUE)),
    Row("13 no number", lambda s: s.tile in MEASURES and not s.holds_number, "ok", _always(None), _always(NO_VALUES)),
    Row("14 known", _always(True), "ok", _always(None), _always(VALUE)),
)


def every_combination() -> list[Seen]:
    before = [Seen(tile, refused=refused, access_unread=unread, keys=keys, ended=ended, total=0 if ended != "finished" else TOTAL)
              for tile, refused, unread, keys, ended in itertools.product(
                  TILES, ("switched_off", "people_not_allowed", "store_cannot_answer", "limited_to_folders", "newer_version"),
                  (False, True), ("none", "others"), ("finished", "failed"))]
    before += [Seen(tile, access_unread=True, keys=keys, ended=ended, total=0 if ended != "finished" else TOTAL)
               for tile, keys, ended in itertools.product(TILES, ("none", "others_all_visible", "others"), ("finished", "failed"))]
    ended = [Seen(tile, keys=keys, ended=how, reach_cut=cut, total=0, needs_me=needs_me, role=role)
             for tile, keys, how, cut, needs_me, role in itertools.product(
                 TILES, ("none", "others_all_visible", "others"), NO_RESULT, (False, True), (False, True),
                 ("yes", "no", "unknown", "not_asked"))]
    finished = [Seen(*parts[:1], keys=parts[1], reach_cut=parts[2], total=parts[3], left=parts[4], unjudged=parts[5],
                     settled=parts[6] != "unsettled", may_be_more=parts[6] == "may be more", needs_me=parts[7], role=parts[8],
                     holds_number=parts[9])
                for parts in itertools.product(
                    TILES, ("none", "others_all_visible", "others"), (False, True), (0, TOTAL), (False, True), (0, 2),
                    ("settled", "unsettled", "may be more"), (False, True), ("yes", "no", "unknown", "not_asked"), (True, False))]
    capped = [Seen(tile, reach_cut=cut, left=left, unjudged=unjudged, settled=how != "unsettled", may_be_more=how == "may be more", capped=True)
              for tile, cut, left, unjudged, how in itertools.product(
                  ("bar", "line"), (False, True), (False, True), (0, 2), ("settled", "unsettled", "may be more"))]
    left_out = [replace(s, left_out=True) for s in ended + finished + capped if not (s.left or s.reach_cut)]
    no_bound = [Seen(tile, left=left, reach_cut=cut, left_out=out, unjudged=unjudged, settled=False, holds_number=number, no_bound=True)
                for tile, left, cut, out, unjudged, number in itertools.product(
                    TILES, (False, True), (False, True), (False, True), (0, 2), (True, False))]
    return before + ended + finished + capped + left_out + no_bound


ALL = every_combination()


def _lines(s: Seen) -> list[str]:
    if s.no_bound:
        return [CHAT_AUTHORS_NOT_ALL_READ_NO_BOUND]
    return [COMMENTERS_NOT_ALL_READ] if s.may_be_more else [] if s.settled else ["being read again"]


def engine_result(s: Seen) -> RecordQueryResult:
    """As the record query says it: no value for a measure over nothing, months and bars that hold a record."""
    measure = s.tile in MEASURES
    value = (float(s.total) if not measure else 7.0 if s.total and s.holds_number else None)
    groups = [Group(key="2026-05", label="2026-05", count=s.total)] if s.total and s.tile in ("bar", "line") else []
    return RecordQueryResult(
        total=s.total, value=value, value_missing=s.total if measure and not s.holds_number else 0, groups=groups,
        unknown={"why": s.unjudged} if s.unjudged else {}, unjudged=s.unjudged,
        checked_all=not (s.left or s.left_out), sources_left_out=s.left_out, not_exact=_lines(s), approximate=s.left and bool(s.total),
        rows=[{"record_id": f"r{n}"} for n in range(s.total)] if s.tile == "table" else [],
        next_cursor="next" if s.tile == "table" and s.total else None, groups_capped=s.capped,
    )


@pytest.mark.parametrize("tile", COUNTS)
@pytest.mark.parametrize("value", [None, 7.0])
def test_a_count_beside_a_sum_of_the_same_run_is_the_count(tile: str, value: float | None) -> None:
    """Tiles on one query share a run, and its value is the sum's: none, when no match holds the number."""
    result = engine_result(Seen(tile, settled=False))
    result.value, result.value_missing = value, TOTAL if value is None else 0
    got = tile_result(RunOutcome("finished", result), TILES[tile], ViewerFacts())
    assert (got.status, got.reason, got.value, got.total, got.without_number) == ("partial", "source_unsettled", TOTAL, TOTAL, 0)
    beside = tile_result(RunOutcome("finished", result), TILES["sum"], ViewerFacts())
    assert (beside.reason, beside.value) == (("undecided", None) if value is None else ("source_unsettled", 7.0))


def shown(s: Seen) -> Any:  # noqa: ANN401 - a TileResult
    outcome = RunOutcome(s.ended, engine_result(s) if s.ended == "finished" else None, reach_cut=s.reach_cut)
    return tile_result(outcome, TILES[s.tile], ViewerFacts(
        keys=s.keys, needs_me=s.needs_me, caller_holds_role=s.role, unsupported=s.refused, access_unread=s.access_unread,
        left_out=s.left_out))


def _row_of(s: Seen) -> Row:
    return next(row for row in ROWS if row.fits(s))


def _carried(got: Any) -> str:  # noqa: ANN401
    if got.value is not None:
        return VALUE
    if got.total is not None:
        return NO_VALUES
    return LOWER_BOUND if got.lower_bound is not None else NOTHING


def test_every_combination_is_decided_by_the_first_row_that_fits() -> None:
    wrong = []
    for s in ALL:
        row, got = _row_of(s), shown(s)
        if (got.status, got.reason, _carried(got)) != (row.status, row.reason(s), row.carries(s)):
            wrong.append((row.name, s, got))
    assert not wrong, f"{len(wrong)} of {len(ALL)}, first: {wrong[0]}"


def test_no_row_of_the_table_is_idle() -> None:
    assert {_row_of(s).name for s in ALL} == {row.name for row in ROWS}


def test_the_rules_are_those_of_the_reference() -> None:
    """The reference reads every source to its end, holds every group and knows no line about a least number, so those
    combinations are left out."""
    carried = {reference.VALUE: VALUE, reference.NO_VALUES: NO_VALUES, reference.LOWER_BOUND: LOWER_BOUND,
               reference.NOTHING: NOTHING}
    compared = 0
    for s in ALL:
        if s.reach_cut or s.capped or s.left_out or s.no_bound:
            continue
        said = reference.verdict(reference.Facts(
            total=0 if s.ended != "finished" else s.total, counts=s.tile not in MEASURES, unsupported=s.refused is not None,
            access_unread=s.access_unread, names_unseen=s.keys == "others", run=s.ended, left=s.left, undecided=int(s.not_judged),
            settled=s.settled, needs_me=s.needs_me, holds_a_role=s.role, with_number=TOTAL if s.holds_number else 0,
            adds_up=s.tile not in ("avg", "min", "max"), line=s.tile == "line"))
        got = shown(s)
        assert (got.status, None if s.refused else got.reason, _carried(got)) == (said[0], said[1], carried[said[2]]), s
        compared += 1
    assert compared > len(ALL) / 3


def test_what_carries_no_value_carries_nothing_that_could_be_read_as_one() -> None:
    for s in ALL:
        got = shown(s)
        if got.value is None:
            assert (got.groups, got.rows, got.next_mark, got.other_groups, got.older) == ((), (), None, None, 0), s
        if got.reason == "nothing_visible" or got.status in ("failed", "unsupported"):
            assert got == replace(got, undecided=0, lacking={}, never_carried={}, lower_bound=None, total=None, archived=0), s


def test_nothing_visible_is_one_answer_whatever_happened_inside() -> None:
    for tile in TILES:
        answers = {repr(shown(s)) for s in ALL if s.tile == tile and _row_of(s).name == "3 names what they were not shown"}
        assert len(answers) == 1


def test_a_sum_over_no_record_is_zero_and_no_other_missing_value_is() -> None:
    assert shown(Seen("sum", total=0)).value == 0
    for op in MEASURES:
        got = shown(Seen(op, holds_number=False))
        assert (got.value, got.total, got.without_number) == (None, TOTAL, TOTAL)


def test_an_outcome_and_its_result_belong_together() -> None:
    for ended in NO_RESULT:
        with pytest.raises(ValueError):
            RunOutcome(ended, RecordQueryResult(total=0))
    with pytest.raises(ValueError):
        RunOutcome("finished")
    with pytest.raises(ValueError):
        RunOutcome("somehow")


# --- what a value holds ------------------------------------------------------------------------------------------------

PLAIN = ViewerFacts()


def _finished(**said: Any) -> RunOutcome:  # noqa: ANN401
    return RunOutcome("finished", RecordQueryResult(**{"checked_all": True, **said}))


def _groups(**counts: int) -> list[Group]:
    return [Group(key=k.replace("_", "-").removeprefix("m"), label=k, count=n) for k, n in counts.items()]


def test_a_table_that_stopped_shows_some_rows_and_offers_no_next_page() -> None:
    rows = [{"record_id": "a"}, {"record_id": "b"}]
    whole = tile_result(_finished(total=9, value=9, rows=rows, next_cursor="next"), TILES["table"], PLAIN)
    assert (whole.reason, [r["record_id"] for r in whole.rows], whole.next_mark) == (None, ["a", "b"], "next")
    stopped = tile_result(_finished(total=9, value=9, rows=rows, next_cursor="next", checked_all=False), TILES["table"], PLAIN)
    assert (stopped.reason, [r["record_id"] for r in stopped.rows], stopped.next_mark) == ("at_least", ["a", "b"], None)


@pytest.mark.parametrize("line", [COMMENTERS_NOT_ALL_READ, CHAT_AUTHORS_NOT_ALL_READ, ROLES_STILL_CHECKED, *sorted({*PARTIAL_ROLE_NOTES.values()})])
def test_where_a_source_does_not_tell_everybody_the_count_is_at_least_that(line: str) -> None:
    """Nothing is being read again: the number stays short for good. The rows that were found are all there are to show, in
    their order, so the next page is offered."""
    said = {"total": 9, "value": 9, "rows": [{"record_id": "a"}], "next_cursor": "next", "not_exact": [line]}
    table = tile_result(_finished(**said), TILES["table"], PLAIN)
    assert (table.status, table.reason, table.value, table.next_mark) == ("partial", "at_least", 9, "next")
    months = tile_result(_finished(**said, groups=_groups(m2026_02=9)), TILES["line"], PLAIN)
    assert (months.status, months.value, months.groups, months.lower_bound) == ("partial", None, (), 9)
    # Beside a source that is read again the number may turn out too high as well.
    both = tile_result(_finished(**{**said, "not_exact": [line, STALE_MEMBERSHIP]}), TILES["count"], PLAIN)
    assert (both.reason, both.value) == ("source_unsettled", 9)


@pytest.mark.parametrize("line", sorted(NO_LOWER_BOUND))
@pytest.mark.parametrize("not_all", [
    {"checked_all": False, "approximate": True}, {"checked_all": False, "sources_left_out": True}, {"unknown": {"why": 1}, "unjudged": 1},
], ids=["the count stopped", "a source was left out", "a record was not judged"])
def test_what_may_be_too_high_is_never_called_a_least_number(line: str, not_all: dict[str, Any]) -> None:
    """Alone the line leaves the number and says that it may change. With something not counted either, the number is neither
    the count nor a least one, and none is shown, whatever other lines are beside it."""
    for lines in ([line], [line, COMMENTERS_NOT_ALL_READ], [COMMENTERS_NOT_ALL_READ, line]):
        said = {"total": 9, "value": 9.0, "rows": [{"record_id": "a"}], "groups": _groups(m2026_02=9), "not_exact": lines}
        for name, tile in TILES.items():
            alone = tile_result(_finished(**said), tile, PLAIN)
            assert (alone.reason, alone.value, alone.lower_bound) == ("source_unsettled", 9, None), name
            got = tile_result(_finished(**said, **not_all), tile, PLAIN)
            assert (got.status, got.value, got.total, got.lower_bound, got.rows, got.groups) == ("partial", None, None, None, (), ()), name
            assert got.reason == ("undecided" if name in MEASURES and "unknown" in not_all else "unfinished"), name


def test_where_an_author_still_to_be_read_can_take_a_record_out_the_count_is_not_at_least_that() -> None:
    """Not written by somebody: a chat whose author is not read yet counts now and may not later."""
    for said in ([CHAT_AUTHORS_NOT_ALL_READ_NO_BOUND], [CHAT_AUTHORS_NOT_ALL_READ, CHAT_AUTHORS_NOT_ALL_READ_NO_BOUND]):
        got = tile_result(_finished(total=9, value=9, not_exact=said), TILES["count"], PLAIN)
        assert (got.status, got.reason, got.value) == ("partial", "source_unsettled", 9)


def test_a_source_that_is_read_again_is_not_said_to_have_at_least_that_many() -> None:
    for line in (STALE_MEMBERSHIP, UNDECLARED_ZERO, "a line nobody here knows"):
        assert tile_result(_finished(total=9, value=9, not_exact=[line]), TILES["count"], PLAIN).reason == "source_unsettled"


@pytest.mark.parametrize("op", MEASURES)
def test_a_number_that_leaves_out_a_record_whose_own_is_not_known_is_not_shown(op: str) -> None:
    result = {"total": 3, "value": 7.0, "value_unknown": 1}
    got = tile_result(_finished(**result), TILES[op], PLAIN)
    assert (got.status, got.reason, got.value, got.lower_bound) == ("partial", "undecided", None, 3)
    assert tile_result(_finished(**result), TILES["count"], PLAIN).status == "ok"  # a count beside it in the same run


def test_a_chart_says_how_many_groups_it_leaves_out_only_when_that_is_known() -> None:
    bars = _groups(open=5, done=4)
    said = {"total": 12, "value": 12, "groups": bars, "other_groups": 7}
    bar = TILES["bar"]
    assert tile_result(_finished(**said), bar, PLAIN).other_groups == 7
    assert tile_result(_finished(**said, other_groups_at_least=True), bar, PLAIN).other_groups is None
    stopped = tile_result(_finished(**said, checked_all=False), bar, PLAIN)
    assert (stopped.reason, stopped.other_groups, len(stopped.groups)) == ("at_least", None, 2)


def test_a_chart_says_that_more_groups_were_met_than_can_be_held() -> None:
    said = {"total": 12, "value": 12, "groups": _groups(open=5), "groups_capped": True, "other_groups_at_least": True}
    got = tile_result(_finished(**said), TILES["bar"], PLAIN)
    assert (got.status, got.groups_capped, got.other_groups) == ("ok", True, None)


def test_a_line_whose_months_could_not_all_be_held_shows_none_of_them() -> None:
    """The month left out may be the latest there is, and then the line would call it older."""
    said = {"total": 12, "value": 12, "groups": _groups(m2026_02=5), "groups_capped": True}
    got = tile_result(_finished(**said), TILES["line"], PLAIN)
    assert (got.status, got.reason, got.value, got.groups, got.older, got.lower_bound) == ("partial", "unfinished", None, (), 0, 12)


def test_a_line_has_every_month_in_a_row_and_says_what_is_older() -> None:
    line = TILES["line"]
    got = tile_result(_finished(total=8, value=8, groups=_groups(m2025_11=2, m2026_02=3),
                                unassigned=[Group(key="", label="none", count=1)]), line, PLAIN)
    assert [(g.key, g.count) for g in got.groups] == [("2025-11", 2), ("2025-12", 0), ("2026-01", 0), ("2026-02", 3)]
    assert (got.ungrouped, got.older) == (1, 2)


def test_a_line_ends_at_its_latest_month_and_is_never_longer_than_it_may_be() -> None:
    line = TILES["line"]
    got = tile_result(_finished(total=5, value=5, groups=_groups(m2023_01=1, m2026_02=4)), line, PLAIN)
    assert (len(got.groups), got.groups[0].key, got.groups[-1].key, got.older) == (LINE_MONTHS, "2024-07", "2026-02", 1)
    assert LINE_MONTHS == 20


def test_what_the_records_lack_and_what_was_left_out_is_said_beside_the_value() -> None:
    got = tile_result(_finished(total=5, value=9.0, value_missing=2, lacking={"due": 3}, never_carried={"labels": 4},
                                archived_not_counted=6), TILES["sum"], PLAIN)
    assert (got.value, got.total, got.without_number) == (9.0, 5, 2)
    assert (dict(got.lacking), dict(got.never_carried), got.archived) == ({"due": 3}, {"labels": 4}, 6)
