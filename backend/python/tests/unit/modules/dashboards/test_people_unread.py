"""A search for people that failed is not "nobody": who describes a dashboard is told that it could not be read. What only the
key asked for can bring about is not told, or an outage would tell a hidden person from one that does not exist."""

from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING, Any

from app.modules.demo_data import access as demo
from app.utils import clock
from tests.unit.modules.dashboards import served
from tests.unit.modules.dashboards.at_random import Traced
from tests.unit.modules.dashboards.web import Service, web
from tests.unit.modules.dashboards.worlds import TICKETS, tickets
from tests.unit.modules.retrieval.record_query_reference import world as w

if TYPE_CHECKING:
    from collections.abc import Callable

    import pytest

WORLD = [*tickets("own", 3, people=[w.person_on(w.ASSIGNEE, w.COLLEAGUE)]), *tickets("mine", 2, people=[w.person_on(w.ASSIGNEE, w.RESTRICTED)])]
KEY = {"person": {"role": "assignee", "ids": [w.COLLEAGUE]}}
PEOPLE = "get_person_nodes"


class Failing(served.Store):
    """Fails the calls of ``step`` that ``fails`` picks by their number, from 0."""

    def __init__(self, step: str, fails: Callable[[int], bool]) -> None:
        super().__init__(WORLD)
        self.calls: Counter[str] = Counter()
        real = getattr(self, step)

        async def call(*args: Any, **kw: Any) -> Any:  # noqa: ANN401
            self.calls[step] += 1
            if fails(self.calls[step] - 1):
                raise RuntimeError("the store is down")
            return await real(*args, **kw)

        setattr(self, step, call)


def _steps(path: str = "describe") -> dict[str, Any]:
    definition = served.definition([{"type": "number", "title": "a", "width": "half", "query": "q"}], {"q": (TICKETS, KEY)}).data
    return {"definition": definition, "timezone": "UTC", **({"tiles": ["t1"]} if path == "evaluate" else {})}


async def _ask(monkeypatch: pytest.MonkeyPatch, store: served.Store, path: str = "describe") -> tuple[int, dict[str, Any], float]:
    with web(monkeypatch):
        demo.clear_caches()
        began = clock.monotonic()
        got = await Service(store).post(path, _steps(path), who=w.RESTRICTED)
        return got.status_code, got.json(), clock.monotonic() - began


async def _probe_step(monkeypatch: pytest.MonkeyPatch) -> str:
    """The read by which people are found, whatever the store calls it: the last new one of a description."""
    store = Traced(WORLD)
    await _ask(monkeypatch, store)
    after = store.calls[len(store.calls) - store.calls[::-1].index(PEOPLE):]
    return after[0]


async def test_a_person_they_can_see_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    status, body, _ = await _ask(monkeypatch, served.Store(WORLD))
    assert (status, [n["name"] is None for n in body["names"]]) == (200, [False])


async def test_a_failed_search_for_people_is_said(monkeypatch: pytest.MonkeyPatch) -> None:
    # The first look is for the viewer's own accounts.
    for fails in (lambda n: n == 1, lambda n: n >= 1):
        status, body, _ = await _ask(monkeypatch, Failing(PEOPLE, fails))
        assert (status, body["details"]["reasonCode"]) == (503, "unavailable")


async def test_and_so_is_one_that_fails_at_the_records_they_stand_on(monkeypatch: pytest.MonkeyPatch) -> None:
    step = await _probe_step(monkeypatch)
    status, body, _ = await _ask(monkeypatch, Failing(step, lambda _: True))
    assert (status, body["details"]["reasonCode"]) == (503, "unavailable")


async def test_a_failure_that_only_this_key_meets_is_tried_once_more_and_then_not_told(monkeypatch: pytest.MonkeyPatch) -> None:
    """The viewer's own accounts are looked for beside them, whatever the key names. Where only the other look fails, saying so
    would say that there is somebody."""
    step = await _probe_step(monkeypatch)
    status, body, _ = await _ask(monkeypatch, Failing(step, lambda n: n == 1))
    assert (status, [n["name"] is None for n in body["names"]]) == (200, [False])
    status, body, _ = await _ask(monkeypatch, Failing(step, lambda n: n >= 1))
    assert (status, [n["name"] for n in body["names"]]) == (200, [None])


async def test_a_late_search_is_still_nobody(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = Traced(WORLD)
    await _ask(monkeypatch, calls)
    second = [at for at, call in enumerate(calls.calls) if call == PEOPLE][1]
    status, body, _ = await _ask(monkeypatch, Traced(WORLD, at=second, how="hang"))
    assert (status, [n["name"] for n in body["names"]]) == (200, [None])


async def test_the_numbers_do_not_wait_for_a_name(monkeypatch: pytest.MonkeyPatch) -> None:
    status, body, _ = await _ask(monkeypatch, Failing(PEOPLE, lambda n: n == 1), "evaluate")
    assert (status, body["tiles"][0]["value"]) == (200, 3)
