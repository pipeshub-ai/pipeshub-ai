"""Dashboards drawn at random over the reference's worlds, for what must hold whatever is asked: no reference says what
their tiles show. With them five people of different rights, and a store whose every read can be made to fail or wait."""

from __future__ import annotations

import asyncio
import copy
from typing import TYPE_CHECKING, Any

from app.modules.dashboards.contract import DefinitionRefused
from tests.unit.modules.dashboards import served
from tests.unit.modules.retrieval.record_query_reference import world as w
from tests.unit.modules.retrieval.record_query_reference.tiles import APPS

if TYPE_CHECKING:
    import random
    from collections.abc import Callable

    import pytest

FIFTH = "u-fifth"
FIVE = (w.ADMIN, w.RESTRICTED, w.NO_ACCESS, w.COLLEAGUE, FIFTH)
_COLUMNS = ("title", "record_type", "status", "priority", "state_category", "source", "source_status", "item_type", "labels",
            "created", "updated", "due", "points", "resolved", "completed")
_GROUPINGS = ("status", "priority", "labels", "state_category", "source", "record_type", "source_status")
_SORTS = ("newest", "oldest", "due asc", "due desc", "points desc", "updated asc")


def five_people(monkeypatch: pytest.MonkeyPatch) -> None:
    """The world's three askers, the colleague and one more, each with other rights. Undone with the test: a seed draws
    from who there is."""
    monkeypatch.setitem(w.EMAILS, FIFTH, "fifth@org.test")
    monkeypatch.setitem(w.APP_GRANTS, w.COLLEAGUE, frozenset({w.APP_LEVEL_APP}))
    monkeypatch.setitem(w.APP_GRANTS, FIFTH, frozenset())
    monkeypatch.setitem(w.MEMBER_OF, FIFTH, ("g-parent",))


def _key(rng: random.Random, records: list[w.Record]) -> dict[str, Any]:
    kind = rng.choice(("person", "container", "parent"))
    if kind == "person":
        ids = rng.sample([*sorted(w.EMAILS), "nobody-1"], rng.choice((1, 1, 2)))
        return {"person": {"role": rng.choice(("assignee", "assignee", "reporter", "involved")), "ids": ids}}
    if kind == "container":
        return {"field": "container", "in": rng.sample([*sorted(w.CONTAINERS), *APPS, "no-such"], rng.choice((1, 1, 2)))}
    tickets = [r.id for r in records if r.kind == "TICKET"] + ["r-none"]
    above = [r.parent for r in records if r.parent] or tickets
    drawn = [rng.choice(rng.choice((tickets, above))) for _ in range(rng.choice((1, 2)))]
    return {"field": "parent", "in": list(dict.fromkeys(drawn))}


def _tile(rng: random.Random, query: str) -> dict[str, Any]:
    kind = rng.choice(("number", "number", "bar", "line", "table"))
    tile: dict[str, Any] = {"type": kind, "title": "A tile", "width": "half", "query": query}
    if kind == "number" and rng.random() < 0.6:
        tile["measure"] = {"op": rng.choice(("sum", "avg", "min", "max")), "field": rng.choice(("points", "points", "progress"))}
    elif kind == "bar":
        tile["group_by"] = rng.choice((
            {"field": rng.choice(_GROUPINGS)}, {"person_role": rng.choice(("assignee", "reporter", "creator", "involved"))}))
    elif kind == "line":
        tile["group_by"] = {"month": rng.choice(("due", "created", "updated"))}
    elif kind == "table":
        tile |= {"columns": rng.sample(_COLUMNS, rng.randint(1, 8)), "rows": rng.choice((1, 3, 25)), "sort": rng.choice(_SORTS)}
    return tile


def dashboard(rng: random.Random, records: list[w.Record]) -> dict[str, Any]:
    """A definition of one to four queries, about half of them with a key, and up to twelve tiles."""
    while True:
        queries: dict[str, Any] = {}
        tiles: list[dict[str, Any]] = []
        for name in ("a", "b", "c", "d")[:rng.randint(1, 4)]:
            where = [w.random_tree(rng, 2, w.WORK_ATOMS)] if rng.random() < 0.7 else []
            if rng.random() < 0.55:
                where.append(_key(rng, records))
            if rng.random() < 0.15 and not any("person" in c for c in where):
                where.append({"person": {"role": "assignee", "ids": ["me"]}})
            queries[name] = where or [{"field": "record_type", "in": ["TICKET"]}]
            tiles += [_tile(rng, name) for _ in range(rng.choice((1, 1, 2, 3)))]
        try:
            return served.definition(tiles[:12], queries, timezone=rng.choice(("viewer", "Pacific/Auckland"))).data
        except DefinitionRefused:  # a draw a dashboard cannot say
            continue


def with_keys_renamed(data: dict[str, Any], names: dict[tuple[str, str], str]) -> dict[str, Any]:
    out = copy.deepcopy(data)
    for query in out["queries"].values():
        for condition in _every_condition(query["where"]):
            for kind in ("person", "container", "parent"):
                if ids := condition.get(kind, {}).get("ids"):
                    condition[kind]["ids"] = [names.get((kind, i), i) for i in ids]
    return out


def _every_condition(where: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for c in where:
        out += [c, *_every_condition(c.get("all_of") or c.get("any_of") or ([c["not"]] if "not" in c else []))]
    return out


class Traced(served.Store):
    """Counts every read of the store. The ``at``-th fails (``raise``), never ends (``hang``) or finds nothing
    (``empty``); ``pace`` seconds pass in each."""

    _STEPS = ("get_knowledge_hub_access_v3", "get_entity_access_context", "check_access", "get_role_carriers",
              "get_person_nodes", "get_record_query_candidates", "get_record_query_rows", "get_org_apps",
              "get_records_by_status", "get_nodes_by_field_in", "get_permitted_entity_records")
    _MAY_BE_EMPTY = ("get_person_nodes", "get_nodes_by_field_in", "get_record_query_rows")

    def __init__(
        self, records: list[w.Record], *, at: int | None = None, how: str = "raise", pace: Callable[[], float] | None = None,
        says: str = "the store is down",
    ) -> None:
        super().__init__(records)
        self.calls: list[str] = []
        self._at, self._how, self._pace, self._says = at, how, pace, says
        for step in self._STEPS:
            setattr(self, step, self._watched(step, getattr(self, step)))

    def _watched(self, step: str, real: Callable[..., Any]) -> Callable[..., Any]:
        async def call(*args: Any, **kw: Any) -> Any:  # noqa: ANN401
            self.calls.append(step)
            if self._pace is not None:
                await asyncio.sleep(self._pace())
            if len(self.calls) - 1 != self._at:
                return await real(*args, **kw)
            if self._how == "raise":
                raise RuntimeError(self._says)
            if self._how == "hang":
                await asyncio.sleep(10_000)
            found = await real(*args, **kw)
            return type(found)() if step in self._MAY_BE_EMPTY else found

        return call
