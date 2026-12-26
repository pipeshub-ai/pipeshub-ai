"""Worlds in which a careless tile misleads the person looking at it: a number that is right about the records counted and
wrong about what it seems to say. Each has a control beside it (``CONTROLS``) that differs in one thing."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Any

from tests.unit.modules.retrieval.record_query_reference import tiles as t
from tests.unit.modules.retrieval.record_query_reference import world as w


@dataclass(frozen=True)
class SpecialWorld:
    records: list[w.Record] = field(repr=False)
    tile: t.Tile
    request: t.Request


def tickets(name: str, how_many: int, **facts: Any) -> list[w.Record]:  # noqa: ANN401
    """Open tickets shared with every asker, unless ``facts`` says otherwise."""
    held = {"app": w.RECORD_LEVEL_APP, "container": "c-team", "status": "OPEN", "category": "open", "priority": "LOW",
            "labels": [], "points": None, "direct": frozenset(w.ASKERS), "inherits": False, "people": [], **facts}
    return [w.Record(id=f"{name}-{n:03}", name=f"{name} {n}", updated=1_700_000_000_000 + n, **held)
            for n in range(how_many)]


def due_in(months: dict[str, int], name: str = "due", **facts: Any) -> list[w.Record]:  # noqa: ANN401
    """So many tickets due on the third of each month."""
    records = tickets(name, sum(months.values()), **facts)
    days = [dt.date.fromisoformat(f"{month}-03") for month, n in months.items() for _ in range(n)]
    for record, day in zip(records, days, strict=True):
        record.due = day
    return records


def months_from(first: str, how_many: int) -> list[str]:
    year, month = map(int, first.split("-"))
    return [f"{year + (month - 1 + n) // 12}-{(month - 1 + n) % 12 + 1:02}" for n in range(how_many)]


def below_parents(how_many: int) -> list[w.Record]:
    """So many tickets, each below one of its own."""
    parents, children = tickets("parent", how_many), tickets("child", how_many)
    for n, (parent, child) in enumerate(zip(parents, children, strict=True)):
        child.parent, parent.name = parent.id, f"parent {n:02}"  # in one order by name and by id
    return parents + children


def _assigned_to(user: str) -> list[dict[str, str]]:
    return [w.person_on(w.ASSIGNEE, user)]


_IN_PROGRESS = {"field": "state_category", "in": ["in_progress"]}
TICKETS = {"field": "record_type", "in": ["TICKET"]}
COUNT = t.Tile(t.NUMBER, (TICKETS,))
SUM = t.Tile(t.NUMBER, (TICKETS,), measure="sum")
BLOCKED = t.Tile(t.NUMBER, (_IN_PROGRESS,))
MINE_OPEN = t.Tile(t.NUMBER, ({"person": {"role": "assignee", "ids": ["me"]}},
                              {"field": "state_category", "in": ["open"]}))

LINE = t.Tile(t.LINE, (TICKETS,))
BY_PARENT = t.Tile(t.BAR, (TICKETS, {"field": "parent", "missing": False}), by="parent")

_TWO_APPS = tickets("tracker", 20) + tickets("other", 10, app=w.APP_LEVEL_APP, container="c-app")
_OF_OTHERS = tickets("theirs", 10, people=_assigned_to(w.COLLEAGUE))
_WITH_DEMO = tickets("real", 5) + tickets("sample", 12, app=w.DEMO_APP, container="c-demo")
_SIZED = tickets("sized", 10, points=2)
_ADMIN = t.Request(w.ADMIN)
_READS_LITTLE = t.Request(w.NO_ACCESS)

SPECIAL: dict[str, SpecialWorld] = {
    "every app": SpecialWorld(_TWO_APPS, COUNT, _ADMIN),
    "token limited to one app": SpecialWorld(
        _TWO_APPS, COUNT, t.Request(w.ADMIN, apps=frozenset({w.RECORD_LEVEL_APP}))),
    "token limited to a folder": SpecialWorld(_TWO_APPS, COUNT, t.Request(w.ADMIN, limited_to_folders=True)),
    "me, matched to no account": SpecialWorld(_OF_OTHERS, MINE_OPEN, _READS_LITTLE),
    "me, matched and with nothing open": SpecialWorld(
        _OF_OTHERS + tickets("mine", 1, status="DONE", category="done", people=_assigned_to(w.NO_ACCESS)),
        MINE_OPEN, _READS_LITTLE),
    "40 tickets whose status is unknown": SpecialWorld(
        tickets("odd", 40, status=w.UNMAPPED_STATUS, category=None), BLOCKED, _ADMIN),
    "40 tickets whose status is known": SpecialWorld(tickets("odd", 40), BLOCKED, _ADMIN),
    "60 of 100 tickets without points": SpecialWorld(
        tickets("sized", 40, points=2) + tickets("unsized", 60), SUM, _ADMIN),
    "100 tickets with points": SpecialWorld(
        tickets("sized", 40, points=2) + tickets("unsized", 60, points=2), SUM, _ADMIN),
    "points on no ticket": SpecialWorld(tickets("unsized", 60), SUM, _ADMIN),
    "sum over no ticket": SpecialWorld(_SIZED, t.Tile(t.NUMBER, (_IN_PROGRESS,), measure="sum"), _ADMIN),
    "average over no ticket": SpecialWorld(_SIZED, t.Tile(t.NUMBER, (_IN_PROGRESS,), measure="avg"), _ADMIN),
    "smallest of no ticket": SpecialWorld(_SIZED, t.Tile(t.NUMBER, (_IN_PROGRESS,), measure="min"), _ADMIN),
    "largest of no ticket": SpecialWorld(_SIZED, t.Tile(t.NUMBER, (_IN_PROGRESS,), measure="max"), _ADMIN),
    "a line that begins this year": SpecialWorld(due_in({"2026-01": 2, "2026-04": 1}), LINE, _ADMIN),
    "months without a ticket": SpecialWorld(due_in({"2023-05": 1, "2026-01": 2, "2026-04": 1}), LINE, _ADMIN),
    "months without a ticket, one of unknown status": SpecialWorld(
        due_in({"2023-05": 1, "2026-01": 2, "2026-04": 1}, status="IN_PROGRESS", category="in_progress")
        + tickets("odd", 1, status=w.UNMAPPED_STATUS, category=None), t.Tile(t.LINE, (_IN_PROGRESS,)), _ADMIN),
    "one ticket due far ahead": SpecialWorld(due_in({"2026-05": 2, "2026-06": 3, "2031-03": 1}), LINE, _ADMIN),
    "20 bars": SpecialWorld(below_parents(20), BY_PARENT, _ADMIN),
    "demo switched off": SpecialWorld(_WITH_DEMO, COUNT, _ADMIN),
    "demo switched on": SpecialWorld(_WITH_DEMO, COUNT, t.Request(w.ADMIN, demo_on=True)),
}

CONTROLS = {
    "token limited to one app": "every app",
    "token limited to a folder": "every app",
    "me, matched to no account": "me, matched and with nothing open",
    "40 tickets whose status is unknown": "40 tickets whose status is known",
    "60 of 100 tickets without points": "100 tickets with points",
    "points on no ticket": "100 tickets with points",
    "average over no ticket": "sum over no ticket",
    "smallest of no ticket": "sum over no ticket",
    "largest of no ticket": "sum over no ticket",
    "demo switched off": "demo switched on",
}
