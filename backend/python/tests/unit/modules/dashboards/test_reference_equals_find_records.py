"""The reference for tiles counts what find_records counts: the same records, the same number and the same groups, over
generated worlds, for a person who reads much, one who reads little and one who reads almost nothing.

A pull request runs 200 worlds. DASHBOARD_WORLDS asks for more and DASHBOARD_SEED for others (the nightly job in
unit-test.yml sets both); they run in chunks of 200, one test each, so none nears the time limit of a test. The seed
is in every test's name and failure. To repeat one world: DASHBOARD_SEED=<its seed> DASHBOARD_WORLDS=1.

A difference is a fault of the reference or of find_records. It is never made to pass by comparing less: a known one is
stated by name and pinned by a test of its own (``test_find_records_known_differences.py``); there is one now, a container
the person is not shown beside one they are.
"""

from __future__ import annotations

import contextlib
import os
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pytest

from tests.unit.modules.dashboards import find_records, worlds
from tests.unit.modules.dashboards.find_records import ask
from tests.unit.modules.dashboards.stand_in import groups_shown
from tests.unit.modules.retrieval.record_query_reference import tiles as t
from tests.unit.modules.retrieval.record_query_reference import world as w

if TYPE_CHECKING:
    from collections.abc import Iterator

CHUNK = 200
WORLDS = int(os.environ.get("DASHBOARD_WORLDS") or 200)
SEED = int(os.environ.get("DASHBOARD_SEED") or 0)
CHUNKS = [(at, min(at + CHUNK, SEED + WORLDS)) for at in range(SEED, SEED + WORLDS, CHUNK)]
# Worlds in which the two once differed, compared in every run: 365, a container of an app that is left out; 410, how a zero
# is worded for a named record of such an app; 690, a named record above that is below another named one; 70010516, files
# under bars of labels; 406, files under bars of another kind; 947, a state category an any_of sibling decides.
# Choose them again when the worlds behind a seed change.
SAVED = (365, 406, 410, 690, 947, 70_010_516)


@contextlib.contextmanager
def _in_the_world_of(seed: int) -> Iterator[None]:
    """Whatever goes wrong, an exception of the reference or of find_records included, says how to see it again."""
    try:
        yield
    except Exception as exc:
        raise AssertionError(f"DASHBOARD_SEED={seed} DASHBOARD_WORLDS=1: {type(exc).__name__}: {exc}") from exc


async def _compare(case: t.Case, monkeypatch: pytest.MonkeyPatch) -> None:
    for request in case.requests:
        if t.names_containers_apart(case.tile, request):
            # Known: find_records counts what lies in a container they are not shown, when it is named beside one they are.
            continue
        text, result = await ask(monkeypatch, case.records, case.tile, request)
        where = f"as {request}: {case.tile}"
        found = t.count(case.records, case.tile, request)
        matched, undecided = found.matched, found.undecided
        assert result.matched_ids == {r.id for r in matched}, where
        assert result.total == len(matched), where

        groups, ungrouped = t.grouped(t.in_scope(case.records, request), case.tile, request.asker, matched)
        got, as_listed = groups_shown(result, case.tile), case.tile
        if case.tile.kind == t.LINE and len(groups) > t.MAX_MONTHS:
            # find_records lists the months with the most records, as it does any group; a line takes the latest.
            got, as_listed = tuple(sorted(got, key=lambda g: -g[2])), replace(case.tile, kind=t.BAR)
        assert t.same_bars(got, groups, as_listed), f"{where}\n{got}\n{groups}"
        assert sum(g.count for g in result.unassigned) == ungrouped, where

        numbers = [r.points for r in matched if r.points is not None]
        if matched:
            measured = t.measured(case.tile, matched, numbers) if case.tile.counts or numbers else None
            assert result.value == (None if measured is None else pytest.approx(measured)), where

        assert result.unjudged == len(undecided), where
        # Told under each condition they are open for: a record may be under several, and is under one at least.
        by_condition = result.unknown.values()
        assert max(by_condition, default=0) <= len(undecided) <= sum(by_condition), where
        # Of a ticket only the state category (when its status maps to none) and the due date (its source is not known to
        # store one on every ticket) can be unsaid; only the first is told by status.
        state_unsaid = any(r.kind == "TICKET" and r.category is None
                           and "state_category" in _left_open(case, request, r) for r in undecided)
        assert ("No state category: " in text) == state_unsaid, f"{where}\n{text}"
        assert f"Total: {result.total} matching records you can open (" in text, f"{where}\n{text}"
        assert ("(not a confirmed zero" in text) == (not found.settled), f"{where}\n{text}"


def _left_open(case: t.Case, request: t.Request, r: w.Record) -> set[str]:
    """The fields whose unsaid value leaves ``r`` undecided under the tile, as find_records tells them: under an
    ``all_of`` every part still open when none rules the record out, under an ``any_of`` every branch still open when
    none matches. A condition decided by a sibling tells nothing."""
    parent = w.readable_parent(case.records, r, request.asker)

    def said(tree: dict[str, Any]) -> bool | str | None:
        return w.holds(tree, r, parent, asker=request.asker, zone=request.zone)

    def open_in(tree: dict[str, Any]) -> set[str]:
        for joined, closes in (("all_of", (False, w.OUTSIDE)), ("any_of", (True,))):
            if joined in tree:
                found = [(part, said(part)) for part in tree[joined]]
                if any(v in closes for _, v in found):
                    return set()
                return set().union(*(open_in(part) for part, v in found if v is None))
        if "not" in tree:
            return open_in(tree["not"])
        return {str(tree.get("field") or "person")} if said(tree) is None else set()

    plain = [c for c in case.tile.where if c.get("field") != "container" and c is not _hierarchy_of(case.tile.where)]
    return open_in({"all_of": plain})


def _hierarchy_of(where: Any) -> Any:  # noqa: ANN401
    return next((c for c in where if "inside" in c or (c.get("field") == "parent" and "in" in c)), None)


async def test_a_state_category_decided_by_its_sibling_is_not_told(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ticket whose status maps to no state category, held undecided only by its due date: the state category sits in
    an ``any_of`` whose other branch holds, so find_records tells no state category, and the reference expects none."""
    (ticket,) = worlds.tickets("item", 1)
    ticket.status, ticket.category, ticket.due, ticket.points = w.UNMAPPED_STATUS, None, None, 3
    tile = t.Tile(t.NUMBER, ({"field": "due", "from": "today"},
                             {"any_of": [{"field": "points", "missing": False}, {"field": "state_category", "in": ["open"]}]}))
    case, request = t.Case(0, [ticket], tile, (t.Request(w.ADMIN),)), t.Request(w.ADMIN)
    assert t.count(case.records, tile, request).undecided == (ticket,)
    assert _left_open(case, request, ticket) == {"due"}
    await _compare(case, monkeypatch)


def test_some_worlds_are_compared() -> None:
    assert CHUNKS, "DASHBOARD_WORLDS asks for none"


@pytest.mark.parametrize(("first", "end"), CHUNKS, ids=lambda seed: f"seed-{seed}")
async def test_total_and_groups_are_what_find_records_gives(
    first: int, end: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for seed in range(first, end):
        with _in_the_world_of(seed):
            await _compare(t.generate_case(seed), monkeypatch)


@pytest.mark.parametrize("seed", SAVED)
async def test_a_world_that_once_differed_does_not_differ_again(seed: int, monkeypatch: pytest.MonkeyPatch) -> None:
    with _in_the_world_of(seed):
        await _compare(t.generate_case(seed), monkeypatch)


async def test_a_named_parent_below_another_that_cannot_be_judged_is_counted_among_those(monkeypatch: pytest.MonkeyPatch) -> None:
    epic, story, task = worlds.tickets("item", 3)
    story.parent, task.parent = epic.id, story.id
    story.status, story.category = w.UNMAPPED_STATUS, None
    tile = t.Tile(t.NUMBER, ({"field": "parent", "in": [epic.id, story.id]}, {"field": "state_category", "in": ["open"]}))
    case, request = t.Case(0, [epic, story, task], tile, (t.Request(w.ADMIN),)), t.Request(w.ADMIN)
    assert t.count(case.records, tile, request).undecided == (story,)
    await _compare(case, monkeypatch)


def _raises(*_: Any, **__: Any) -> None:  # noqa: ANN401
    raise ZeroDivisionError("planted")


async def _refuses(*_: Any, **__: Any) -> tuple[bool, str]:  # noqa: ANN401
    return False, "the search failed"


@pytest.mark.parametrize(("module", "name", "fault", "said"), [
    (t, "generate_case", _raises, "ZeroDivisionError: planted"), (t, "count", _raises, "ZeroDivisionError: planted"),
    (find_records.op, "run_record_query", _raises, ""), (find_records.op, "execute_find_records", _refuses, "the search failed"),
    (t, "same_bars", lambda *_: False, "AssertionError"),
], ids=["the world", "the reference", "the record query", "find_records refuses", "a difference"])
async def test_a_failure_names_its_world(
    module: Any, name: str, fault: Any, said: str, monkeypatch: pytest.MonkeyPatch,  # noqa: ANN401
) -> None:
    monkeypatch.setattr(module, name, fault)
    with pytest.raises(AssertionError, match=f"^DASHBOARD_SEED=7 DASHBOARD_WORLDS=1: .*{said}"):
        await test_total_and_groups_are_what_find_records_gives(7, 9, monkeypatch)
