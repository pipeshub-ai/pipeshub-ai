"""The special worlds (``worlds.py``) hold what they claim: in each, a careless tile would show a number that misleads the
person, and beside it is a control that differs in one thing and whose number is right. What must be shown is written
out by hand here, then asked of the reference, of a tile answered through the record query, and of find_records.
"""

from __future__ import annotations

import datetime as dt
from collections import Counter
from dataclasses import replace
from typing import Any

import pytest

from app.modules.retrieval.record_query.model import Group, RecordQueryResult
from tests.unit.modules.dashboards import stand_in as s
from tests.unit.modules.dashboards import worlds
from tests.unit.modules.dashboards.find_records import ask
from tests.unit.modules.retrieval.record_query_reference import tiles as t
from tests.unit.modules.retrieval.record_query_reference import world as w


def _line(first: str, tickets: dict[str, int]) -> t.Groups:
    return tuple((month, month, tickets.get(month, 0)) for month in worlds.months_from(first, 20))


WANTED: dict[str, t.Shown] = {
    # A token limited to whole apps narrows the count; one limited to folders or files is refused.
    "every app": t.Shown("ok", value=30.0, total=30),
    "token limited to one app": t.Shown("ok", value=20.0, total=20),
    "token limited to a folder": t.Shown("unsupported"),
    # "Mine: 0" is good news only for someone the source knows.
    "me, matched to no account": t.Shown("partial", "no_account_matched"),
    "me, matched and with nothing open": t.Shown("ok", value=0.0, total=0),
    # 0 blocked is good news only when every status is known.
    "40 tickets whose status is unknown": t.Shown("partial", "undecided", undecided=40),
    "40 tickets whose status is known": t.Shown("ok", value=0.0, total=0),
    # The sum of 40 tickets is not the sum of 100.
    "60 of 100 tickets without points": t.Shown("ok", value=80.0, total=100, without_number=60),
    "100 tickets with points": t.Shown("ok", value=200.0, total=100),
    "points on no ticket": t.Shown("ok", total=60, without_number=60),
    # Nothing adds up to 0, but 0 is not its average, its smallest or its largest.
    "sum over no ticket": t.Shown("ok", value=0.0, total=0),
    "average over no ticket": t.Shown("ok", total=0),
    "smallest of no ticket": t.Shown("ok", total=0),
    "largest of no ticket": t.Shown("ok", total=0),
    # A line runs from the first month with a ticket to the last, 20 in a row at most, and says when older ones were cut.
    "a line that begins this year": t.Shown("ok", value=3.0, total=3, groups=(
        ("2026-01", "2026-01", 2), ("2026-02", "2026-02", 0), ("2026-03", "2026-03", 0), ("2026-04", "2026-04", 1))),
    "months without a ticket": t.Shown("ok", value=4.0, total=4, older=1, groups=_line(
        "2024-09", {"2026-01": 2, "2026-04": 1})),
    # What was not judged may be due in any month: no line, and how many were found.
    "months without a ticket, one of unknown status": t.Shown("partial", "unfinished", lower_bound=4, undecided=1),
    "one ticket due far ahead": t.Shown("ok", value=6.0, total=6, older=5, groups=_line("2029-08", {"2031-03": 1})),
    "20 bars": t.Shown("ok", value=20.0, total=20, other_groups=0, groups=tuple(
        (f"parent-{n:03}", f"parent {n:02}", 1) for n in range(20))),
    # Sample data counts only while the demo is on.
    "demo switched off": t.Shown("ok", value=5.0, total=5),
    "demo switched on": t.Shown("ok", value=17.0, total=17),
}


def test_every_special_world_has_its_wanted_answer_written_here() -> None:
    assert set(worlds.SPECIAL) == set(WANTED)


@pytest.mark.parametrize("name", WANTED)
async def test_the_reference_and_a_tile_show_what_is_written(name: str) -> None:
    world = worlds.SPECIAL[name]
    assert t.expected(world.records, world.tile, world.request) == WANTED[name]
    assert await s.shown(world.records, world.tile, world.request) == WANTED[name]


@pytest.mark.parametrize("name", [n for n in WANTED if n != "token limited to a folder"])
async def test_find_records_counts_the_same_records(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    world = worlds.SPECIAL[name]
    text, result = await ask(monkeypatch, world.records, world.tile, world.request)
    assert result.total == (WANTED[name].total or WANTED[name].lower_bound or 0)
    assert f"Total: {result.total} matching records you can open" in text


def test_each_control_differs_from_its_world_in_one_thing() -> None:
    """Else the control could be right for another reason."""
    for name, other in worlds.CONTROLS.items():
        world, control = worlds.SPECIAL[name], worlds.SPECIAL[other]
        differs = [world.records != control.records, world.tile != control.tile, world.request != control.request]
        assert sum(differs) == 1, (name, other)


async def test_with_the_demo_off_neither_a_tile_nor_find_records_lists_a_demo_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    demo = {r.id for r in worlds.SPECIAL["demo switched off"].records if r.app == w.DEMO_APP}
    assert len(demo) == 12
    for name, some in (("demo switched off", False), ("demo switched on", True)):
        world = worlds.SPECIAL[name]
        table = t.Tile(t.TABLE, world.tile.where, rows=50)
        shown = await s.shown(world.records, table, world.request)
        _, result = await ask(monkeypatch, world.records, table, world.request)
        listed = {r["record_id"] for r in result.rows}
        assert set(shown.rows) == listed
        assert bool(listed & demo) is some, name


# --- more groups than a tile shows -----------------------------------------------------------------------------------

THIRTY_MONTHS = worlds.due_in(dict.fromkeys(worlds.months_from("2024-01", 30), 1))
LATEST_TWENTY = t.Shown("ok", value=30.0, total=30, older=10, groups=_line(
    "2024-11", dict.fromkeys(worlds.months_from("2024-11", 20), 1)))
TWENTY_SIX = worlds.below_parents(26)


def test_a_line_over_thirty_months_has_the_latest_twenty() -> None:
    assert t.expected(THIRTY_MONTHS, worlds.LINE, t.Request(w.ADMIN)) == LATEST_TWENTY


async def test_a_tile_over_the_record_query_has_the_latest_twenty_months() -> None:
    assert await s.shown(THIRTY_MONTHS, worlds.LINE, t.Request(w.ADMIN)) == LATEST_TWENTY


@pytest.mark.parametrize("stop_after", [None, 8])
async def test_a_line_whose_count_stopped_is_not_drawn(stop_after: int | None) -> None:
    records, request = worlds.due_in({"2026-01": 10, "2026-02": 10}), t.Request(w.ADMIN)
    drawn = t.Shown("ok", value=20.0, total=20, groups=(("2026-01", "2026-01", 10), ("2026-02", "2026-02", 10)))
    read, left = (None, False) if stop_after is None else s.first_window(records, worlds.LINE, request, stop_after)
    want = drawn if stop_after is None else t.Shown("partial", "unfinished", lower_bound=8)
    assert t.expected(records, worlds.LINE, request, read=read, left=left) == want
    assert await s.shown(records, worlds.LINE, request, stop_after=stop_after) == want


def test_bars_say_how_many_groups_are_not_shown_unless_the_count_did_not_finish() -> None:
    request = t.Request(w.ADMIN)
    whole = t.expected(TWENTY_SIX, worlds.BY_PARENT, request)
    assert (whole.status, whole.total, whole.other_groups) == ("ok", 26, 6)
    stopped = t.expected(TWENTY_SIX, worlds.BY_PARENT, request, read=frozenset(r.id for r in TWENTY_SIX[1:]), left=True)
    assert (stopped.reason, stopped.total, stopped.other_groups) == ("at_least", 26, None)


async def test_a_tile_over_the_record_query_has_twenty_of_twenty_six_bars() -> None:
    request = t.Request(w.ADMIN)
    want, got = t.expected(TWENTY_SIX, worlds.BY_PARENT, request), await s.shown(TWENTY_SIX, worlds.BY_PARENT, request)
    assert len(got.groups) == 20
    assert t.findings(got, replace(want, other_groups=got.other_groups), TWENTY_SIX, worlds.BY_PARENT, request) == set()


async def test_a_tile_over_the_record_query_says_how_many_bars_it_does_not_show() -> None:
    assert (await s.shown(TWENTY_SIX, worlds.BY_PARENT, t.Request(w.ADMIN))).other_groups == 6


@pytest.mark.parametrize("by", ["labels", "status"])
async def test_the_number_of_other_bars_is_said_for_every_grouping(by: str) -> None:
    records = worlds.tickets("each", 26)
    for n, record in enumerate(records):
        record.labels, record.status = (f"L{n:02}",), f"S{n:02}"
    tile = t.Tile(t.BAR, (worlds.TICKETS,), by=by)
    assert t.expected(records, tile, t.Request(w.ADMIN)).other_groups == 6
    assert (await s.shown(records, tile, t.Request(w.ADMIN))).other_groups == 6


def test_a_tile_takes_the_latest_months_and_the_number_of_other_groups_from_a_result_that_has_them() -> None:
    """Such a result lists only the 20 latest months, so what lies before them is known from the total alone."""
    def read(tile: t.Tile, groups: t.Groups, **more: Any) -> t.Shown:  # noqa: ANN401
        result = RecordQueryResult(total=30, value=30.0, checked_all=True, groups=[Group(key=k, label=v, count=n) for k, v, n in groups])
        return s.read_result(result.model_copy(update=more), tile, names_unseen=False, mine_only=False, holds_a_role=True)

    assert read(worlds.LINE, LATEST_TWENTY.groups) == LATEST_TWENTY
    bars = tuple((f"L{n:02}", f"L{n:02}", 1) for n in range(20))
    by_label = replace(worlds.BY_PARENT, by="labels")
    assert read(by_label, bars, other_groups=6, other_groups_at_least=False).other_groups == 6
    assert read(by_label, bars, other_groups=6, other_groups_at_least=True).other_groups is None


# --- a due time, and a record that is no ticket ------------------------------------------------------------------------

LOS_ANGELES, AUCKLAND = "America/Los_Angeles", "Pacific/Auckland"


# At the clock of the worlds it is 14 June in Los Angeles and 15 June in the other two.
@pytest.mark.parametrize(("time", "zone", "bound", "holds"), [
    (dt.time(3), LOS_ANGELES, {"to": "today"}, True), (dt.time(3), LOS_ANGELES, {"from": "today+1d"}, False),
    (None, LOS_ANGELES, {"to": "today"}, False), (None, LOS_ANGELES, {"from": "today+1d"}, True),
    (dt.time(3), "UTC", {"from": "today", "to": "today"}, True), (None, "UTC", {"from": "today", "to": "today"}, True),
    (dt.time(12), AUCKLAND, {"to": "today"}, False), (dt.time(11, 59, 59), AUCKLAND, {"to": "today"}, True),
    (None, AUCKLAND, {"to": "today"}, True),
    # A written day is a day in UTC, for a time as for a date.
    (dt.time(3), LOS_ANGELES, {"to": "2026-06-14"}, False), (dt.time(23, 30), AUCKLAND, {"to": "2026-06-15"}, True),
])
async def test_only_a_due_date_without_a_time_is_a_calendar_date(
    time: dt.time | None, zone: str, bound: dict[str, str], holds: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    records = worlds.tickets("due", 1, due=dt.date(2026, 6, 15), due_time=time)
    tile, request = t.Tile(t.NUMBER, ({"field": "due", **bound},)), t.Request(w.ADMIN, zone)
    assert t.expected(records, tile, request).total == holds
    assert (await s.shown(records, tile, request)).total == holds
    assert (await ask(monkeypatch, records, tile, request))[1].total == holds


A_TICKET = {"field": "record_type", "in": ["TICKET"]}


@pytest.mark.parametrize(("where", "total", "undecided"), [
    ({"field": "record_type", "in": ["FILE"]}, 2, 0), (A_TICKET, 1, 0), ({"field": "status", "in": ["OPEN"]}, 1, 0),
    ({"not": {"field": "status", "in": ["OPEN"]}}, 2, 0), ({"field": "due", "to": "today"}, 0, 0),
    ({"field": "points", "missing": True}, 3, 0),
    # A state and labels are not kept for a file: no match either way, and nothing is open. It does not say that nobody was asked.
    ({"field": "state_category", "in": ["open"]}, 1, 0), ({"not": {"field": "labels", "in": ["alpha"]}}, 1, 0),
    ({"not": {"all_of": [{"field": "labels", "in": ["alpha"]}, {"person": {"role": "assignee", "missing": True}}]}}, 1, 2),
    ({"person": {"role": "assignee", "missing": True}}, 1, 2), ({"all_of": [A_TICKET, {"field": "labels", "in": ["alpha"]}]}, 0, 0),
], ids=str)
async def test_a_file_has_no_status_and_its_labels_are_not_kept(
    where: dict[str, Any], total: int, undecided: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    records = worlds.tickets("ticket", 1) + [w.as_file(r) for r in worlds.tickets("file", 2)]
    tile, request = t.Tile(t.NUMBER, (where,)), t.Request(w.ADMIN)
    want = t.expected(records, tile, request)
    assert (want.total or 0, want.undecided) == (total, undecided)
    assert await s.shown(records, tile, request) == want
    assert (await ask(monkeypatch, records, tile, request))[1].total == total


@pytest.mark.parametrize(("kind", "labels", "state"), [("FILE", 0, 0), ("MAIL", 1, 0), ("COMMENT", 0, 1)])
@pytest.mark.parametrize("negated", [False, True])
async def test_a_record_with_labels_or_a_state_nobody_reads_is_named_as_not_known(kind: str, labels: int, state: int, negated: bool) -> None:
    records = worlds.tickets("ticket", 1) + [w.as_file(r, kind) for r in worlds.tickets("other", 1)]
    for cond, undecided in ({"field": "labels", "in": ["alpha"]}, labels), ({"field": "state_category", "in": ["done"]}, state):
        tile = t.Tile(t.NUMBER, ({"not": cond} if negated else cond,))
        want = t.expected(records, tile, t.Request(w.ADMIN))
        assert ((want.total or 0), want.undecided) == (int(negated), undecided)
        assert await s.shown(records, tile, t.Request(w.ADMIN)) == want


async def test_a_tile_over_the_record_query_says_how_many_records_two_conditions_could_not_judge() -> None:
    records = worlds.tickets("odd", 1, status=w.UNMAPPED_STATUS, category=None) + [w.as_file(r, "MAIL") for r in worlds.tickets("mail", 1)]
    tile = t.Tile(t.NUMBER, ({"any_of": [{"field": "state_category", "in": ["open"]}, {"field": "labels", "in": ["alpha"]}]},))
    assert t.expected(records, tile, t.Request(w.ADMIN)).undecided == 2
    assert (await s.shown(records, tile, t.Request(w.ADMIN))).undecided == 2


# --- a container out of reach ----------------------------------------------------------------------------------------

async def test_a_record_shared_with_the_person_is_left_out_when_the_tile_names_its_container_which_they_cannot_reach(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """How the record query works, and accepted: the container is answered as one that does not exist, though the person
    can open a record in it. Without the container in the question they find the record. The assistant is told that the
    container is not known, not that it holds nothing."""
    records = worlds.tickets("shared", 1, container="c-break", inherits=True, direct=frozenset({w.RESTRICTED}))
    request, named = t.Request(w.RESTRICTED), {"field": "container", "in": ["c-break"]}
    for tile, total in ((worlds.COUNT, 1), (replace(worlds.COUNT, where=(worlds.TICKETS, named)), 0)):
        want = t.Shown("ok", value=1.0, total=1) if total else t.Shown("partial", "nothing_visible")
        assert t.expected(records, tile, request) == want
        assert await s.shown(records, tile, request) == want
        text, result = await ask(monkeypatch, records, tile, request)
        assert result.total == total
        assert text.startswith("Total: 1 matching" if total else 'I do not know a container "c-break"')


# --- what the generated worlds reach ---------------------------------------------------------------------------------

def _rule(tile: t.Tile, shown: t.Shown) -> str:
    """The rule that decided, in the words of ``test_tile_results.RULES``."""
    if shown.status == "ok":
        if shown.total:
            return "a value" if shown.value is not None else "a measure of no numbers"
        return "a true zero" if shown.value is not None else "an average, smallest or largest over nothing"
    if shown.reason in ("unfinished", "undecided"):
        so_far = "a line so far" if tile.kind == t.LINE else "a measure so far"
        return f"{shown.reason}, {so_far if shown.lower_bound else 'no match'}"
    return str(shown.reason)


def _ways_in(record: w.Record, user: str) -> set[str]:
    """Every way ``user`` has to ``record``, each named; empty when they cannot open it."""
    if record.app in w.APP_LEVEL_APPS:
        return {"the whole app"} if record.app in w.APP_GRANTS[user] else set()

    def to_whom(grants: frozenset[str]) -> set[str]:
        return {"them" if g == user else "their group" if g in w.MEMBER_OF.get(user, ()) else "a group above theirs"
                for g in grants & w.principals(user)}

    ways = {f"the record, shared with {whom}" for whom in to_whom(record.direct)}
    at, where = record.container if record.inherits else None, "its container"
    while at:
        container = w.CONTAINERS[at]
        ways |= {f"{where}, shared with {whom}" for whom in to_whom(container.grants)}
        at, where = container.parent if container.inherits else None, "a container above"
    return ways


GENERATED = 300
# How many answers must rest on each rule, and how many records be open to someone in one way alone: about half of what
# there is, so a change of the worlds that loses one is seen. Rules no world reaches (the tile cannot be served, access
# was not read, a run gave no result, the roles are not known, a match while the source is unsettled) are held by hand,
# in test_tile_results.py and test_reference_keys.py.
LEAST_RULES = {
    "a value": 300, "at_least": 140, "nothing_visible": 170, "unfinished, no match": 100, "a true zero": 45,
    "unfinished, a measure so far": 45, "unfinished, a line so far": 70, "a measure of no numbers": 8, "an average, smallest or largest over nothing": 6,
    "undecided, no match": 6, "undecided, a measure so far": 6, "no_account_matched": 4,
}
LEAST_WAYS = {
    "its container, shared with them": 750, "its container, shared with their group": 2_500,
    "its container, shared with a group above theirs": 500, "a container above, shared with them": 280,
    "a container above, shared with their group": 1_300, "a container above, shared with a group above theirs": 200,
    "the record, shared with them": 300, "the record, shared with their group": 95,
    "the record, shared with a group above theirs": 70, "the whole app": 1_250,
}
LEAST_OF_MANY = {"more than 20 months": 8, "months cut": 17, "more than 20 bars": 3}


def test_the_generated_worlds_reach_every_rule_and_every_way_to_a_record() -> None:
    rules: Counter[str] = Counter()
    ways: Counter[str] = Counter()
    many: Counter[str] = Counter()
    groupings = {t.LINE: "more than 20 months", t.BAR: "more than 20 bars"}
    for seed in range(GENERATED):
        case = t.generate_case(seed)
        walks = any("inside" in c or (c.get("field") == "parent" and "in" in c) for c in case.tile.where)
        for request in case.requests:
            whole = t.expected(case.records, case.tile, request)
            rules[_rule(case.tile, whole)] += 1
            if not walks:
                read, left = s.first_window(case.records, case.tile, request, 8)
                rules[_rule(case.tile, t.expected(case.records, case.tile, request, read=read, left=left))] += 1
            many["months cut"] += bool(whole.older)
            for record in t.in_scope(case.records, request):
                open_by = _ways_in(record, request.asker)
                assert bool(open_by) is w.readable(record, request.asker)
                if len(open_by) == 1:
                    ways.update(open_by)
            if case.tile.kind in groupings:
                matched = t.count(case.records, case.tile, request).matched
                groups, _ = t.grouped(t.in_scope(case.records, request), case.tile, request.asker, matched)
                many[groupings[case.tile.kind]] += len(groups) > 20
    for found, least in ((rules, LEAST_RULES), (ways, LEAST_WAYS), (many, LEAST_OF_MANY)):
        assert set(found) == set(least)
        assert not {name: n for name, n in found.items() if n < least[name]}
