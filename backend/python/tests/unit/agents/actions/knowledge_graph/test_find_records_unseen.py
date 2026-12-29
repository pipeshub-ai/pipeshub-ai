"""Nothing ``find_records`` answers depends on a record the asker cannot open (``docs/record-query.md``, "Permissions"): random questions, asked of a
tracker that holds one such ticket and of the same tracker without it, are answered alike to the letter.

The ticket has, in each field a question can name, a value no other ticket has, and somebody in every role; and it alone names two people outside the
organisation, one of them with the address of a member. One kind of question is left out: whether anybody holds a role at all (``missing``) is decided by
the roles its connector is noted to write for records of its type, all of them (``role_carriers``)."""

from __future__ import annotations

import copy
import random
from typing import TYPE_CHECKING, Any

import pytest

from app.agents.actions.knowledge_graph.ops import people_named
from app.agents.actions.knowledge_graph.ops import record_query as op
from app.modules.retrieval.record_fields import ROLE_EDGES
from tests.unit.agents.actions.knowledge_graph import test_find_records_words as words
from tests.unit.agents.actions.knowledge_graph.test_find_records_words import (
    tracker,  # noqa: F401 -- a fixture
)
from tests.unit.agents.actions.knowledge_graph.test_record_query_tool import _state

if TYPE_CHECKING:
    from collections.abc import Callable

    from tests.unit.agents.actions.knowledge_graph.test_find_records_words import (
        Tracker,
    )

# Words other tickets have, words only the unseen one has, and words none has.
VALUES = {
    "status": ("Todo", "Backlog", "Done", "Embargoed", "EMBARGOED", "Parked", "OPEN", "NEW"), "source_status": ("Todo", "Embargoed", "Parked", "In Progress"),
    "priority": ("HIGH", "Urgent", "LOW", "REGULATED", "Severe"), "labels": ("api", "secret", "apis"), "item_type": ("BUG", "TASK", "DEEDS", "Chore"),
    "component": ("vault", "core"), "release": ("R9", "R1"), "iteration": ("Sprint 9", "Sprint 1"), "milestone": ("M9", "M1"), "health": ("AT_RISK", "ON_TRACK"),
    "state_category": ("open", "done", "in_progress", "not_started", "cancelled"), "record_type": ("TICKET", "FILE", "BUG"), "source": ("Jira", "Linear", "Asana"),
    "container": ("Web platform", "Acquisition", "ACQ", words.HIDDEN_TEAM, "Nowhere", "Shop", words.WEB), "parent": ("t7", words.HIDDEN, "t1", "nowhere"),
    "content_state": ("archived", "published"),
}
NAMES = ("Ann Lee", "Omar Reyes", "Omar", "Dana", "Zoe", "omar@x.io", "me", "Sam", "Ida Idle", "Night Heron", "Heron", "dana.fox@x.io", "Dana Fo")
IDS = ("u-ann", "u-omar", "u-sam", "u-idle", "p-heron", "u-nobody")
# Whom only that ticket names.
OUTSIDE = {"p-heron": ("Night Heron", "dana.fox@x.io"), "p-fo": ("Dana Fo", "fo@x.io")}


def _condition(rng: random.Random, depth: int = 0) -> dict[str, Any]:
    def several(values: tuple[str, ...], most: int) -> list[str]:
        return rng.sample(values, rng.randint(1, min(most, len(values))))

    def value() -> dict[str, Any]:
        name = rng.choice(list(VALUES))
        return {"field": name, "in": several(VALUES[name], 3)}

    def person() -> dict[str, Any]:
        role = rng.choice((None, "assignee", *ROLE_EDGES))
        return {"person": {**({"role": role} if role else {}), **({"name": rng.choice(NAMES)} if rng.random() < 0.6 else {"ids": several(IDS, 2)})}}

    kinds: tuple[tuple[int, Callable[[], dict[str, Any]]], ...] = (
        (48, value), (24, person),
        (7, lambda: {"field": rng.choice(("priority", "labels", "due", "component", "parent", "points", "status")), "missing": rng.random() < 0.6}),
        (8, lambda: {"field": rng.choice(("due", "created", "updated")), rng.choice(("from", "to")): rng.choice(("today", "today-1d", "today-60d"))}),
        (4, lambda: {"linked_to": {"ids": [rng.choice(("t1", words.HIDDEN, "t2", "nowhere"))]}}),
        (3, lambda: {"inside": {"id": rng.choice(("t7", words.HIDDEN, "nowhere"))}}),
        (6, lambda: {"not": _condition(rng, depth + 1)}), (6, lambda: {"any_of": [_condition(rng, depth + 1) for _ in range(2)]}),
    )
    usable = kinds if depth < 2 else kinds[:-2]
    return rng.choices([make for _, make in usable], [weight for weight, _ in usable])[0]()


def _question(rng: random.Random) -> dict[str, Any]:
    asked: dict[str, Any] = {"where": [_condition(rng) for _ in range(rng.choice((0, 1, 1, 2, 3)))], "limit": rng.choice((0, 3, 50))}
    if rng.random() < 0.3:
        asked["group_by"] = rng.choice(({"field": rng.choice(("status", "priority", "labels", "parent", "container", "component"))}, {"by_person": True},
                                        {"person_role": rng.choice(list(ROLE_EDGES))}, {"month": "due"}))
    if rng.random() < 0.2:
        asked["describe"] = rng.sample(("status", "priority", "labels", "item_type", "component", "iteration", "container", "health"), 2)
    if rng.random() < 0.15:
        asked["sort"] = rng.choice(("due asc", "priority desc", "created asc"))
    return asked


def _in_every_field(ticket: dict[str, Any]) -> None:
    everybody = [ticket["people"][0], *({"id": i, "collection": words.OUTSIDERS, "name": name, "email": address} for i, (name, address) in OUTSIDE.items())]
    ticket["people"] = [{**somebody, "role": edge} for edges in ROLE_EDGES.values() for edge in edges for somebody in everybody]
    ticket["ticket"].update(components=["vault"], fixVersions=["R9"], iterations=["Sprint 9"], milestone="M9", storyPoints=99)
    ticket.update(parentIds=["t7"], links=[{"id": "t1", "relation": "RELATED"}], contentState="archived", project={"health": "AT_RISK"})


@pytest.mark.parametrize("seed", range(8))
async def test_a_question_is_answered_as_if_the_unseen_record_were_not_there(
    tracker: Tracker, monkeypatch: pytest.MonkeyPatch, seed: int,  # noqa: F811
) -> None:
    everything, unseen = tracker.rows, next(r for r in tracker.rows if r["_key"] == words.HIDDEN)
    _in_every_field(unseen)
    readable = [r for r in everything if r is not unseen]
    rng, counted = random.Random(seed), 0

    async def answer(rows: list[dict[str, Any]], asked: dict[str, Any]) -> tuple[bool, str]:
        tracker.rows = rows
        for i in OUTSIDE:  # known to the directory by that ticket, and gone with it
            if rows is everything:
                monkeypatch.setitem(words.PEOPLE, i, OUTSIDE[i])
            else:
                monkeypatch.delitem(words.PEOPLE, i, raising=False)
        state = {**_state(), "graph_provider": tracker, "org_id": "org", "user_id": "ann", "user_email": "ann.lee@x.io",
                 "current_time": f"{words.TODAY}T12:00:00+00:00", "timezone": "UTC"}
        return await op.execute_find_records(state, **copy.deepcopy(asked))

    for _ in range(50):
        asked = _question(rng)
        ok, text = await answer(everything, asked)
        assert text != op.LOOKUP_FAILED_MSG, asked      # two calls that failed are alike as well, and show nothing
        assert (ok, text) == await answer(readable, asked), asked
        counted += "Total:" in text
    assert counted > 10


def _crowd(rng: random.Random, tag: str, count: int, told: dict[str, tuple[str, str]]) -> dict[str, tuple[str, str]]:
    """``count`` people whose names resemble each other: members and others, some without a name, some with the address of one of ``told``. Accounts of one address are one
    member, so a member has only addresses of people outside the organisation."""
    members = {address for i, (_, address) in told.items() if i.startswith("u-")}
    outside = [address for _, address in told.values() if address not in members]
    out = {}
    for n in range(count):
        kind = rng.choice("up")
        name = f"{rng.choice(('Bavok', 'Bavo', 'Bo', 'Ann'))} {rng.choice(('Lee', 'Le', 'Leeson', 'Li', 'Bo', ''))}".strip() if rng.random() < 0.92 else ""
        addresses = [address for _, address in told.values()] if kind == "p" else outside
        address = rng.choice(addresses) if addresses and rng.random() < 0.2 else f"{rng.choice(('bavok', 'ann.lee', 'x'))}{tag}{n}@x.io"
        out[f"{kind}-{rng.choice('amz')}{tag}{n:03}"] = (name, address)
    return out


@pytest.mark.parametrize("seed", range(60))
async def test_a_name_means_the_same_people_whoever_else_has_one_like_it(
    tracker: Tracker, monkeypatch: pytest.MonkeyPatch, seed: int,  # noqa: F811
) -> None:
    """More and more people are added whom only the unseen ticket names. Who is found, listed or only comes close, in which order and with which words, stays the same."""
    rng = random.Random(seed)
    monkeypatch.setattr(people_named, "_ASKED_AT_ONCE", rng.choice((1, 3, 10, 100)))      # where one batch of them ends is nothing an answer may show
    told = _crowd(rng, "r", rng.choice((0, 1, 4, 9, 24, 70)), {})
    told |= _crowd(rng, "s", rng.choice((0, 3)), told)
    unseen = _crowd(rng, "h", rng.choice((2, 40, 130, 400)), told)

    def on(ticket: dict[str, Any], people: dict[str, tuple[str, str]]) -> None:
        ticket["people"] = [{"role": "ASSIGNED_TO", "id": i, "collection": words.OUTSIDERS if i.startswith("p-") else "users", "name": name, "email": address}
                            for i, (name, address) in people.items()]

    for i, somebody in told.items():
        monkeypatch.setitem(words.PEOPLE, i, somebody)
    on(tracker.rows[4], told)
    names = ("Bavok Lee", "bavok", "Lee", "Bo", "li bo", "Ann Le", "Leeson Bavok", "ann.lee", *(address for _, address in list(told.values())[:2]))
    people = [*(words.assignee(name) for name in names), *({"person": {"role": "assignee", "ids": [i]}} for i in list(told)[:3])]
    asked = [[person, *more] for person in people for more in ([], [words.field("priority", "LOW")])]      # nothing they hold is of low priority
    before = [await words.tell(tracker, *question) for question in asked]
    on(next(r for r in tracker.rows if r["_key"] == words.HIDDEN), unseen)
    for i, somebody in unseen.items():
        monkeypatch.setitem(words.PEOPLE, i, somebody)
    for question, was in zip(asked, before, strict=True):
        assert await words.tell(tracker, *question) == was, question


async def test_that_ticket_is_in_the_answers_of_who_can_open_it(tracker: Tracker, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    """Else the test above would hold whatever an answer told."""
    for i, somebody in OUTSIDE.items():
        monkeypatch.setitem(words.PEOPLE, i, somebody)
    _in_every_field(next(r for r in tracker.rows if r["_key"] == words.HIDDEN))
    tracker.readable.add(words.HIDDEN)
    alone = {"status": "Embargoed", "source_status": "Embargoed", "priority": "REGULATED", "labels": "secret", "item_type": "DEEDS", "component": "vault", "release": "R9",
             "iteration": "Sprint 9", "milestone": "M9", "health": "AT_RISK"}
    assert all(word in VALUES[name] for name, word in alone.items())
    for where in (*(words.field(name, word) for name, word in alone.items()), *({"person": {"role": role, "ids": ["u-omar"]}} for role in ROLE_EDGES), {"person": {"name": "Night Heron"}},
                  {"linked_to": {"ids": ["t1"]}}, words.field("parent", "t7")):
        text = await words.tell(tracker, where, words.field("content_state", "archived"))
        assert words.listed(text) == {9}, where
