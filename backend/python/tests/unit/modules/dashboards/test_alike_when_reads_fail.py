"""A key that names something hidden and one that names nothing are one answer also when the store fails, stalls, finds
nothing or is slow, at every read in turn: status, headers, body, the moment of sending and the places held."""

from __future__ import annotations

import itertools
import json
from typing import Any

import pytest

from app.modules.demo_data import access as demo
from app.utils import clock
from tests.unit.modules.dashboards import served
from tests.unit.modules.dashboards.at_random import Traced
from tests.unit.modules.dashboards.web import Service, web
from tests.unit.modules.dashboards.worlds import TICKETS, tickets
from tests.unit.modules.retrieval.record_query_reference import world as w

WORLD = [*tickets("hidden", 12, container="c-break", direct=frozenset(), inherits=True, people=[w.person_on(w.ASSIGNEE, w.COLLEAGUE)]),
         *tickets("open", 3)]
# One that is hidden from the asker, and one of the same length that names nothing.
PAIRS: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
    "person": ({"person": {"role": "assignee", "ids": [w.COLLEAGUE]}}, {"person": {"role": "assignee", "ids": ["u-colleagux"]}}),
    "container": ({"field": "container", "in": ["c-break"]}, {"field": "container", "in": ["c-brxxx"]}),
    "container beside one they see": ({"field": "container", "in": ["c-shared-deep", "c-break"]},
                                      {"field": "container", "in": ["c-shared-deep", "c-brxxx"]}),
    "parent": ({"field": "parent", "in": ["hidden-000"]}, {"field": "parent", "in": ["hidden-999"]}),
}
VIEWS = {
    "sum": {"type": "number", "measure": {"op": "sum", "field": "points"}},
    "table": {"type": "table", "columns": ["title"], "sort": "newest", "rows": 5},
}


@pytest.mark.parametrize("path", ["evaluate", "describe"])
@pytest.mark.parametrize("pair", PAIRS)
@pytest.mark.parametrize("view", VIEWS)
async def test_whatever_fails_a_hidden_and_a_missing_key_are_one_answer(
    monkeypatch: pytest.MonkeyPatch, path: str, pair: str, view: str,
) -> None:
    with web(monkeypatch) as leases:
        async def told(key: dict[str, Any], **how: Any) -> tuple[Any, list[str]]:  # noqa: ANN401
            leases.held.clear()
            demo.clear_caches()
            store = Traced(WORLD, **how)
            definition = served.definition([{**VIEWS[view], "title": "a", "width": "half", "query": "q"}], {"q": (TICKETS, key)}).data
            body = {"definition": definition, "timezone": "UTC", **({"tiles": ["t1"]} if path == "evaluate" else {})}
            began = clock.monotonic()
            got = await Service(store).post(path, body, who=w.NO_ACCESS)
            took, said = round(clock.monotonic() - began, 6), got.json()
            said.pop("now", None)
            for name in said.get("names", ()):
                del name["id"]
            # What of the limits the next request meets. A silence is not of it: a query left alone reads as one that was run.
            held = [leases.places(kind) for kind in ("answers", "keyed", "minute")]
            return (got.status_code, dict(got.headers), json.dumps(said), took, held), store.calls

        hidden, missing = PAIRS[pair]
        (whole, reads), (also, others) = await told(hidden), await told(missing)
        assert whole == also
        for how in ("raise", "hang", "empty"):
            for step in sorted({*reads, *others}):
                places = [[at for at, call in enumerate(calls) if call == step] for calls in (reads, others)]
                for one, other in itertools.zip_longest(*places):
                    assert (await told(hidden, at=one, how=how))[0] == (await told(missing, at=other, how=how))[0], (how, step)
        for seconds in (0.05, 0.3, 0.7, 1.4):
            assert (await told(hidden, pace=lambda s=seconds: s))[0] == (await told(missing, pace=lambda s=seconds: s))[0], seconds
