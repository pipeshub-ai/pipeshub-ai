"""A query that lost a key counts nothing, for anybody: without the key it would count something else."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from app.modules.dashboards.contract import check_draft
from app.modules.dashboards.evaluator import Asked, answer_description
from app.modules.dashboards.limits import Limits
from app.utils import clock
from tests.unit.modules.dashboards import served
from tests.unit.modules.dashboards.at_random import Traced
from tests.unit.modules.dashboards.worlds import tickets
from tests.unit.modules.retrieval.record_query_reference import tiles as t
from tests.unit.modules.retrieval.record_query_reference import world as w

if TYPE_CHECKING:
    from app.modules.dashboards.contract import Definition

TAKEN = {
    "a person": {"person": {"role": "assignee", "removed": True}},
    "a person beside one that stayed": {"person": {"role": "assignee", "ids": [w.COLLEAGUE], "removed": True}},
    "a container beside one that stayed": {"container": {"ids": ["c-team"], "removed": True}},
    "a parent": {"parent": {"removed": True}},
    "under not": {"not": {"person": {"role": "assignee", "removed": True}}},
    "under any_of": {"any_of": [{"field": "record_type", "in": ["TICKET"]}, {"person": {"role": "assignee", "removed": True}}]},
}


def _definition(broken: dict[str, Any]) -> Definition:
    number = {"type": "number", "title": "How many", "width": "third"}
    return check_draft({
        "schemaVersion": 1, "title": "A copy", "layout": "grid", "timezone": "viewer", "weekStartsOn": "monday", "refreshSeconds": None,
        "queries": {"broken": {"where": [broken]}, "whole": {"where": [{"field": "record_type", "in": ["TICKET"]}]}},
        "tiles": [number | {"query": "broken"}, number | {"query": "whole"}],
    })


@pytest.mark.parametrize("taken", TAKEN)
@pytest.mark.parametrize("person", [w.RESTRICTED, w.NO_ACCESS])
async def test_it_never_runs_whoever_asks(monkeypatch: pytest.MonkeyPatch, taken: str, person: str) -> None:
    store = Traced(tickets("own", 5))
    with served.serving(monkeypatch):
        body = await served.ask(store, Asked(_definition(TAKEN[taken]), (0,)), t.Request(person))
    tile = body["tiles"][0]
    assert (tile["status"], tile["reason"], tile["value"]) == ("unsupported", "needs_repair", None)
    assert "lowerBound" not in tile
    with served.serving(monkeypatch):
        no_people = served.config(include_demo=False, KNOWLEDGE_GRAPH_PEOPLE_AND_COMPANIES=False)
        off = await served.ask(store, Asked(_definition(TAKEN[taken]), (0,)), t.Request(person), settings=no_people)
    assert off["tiles"][0]["reason"] == "needs_repair"
    assert "get_record_query_candidates" not in store.calls


@pytest.mark.parametrize("taken", TAKEN)
async def test_the_words_say_where_the_key_was_and_the_tile_beside_it_counts(monkeypatch: pytest.MonkeyPatch, taken: str) -> None:
    definition = _definition(TAKEN[taken])
    reader = t.Request(w.RESTRICTED)
    with served.serving(monkeypatch):
        got = await answer_description(
            definition, lambda: served.viewer(served.Store(tickets("own", 5)), reader), Limits(served.Leases()),
            org_id=w.ORG, user_id=reader.asker, started=clock.monotonic())
        await got.sent()
        said = got.body["tiles"]
        beside = await served.ask(served.Store(tickets("own", 5)), Asked(definition, (1,)), reader)
    assert [(s["status"], s.get("reason")) for s in said] == [("unsupported", "needs_repair"), ("ok", None)]
    assert "something that was taken out" in "".join(part["text"] for part in said[0]["sentence"])
    assert (beside["tiles"][0]["status"], beside["tiles"][0]["value"]) == ("ok", 5)
