"""``find_records`` asked the way people talk (``docs/record-query.md``, "The words of a question"): a name, a status, a
team or an id no record the asker can open has is said, never counted as 0; the source's own words, parts of names and the
names of containers find what they mean; and nothing the answer says tells of a record they cannot open.

The real tool and engine run over a small tracker held in memory: two sources, a team inside a team, two people of one
name, and one ticket of a team, a person, a status, a label and a priority word that the asker cannot open."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import re
from dataclasses import replace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents.actions.knowledge_graph.ops import people_named, record_words
from app.agents.actions.knowledge_graph.ops import record_query as op
from app.config.constants.arangodb import CollectionNames
from app.modules.retrieval import entity_permissions as access_module
from app.modules.retrieval.entity_permissions import (
    EntityAccessContext,
    EntityAccessError,
)
from app.modules.retrieval.record_fields import ROLE_EDGES
from app.modules.retrieval.record_query import engine, policy, role_carriers
from app.modules.retrieval.turn_filters import TURN_TIME_RANGE_STATE_KEY
from app.services.graph_db.common.record_query_rows import (
    CandidateKey,
    RecordCandidates,
    WalkEdge,
    bounded_walk,
)
from app.utils import clock
from app.utils.error_class import classify_error
from tests.support.log_capture import assert_text_free, failure_line
from tests.unit.agents.actions.knowledge_graph.test_find_records_surface import (
    FIND_RECORDS,
    _build,
)
from tests.unit.agents.actions.knowledge_graph.test_record_query_tool import _state

if TYPE_CHECKING:
    from app.modules.retrieval.record_query.model import RecordQuery

JIRA, LINEAR = "app-jira", "app-linear"
OUTSIDERS = CollectionNames.PEOPLE.value
TODAY = dt.date(2026, 12, 20)
WEB, STORAGE, SUPPORT, SHOP, HIDDEN_TEAM = "g-web", "g-storage", "g-support", "g-shop", "g-hidden"
# id: (name, key, connector, container above)
CONTAINERS = {
    WEB: ("Web platform", "WEB", LINEAR, None), STORAGE: ("Storage checks", "STO", LINEAR, WEB),
    SUPPORT: ("Support desk", "SUP", LINEAR, None), SHOP: ("Shop (web)", "SHOP", JIRA, None), HIDDEN_TEAM: ("Acquisition", "ACQ", LINEAR, None),
}
PEOPLE = {
    "u-ann": ("Ann Lee", "ann.lee@x.io"), "u-sam": ("Sam", "sam.taylor@x.io"), "u-dana": ("Dana", "dana.fox@x.io"),
    "u-dana2": ("Dana", "danafox7@mail.io"), "u-benedict": ("Benedict", "benedict.rao@x.io"),
    "u-omar": ("Omar Reyes", "omar@x.io"), "u-idle": ("Ida Idle", "ida@x.io"),
}


def _kind(app: str) -> str:
    """What records and containers of a connector carry: "app-jira-eu" is a Jira."""
    return app.split("-")[1].upper()


def _ms(day: dt.date | None) -> int | None:
    return None if day is None else int(dt.datetime.combine(day, dt.time(9), tzinfo=dt.UTC).timestamp() * 1000)


def _ticket(
    n: int, group: str, words: tuple[str, str, str | None], priority: str | None, who: str | None, *, kind: str = "TASK",
    labels: tuple[str, ...] = (), due: int | None = None, parent: str | None = None, created: int = 30,
) -> dict[str, Any]:
    """``words``: the status stored, the source's own name for it and its state category; ``due`` and ``created`` in days from
    today, ``created`` back."""
    connector = CONTAINERS[group][2]
    made = _ms(TODAY - dt.timedelta(days=created))
    return {
        "_key": f"t{n}", "recordName": f"Ticket {n}", "recordType": "TICKET", "connectorName": _kind(connector),
        "connectorId": connector, "recordGroupId": group, "createdAt": made, "updatedAt": made + n, "sourceCreatedAtTimestamp": made,
        "sourceLastModifiedTimestamp": made, "parentIds": [parent] if parent else [],
        "extractionStatus": "COMPLETED", "indexingStatus": "COMPLETED",
        "ticket": {"status": words[0], "sourceStatus": words[1], "stateCategory": words[2], "priority": priority, "type": kind,
                   "labels": list(labels), "dueAt": _ms(None if due is None else TODAY + dt.timedelta(days=due)),
                   "components": [], "fixVersions": [], "iterations": []},
        "people": [{"role": "ASSIGNED_TO", "id": who, "collection": "users", "name": PEOPLE[who][0], "email": PEOPLE[who][1]}] if who else [],
        "organizations": [], "links": [],
    }


TODO, BACKLOG, DOING = ("NEW", "Todo", "not_started"), ("NEW", "Backlog", "not_started"), ("IN_PROGRESS", "In Progress", "in_progress")
DONE, DROPPED = ("DONE", "Done", "done"), ("CANCELLED", "Canceled", "cancelled")
HIDDEN = "t9"


def _tickets() -> list[dict[str, Any]]:
    return [
        _ticket(1, WEB, TODO, "HIGHEST", "u-ann", labels=("api",), due=-9),
        _ticket(2, WEB, BACKLOG, "HIGH", "u-sam", due=-2),
        _ticket(3, STORAGE, DOING, "HIGH", "u-sam", kind="BUG", due=-5),
        _ticket(4, STORAGE, DONE, "MEDIUM", "u-ann", labels=("api",), due=-7),
        _ticket(5, SUPPORT, TODO, "UNKNOWN", None),
        _ticket(6, SHOP, ("NEW", "To Do", "not_started"), None, None, kind="SUBTASK", parent="t7"),
        _ticket(7, SHOP, DOING, "LOW", "u-dana", due=3),
        _ticket(8, SHOP, DONE, "HIGH", "u-dana2"),
        _ticket(9, HIDDEN_TEAM, ("EMBARGOED", "Embargoed", None), "REGULATED", "u-omar", kind="DEEDS", labels=("secret",), due=-1),
        _ticket(10, SHOP, DROPPED, "LOW", "u-benedict", due=-20, created=400),
    ]


class Tracker:
    """The graph the tool asks. Only containers, walks and the people of a pushdown are applied to the candidates: the engine
    decides every other condition on the rows."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows, self.readable = rows, {r["_key"] for r in rows} - {HIDDEN}
        self.fail: set[str] = set()
        # What the store knows of the roles each connector keeps; a connector named here is not read through yet, and
        # has so many pages left.
        self.unread_pages: dict[str, int] = {}
        self.scans = 0
        # How many people were asked about at a time, and whether the time for it is over before all are decided.
        self.asked_about: list[int] = []
        self.slow = False

    def _failing(self, step: str) -> None:
        if step in self.fail:
            raise ConnectionError("bolt://graph.internal:7687 down, query MATCH (secret)")

    async def get_record_query_candidates(self, org_id: str, **kw: Any) -> RecordCandidates:  # noqa: ANN401
        self.scans += 1
        self._failing("scan")
        pushed = kw["pushdown"]
        rows = sorted((r for r in self.rows if r["connectorId"] in kw["connector_ids"]), key=lambda r: (-r["updatedAt"], r["_key"]))
        for named in pushed.get("containers") or ():
            rows = [r for r in rows if _above(r["recordGroupId"]) & set(named)]
        for people in pushed.get("people") or ():
            rows = [r for r in rows if any(p["role"] in people["edges"] and p["id"] in people["ids"] for p in r["people"])]
        if since := (pushed.get("updated") or [None])[0]:
            rows = [r for r in rows if r["sourceLastModifiedTimestamp"] >= since]
        walk, capped_walk = (), False
        if "walk" in pushed:
            roots = set(pushed["walk"]["ids"])
            edges = [WalkEdge(r["_key"], parent, r["connectorId"]) for r in self.rows for parent in r["parentIds"] if parent in roots]
            walk, capped_walk = bounded_walk(list(roots), edges, kw["scan_cap"])
            rows = [r for r in rows if r["_key"] in {e.id for e in walk}]
        capped = len(rows) >= kw["scan_cap"]
        return RecordCandidates([CandidateKey(r["_key"], r["updatedAt"]) for r in rows[:kw["scan_cap"]]], capped=capped,
                                walk=walk, walk_capped=capped_walk)

    async def get_record_query_rows(self, org_id: str, *, admitted: Any, **_: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        self._failing("rows")
        return [dict(r) for r in self.rows if r["_key"] in admitted.ids]

    async def get_nodes_by_field_in(self, collection: str, field: str, values: list[str], **_: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        self._failing("containers")
        rows = [{"id": i, "groupName": name, "shortName": key, "connectorId": app, "connectorName": _kind(app)}
                for i, (name, key, app, _) in CONTAINERS.items()]
        return [r for r in rows if r.get(field) in values]

    async def find_users(self, org_id: str, name: str, *, limit: int = 20, match_email: bool = True) -> list[dict[str, Any]]:
        """As the stores do: whoever has the name or the address, and only when nobody does, those whose name, a word of it or the
        part of the address before the @ starts with it; each with every member of their address."""
        asked, members = name.strip().lower(), [i for i in PEOPLE if not i.startswith("p-")]
        if "@" in asked:
            return [_person(i) for i in members if match_email and PEOPLE[i][1] == asked]
        exact = [i for i in members if PEOPLE[i][0].lower() == asked]
        starts = [i for i in members if len(asked) >= 3 and any(w.startswith(asked) for w in (
            PEOPLE[i][0].lower(), *PEOPLE[i][0].lower().split(), *([PEOPLE[i][1].partition("@")[0]] if match_email else [])))]
        addresses = {PEOPLE[i][1].lower() for i in (exact or starts)[:limit]}
        return [_person(i) for i in members if PEOPLE[i][1].lower() in addresses]

    async def find_people(self, org_id: str, name: str, *, limit: int = 20) -> list[dict[str, Any]]:
        asked, outside = name.strip().lower(), [i for i in PEOPLE if i.startswith("p-")]
        exact = [i for i in outside if asked in (PEOPLE[i][0].lower(), PEOPLE[i][1])]
        starts = [i for i in outside if len(asked) >= 3 and any(w.startswith(asked) for w in (PEOPLE[i][0].lower(), *PEOPLE[i][0].lower().split()))]
        return [_person(i) for i in (exact or starts)[:limit]]

    async def find_named_nodes(self, org_id: str, text: str, *, limit: int, after: Any = None) -> list[dict[str, Any]]:  # noqa: ANN401
        """A page of the directory: by collection, then id."""
        self._failing("directory")
        found = sorted((OUTSIDERS if i.startswith("p-") else "users", i) for i, (full, email) in PEOPLE.items() if text in f"{full} {email}".lower())
        return [{**_person(i), "collection": c} for c, i in found if after is None or (c, i) > after][:limit]

    async def get_person_nodes(self, org_id: str, ids: list[str], *, limit: int = 200) -> list[dict[str, Any]]:
        """Every account with an address of those asked, too."""
        addresses = {PEOPLE[i][1].lower() for i in ids if i in PEOPLE}
        return [{"id": i, "collection": OUTSIDERS if i.startswith("p-") else "users", "name": name, "email": email}
                for i, (name, email) in PEOPLE.items() if email.lower() in addresses][:limit]

    async def get_role_carriers(self, org_id: str, app_ids: list[str]) -> dict[str, frozenset[str] | None]:
        """The pairs a sync noted as it wrote the people of every record, whoever may open it."""
        self._failing("roles")
        return {a: None if self.unread_pages.get(a) else frozenset(
            f"{r['recordType']}:{p['role']}" for r in self.rows if r["connectorId"] == a for p in r["people"]) for a in app_ids}

    async def backfill_role_carriers(self, org_id: str, app_id: str, *, limit: int) -> bool | None:
        self.unread_pages[app_id] -= 1
        return not self.unread_pages[app_id]


def _above(group: str) -> set[str]:
    found: set[str] = set()
    at: str | None = group
    while at is not None:
        found.add(at)
        at = CONTAINERS[at][3]
    return found


def _person(i: str) -> dict[str, Any]:
    return {"id": i, "fullName": PEOPLE[i][0], "email": PEOPLE[i][1]}


CONTEXT = EntityAccessContext(
    org_id="org", user_key="u-ann", app_level_app_ids=frozenset(), record_level_app_ids=frozenset({JIRA, LINEAR}),
    record_group_ids=frozenset({WEB, STORAGE, SUPPORT, SHOP}), app_names={JIRA: "Jira", LINEAR: "Linear"},
    app_types={JIRA: "JIRA", LINEAR: "LINEAR"},
)


@pytest.fixture
def tracker(monkeypatch: pytest.MonkeyPatch) -> Tracker:
    graph = Tracker(_tickets())

    async def admitted(_provider: object, _context: object, keys: Any) -> frozenset[str]:  # noqa: ANN401
        return frozenset(k for k in keys if k in graph.readable)

    async def readable_people(
        _graph: object, _context: object, people: list[list[tuple[str, str]]], *, edge_types: list[str], **_: Any,  # noqa: ANN401
    ) -> tuple[list[bool], bool]:
        graph.asked_about.append(len(people))
        on_readable = {(p["collection"], p["id"]) for r in graph.rows if r["_key"] in graph.readable for p in r["people"] if p["role"] in edge_types}
        return [any(node in on_readable for node in nodes) for nodes in people], not graph.slow

    monkeypatch.setattr(engine, "admitted_node_ids", admitted)
    monkeypatch.setattr(access_module, "admitted_node_ids", admitted)
    monkeypatch.setattr(people_named, "readable_people", readable_people)
    monkeypatch.setattr(people_named, "_NEAR_SECONDS", 30.0)      # a slow machine tells of whoever comes close too
    monkeypatch.setattr(engine, "readable_people", readable_people)
    monkeypatch.setattr(op, "load_entity_access_context", AsyncMock(return_value=CONTEXT))
    monkeypatch.setattr(op, "cite_listed_records", AsyncMock(return_value={}))
    monkeypatch.setattr(op, "remember_record_ids", MagicMock())
    monkeypatch.setattr(op, "note_retrieved_by", MagicMock())
    monkeypatch.setattr(role_carriers, "_queue_backfill", MagicMock())
    return graph


async def tell(graph: Tracker, *where: dict[str, Any], state: dict[str, Any] | None = None, **args: Any) -> str:  # noqa: ANN401
    asked = {**_state(), "graph_provider": graph, "org_id": "org", "user_id": "ann", "user_email": "ann.lee@x.io",
             "current_time": f"{TODAY}T12:00:00+00:00", "timezone": "UTC", **(state or {})}
    ok, text = await op.execute_find_records(asked, **{"where": list(where), "limit": 50, **args})
    assert ok, text
    return text


def field(name: str, *values: str, **more: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"field": name, "in": list(values), **more}


def assignee(name: str) -> dict[str, Any]:
    return {"person": {"role": "assignee", "name": name}}


def listed(text: str) -> set[int]:
    """The numbers of the tickets a page lists."""
    return {int(json.loads(line[2:])["record_id"][1:]) for line in text.splitlines() if line.startswith("- {")}


def ways(where: dict[str, Any]) -> list[dict[str, Any]]:
    """The condition, and the condition under a not where it may stand under one."""
    top_level_only = {"inside", "attached_to"} & where.keys() or where.get("field") in ("container", "parent")
    return [where] if top_level_only else [where, {"not": where}]


def is_no_count(text: str) -> bool:
    return "Total:" not in text and "(exact)" not in text and text.splitlines()[-1] == policy.NOTHING_COUNTED


# --- a word nobody uses is said, never counted as 0 ------------------------------------------------------------------------


@pytest.mark.parametrize(("where", "said"), [
    (field("status", "Parked"), 'I do not know status "Parked": no record you can open has it. Known status values here: '),
    # People say "open" for all unfinished work; no source here has a status of that name.
    (field("status", "OPEN"), 'I do not know status "OPEN": no record you can open has it. Known status values here: '),
    (field("priority", "Severe"), 'I do not know priority "Severe": no record you can open has it. Known priority values here: HIGH (3), '),
    (field("labels", "apis"), 'I do not know labels "apis": no record you can open has it. Known labels values here: api (2).'),
    (field("item_type", "Chore"), 'I do not know item_type "Chore": no record you can open has it. Known item_type values here: '),
    (field("iteration", "Sprint 9"), 'I do not know iteration "Sprint 9": no record you can open has it. Known iteration values here: none.'),
    (field("record_type", "BUG"), 'I do not know a record_type "BUG". An issue, bug, story or task is record_type TICKET, told apart by item_type.'),
    (field("source", "Asana"), 'I do not know a source "Asana". Yours: Jira, Linear.'),
    (field("container", "Webb"), 'I do not know a container "Webb" (a team, project, space, channel or folder) among those you can open'),
    (assignee("Zoe"), 'I do not know a person "Zoe" as assignee on the records you can open, so nothing was counted.'),
    ({"person": {"role": "assignee", "ids": ["u-nobody"]}}, 'I do not know the id "u-nobody": I found no record you can open that has it.'),
    ({"organization": {"ids": ["o-nobody"]}}, 'I do not know the id "o-nobody": I found no record you can open that has it.'),
    ({"linked_to": {"ids": ["WEB-1"]}}, 'I do not know the record "WEB-1" among those you can open. This condition takes record ids: '),
    ({"inside": {"id": "WEB-1"}}, 'I do not know the record "WEB-1" among those you can open.'),
    (field("parent", "WEB-1"), 'I do not know the record "WEB-1" among those you can open.'),
    ({"attached_to": {"ids": ["WEB-1"]}}, 'I do not know the record "WEB-1" among those you can open.'),
])
async def test_a_word_no_record_has_is_said_and_never_counted(tracker: Tracker, where: dict[str, Any], said: str) -> None:
    """Under a not the unknown word would leave every record in, which reads as a fact as well."""
    for asked in ways(where):
        text = await tell(tracker, asked)
        assert said in text.splitlines()[0]
        if where.get("field") != "container" and where.get("person", {}).get("name") is None:
            assert is_no_count(text)
        assert "Total:" not in text and "Ticket" not in text


async def test_the_reply_for_a_status_says_how_to_ask_for_open_work(tracker: Tracker) -> None:
    text = await tell(tracker, field("status", "OPEN"))
    assert "Known status values here: Done (2), In Progress (2), Todo (2), " in text
    recipe = json.loads(re.search(r"open or not done is (\{.*\})\.", text).group(1))
    assert listed(await tell(tracker, recipe)) == {1, 2, 3, 5, 6, 7}


async def test_the_people_in_a_role_that_is_no_noun_are_called_what_they_are(tracker: Tracker) -> None:
    for role, called in (("mentioned", "people mentioned"), ("shared_with", "people shared with"), ("involved", "people involved"), ("reviewer", "reviewers")):
        tracker.rows[1]["people"] = [{"role": ROLE_EDGES[role][0], "id": "u-ann", "collection": "users", "name": "Ann Lee", "email": "ann.lee@x.io"}]
        text = await tell(tracker, {"person": {"role": role, "name": "Zoe"}})
        assert f"Known {called} here, with their number of records: Ann Lee (ann.lee@x.io) 1." in text, text


async def test_an_unknown_person_is_answered_with_the_people_who_hold_the_role(tracker: Tracker) -> None:
    text = await tell(tracker, assignee("Zoe"))
    [known] = [line for line in text.splitlines() if line.startswith("Known assignees here")]
    assert known.startswith("Known assignees here, with their number of records: ")
    for name in ("Ann Lee", "Sam", "Dana", "Benedict"):
        assert name in known
    assert "Omar" not in text  # holds only a record the asker cannot open


@pytest.mark.parametrize("around", [
    lambda c: {"any_of": [c, field("status", "Todo")]}, lambda c: {"not": c}, lambda c: {"all_of": [c, field("priority", "HIGH")]},
])
async def test_an_unknown_person_is_not_left_out_of_a_wider_condition_in_silence(tracker: Tracker, around: Any) -> None:  # noqa: ANN401
    text = await tell(tracker, around(assignee("Zoe")))
    assert text.startswith('I do not know a person "Zoe"') and "Total:" not in text


async def test_a_known_word_that_no_ticket_fits_with_the_others_is_a_real_zero(tracker: Tracker) -> None:
    for where in ([field("status", "Todo"), field("priority", "LOW")], [assignee("Ann Lee"), field("item_type", "BUG")],
                  [field("priority", "LOWEST")], [field("labels", "api"), field("container", "Support desk")]):
        text = await tell(tracker, *where)
        assert "Total: 0 matching records you can open (exact)" in text.splitlines(), where


async def test_a_word_beside_known_ones_that_no_match_has_is_named(tracker: Tracker) -> None:
    text = await tell(tracker, field("status", "Todo", "Blockd"))
    assert "Total: 2 matching records you can open (exact)" in text and 'None of the matches has status "Blockd".' in text
    text = await tell(tracker, {"any_of": [field("status", "Todo"), field("labels", "apis")]})
    assert listed(text) == {1, 5} and 'None of the matches has labels "apis".' in text


async def test_a_word_no_match_has_so_far_is_not_said_to_be_on_none(tracker: Tracker, monkeypatch: pytest.MonkeyPatch) -> None:
    """The count stopped after the matches it could read: a later one may have the word."""
    run = op.run_record_query

    async def capped(graph: Any, context: Any, query: RecordQuery, **kw: Any) -> Any:  # noqa: ANN401
        return await run(graph, context, query, **kw, scan_cap=2, window=1, candidate_ceiling=2)

    asked = field("source_status", "Done", "Todo", "Canceled")
    assert "None of the matches" not in await tell(tracker, asked)
    monkeypatch.setattr(op, "run_record_query", capped)
    text = await tell(tracker, asked)
    assert text.startswith("Total: at least 1 ")
    assert 'None of the matches read before the count stopped has source_status "Todo", "Canceled"; one of the others may.' in text
    assert "None of the matches has" not in text


async def test_a_word_is_not_said_to_be_on_no_match_while_one_of_them_may_hold_it(tracker: Tracker) -> None:
    """Ticket 1 matches by its priority, and its labels are not stored."""
    either = {"any_of": [field("priority", "HIGHEST"), field("labels", "secrets")]}
    assert 'None of the matches has labels "secrets".' in await tell(tracker, either)
    tracker.rows[0]["ticket"]["labels"] = None
    text = await tell(tracker, either)
    assert listed(text) == {1} and "None of the matches" not in text


async def test_what_is_known_does_not_depend_on_the_dates_of_the_turn(tracker: Tracker) -> None:
    """The one cancelled ticket is older than the days the chat is limited to: its status is a word all the same."""
    dated = {TURN_TIME_RANGE_STATE_KEY: {"source_updated_after_ms": _ms(TODAY - dt.timedelta(days=60))}}
    assert listed(await tell(tracker, field("status", "Canceled"))) == {10}
    text = await tell(tracker, field("status", "Canceled"), state=dated)
    assert "Total: 0 matching records you can open (exact)" in text.splitlines()
    text = await tell(tracker, field("status", "Parked"), state=dated)
    # Their numbers would be those of other dates than the question's.
    assert is_no_count(text) and "Canceled" in text and "(2)" not in text


# --- and tells nothing of what the asker cannot open ----------------------------------------------------------------------


@pytest.mark.parametrize(("hidden", "nowhere"), [
    (field("status", "Embargoed"), field("status", "Embargoes")),
    (field("priority", "Regulated"), field("priority", "Regulates")),
    (field("labels", "secret"), field("labels", "secrex")),
    (field("item_type", "Deeds"), field("item_type", "Deedx")),
    (field("container", "Acquisition"), field("container", "Acquisitiox")),
    (field("container", HIDDEN_TEAM), field("container", "g-hiddex")),
    (assignee("Omar Reyes"), assignee("Omar Reyex")),
    (assignee("Omar"), assignee("Omax")),
    ({"person": {"role": "assignee", "ids": ["u-omar"]}}, {"person": {"role": "assignee", "ids": ["u-omax"]}}),
    ({"linked_to": {"ids": [HIDDEN]}}, {"linked_to": {"ids": ["t0"]}}),
    (field("parent", HIDDEN), field("parent", "t0")),
    ({"inside": {"id": HIDDEN}}, {"inside": {"id": "t0"}}),
])
async def test_a_word_only_a_hidden_record_has_reads_as_one_found_nowhere(
    tracker: Tracker, hidden: dict[str, Any], nowhere: dict[str, Any],
) -> None:
    def word(where: dict[str, Any]) -> str:
        [value] = [v for k, v in where.items() if k != "field"]
        return value[0] if isinstance(value, list) else value.get("name") or value.get("id") or value["ids"][0]

    for one, other in zip(ways(hidden), ways(nowhere), strict=True):
        told, elsewhere = await tell(tracker, one), await tell(tracker, other)
        assert told.replace(word(hidden), "?") == elsewhere.replace(word(nowhere), "?")
        assert "Total:" not in told
        assert not any(of_hidden in told for of_hidden in ("Ticket 9", "omar@x.io", "ACQ"))


async def test_no_list_of_known_words_holds_one_of_a_hidden_record(tracker: Tracker) -> None:
    for where in (field("status", "x-1"), field("priority", "x-1"), field("labels", "x-1"), field("item_type", "x-1"),
                  field("container", "x-1"), assignee("x-1")):
        text = await tell(tracker, where)
        assert not re.search(r"embargoed|regulated|secret|deeds|acquisition|omar", text, re.IGNORECASE), where
    tracker.readable.add(HIDDEN)  # the same questions of someone who can open it
    assert "Embargoed (1)" in await tell(tracker, field("status", "x-1"))
    assert "Omar Reyes" in await tell(tracker, assignee("x-1"))


async def test_a_container_that_only_holds_a_readable_record_is_counted_and_not_named(
    tracker: Tracker, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ticket shared with the asker alone, in a team they cannot open: below the team they ask for, but its name is not
    theirs to know."""
    tracker.rows[2]["recordGroupId"] = "g-inner"
    monkeypatch.setitem(CONTAINERS, "g-inner", ("Project Nightjar", "NJ", LINEAR, WEB))
    text = await tell(tracker, field("container", "Web platform"))
    assert "Counted by container: Web platform (Linear) 2; Storage checks (Linear) 1; others 1." in text
    assert "Nightjar" not in text


# --- a check that did not finish makes no fact -----------------------------------------------------------------------------


async def test_a_word_check_that_did_not_read_every_record_leaves_no_exact_zero(tracker: Tracker, monkeypatch: pytest.MonkeyPatch) -> None:
    run = op.run_record_query

    async def short(graph: Any, context: Any, query: RecordQuery, **kw: Any) -> Any:  # noqa: ANN401
        result = await run(graph, context, query, **kw)
        result.approximate = bool(query.describe)
        return result

    monkeypatch.setattr(op, "run_record_query", short)
    text = await tell(tracker, field("status", "Parked"))
    assert text.startswith('Total: 0 matching records you can open (not a confirmed zero: whether any record has status "Parked" was not checked to the end)')


async def test_a_list_of_known_words_that_was_not_read_to_the_end_says_so_and_gives_no_numbers(
    tracker: Tracker, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The word itself is asked for, so it is known to be unknown; the others are only advice, and get a part of the time."""
    run, asked = op.run_record_query, []

    async def short(graph: Any, context: Any, query: RecordQuery, **kw: Any) -> Any:  # noqa: ANN401
        result = await run(graph, context, query, **kw)
        asked.append(kw["deadline_seconds"])
        listing = bool(query.describe or query.group_by) and not any("in" in c.model_dump(by_alias=True, exclude_none=True) for c in query.where)
        result.approximate = result.approximate or listing
        return result

    monkeypatch.setattr(op, "run_record_query", short)
    text = await tell(tracker, field("status", "Parked"))
    assert text.startswith('I do not know status "Parked"') and "Todo" in text and "(2)" not in text
    assert ", among the records read in the time there was." in text.splitlines()[0]
    assert asked[-1] == record_words.ADVICE_SECONDS < min(asked[:-1])
    text = await tell(tracker, assignee("Zoe"))
    assert "Known assignees here, with their number of records: " in text and "Ann Lee (ann.lee@x.io)" in text and "Ann Lee (ann.lee@x.io) 2" not in text


async def test_a_word_check_that_failed_leaves_no_exact_zero_and_no_store_text(
    tracker: Tracker, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    run = op.run_record_query

    async def failing(graph: Any, context: Any, query: RecordQuery, **kw: Any) -> Any:  # noqa: ANN401
        if query.describe:
            raise EntityAccessError("bolt://graph.internal:7687 down")
        return await run(graph, context, query, **kw)

    monkeypatch.setattr(op, "run_record_query", failing)
    text = await tell(tracker, field("status", "Parked"))
    assert text.startswith("Total: 0 matching records you can open (not a confirmed zero: whether any record holds the asked words could not be checked)")
    assert "graph.internal" not in text
    assert_text_free(caplog.records, "graph.internal")


@pytest.mark.parametrize(("where", "event"), [
    (field("status", "Parked"), "record_query.known_values_not_read"), (assignee("Zoe"), "record_query.known_people_not_read"),
], ids=["a word", "a person"])
async def test_a_list_of_known_ones_that_cannot_be_read_is_left_out_and_its_failure_logged_without_text(
    tracker: Tracker, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, where: dict[str, Any], event: str,
) -> None:
    run = op.run_record_query

    async def failing(graph: Any, context: Any, query: RecordQuery, **kw: Any) -> Any:  # noqa: ANN401
        if kw["deadline_seconds"] <= record_words.ADVICE_SECONDS:
            raise EntityAccessError("bolt://graph.internal:7687 down")
        return await run(graph, context, query, **kw)

    monkeypatch.setattr(op, "run_record_query", failing)
    text = await tell(tracker, where)
    assert text.startswith("I do not know ") and "Total:" not in text and "Known assignees" not in text and "Todo" not in text
    assert "none" not in text and ("The status values there are could not be read." in text) is (event == "record_query.known_values_not_read")
    failure_line(caplog.records, event, classify_error(EntityAccessError("down")), logging.WARNING, "graph.internal")
    assert [r.getMessage() for r in caplog.records if getattr(r, "error_type", None)] == [event]


@pytest.mark.parametrize(("where", "said"), [
    (field("status", "Parked"), "Total: 0 matching records you can open (not a confirmed zero: whether any record holds the asked words could not be checked)"),
    ({"not": field("status", "Parked")}, "Total: 9 matching records you can open (not confirmed: whether any record holds the words under not could not be checked; "),
    (field("state_category", "open"), "Whether there is other unfinished work could not be looked up."),
])
async def test_what_is_beside_the_count_starts_nothing_once_the_time_is_over(
    tracker: Tracker, monkeypatch: pytest.MonkeyPatch, where: dict[str, Any], said: str,
) -> None:
    """The count used up the time of the question. Each look-up beside it then still read the store for a moment, one after
    the other; what it could not look at is said."""
    run, scans = op.run_record_query, []

    async def slow(graph: Any, context: Any, query: RecordQuery, **kw: Any) -> Any:  # noqa: ANN401
        scans.append(kw["deadline_seconds"])
        result = await run(graph, context, query, **kw)
        now = clock.monotonic()
        monkeypatch.setattr(record_words.clock, "monotonic", lambda: now + 3_600)
        return result

    monkeypatch.setattr(op, "run_record_query", slow)
    assert said in await tell(tracker, where)
    assert len(scans) == 1


async def test_the_people_of_a_name_are_told_when_there_is_no_time_to_count_each(tracker: Tracker, monkeypatch: pytest.MonkeyPatch) -> None:
    run, first = op.run_record_query, True

    async def slow(graph: Any, context: Any, query: RecordQuery, **kw: Any) -> Any:  # noqa: ANN401
        nonlocal first
        if not first:
            raise EntityAccessError("no time left")
        first = False
        return await run(graph, context, query, **kw)

    monkeypatch.setattr(op, "run_record_query", slow)
    text = await tell(tracker, assignee("Dana"))
    assert text.startswith("Total: 2 ") and 'Person "Dana" is 2 people, see below.' in text
    assert re.search(r'^The name "Dana" fits several people and the total counts all of them: Dana [^;]+; Dana [^;]+\. ', text, re.M), text
    assert not re.search(r"Dana [^;.]*\) \d", text)


@pytest.mark.parametrize("before_any", [False, True])
async def test_a_list_of_known_words_that_stopped_before_the_first_one_is_not_told_as_an_empty_one(
    tracker: Tracker, monkeypatch: pytest.MonkeyPatch, before_any: bool,
) -> None:
    """``before_any``: it stopped among records the asker cannot open. The word was then counted as 0, and that called exact."""
    run = op.run_record_query

    async def stopped(graph: Any, context: Any, query: RecordQuery, **kw: Any) -> Any:  # noqa: ANN401
        result = await run(graph, context, query, **kw)
        if kw["deadline_seconds"] <= record_words.ADVICE_SECONDS:
            result.described, result.approximate, result.stopped_before_any = {}, not before_any, before_any
            result.total = 0 if before_any else result.total
        return result

    assert "Known component values here: none." in await tell(tracker, field("component", "vault"))  # read to the end, and no ticket has one
    monkeypatch.setattr(op, "run_record_query", stopped)
    text = await tell(tracker, field("component", "vault"))
    assert text.startswith('I do not know component "vault": no record you can open has it. The component values there are could not be read.') and is_no_count(text)


async def test_a_word_under_a_not_that_could_not_be_checked_leaves_no_exact_number(
    tracker: Tracker, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A misspelt word under a not leaves every record in. The number is then right for the word as it was written, and wrong
    for the one that was meant: it is told as exact only once the word is known."""
    run, broken = op.run_record_query, True

    async def not_finished(graph: Any, context: Any, query: RecordQuery, **kw: Any) -> Any:  # noqa: ANN401
        if query.describe and broken:
            raise EntityAccessError("bolt://graph.internal:7687 down")
        result = await run(graph, context, query, **kw)
        result.approximate = bool(query.describe)
        return result

    monkeypatch.setattr(op, "run_record_query", not_finished)
    for said in ("whether any record holds the words under not could not be checked; a word none holds leaves nothing out",
                 'whether any record has labels "apis" was not checked to the end; if none has, nothing is left out for it'):
        text = await tell(tracker, {"not": field("labels", "apis")}, group_by={"field": "priority"})
        assert text.startswith(f"Total: 9 matching records you can open (not confirmed: {said})"), text
        assert "(exact)" not in text and "zero" not in text.splitlines()[0]
        broken = False


def _stopping(monkeypatch: pytest.MonkeyPatch, when: Any) -> None:  # noqa: ANN401
    """Every query ``when`` holds for stops before it read a record the asker can open."""
    run = op.run_record_query

    async def stopped(graph: Any, context: Any, query: RecordQuery, **kw: Any) -> Any:  # noqa: ANN401
        result = await run(graph, context, query, **kw)
        if when(query):
            result.total, result.described, result.groups, result.checked_all, result.stopped_before_any = 0, {}, [], False, True
        return result

    monkeypatch.setattr(op, "run_record_query", stopped)


async def test_a_word_whose_look_up_stopped_before_any_record_is_not_called_unknown(tracker: Tracker, monkeypatch: pytest.MonkeyPatch) -> None:
    """Many tickets the asker cannot open have the word. Whether one they can open has it too was not found out in time."""
    asked = [field("priority", "HIGH"), field("component", "vault")]
    assert (await tell(tracker, *asked)).startswith('I do not know component "vault"')
    _stopping(monkeypatch, lambda query: bool(query.describe))
    assert (await tell(tracker, *asked)).startswith(
        'Total: 0 matching records you can open (not a confirmed zero: whether any record has component "vault" was not checked to the end)')
    text = await tell(tracker, {"not": field("component", "vault")})
    assert text.startswith('Total: 9 matching records you can open (not confirmed: whether any record has component "vault" was not checked to the end;')


async def test_the_number_of_a_person_whose_count_stopped_before_any_record_is_not_said_to_be_none(tracker: Tracker, monkeypatch: pytest.MonkeyPatch) -> None:
    _stopping(monkeypatch, lambda query: any(getattr(c, "person", None) and c.person.ids == ["u-dana2"] for c in query.where))
    text = await tell(tracker, assignee("Dana"))
    assert "Dana (danafox7@mail.io) at least 0" in text and "Dana (dana.fox@x.io) 1" in text, text
    # Nor is whoever only comes close left out as if they had none.
    text = await tell(tracker, assignee("Dana Fox"))
    assert 'Not in the total, other people with a name like "Dana Fox": Dana (danafox7@mail.io) at least 0.' in text, text


async def test_a_word_is_not_called_unknown_while_a_record_that_may_hold_it_cannot_be_judged(tracker: Tracker) -> None:
    """The labels of one ticket are not read yet, so whether anybody uses the word is not known either."""
    tracker.rows[4]["ticket"]["labels"] = None
    text = await tell(tracker, field("labels", "apis"))
    assert text.startswith('Total: 0 matching records you can open (not a confirmed zero: whether any record has labels "apis" was '
                           "not checked to the end; not a confirmed zero: 1 records could not be judged, see the lines below)"), text
    assert "1 with labels unknown" in text
    text = await tell(tracker, {"not": field("labels", "apis")})
    assert text.startswith('Total: 8 matching records you can open (not confirmed: whether any record has labels "apis" was not checked'), text
    # A word that another ticket holds is known all the same.
    assert (await tell(tracker, field("labels", "api"))).startswith("Total: 2 matching records you can open (exact)")


async def test_records_that_cannot_be_judged_make_the_zero_none(tracker: Tracker) -> None:
    for row in tracker.rows:
        row["ticket"].update(stateCategory=None, status="Parked")
    text = await tell(tracker, field("state_category", "done"))
    assert text.startswith("Total: 0 matching records you can open (not a confirmed zero: 9 records could not be judged, see the lines below)")


# --- the first question about a role --------------------------------------------------------------------------------------


NOBODY = {"person": {"role": "assignee", "missing": True}}


async def test_the_first_question_for_nobody_assigned_is_as_right_as_the_second(tracker: Tracker) -> None:
    """Which kinds of record a source keeps an assignee for is read once per connector, and a record is judged by it: the
    first question used to find it unread, count 0 and call that exact."""
    tracker.unread_pages = {JIRA: 3, LINEAR: 2}
    first, second = await tell(tracker, NOBODY), await tell(tracker, NOBODY)
    assert listed(first) == {5, 6} and first == second
    assert first.startswith("Total: 2 matching records you can open (exact)")


async def test_a_first_question_that_cannot_wait_long_enough_says_so(tracker: Tracker, monkeypatch: pytest.MonkeyPatch) -> None:
    tracker.unread_pages = {LINEAR: 1, JIRA: 10**9}
    monkeypatch.setattr(engine, "ROLE_CARRIERS_WAIT_SECONDS", 0.05)
    text = await tell(tracker, NOBODY)
    # Linear is read, Jira is not yet: whether its one ticket without an assignee has none is no match and no miss.
    assert listed(text) == {5} and "Not counted: 1 records whose source does not record the assignee role" in text
    assert text.startswith("Total: 1 matching records you can open (not exact yet: who holds the asked role is still being read")
    text = await tell(tracker, NOBODY, field("source", "Jira"))
    assert text.startswith("Total: 0 matching records you can open (not exact yet: ")
    assert "not a confirmed zero: 1 records could not be judged, see the lines below)" in text.splitlines()[0]
    tracker.unread_pages = {}
    text = await tell(tracker, NOBODY)
    assert listed(text) == {5, 6} and text.startswith("Total: 2 matching records you can open (exact)")


# --- the words people use --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("where", "found"), [
    (field("priority", "Urgent"), {1}), (field("priority", "urgent", "high"), {1, 2, 3, 8}),
    (field("priority", "No priority"), {5, 6}),  # one source sends a value for it, the other none
    (field("status", "Todo"), {1, 5}), (field("status", "todo", "backlog"), {1, 2, 5}), (field("status", "In Progress"), {3, 7}),
    (field("status", "Canceled"), {10}), (field("status", "new"), {1, 2, 5, 6}),
    (field("item_type", "Sub-task"), {6}), (field("item_type", "bug"), {3}),
    ({"not": field("status", "Todo")}, {2, 3, 4, 6, 7, 8, 10}),
])
async def test_the_sources_own_words_find_the_records_they_mean(tracker: Tracker, where: dict[str, Any], found: set[int]) -> None:
    assert listed(await tell(tracker, where)) == found


async def test_a_word_read_as_a_stored_value_is_said(tracker: Tracker) -> None:
    text = await tell(tracker, field("priority", "Urgent"))
    assert 'The word "Urgent" is stored as priority HIGHEST.' in text
    assert "is stored as" not in await tell(tracker, field("priority", "highest"))


@pytest.mark.parametrize(("name", "found"), [
    ("Ann Lee", {1, 4}), ("ann", {1, 4}), ("Lee", {1, 4}), ("ann.lee@x.io", {1, 4}), ("Lee, Ann", {1, 4}),
    ("Sam", {2, 3}), ("Sam Taylor", {2, 3}),  # the directory knows only "Sam"; the address holds the rest
    ("Ben", {10}), ("benedict rao", {10}), ("me", {1, 4}),
])
async def test_a_person_is_found_by_the_name_people_use(tracker: Tracker, name: str, found: set[int]) -> None:
    text = await tell(tracker, assignee(name))
    assert listed(text) == found and f'Person "{name}" is ' in text


async def test_with_addresses_hidden_no_word_of_an_address_finds_a_person(tracker: Tracker, monkeypatch: pytest.MonkeyPatch) -> None:
    """Neither of the address itself nor of a name that is one, as connectors store it for a person without a name."""
    monkeypatch.setitem(PEOPLE, "u-benedict", ("benedict.rao@x.io", "benedict.rao@x.io"))
    assert listed(await tell(tracker, assignee("Sam Taylor"))) == {2, 3} and listed(await tell(tracker, assignee("rao"))) == {10}
    monkeypatch.setenv("HIDE_EMAIL", "true")
    for name in ("Sam Taylor", "taylor", "rao", "benedict", "ben"):
        text = await tell(tracker, assignee(name))
        assert text.startswith(f'I do not know a person "{name}"') and "@" not in text, text
    assert listed(await tell(tracker, assignee("Sam"))) == {2, 3} and listed(await tell(tracker, assignee("ann"))) == {1, 4}


async def test_two_people_of_one_name_are_both_counted_and_told_apart(tracker: Tracker) -> None:
    text = await tell(tracker, assignee("Dana"))
    assert listed(text) == {7, 8} and text.startswith("Total: 2 matching")
    assert ('The name "Dana" fits several people and the total counts all of them: Dana (dana.fox@x.io) 1; '
            "Dana (danafox7@mail.io) 1.") in text


async def test_a_full_name_that_fits_one_account_names_the_other_beside_the_count(tracker: Tracker) -> None:
    """dana.fox@ is Dana Fox by its words; danafox7@ only comes close: not counted, and not kept quiet either."""
    text = await tell(tracker, assignee("Dana Fox"))
    assert listed(text) == {7}
    assert 'Not in the total, other people with a name like "Dana Fox": Dana (danafox7@mail.io) 1.' in text


@pytest.mark.parametrize(("asked", "unseen"), [
    ("Lee Ann", [("Lee Ann", "l.ann@x.io")]),                      # the very name, where Ann Lee has only its words
    ("Ben", [("Ben", "b@x.io")]), ("Ben", [("Otto Ben", "o@x.io")]),  # nearer than Benedict, whose name starts with it
    ("Dana Fox", [("Dana Fox", "d.f@x.io")]),
    ("Dana Fox", [("Dana Foxworth", f"foxworth{n}@x.io") for n in range(6)]),  # nearer than danafox7@, and enough to fill the list
    ("Dana Fox", [("Dana", f"danafox{n}@x.io") for n in range(10, 20)]),
    # More than any number of people a look at the readable ones could stop at, and more than a page of the directory.
    ("Lee Ann", [("Lee Ann", f"l{n}@x.io") for n in range(1200)]), ("Dana Fox", [("Dana Foxworth", f"foxworth{n}@x.io") for n in range(1200)]),
    ("Benedict", [("Benedict Rao", f"benedict{n}@x.io") for n in range(1200)]),
    # The stores give the start of a name only when nobody has the name itself, whoever that is.
    ("Dan", [("Dan", "d@x.io")]), ("Ann Le", [("Ann Le", "a.le@x.io")]), ("sam.t", [("sam.t", "s.t@x.io")]), ("Sam", [("Sam Sam", "sam@x.io")]),
])
async def test_a_person_the_asker_cannot_see_moves_nobody_they_can(
    tracker: Tracker, monkeypatch: pytest.MonkeyPatch, asked: str, unseen: list[tuple[str, str]],
) -> None:
    """Who is counted and who is told as near is chosen among the people the asker may be shown. Chosen before that, an answer
    about one person told that another of that very name is there."""
    # One of those they can see is no member: the stores look the two up apart, each by its own nearest.
    monkeypatch.setitem(PEOPLE, "p-danilo", ("Danilo Leeds", "danilo@y.io"))
    tracker.rows[4]["people"] = [{"role": "ASSIGNED_TO", "id": "p-danilo", "collection": OUTSIDERS, "name": "Danilo Leeds", "email": "danilo@y.io"}]
    questions = [assignee(asked), {"not": assignee(asked)}]
    without = [await tell(tracker, where) for where in questions]
    known = dict(PEOPLE)
    for i in known:
        monkeypatch.delitem(PEOPLE, i)
    # They stand first in the directory, and hold the ticket the asker cannot open.
    for n, person in enumerate(unseen):
        monkeypatch.setitem(PEOPLE, f"u-unseen{n}", person)
    for i, person in known.items():
        monkeypatch.setitem(PEOPLE, i, person)
    tracker.rows[8]["people"] = [{"role": "ASSIGNED_TO", "id": i, "collection": "users", "name": PEOPLE[i][0], "email": PEOPLE[i][1]}
                                 for i in PEOPLE if "unseen" in i]
    assert [await tell(tracker, where) for where in questions] == without
    tracker.readable.add(HIDDEN)  # and to someone who can open that ticket they are there
    assert [await tell(tracker, where) for where in questions] != without


def _many(monkeypatch: pytest.MonkeyPatch, count: int, name: str, address: str) -> None:
    """So many more people in the directory, none of whom holds a ticket the asker can open."""
    for n in range(count):
        monkeypatch.setitem(PEOPLE, f"u-m{n:04}", (name.format(n), address.format(n)))


async def test_everybody_of_a_name_is_counted_however_many_unseen_ones_stand_between(tracker: Tracker, monkeypatch: pytest.MonkeyPatch) -> None:
    _many(monkeypatch, 350, "Dana", "m{}@x.io")
    monkeypatch.setitem(PEOPLE, "u-zdana", ("Dana", "last@x.io"))  # after all of them
    tracker.rows[9]["people"][0].update(id="u-zdana", name="Dana", email="last@x.io")
    text = await tell(tracker, assignee("Dana"))
    assert listed(text) == {7, 8, 10} and "Dana (last@x.io) 1" in text
    assert sum(tracker.asked_about) == 353


async def test_many_of_one_name_are_asked_about_side_by_side_but_few_at_once(tracker: Tracker, monkeypatch: pytest.MonkeyPatch) -> None:
    """One hundred after the other, a name some thousand people have took a store longer than there is time for a name. And a hundred people with a few hundred records each did."""
    _many(monkeypatch, 950, "Dana", "m{}@x.io")
    asked_of, running, most = people_named.readable_people, 0, []

    async def counted(*args: Any, **kw: Any) -> tuple[list[bool], bool]:  # noqa: ANN401
        nonlocal running
        running += 1
        await asyncio.sleep(0)
        most.append(running)
        running -= 1
        return await asked_of(*args, **kw)

    monkeypatch.setattr(people_named, "readable_people", counted)
    assert listed(await tell(tracker, assignee("Dana"))) == {7, 8}
    assert sum(tracker.asked_about) == 952 and max(most) == 4 and tracker.asked_about[:4] == [25] * 4


@pytest.mark.parametrize(("asked", "beside"), [("Dana", 3), ("zoe@x.io", 1)], ids=["by name", "by address"])
async def test_no_look_up_runs_on_when_another_beside_it_failed(tracker: Tracker, monkeypatch: pytest.MonkeyPatch, asked: str, beside: int) -> None:
    """The question has its answer, that it failed. The others went on reading the store until their time was over."""
    _many(monkeypatch, 120, "Dana", "m{}@x.io")
    started, ended = [], []

    async def first_fails(*_: Any, **__: Any) -> None:  # noqa: ANN401
        started.append(len(started))
        if len(started) == 1:
            await asyncio.sleep(0)      # the others start
            raise EntityAccessError("bolt://graph.internal:7687 down")
        try:
            await asyncio.Event().wait()
        finally:
            ended.append(True)

    monkeypatch.setattr(people_named, "readable_people", first_fails)
    monkeypatch.setattr(tracker, "find_users", first_fails)
    monkeypatch.setattr(tracker, "find_people", first_fails)
    running = asyncio.all_tasks()
    state = {**_state(), "graph_provider": tracker, "org_id": "org"}
    assert await op.execute_find_records(state, where=[assignee(asked)]) == (False, op.LOOKUP_FAILED_MSG)
    assert len(ended) == beside == len(started) - 1 and asyncio.all_tasks() == running


def _crowd(tag: str, names: list[str], *, outside: bool = False) -> dict[str, tuple[str, str]]:
    return {f"{'p' if outside else 'u'}-{tag}{i:04}": (name, f"{tag}{i:04}@x.io") for i, name in enumerate(names)}


# Name: (people on a ticket the asker can open, people on none of those, what is asked).
CROWDS = {
    "an outsider next after the end of the list": (
        {**_crowd("a", [f"Bavok A{i:03}" for i in range(20)]), **_crowd("z", ["Bavok Zoe"], outside=True)}, _crowd("m", [f"Bavok M{i:03}" for i in range(300)]), ["bavok"]),
    "an outsider past the end of the list": (
        {**_crowd("a", [f"Bavok A{i:03}" for i in range(22)]), **_crowd("z", ["Bavok Zoe"], outside=True)}, _crowd("m", [f"Bavok M{i:03}" for i in range(300)]), ["bavok"]),
    "the last of many has the only bug": (
        _crowd("a", [f"Bavok A{i:03}" for i in range(30)] + ["Bavok Zoe"], outside=True), _crowd("m", [f"Bavok M{i:03}" for i in range(200)], outside=True), ["bavok", "bavok zoe"]),
    "a member without a name shares an address": (
        {**_crowd("a", [f"Bavok A{i:03}" for i in range(19)]), "u-no": ("", "nemo@x.io"), "p-nemo": ("Bavok Nemo", "nemo@x.io")}, _crowd("b", [f"Bavok B{i:03}" for i in range(180)]), ["bavok"]),
    "one of a very common name": (
        {"p-lee": ("Bavok Lee", "lee@y.io"), "u-leeson": ("Bavok Leeson", "leeson@x.io")}, {**_crowd("m", ["Bavok Lee"] * 600), **_crowd("o", ["Bavok Lee"] * 600, outside=True)},
        ["bavok lee", "bavok le", "bavok", "lee@y.io", "lee bavok"]),
    "a name that only begins with it": (
        {"p-lee": ("Bavok Lee", "lee@y.io")}, {**_crowd("m", ["Bavok Le"] * 150 + [f"Bavok L{i:04}" for i in range(600)]), **_crowd("o", ["Bavok Le"] * 150 + [f"Bavok M{i:04}" for i in range(600)], outside=True)},
        ["bavok le", "bavok", "bavok l"]),
    "nobody the asker may be told of": ({}, _crowd("m", ["Bavok Lee"] * 1_300, outside=True), ["bavok lee", "bavok"]),
    "two letters": ({"p-bo": ("Qz", "bo@y.io")}, {**_crowd("m", ["Qz"] * 200), **_crowd("o", ["Qz"] * 100 + ["Qzz"] * 5, outside=True)}, ["qz"]),
}


@pytest.mark.parametrize("world", CROWDS)
async def test_a_crowd_that_may_not_be_told_of_changes_no_answer(tracker: Tracker, monkeypatch: pytest.MonkeyPatch, world: str) -> None:
    shown, unseen, names = CROWDS[world]
    for i, somebody in shown.items():
        monkeypatch.setitem(PEOPLE, i, somebody)
    tracker.rows[2]["people"] = [
        {"role": "ASSIGNED_TO", "id": i, "collection": OUTSIDERS if i.startswith("p-") else "users", "name": name, "email": email} for i, (name, email) in shown.items()]
    questions = [[w(assignee(name)), *more] for name in names for w in (lambda c: c, lambda c: {"not": c}) for more in ([], [field("item_type", "BUG")])]
    before = [await tell(tracker, *asked) for asked in questions]
    for i, somebody in unseen.items():
        monkeypatch.setitem(PEOPLE, i, somebody)
    for asked, was in zip(questions, before, strict=True):
        assert await tell(tracker, *asked) == was, asked


async def test_the_lines_below_a_list_of_people_speak_of_those_it_lists(tracker: Tracker, monkeypatch: pytest.MonkeyPatch) -> None:
    people = {**_crowd("a", [f"Bavok A{i:03}" for i in range(20)]), **_crowd("z", ["Bavok Zoe"], outside=True)}
    for i, somebody in people.items():
        monkeypatch.setitem(PEOPLE, i, somebody)
    tracker.rows[2]["people"] = [
        {"role": "ASSIGNED_TO", "id": i, "collection": OUTSIDERS if i.startswith("p-") else "users", "name": name, "email": email} for i, (name, email) in people.items()]
    text = await tell(tracker, assignee("bavok"))
    assert text.count("\n- Bavok A") == 20 and "(not a member)" not in text and text.splitlines()[-1] == policy.MORE_PEOPLE
    tracker.rows[2]["people"] = tracker.rows[2]["people"][5:]
    text = await tell(tracker, assignee("bavok"))
    assert text.count("\n- Bavok ") == 16 and "Bavok Zoe (not a member)" in text and "People marked (not a member) have no email to give" in text and policy.MORE_PEOPLE not in text


async def test_a_name_many_people_share_is_asked_back_without_looking_at_all_of_them(tracker: Tracker, monkeypatch: pytest.MonkeyPatch) -> None:
    _many(monkeypatch, 350, "Kim Vale", "m{}@x.io")
    tracker.rows[9]["people"] = [{"role": "ASSIGNED_TO", "id": f"u-m{n:04}", "collection": "users", "name": "Kim Vale", "email": f"m{n}@x.io"} for n in range(350)]
    text = await tell(tracker, assignee("kim"))
    assert text.startswith('Several people match "kim":') and text.count("Kim Vale (m") == 20 and "Total:" not in text
    assert text.endswith("These are the first by name. The name fits more people: ask with more of it.")
    assert sum(tracker.asked_about) == 100


async def test_a_word_every_address_holds_is_not_what_the_directory_is_read_by(tracker: Tracker, monkeypatch: pytest.MonkeyPatch) -> None:
    """The name of the company, which stands in every address, is a part of somebody's name as well."""
    _many(monkeypatch, 2500, "Somebody {}", "m{}@taylorworks.io")
    read, pages = tracker.find_named_nodes, []

    async def counted(org_id: str, text: str, **kw: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        pages.append(text)
        return await read(org_id, text, **kw)

    monkeypatch.setattr(tracker, "find_named_nodes", counted)
    assert listed(await tell(tracker, assignee("Sam Taylor"))) == {2, 3} and pages == ["taylor", "sam"]
    pages.clear()
    assert listed(await tell(tracker, assignee("Taylor"))) == {2, 3} and pages == ["taylor"] * 3  # with one word there is no other way


@pytest.mark.parametrize("asked", ["Ann Lee", "ann", "Zoe Unseen", "sam.taylor@x.io"])
async def test_a_search_for_a_person_that_ran_out_of_time_never_says_there_is_no_such_person(
    tracker: Tracker, monkeypatch: pytest.MonkeyPatch, asked: str,
) -> None:
    monkeypatch.setitem(PEOPLE, "u-zoe", ("Zoe Unseen", "zoe@x.io"))
    told = {}
    for where in (assignee(asked), {"not": assignee(asked)}, {"any_of": [assignee(asked), field("priority", "HIGH")]}):
        tracker.slow = True
        text = told[json.dumps(where)] = await tell(tracker, where)
        assert text == (f'It could not be decided in time whom "{asked}" means, so nothing was counted. This does not say that there is no such '
                        "person: ask again, or with the email or more of the name.")
        tracker.slow = False
        assert await tell(tracker, where) != text

    async def stuck(*_: Any, **__: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        await asyncio.Event().wait()
        return []

    monkeypatch.setattr(people_named, "NAMES_SECONDS", 0.05)
    monkeypatch.setattr(tracker, "find_users" if "@" in asked else "find_named_nodes", stuck)
    assert await tell(tracker, assignee(asked)) == told[json.dumps(assignee(asked))]


async def test_who_only_comes_close_does_not_hold_up_an_answer(tracker: Tracker, monkeypatch: pytest.MonkeyPatch) -> None:
    """Dana Fox is found among the first asked about. The time is over while those who only come close are looked at."""
    _many(monkeypatch, 250, "Dana Foxworth", "m{}@x.io")
    asked_of = people_named.readable_people

    async def slower_and_slower(*args: Any, **kw: Any) -> tuple[list[bool], bool]:  # noqa: ANN401
        found, decided = await asked_of(*args, **kw)
        return found, decided and sum(tracker.asked_about) <= 100

    monkeypatch.setattr(people_named, "readable_people", slower_and_slower)
    text = await tell(tracker, assignee("Dana Fox"))
    assert listed(text) == {7} and text.startswith("Total: 1 matching records you can open (exact)") and "other people with a name like" not in text


async def test_a_part_of_the_people_of_one_name_is_never_told_as_all_of_them(tracker: Tracker, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two people called Dana are found among the first asked about. More of that very name follow when the time is over."""
    _many(monkeypatch, 250, "Dana", "m{}@x.io")
    asked_of = people_named.readable_people

    async def slower_and_slower(*args: Any, **kw: Any) -> tuple[list[bool], bool]:  # noqa: ANN401
        found, decided = await asked_of(*args, **kw)
        return found, decided and sum(tracker.asked_about) <= 100

    monkeypatch.setattr(people_named, "readable_people", slower_and_slower)
    monkeypatch.setitem(PEOPLE, "u-dana", ("Dana", "dana.fox@x.io"))
    text = await tell(tracker, assignee("Dana"))
    assert text.startswith('It could not be decided in time whom "Dana" means') and sum(tracker.asked_about) > 100


async def test_an_outsider_shown_in_place_of_an_unseen_member_stands_where_their_own_name_does(
    tracker: Tracker, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The member with the very name comes first and is not shown. Whoever has their address outside is, further away than the
    other person of the very name."""
    monkeypatch.setitem(PEOPLE, "u-1kim", ("Kim Stone", "kim@x.io"))
    monkeypatch.setitem(PEOPLE, "p-kim", ("Kim Stoneham", "kim@x.io"))
    monkeypatch.setitem(PEOPLE, "u-9kim", ("Kim Stone", "stone@x.io"))
    for n, (who, where) in enumerate((("p-kim", OUTSIDERS), ("u-9kim", "users")), start=4):
        tracker.rows[n]["people"] = [{"role": "ASSIGNED_TO", "id": who, "collection": where, "name": PEOPLE[who][0], "email": PEOPLE[who][1]}]
    text = await tell(tracker, assignee("Kim Stone"))
    assert listed(text) == {6} and 'other people with a name like "Kim Stone": Kim Stoneham' in text


async def test_the_name_of_an_unseen_member_does_not_speak_for_the_outsider_with_their_address(
    tracker: Tracker, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A member and a person outside with one address are looked at as one person. Only the outsider holds a ticket the asker
    can open, so the outsider alone is shown, by what their own name is."""
    monkeypatch.setitem(PEOPLE, "p-kim", ("Kim Stone", "kim@x.io"))
    tracker.rows[4]["people"] = [{"role": "ASSIGNED_TO", "id": "p-kim", "collection": OUTSIDERS, "name": "Kim Stone", "email": "kim@x.io"}]
    monkeypatch.setitem(PEOPLE, "u-stone", ("Stone Kim", "stone.kim@x.io"))
    tracker.rows[5]["people"] = [{"role": "ASSIGNED_TO", "id": "u-stone", "collection": "users", "name": "Stone Kim", "email": "stone.kim@x.io"}]
    without = await tell(tracker, assignee("Kim Ston"))
    monkeypatch.setitem(PEOPLE, "u-kim", ("Kim Ston", "kim@x.io"))
    assert await tell(tracker, assignee("Kim Ston")) == without


def _named_only_by_an_unseen_ticket(tracker: Tracker, monkeypatch: pytest.MonkeyPatch, who: str, name: str, address: str) -> None:
    monkeypatch.setitem(PEOPLE, who, (name, address))
    unseen = next(r for r in tracker.rows if r["_key"] == HIDDEN)
    unseen["people"].append({"role": "ASSIGNED_TO", "id": who, "collection": OUTSIDERS, "name": name, "email": address})


@pytest.mark.parametrize("named", ["a member", "a member without a name", "somebody outside"])
async def test_what_an_unseen_record_calls_an_address_is_not_told_and_finds_nobody(
    tracker: Tracker, monkeypatch: pytest.MonkeyPatch, named: str,
) -> None:
    """Dana holds a ticket the asker can open. A record they cannot open has her address under the name Night Heron."""
    if named == "a member without a name":
        monkeypatch.setitem(PEOPLE, "u-dana", ("", "dana.fox@x.io"))
        tracker.rows[6]["people"][0]["name"] = None
    if named == "somebody outside":
        monkeypatch.delitem(PEOPLE, "u-dana")
        monkeypatch.setitem(PEOPLE, "p-dana", ("Dana", "dana.fox@x.io"))
        tracker.rows[6]["people"][0].update(id="p-dana", collection=OUTSIDERS)
    people = [assignee(name) for name in ("dana.fox@x.io", "Dana", "Dana Fox", "Night Heron", "Heron")]
    people += [{"person": {"role": "assignee", "ids": ids}} for ids in (["p-heron"], ["p-heron", "u-sam"], ["u-dana"])]
    questions = [asked for person in people for asked in (person, {"not": person})]
    before = [await tell(tracker, asked) for asked in questions]
    _named_only_by_an_unseen_ticket(tracker, monkeypatch, "p-heron", "Night Heron", "dana.fox@x.io")
    assert [await tell(tracker, asked) for asked in questions] == before
    assert listed(before[0]) == {7} and before[8].startswith('I do not know a person "Heron"')
    assert before[10].startswith('I do not know the id "p-heron"')


async def test_a_person_is_found_when_the_tickets_name_another_account_of_theirs(tracker: Tracker, monkeypatch: pytest.MonkeyPatch) -> None:
    """The account the name finds holds nothing the asker can open; the one that does has the same address and no name."""
    monkeypatch.setitem(PEOPLE, "u-benedict", ("Benedict Rao", "br@x.io"))
    monkeypatch.setitem(PEOPLE, "u-benedict2", ("", "BR@x.io"))
    tracker.rows[9]["people"][0].update(id="u-benedict2", name="")
    for name in ("Benedict Rao", "bened", "Rao, Benedict"):
        text = await tell(tracker, assignee(name))
        assert listed(text) == {10} and f'Person "{name}" is Benedict Rao (' in text, text


async def test_a_name_of_two_letters_is_matched_whole(tracker: Tracker, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(PEOPLE, "u-benedict", ("Bo", "b.rao@x.io"))
    assert listed(await tell(tracker, assignee("bo"))) == {10}
    assert (await tell(tracker, assignee("An"))).startswith('I do not know a person "An"')  # not the start of Ann
    # Of a longer name of short words the start is enough, whoever has just that for a name.
    monkeypatch.setitem(PEOPLE, "u-benedict", ("Bo Li", "b.rao@x.io"))
    monkeypatch.setitem(PEOPLE, "u-idle", ("Bo L", "ida@x.io"))
    for name in ("bo li", "Bo L"):
        assert listed(await tell(tracker, assignee(name))) == {10}


@pytest.mark.parametrize("asked", ["Bo Li", "Li Bo", "li, bo", "bo  LI"])
@pytest.mark.parametrize("known_as", [("Bo Li", "b.l@x.io"), ("Bo Xu Li", "b.l@x.io"), ("", "bo.li@x.io")], ids=["name", "a word between", "address alone"])
async def test_a_name_of_short_words_is_found_by_its_words_too(
    tracker: Tracker, monkeypatch: pytest.MonkeyPatch, asked: str, known_as: tuple[str, str],
) -> None:
    """No word of it is long enough to be the start of another, and each is a part of many other names."""
    _many(monkeypatch, 1_500, "Alibou {}", "m{}@boliden.io")
    monkeypatch.setitem(PEOPLE, "u-boli", known_as)
    tracker.rows[4]["people"] = [{"role": "ASSIGNED_TO", "id": "u-boli", "collection": "users", "name": known_as[0], "email": known_as[1]}]
    assert listed(await tell(tracker, assignee(asked))) == {5}


async def test_more_of_one_short_name_than_are_looked_at_is_not_told_as_nobody(tracker: Tracker, monkeypatch: pytest.MonkeyPatch) -> None:
    for i in range(4):
        monkeypatch.setitem(PEOPLE, f"p-bo{i}", ("Bo", f"bo{i}@x.io"))
    tracker.rows[4]["people"] = [{"role": "ASSIGNED_TO", "id": "p-bo3", "collection": OUTSIDERS, "name": "Bo", "email": "bo3@x.io"}]
    assert listed(await tell(tracker, assignee("Bo"))) == {5}
    monkeypatch.setattr(people_named, "_WHOLE_MATCHES", 3)
    assert (await tell(tracker, assignee("Bo"))).startswith('It could not be decided in time whom "Bo" means')


async def test_what_comes_before_the_count_is_held_to_the_time_of_the_question(tracker: Tracker, monkeypatch: pytest.MonkeyPatch) -> None:
    """Finding the containers used up the time. The search for a person then had eight more seconds, and the look-up of a record's id twenty."""
    containers, given = record_words.resolve_containers, []

    async def slow(*args: Any, **kw: Any) -> Any:  # noqa: ANN401
        now = clock.monotonic()
        monkeypatch.setattr(record_words.clock, "monotonic", lambda: now + 3_600)
        return await containers(*args, **kw)

    async def readable(*_: Any, **kw: Any) -> frozenset[str]:  # noqa: ANN401
        given.append(kw["timeout_seconds"])
        return frozenset({"t1"})

    monkeypatch.setattr(record_words, "resolve_containers", slow)
    monkeypatch.setattr(record_words, "readable_records", readable)
    monkeypatch.setattr(tracker, "find_named_nodes", AsyncMock(side_effect=AssertionError("the directory is not read")))
    monkeypatch.setattr(tracker, "find_users", AsyncMock(side_effect=AssertionError("nobody is looked up")))
    assert (await tell(tracker, assignee("Ann Lee"))).startswith('It could not be decided in time whom "Ann Lee" means')
    state = {**_state(), "graph_provider": tracker, "org_id": "org"}
    assert await op.execute_find_records(state, where=[{"linked_to": {"ids": ["t1"]}}]) == (False, op.LOOKUP_FAILED_MSG) and not given      # it is not even started
    monkeypatch.setattr(tracker, "get_nodes_by_field_in", lambda *_, **__: readable(timeout_seconds="containers"))
    assert await op.execute_find_records(state, where=[field("container", "Web platform")]) == (False, op.LOOKUP_FAILED_MSG) and not given
    text = (await op.execute_find_records({**state, "user_email": "sam.taylor@x.io"}, where=[assignee("me")]))[1]
    assert 'Person "me" is you.' in text


async def test_what_is_stuck_before_the_count_ends_with_the_time_of_the_question(
    tracker: Tracker, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    async def stuck(*_: Any, **__: Any) -> frozenset[str]:  # noqa: ANN401
        await asyncio.Event().wait()
        return frozenset()

    state = {**_state(), "graph_provider": tracker, "org_id": "org", "user_email": "sam.taylor@x.io"}
    monkeypatch.setattr(op, "question_deadline", lambda: clock.monotonic() + 0.5)
    monkeypatch.setattr(record_words, "readable_records", stuck)
    assert await asyncio.wait_for(op.execute_find_records(state, where=[{"linked_to": {"ids": ["t1"]}}]), 20) == (False, op.LOOKUP_FAILED_MSG)
    # Whom "me" means is known without the look-up, which only tells the name.
    monkeypatch.setattr(op, "question_deadline", lambda: clock.monotonic() + 20)
    monkeypatch.setattr(people_named, "NAMES_SECONDS", 0.05)
    down = AsyncMock(side_effect=RuntimeError("bolt://graph.internal:7687 down"))
    for lookup, error in ((stuck, TimeoutError()), (down, RuntimeError("down"))):
        monkeypatch.setattr(tracker, "find_users", lookup)
        caplog.clear()
        ok, text = await asyncio.wait_for(op.execute_find_records(state, where=[assignee("me")]), 20)
        assert ok and 'Person "me" is you.' in text and re.search(r"^Total: \d+ matching records you can open \(exact\)", text, re.M), text
        failure_line(caplog.records, "record_query.caller_not_named", classify_error(error), logging.WARNING, "graph.internal")


async def test_no_read_of_containers_is_started_once_the_time_is_over(tracker: Tracker, monkeypatch: pytest.MonkeyPatch) -> None:
    """There are several, and the time ends while the first runs."""
    read, started, late = tracker.get_nodes_by_field_in, [], [0.0]
    real = clock.monotonic

    async def slow(*args: Any, **kw: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        started.append(args)
        late[0] = 3_600.0
        return await read(*args, **kw)

    monkeypatch.setattr(record_words, "_CONTAINERS_PER_READ", 1)
    monkeypatch.setattr(record_words.clock, "monotonic", lambda: real() + late[0])
    monkeypatch.setattr(tracker, "get_nodes_by_field_in", slow)
    state = {**_state(), "graph_provider": tracker, "org_id": "org"}
    assert await op.execute_find_records(state, where=[field("container", "Web platform")]) == (False, op.LOOKUP_FAILED_MSG)
    assert len(started) == 1


async def test_the_look_up_of_containers_is_held_to_the_time_of_the_question(tracker: Tracker, monkeypatch: pytest.MonkeyPatch) -> None:
    async def stuck(*_: Any, **__: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        await asyncio.Event().wait()
        return []

    monkeypatch.setattr(tracker, "get_nodes_by_field_in", stuck)
    monkeypatch.setattr(op, "question_deadline", lambda: clock.monotonic() + 0.3)
    state = {**_state(), "graph_provider": tracker, "org_id": "org"}
    assert await asyncio.wait_for(op.execute_find_records(state, where=[field("container", "Web platform")]), 20) == (False, op.LOOKUP_FAILED_MSG)
    # Beside the count: the number stands, and the line about the containers is left out.
    text = await asyncio.wait_for(tell(tracker, group_by={"field": "container"}, limit=0), 20)
    assert text.startswith("Total: 9 ") and "Counted by container" not in text


async def test_a_name_written_together_in_an_address_only_comes_close(tracker: Tracker, monkeypatch: pytest.MonkeyPatch) -> None:
    """danabell@ is Dana Bell's as much as Dan Abell's: the person is named to be asked for, never taken for the one meant."""
    monkeypatch.setitem(PEOPLE, "u-dana2", ("Dana", "danabell@x.io"))
    for where in ways(assignee("Dan Abell")):
        text = await tell(tracker, where)
        assert text.startswith('I do not know a person "Dan Abell"') and "Total:" not in text, text
        assert "Dana (danabell@x.io)" in text.splitlines()[1], text
    assert listed(await tell(tracker, assignee("danabell@x.io"))) == {8}


async def test_under_a_not_every_person_of_the_name_is_left_out(tracker: Tracker) -> None:
    text = await tell(tracker, {"not": assignee("Dana")})
    assert listed(text) == {1, 2, 3, 4, 5, 6, 10}
    assert 'The name "Dana" fits several people and the condition takes all of them' in text


@pytest.mark.parametrize(("name", "found"), [
    ("Web platform", {1, 2, 3, 4}), ("web platform", {1, 2, 3, 4}), ("WEB", {1, 2, 3, 4}), ("platform", {1, 2, 3, 4}),
    ("Storage checks", {3, 4}), ("stor", {3, 4}), ("shop web", {6, 7, 8, 10}), (STORAGE, {3, 4}),
])
async def test_a_container_is_found_by_its_name_key_or_part_of_it(tracker: Tracker, name: str, found: set[int]) -> None:
    assert listed(await tell(tracker, field("container", name))) == found


async def test_what_lies_in_a_team_inside_is_counted_apart_and_can_be_left_out(tracker: Tracker) -> None:
    text = await tell(tracker, field("container", "Web platform"))
    assert "Counted by container: Web platform (Linear) 2; Storage checks (Linear) 2." in text and '"nested": false' in text
    text = await tell(tracker, field("container", "Web platform", nested=False))
    assert listed(text) == {1, 2} and "Counted by container: Web platform (Linear) 2." in text


async def test_a_number_per_container_names_only_those_the_asker_can_open(tracker: Tracker, monkeypatch: pytest.MonkeyPatch) -> None:
    text = await tell(tracker, group_by={"field": "container"}, limit=0)
    assert "Total: 9 matching records you can open (exact)" in text
    assert "Counted by container: Shop (web) (Jira) 4; Storage checks (Linear) 2; Web platform (Linear) 2; Support desk (Linear) 1." in text
    assert text == await tell(tracker, describe=["container"], limit=0)
    text = await tell(tracker, field("priority", "HIGH"), group_by={"field": "Container"}, limit=0)
    assert "Counted by container: Shop (web) (Jira) 1; Storage checks (Linear) 1; Web platform (Linear) 1." in text
    monkeypatch.setitem(CONTAINERS, "g-inner", ("Project Nightjar", "NJ", LINEAR, None))
    tracker.rows[2]["recordGroupId"], tracker.rows[4]["recordGroupId"] = "g-inner", None
    text = await tell(tracker, group_by={"field": "container"}, limit=0)
    assert text.count("Counted by container: ") == 1 and "others 1; in no container 1." in text and "Nightjar" not in text


async def test_a_sum_per_container_is_refused_and_not_guessed(tracker: Tracker) -> None:
    state = {**_state(), "graph_provider": tracker, "org_id": "org"}
    ok, text = await op.execute_find_records(state, group_by={"field": "container"}, aggregate={"op": "sum", "field": "points"})
    assert not ok and text.startswith("group_by container counts records")


ANN_OR_ZOE = ({"name": "Ann Lee"}, {"name": "Zoe"}, {"ids": ["u-ann"]})


async def test_a_role_nobody_has_is_said_and_not_blamed_on_the_person(tracker: Tracker) -> None:
    for who in ANN_OR_ZOE:
        text = await tell(tracker, {"person": {"role": "reporter", **who}})
        assert text.startswith("No record you can open names anybody as reporter, which says nothing about the person asked. "
                               "Roles people have on them: assignee.")
        assert is_no_count(text)
    text = await tell(tracker, field("source", "Jira"), {"person": {"role": "reporter", "ids": ["u-ann"]}})
    assert text.startswith("No record of the asked source or type that you can open names anybody as reporter, ")


@pytest.mark.parametrize("role", ["reviewer", "reporter"])
async def test_a_role_only_an_unseen_record_names_reads_as_one_nobody_has(tracker: Tracker, role: str) -> None:
    """What a connector writes is noted for all its records together. An answer that listed it, or was worded by it, told that
    a ticket the asker cannot open has a reviewer."""
    questions = [{"person": {"role": role, **who}} for who in ANN_OR_ZOE]
    before = [await tell(tracker, asked) for asked in questions]
    unseen = next(r for r in tracker.rows if r["_key"] == HIDDEN)
    unseen["people"].append({**unseen["people"][0], "role": "REVIEWED_BY"})
    assert "TICKET:REVIEWED_BY" in (await tracker.get_role_carriers("org", [LINEAR]))[LINEAR]
    assert [await tell(tracker, asked) for asked in questions] == before
    tracker.readable.add(HIDDEN)
    assert "Roles people have on them: assignee, reviewer." in await tell(tracker, {"person": {"role": "reporter", "name": "Zoe"}})


async def test_whether_somebody_has_the_role_is_asked_of_their_own_records_first(tracker: Tracker, monkeypatch: pytest.MonkeyPatch) -> None:
    """A 0 for somebody who has the role elsewhere is one. To see that, the records of the whole source need not be read."""
    run, asked = op.run_record_query, []

    async def noted(graph: Any, context: Any, query: RecordQuery, **kw: Any) -> Any:  # noqa: ANN401
        asked.append((len(query.where), bool(query.group_by)))
        return await run(graph, context, query, **kw)

    monkeypatch.setattr(op, "run_record_query", noted)
    assert is_an_exact_zero(await tell(tracker, assignee("Dana"), field("item_type", "BUG")))
    assert not any(grouped for _, grouped in asked)
    asked.clear()
    assert is_an_exact_zero(await tell(tracker, {"person": {"role": "assignee", "ids": ["u-dana"]}}, field("source", "Linear")))
    assert [grouped for _, grouped in asked].count(True) == 1  # nothing of hers there: does anybody have the role in Linear?


async def test_a_role_is_not_said_to_be_nobodys_when_not_every_record_was_read(tracker: Tracker, monkeypatch: pytest.MonkeyPatch) -> None:
    run = op.run_record_query

    async def stopped(graph: Any, context: Any, query: RecordQuery, **kw: Any) -> Any:  # noqa: ANN401
        result = await run(graph, context, query, **kw)
        result.approximate = query.group_by is not None
        return result

    monkeypatch.setattr(op, "run_record_query", stopped)
    text = await tell(tracker, {"person": {"role": "reporter", "name": "Zoe"}})
    assert text.startswith('I do not know a person "Zoe" as reporter on the records you can open') and "names anybody" not in text
    # That nobody has the role was not found out, so the 0 may say nothing about her.
    assert (await tell(tracker, {"person": {"role": "reporter", "ids": ["u-ann"]}})).startswith(
        "Total: 0 matching records you can open (not a confirmed zero: whether any record names anybody as reporter was not checked to the end)")


@pytest.fixture
def two_more(tracker: Tracker, monkeypatch: pytest.MonkeyPatch) -> Tracker:
    """Two more connectors of the kind Jira, by the names "Jira EU" and "Jira US", each with a ticket of its own."""
    apps = {"app-jira-eu": ("Jira EU", "g-eu", 11, "u-ann"), "app-jira-us": ("Jira US", "g-us", 12, "u-benedict")}
    for app, (name, group, n, who) in apps.items():
        monkeypatch.setitem(CONTAINERS, group, (f"Shop {name[-2:]}", f"S{name[-2:]}", app, None))
        ticket = _ticket(n, group, TODO, "HIGH", who, labels=("regional",))
        tracker.rows.append(ticket)
        tracker.readable.add(f"t{n}")
    monkeypatch.setattr(op, "load_entity_access_context", AsyncMock(return_value=replace(
        CONTEXT, record_level_app_ids=CONTEXT.record_level_app_ids | set(apps), record_group_ids=CONTEXT.record_group_ids | {"g-eu", "g-us"},
        app_names={**CONTEXT.app_names, **{app: name for app, (name, *_) in apps.items()}},
        app_types={**CONTEXT.app_types, **dict.fromkeys(apps, "JIRA")})))
    return tracker


EU, US = field("source", "Jira EU"), field("source", "Jira US")


def is_an_exact_zero(text: str) -> bool:
    return "Total: 0 matching records you can open (exact)" in text.splitlines() and "I do not know" not in text


async def test_a_source_is_found_by_its_kind_and_by_the_name_its_connector_has(two_more: Tracker) -> None:
    """Records carry the kind of their connector alone, so asked by its own name one of three held nothing."""
    assert listed(await tell(two_more, field("source", "jira"))) == {6, 7, 8, 10, 11, 12}  # a kind: every connector of it
    text = await tell(two_more, EU)
    assert listed(text) == {11} and '"Jira EU" is one of your connectors: only its records are counted' in text
    assert listed(await tell(two_more, field("source", "Jira EU", "Linear"), field("priority", "HIGH"))) == {2, 3, 11}
    assert listed(await tell(two_more, field("source", "Jira EU", "Jira US"), US)) == {12}
    text = await tell(two_more, {"not": EU})
    assert text.startswith('I do not know a source "Jira EU". Yours: Jira, Jira EU (JIRA), Jira US (JIRA), Linear.') and is_no_count(text)


async def test_a_container_is_looked_for_in_the_connector_that_is_asked(two_more: Tracker) -> None:
    """SHOP is the key of a project of another connector of the kind, and the start of the name of this one's."""
    assert listed(await tell(two_more, field("source", "Jira"), field("container", "shop"))) == {6, 7, 8, 10}
    assert listed(await tell(two_more, EU, field("container", "shop"))) == {11}
    text = await tell(two_more, EU, field("container", "Depot"))
    assert 'I do not know a container "Depot"' in text and "Containers here: Shop EU (Jira EU)." in text


@pytest.mark.parametrize("beside", [
    [], [field("priority", "HIGH")], [field("labels", "regional")], [assignee("Ann Lee")], [field("record_type", "TICKET")],
    [{"person": {"role": "assignee", "ids": ["u-ann"]}}], [{"not": field("labels", "regional")}],
])
@pytest.mark.parametrize("sources", [[EU, US], [field("source", "Jira"), field("source", "Linear")], [EU, field("source", "Linear")]])
async def test_two_sources_no_record_can_be_from_hold_none_and_say_nothing_of_the_words(
    two_more: Tracker, sources: list[dict[str, Any]], beside: list[dict[str, Any]],
) -> None:
    """No connector is left to look at. That once read as every connector of the kind, and once as "no record you can open
    has it" about words, people and ids that are on records of either source."""
    text = await tell(two_more, *sources, *beside)
    assert is_an_exact_zero(text), text


@pytest.mark.parametrize("elsewhere", [
    {"person": {"role": "assignee", "ids": ["u-sam"]}}, assignee("Sam"), field("parent", "t7"), {"inside": {"id": "t7"}},
    {"linked_to": {"ids": ["t3"]}},
])
async def test_what_lies_in_another_source_is_not_called_unknown(two_more: Tracker, elsewhere: dict[str, Any]) -> None:
    """Held to one connector the count is 0, and the id is still one the asker knows from another."""
    assert "I do not know" not in await tell(two_more, elsewhere)
    text = await tell(two_more, EU, elsewhere)
    assert "Total: 0 matching records you can open" in text and "I do not know" not in text, text


async def test_the_askers_own_roles_are_looked_up_in_every_source(two_more: Tracker) -> None:
    text = await tell(two_more, US, assignee("me"))
    assert is_an_exact_zero(text) and "You hold a role on 3 records you can open; none of them meets these conditions." in text


async def test_a_word_only_another_source_has_is_said_to_be_unknown_in_the_asked_one_alone(two_more: Tracker) -> None:
    said = 'I do not know labels "api": no record of the asked source or type that you can open has it. Known labels values here: '
    assert (await tell(two_more, EU, field("labels", "api"))).startswith(said + "regional (1).")
    assert (await tell(two_more, field("source", "Jira"), field("labels", "api"))).startswith(said + "regional (2).")
    # A type the asked source holds nothing of: no record was there to have the word or not.
    assert is_an_exact_zero(await tell(two_more, EU, field("record_type", "FILE"), field("labels", "api")))


async def test_a_part_that_fits_several_containers_is_asked_about(tracker: Tracker) -> None:
    text = await tell(tracker, field("container", "s"))
    assert text.startswith('"s" fits several containers: Shop (web) (Jira), Storage checks (Linear), Support desk (Linear). Nothing was counted')
    text = await tell(tracker, field("container", "s"), field("source", "Jira"))
    assert listed(text) == {6, 7, 8, 10}


async def test_past_due_alone_says_how_many_are_finished(tracker: Tracker) -> None:
    """Most people call only unfinished work overdue, and the date alone does not say it."""
    late, unfinished = {"field": "due", "to": "today-1d"}, {"not": field("state_category", "done", "cancelled")}
    for where in (late, {"field": "due", "to": "2026-12-19"}):
        text = await tell(tracker, where)
        assert listed(text) == {1, 2, 3, 4, 10}
        assert "Finished work is counted too: 2 of these are done or cancelled." in text
        [advised] = re.findall(r"for that add (\{.*?\}\}), or say", text)
        assert json.loads(advised) == unfinished
    for where in ([late, unfinished], [late, field("state_category", "done")], [late, field("status", "Done", "Todo")],
                  [{"field": "due", "to": "today"}], [{"field": "due", "from": "today"}], [late, field("priority", "HIGHEST")]):
        assert "Finished work" not in await tell(tracker, *where), where
    # "Today" is the asker's: just after their midnight the day before is over, though it still runs in UTC.
    early = {"current_time": f"{TODAY + dt.timedelta(days=4)}T00:30:00+05:30", "timezone": "Asia/Kolkata"}
    tracker.rows[6]["ticket"].update(status="DONE", sourceStatus="Done", stateCategory="done")  # due three days from now
    text = await tell(tracker, late, state=early)
    assert 7 in listed(text) and "Finished work is counted too: 3 of these" in text


async def test_open_by_its_category_alone_says_what_it_leaves_out(tracker: Tracker) -> None:
    text = await tell(tracker, field("state_category", "open"))
    assert "(exact)" not in text.splitlines()[0]
    assert "Unfinished too and not counted: 4 not_started, 2 in_progress." in text


# --- what the tool says it can and cannot do --------------------------------------------------------------------------------


def _description() -> str:
    _, _, served = _build(record_query=True)
    return next(t.description for t in served if t.name == FIND_RECORDS)


async def test_the_ways_to_ask_that_the_description_names_give_what_they_promise(tracker: Tracker) -> None:
    text = _description()
    unfinished = json.loads(re.search(r"open or not done: (\{.*?\}\})", text).group(1))
    no_due = json.loads(re.search(r"no due date: (\{.*?\})", text).group(1))
    assert listed(await tell(tracker, unfinished)) == {1, 2, 3, 5, 6, 7}
    assert listed(await tell(tracker, no_due)) == {5, 6, 8}
    late = {"field": "due", "to": "today-1d"}
    assert late == json.loads(re.search(r"past due is (\{.*?\})", text).group(1))
    most = await tell(tracker, unfinished, late, sort="due asc", limit=2)
    assert [json.loads(line[2:])["record_id"] for line in most.splitlines() if line.startswith("- {")] == ["t1", "t3"]
    assert most.startswith("Total: 3 ")
    each = await tell(tracker, unfinished, group_by={"person_role": "assignee"}, limit=0)
    assert {line for line in each.splitlines() if line.startswith("- ")} == {
        "- Sam (sam.taylor@x.io): 2 (exact)", "- Ann Lee (ann.lee@x.io): 1 (exact)", "- Dana (dana.fox@x.io): 1 (exact)", "- (no assignee): 2 (exact)"}
    assert listed(await tell(tracker, {"not": assignee("Sam")}, unfinished)) == {1, 5, 6, 7}


def test_the_description_says_what_the_tool_cannot_tell() -> None:
    text = _description()
    assert "It cannot tell what a field held before, when or by whom it was changed, what comments say" in text
    assert "never report it as none" in text
