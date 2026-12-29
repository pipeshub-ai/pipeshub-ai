"""The reference for tiles counts what find_records counts: the same records, the same number and the same groups, over
generated worlds, for a person who reads much, one who reads little and one who reads almost nothing.

A pull request runs 200 worlds. DASHBOARD_WORLDS asks for more and DASHBOARD_SEED for others (the nightly job in
unit-test.yml sets both); they run in chunks of 200, one test each, so none nears the time limit of a test. The seed
is in every test's name and failure. To repeat one world: DASHBOARD_SEED=<its seed> DASHBOARD_WORLDS=1.

A difference is a fault of the reference or of find_records. It is never made to pass by comparing less: a known one is
stated by name and pinned by a test of its own (``test_find_records_known_differences.py``); there is none now.
"""

from __future__ import annotations

import contextlib
import os
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pytest

from app.modules.retrieval.record_query import policy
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
# under bars of labels; 406, files under bars of another kind.
# Choose them again when the worlds behind a seed change.
SAVED = (365, 406, 410, 690, 70_010_516)


@contextlib.contextmanager
def _in_the_world_of(seed: int) -> Iterator[None]:
    """Whatever goes wrong, an exception of the reference or of find_records included, says how to see it again."""
    try:
        yield
    except Exception as exc:
        raise AssertionError(f"DASHBOARD_SEED={seed} DASHBOARD_WORLDS=1: {type(exc).__name__}: {exc}") from exc


async def _compare(case: t.Case, monkeypatch: pytest.MonkeyPatch) -> None:
    for request in case.requests:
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
        said = f"{where}\n{text}"
        if t.not_known(case.records, case.tile, request, total=len(matched)):
            assert text.startswith("I do not know ") and "Total:" not in text, said
            continue
        if not matched and t.nobody_in_role(case.records, case.tile, request):
            assert text.startswith("No record ") and " you can open names anybody as " in text and "Total:" not in text, said
            continue
        assert "names anybody as" not in text, said
        # Of a ticket only the state category can be unsaid, when its status maps to none.
        assert ("No state category: " in text) == any(r.kind == "TICKET" for r in undecided), said
        assert f"Total: {result.total} matching records you can open (" in text, said
        assert (policy.UNDECLARED_ZERO in text) == (not found.settled), said
        unjudged = policy.UNJUDGED_ZERO.format(n=len(undecided))
        assert (unjudged in text) == bool(undecided and not matched), said
        assert ("(exact)" in text.splitlines()[0]) <= (found.settled and bool(matched or not undecided)), said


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
