"""What the reference (``record_query_reference/tiles.py``) says of a tile's keys: whether it names something the person is
not shown, whether every match must be theirs, and what it shows for a run that gave no result. Written by hand: the
stand-in takes both facts from the reference, so comparing the two would not show a mistake in them."""

from __future__ import annotations

from typing import Any

import pytest

from tests.unit.modules.dashboards import worlds
from tests.unit.modules.retrieval.record_query_reference import tiles as t
from tests.unit.modules.retrieval.record_query_reference import world as w

PERSON, ADMIN, READS_LITTLE = w.RESTRICTED, w.ADMIN, w.NO_ACCESS
HIDDEN = f"c-{w.SENTINEL}"


def _record(name: str, **facts: Any) -> w.Record:  # noqa: ANN401
    return worlds.tickets(name, 1, **{"direct": frozenset(), "inherits": True, **facts})[0]


RECORDS = [
    _record("open"), _record("hidden", container=HIDDEN),
    _record("shared", container="c-break", direct=frozenset({PERSON})),
    _record("demo", app=w.DEMO_APP, container="c-demo"), _record("whole-app", app=w.APP_LEVEL_APP, container="c-app"),
]


def who(*ids: str, role: str = "assignee") -> dict[str, Any]:
    return {"person": {"role": role, "ids": list(ids)}}


def kept_in(*containers: str) -> dict[str, Any]:
    return {"field": "container", "in": list(containers)}


def below(*names: str) -> dict[str, Any]:
    return {"field": "parent", "in": [f"{n}-000" for n in names]}


def inside(name: str) -> dict[str, Any]:
    return {"inside": {"id": f"{name}-000", "depth": 1}}


OPEN = {"field": "status", "in": ["OPEN"]}
UNSEEN, SEEN = True, False
MINE, NOT_MINE = True, False
TRACKER_ONLY, DEMO_ONLY = frozenset({w.RECORD_LEVEL_APP}), frozenset({w.DEMO_APP})

CASES: dict[str, tuple[dict[str, Any], t.Request, bool, bool]] = {
    "no one": (OPEN, t.Request(PERSON), SEEN, NOT_MINE),
    "me": (who("me"), t.Request(PERSON), SEEN, MINE),
    "my own id": (who(PERSON), t.Request(PERSON), SEEN, MINE),
    "my second account": (who("u-restricted-2"), t.Request(PERSON), SEEN, MINE),
    "a colleague": (who(w.COLLEAGUE), t.Request(PERSON), UNSEEN, NOT_MINE),
    "an id that names no one": (who("u-gone"), t.Request(PERSON), UNSEEN, NOT_MINE),
    "me or a colleague": (who("me", w.COLLEAGUE), t.Request(PERSON), UNSEEN, NOT_MINE),
    "not a colleague": ({"not": who(w.COLLEAGUE)}, t.Request(PERSON), UNSEEN, NOT_MINE),
    "a colleague deep inside": (
        {"any_of": [{"all_of": [{"not": who(w.COLLEAGUE)}]}]}, t.Request(PERSON), UNSEEN, NOT_MINE),
    "me in all_of": ({"all_of": [OPEN, who("me")]}, t.Request(PERSON), SEEN, MINE),
    "me as one branch": ({"any_of": [who("me"), OPEN]}, t.Request(PERSON), SEEN, NOT_MINE),
    "me in both branches": ({"any_of": [who("me"), who("me", role="reporter")]}, t.Request(PERSON), SEEN, NOT_MINE),
    "not me": ({"not": who("me")}, t.Request(PERSON), SEEN, NOT_MINE),
    "not all of me": ({"not": {"all_of": [who("me")]}}, t.Request(PERSON), SEEN, NOT_MINE),
    # Whether anyone holds a role names no one, so it is not about someone unseen, and not about me.
    "assigned to no one": ({"person": {"role": "assignee", "missing": True}}, t.Request(PERSON), SEEN, NOT_MINE),
    "assigned to someone": ({"person": {"role": "assignee", "missing": False}}, t.Request(PERSON), SEEN, NOT_MINE),
    "a container reached through a nested group": (kept_in("c-team"), t.Request(PERSON), SEEN, NOT_MINE),
    "a container reached from the one above": (kept_in("c-team-sub"), t.Request(PERSON), SEEN, NOT_MINE),
    "a container that breaks inheritance": (kept_in("c-break"), t.Request(PERSON), UNSEEN, NOT_MINE),
    "a container below the break": (kept_in("c-below-break"), t.Request(PERSON), UNSEEN, NOT_MINE),
    "a container of mine under a hidden one": (kept_in("c-under-hidden"), t.Request(PERSON), SEEN, NOT_MINE),
    "the hidden one above it": (kept_in(HIDDEN), t.Request(PERSON), UNSEEN, NOT_MINE),
    # The hidden one is as if it were not there: what is left is about the one they see.
    "one container seen and one hidden": (kept_in("c-team", "c-break"), t.Request(PERSON), SEEN, NOT_MINE),
    "one container hidden and one missing": (kept_in("c-break", "c-none"), t.Request(PERSON), UNSEEN, NOT_MINE),
    "no such container": (kept_in("c-none"), t.Request(PERSON), UNSEEN, NOT_MINE),
    "a container of an app out of reach": (kept_in("c-app"), t.Request(PERSON), UNSEEN, NOT_MINE),
    "a container of an app in reach": (kept_in("c-app"), t.Request(ADMIN), SEEN, NOT_MINE),
    "a container of an app the token leaves out": (kept_in("c-app"), t.Request(ADMIN, apps=TRACKER_ONLY), UNSEEN, NOT_MINE),
    "a tracker container, the token for the demo": (
        kept_in("c-team"), t.Request(ADMIN, demo_on=True, apps=DEMO_ONLY), UNSEEN, NOT_MINE),
    "a demo container, demo off": (kept_in("c-demo"), t.Request(ADMIN), UNSEEN, NOT_MINE),
    "a demo container, demo on": (kept_in("c-demo"), t.Request(READS_LITTLE, demo_on=True), SEEN, NOT_MINE),
    "below a record I can open": (below("open"), t.Request(PERSON), SEEN, NOT_MINE),
    "below a record I cannot open": (below("hidden"), t.Request(PERSON), UNSEEN, NOT_MINE),
    "below a record shared with me alone": (below("shared"), t.Request(PERSON), SEEN, NOT_MINE),
    "below two records, one hidden": (below("open", "hidden"), t.Request(PERSON), SEEN, NOT_MINE),
    "below a hidden record and a missing one": (below("hidden", "gone"), t.Request(PERSON), UNSEEN, NOT_MINE),
    "below a demo record, demo off": (below("demo"), t.Request(ADMIN), UNSEEN, NOT_MINE),
    "inside a record I can open": (inside("open"), t.Request(PERSON), SEEN, NOT_MINE),
    "inside a record I cannot open": (inside("hidden"), t.Request(PERSON), UNSEEN, NOT_MINE),
    "inside a demo record, demo off": (inside("demo"), t.Request(ADMIN), UNSEEN, NOT_MINE),
    "inside a demo record, demo on": (inside("demo"), t.Request(ADMIN, demo_on=True), SEEN, NOT_MINE),
    "inside a record that does not exist": (inside("gone"), t.Request(ADMIN), UNSEEN, NOT_MINE),
    "has a record above": ({"field": "parent", "missing": False}, t.Request(PERSON), SEEN, NOT_MINE),
}


@pytest.mark.parametrize("name", CASES)
def test_what_a_condition_names(name: str) -> None:
    where, request, unseen, mine = CASES[name]
    for conditions in ((where,), (OPEN, where)):
        tile = t.Tile(t.NUMBER, conditions)
        assert (t.names_unseen(RECORDS, tile, request), t.needs_me(conditions, request.asker)) == (unseen, mine)


@pytest.mark.parametrize("where", [
    ({"any_of": [kept_in("c-team"), OPEN]},), ({"not": kept_in("c-team")},), ({"not": below("open")},), ({"any_of": [inside("open")]},),
    (inside("open"), below("open")), ({"field": "source_status", "in": ["OPEN"]},), ({"field": "status", "missing": True},),
], ids=str)
def test_a_condition_the_reference_does_not_read_there_is_refused(where: tuple[dict[str, Any], ...]) -> None:
    """The record query takes a container or a walk only at the top level, one walk in all. An answer here would be a guess."""
    with pytest.raises(ValueError, match="not a condition the reference reads"):
        t.expected(RECORDS, t.Tile(t.NUMBER, where), t.Request(PERSON))


# --- a run that gave no result ---------------------------------------------------------------------------------------

THEIRS, OF_ME = t.Tile(t.NUMBER, (who(w.COLLEAGUE),)), t.Tile(t.NUMBER, (who("me"),))
TWO_OF_THEIRS = worlds.tickets("theirs", 2, people=[w.person_on(w.ASSIGNEE, w.COLLEAGUE)])
NOBODYS = worlds.tickets("nobodys", 5)
NO_RESULT = {"timed_out": "too_slow", "failed": "unavailable", "too_broad": "too_broad"}


@pytest.mark.parametrize("run", NO_RESULT)
def test_a_run_without_a_result_says_why(run: str) -> None:
    assert t.expected(NOBODYS, worlds.COUNT, t.Request(PERSON), run=run) == t.Shown("failed", NO_RESULT[run])


def test_a_tile_that_names_a_colleague_counts_their_tickets_the_person_can_open() -> None:
    assert t.expected(TWO_OF_THEIRS, THEIRS, t.Request(PERSON)).total == 2
    assert t.expected(NOBODYS, THEIRS, t.Request(PERSON)) == t.Shown("partial", "nothing_visible")


def test_access_that_was_not_read_is_said_whatever_the_tile_names() -> None:
    for tile in (worlds.COUNT, THEIRS):
        assert t.expected(TWO_OF_THEIRS, tile, t.Request(PERSON), access_unread=True) == t.Shown("failed", "unavailable")


def test_a_zero_of_mine_waits_for_the_answer_whether_the_source_knows_me() -> None:
    request = t.Request(PERSON)
    assert t.expected(NOBODYS, OF_ME, request, role_known=False) == t.Shown("partial", "unfinished")
    assert t.expected(NOBODYS, OF_ME, request) == t.Shown("partial", "no_account_matched")
    # A tile that is not about me does not ask.
    done = t.Tile(t.NUMBER, ({"field": "status", "in": ["DONE"]},))
    assert t.expected(NOBODYS, done, request, role_known=False) == t.Shown("ok", value=0.0, total=0)


def test_a_zero_of_a_count_that_stopped_is_not_shown() -> None:
    assert t.expected(NOBODYS, worlds.COUNT, t.Request(PERSON), read=frozenset(), left=True) == t.Shown("partial", "unfinished")
