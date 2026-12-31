"""Records counted by what they have in common (``record_query/folded.py``): the same answer as counted one by one, and an
error, never a number, when a value is read that nobody asked the store for."""

from __future__ import annotations

import contextlib
import itertools
import json
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import ValidationError

from app.config.constants.arangodb import Connectors
from app.modules.retrieval.record_fields import FIELDS, FieldKind, Store
from app.modules.retrieval.record_query import engine
from app.modules.retrieval.record_query.engine import run_record_query
from app.modules.retrieval.record_query.folded import (
    AskedRow,
    NotAsked,
    RowFields,
    fold_rows,
    folds,
    row_fields,
)
from app.modules.retrieval.record_query.model import RecordQuery
from app.services.graph_db.common.record_query_rows import (
    CandidateKey,
    RecordCandidates,
)
from tests.unit.modules.retrieval.record_query_reference import world as w
from tests.unit.modules.retrieval.record_query_reference.memory_store import (
    GrantsProvider,
    context,
    row,
)

if TYPE_CHECKING:
    from app.modules.retrieval.record_query.evaluate import Row

DAY = 86_400_000
NODES = {
    "ticket": {"status": "OPEN", "sourceStatus": "In review", "priority": "HIGH", "resolvedAt": 20 * DAY, "dueAt": 30 * DAY,
               "stateCategory": "in_progress", "type": "BUG", "labels": ["a", "b"], "milestone": "M1", "fixVersions": ["1.0"],
               "components": ["core"], "iterations": ["S1"], "storyPoints": 3},
    "project": {"status": "On track", "priority": "LOW", "health": "AT_RISK", "progress": 0.5, "startAt": DAY, "targetAt": 9 * DAY,
                "completedAt": 8 * DAY, "stateCategory": "done"},
    "pullRequest": {"status": "DONE", "stateCategory": None, "labels": ["a", "c"], "milestone": "M1", "closedAt": None, "mergedAt": 21 * DAY},
    "deal": {"amount": 12.5, "closeDate": "2026-05-01", "isWon": True, "isClosed": True},
    "file": {"extension": "PDF", "isFile": True, "sizeInBytes": 700},
    "mail": {"subject": "Report"},
}
PEOPLE = [{"role": "ASSIGNED_TO", "id": "u1", "collection": "users", "name": "Ada", "email": "ada@example.com"},
          {"role": "REPORTED_BY", "id": "u2", "collection": "users", "name": "Bob", "email": None},
          {"role": "COMMENTED_BY", "id": "u1", "collection": "users", "name": "Ada", "email": "ada@example.com"}]
# Sources that differ in what a missing value means: of a milestone, of a mail's subject, of who commented.
SOURCES = {"pullRequest": (Connectors.GITHUB, Connectors.GITLAB), "mail": (Connectors.OUTLOOK, Connectors.GOOGLE_MAIL),
           "ticket": (Connectors.JIRA, Connectors.SERVICENOW)}
WANTED = {FieldKind.DATE: {"from": "1970-01-05"}, FieldKind.NUMBER: {"from": 1}}
STORED = [name for name, spec in FIELDS.items() if spec.store not in (Store.EDGE, Store.PARENT)]


def records() -> list[Row]:
    """A record of each type with each node, without it, and with a node that holds nothing; a folder; and chat messages."""
    out = []
    of_type = {"ticket": "TICKET", "project": "PROJECT", "pullRequest": "PULL_REQUEST", "deal": "DEAL", "file": "FILE",
               "mail": "MAIL"}
    for n, (node, held, state) in enumerate(itertools.product(
            NODES, ("full", "blank", "none"), (("COMPLETED", None, None), ("FAILED", None, "ARCHIVED"), (None, True, "LIVE")))):
        nodes = dict.fromkeys(NODES)
        if held != "none":
            nodes[node] = NODES[node] if held == "full" else dict.fromkeys(NODES[node])
        sources = SOURCES.get(node, (Connectors.GOOGLE_DRIVE,))
        out.append({
            "_key": f"r{n}", "recordName": f"Record {n}", "recordType": of_type[node], "connectorName": sources[n % len(sources)].value,
            "connectorId": "app", "mimeType": "application/pdf" if held == "full" else None, "sizeInBytes": 900 if held == "full" and n % 2 else 0,
            "commenterCount": (None, 1, 2)[n % 3] if node == "ticket" else None, "commenterEdges": n % 2,
            "recordGroupId": "c", "createdAt": 2 * DAY if held == "full" else None, "updatedAt": 3 * DAY, "contentState": state[2],
            "indexingStatus": state[0], "hasIndexedCopy": state[1], "extractionStatus": "COMPLETED", **nodes,
            "people": PEOPLE if n % 2 else [], "organizations": [], "links": []})
    folder = next(r for r in out if r["file"])
    bare = {**folder, **dict.fromkeys(NODES), "recordType": "MESSAGE", "connectorName": Connectors.SLACK.value}
    return [*out, {**folder, "_key": "folder", "mimeType": None, "sizeInBytes": 5, "file": {**NODES["file"], "isFile": False}},
            {**bare, "_key": "written", "people": [{**PEOPLE[0], "role": "AUTHORED_BY"}]}, {**bare, "_key": "unwritten", "people": []}]


def queries(name: str) -> list[RecordQuery]:
    """The ways a question can use the field ``name``."""
    spec = FIELDS[name]
    wanted = {"field": name, **WANTED.get(spec.kind, {"in": list(spec.values[:2]) or ["BUG", "a", "1.0", "S1", "core", "M1", "In review", "c", "TICKET"]})}
    out: list[dict[str, Any]] = [{"where": [c]} for c in (
        wanted, {"not": wanted}, {"any_of": [wanted, {"field": "source", "in": ["nothing"]}]}, {"field": name, "missing": True})]
    if spec.kind is FieldKind.DATE:
        out.append({"group_by": {"month": name}})
    elif spec.kind is FieldKind.NUMBER:
        out += [{"aggregate": {"op": op, "field": name}} for op in ("sum", "min", "max", "avg")]
    else:
        out.append({"group_by": {"field": name}})
    valid = []
    for asked in out:
        with contextlib.suppress(ValidationError):  # a container is no group, and stands in no nested condition
            valid.append(RecordQuery.model_validate({**asked, "limit": 0}))
    assert len(valid) == len(out) or (name == "container" and valid)
    return valid


def answered(query: RecordQuery, rows: list[Any], *, named: bool) -> dict[str, Any]:
    kept, archived = engine.split_archived(query, rows)
    said = engine._result(query, kept, approximate=False, named=named).model_dump(
        exclude={"matched_ids", "matched_virtual_ids", "rows", "not_classified"})
    return json.loads(json.dumps({**said, "archived": len(engine.tally(query, archived).matched)}, sort_keys=True))


def combined(fields: RowFields, rows: list[Row]) -> list[AskedRow]:
    return [fields.asked_row(held, times) for held, times in fold_rows(rows, fields)]


def ordered(said: dict[str, Any]) -> dict[str, Any]:
    """Groups of one size stand in no order that a store promises."""
    return {**said, "groups": sorted(said["groups"], key=lambda g: (-g["count"], g["label"], g["key"]))}


@pytest.mark.parametrize("name", STORED)
def test_a_question_about_any_field_gets_one_answer_both_ways(name: str) -> None:
    rows = records() * 3
    for query in queries(name):
        assert folds(query), query
        classes = combined(row_fields(query), rows)
        assert sum(c.times for c in classes) == len(rows) > len(classes)
        assert ordered(answered(query, classes, named=False)) == ordered(answered(query, rows, named=True)), query


@pytest.mark.parametrize("name", STORED)
def test_a_value_left_out_of_the_question_to_the_store_is_an_error(name: str) -> None:
    """Whichever of them it is: so each one asked for is needed too."""
    rows, untold = records(), []
    asked = queries(name)
    fields = [row_fields(q) for q in asked]
    # A record's type is read where a value is missing; a question about a field every record has may never meet that.
    parts = {(None, pair) for f in fields for pair in f.record if pair[0] != "recordType"} | {(s, pair) for f in fields for s, held in f.sections.items() for pair in held}
    for section, pair in sorted(parts, key=str):
        for query, f in zip(asked, fields, strict=True):
            record = tuple(p for p in f.record if section is not None or p != pair)
            sections = {s: tuple(p for p in held if s != section or p != pair) for s, held in f.sections.items()}
            try:
                answered(query, combined(RowFields(record, sections, f.person), rows), named=False)
            except NotAsked:
                break
        else:
            untold.append((section, pair[0]))
    assert not untold


def test_a_name_that_was_not_asked_for_raises_however_it_is_read() -> None:
    whole = AskedRow({"recordType": "TICKET", "ticket": AskedRow({"status": None})}, absent=frozenset({"links"}))
    assert whole["ticket"].get("status", "none") is None
    assert whole.get("links") is None
    assert "links" not in whole
    for held in (whole, whole["ticket"]):
        for read in (lambda r: r.get("priority"), lambda r: r["priority"], lambda r: "priority" in r, lambda r: r.get("priority") or {}):
            with pytest.raises(NotAsked):
                read(held)
        for copy in (dict, list, lambda r: {**r, "sortTs": 1}):
            with pytest.raises(TypeError):
                copy(held)


@pytest.mark.parametrize("role", [None, "assignee", "author", "commenter"])
def test_people_are_told_apart_and_named_only_where_the_question_groups_by_them(role: str | None) -> None:
    rows = records()
    by = {"person_role": role} if role else {"by_person": True}
    for asked, person in (({"where": [{"person": {"ids": ["u1"], **({"role": role} if role else {})}}]}, ("role", "id")),
                          ({"group_by": by}, ("role", "id", "collection", "name", "email"))):
        query = RecordQuery.model_validate({**asked, "limit": 0})
        assert row_fields(query).person == person
        for known in (True, False):
            read = rows if known else [engine.without_people(r) for r in rows]
            fields = row_fields(query, people_known=known)
            assert ordered(answered(query, combined(fields, read), named=False)) == ordered(answered(query, read, named=True))


def test_a_commenter_is_judged_by_the_number_of_edges_and_not_by_the_people_listed() -> None:
    rows = records()
    for where in ({"person": {"ids": ["u1"], "role": "commenter"}}, {"not": {"person": {"ids": ["u1"], "role": "commenter"}}}):
        query = RecordQuery.model_validate({"where": [where], "limit": 0})
        for known in (True, False):
            read = rows if known else [engine.without_people(r) for r in rows]
            fields = row_fields(query, people_known=known)
            assert answered(query, combined(fields, read), named=False) == answered(query, read, named=True)
            without = RowFields(fields.record, fields.sections, fields.person, known)
            with pytest.raises(NotAsked):
                answered(query, combined(without, read), named=False)


def test_values_that_python_calls_equal_stay_apart() -> None:
    fields = RowFields((("v", "v"),))
    awkward = [1, True, "1", None, "", [], [None], [1], ["1"], "a", "A", "a ", "\u00e9", "e\u0301", "\ud800", 10**400]
    assert len(fold_rows([{"v": v} for v in awkward * 2], fields)) == len(awkward)


@pytest.mark.parametrize("asked", [
    {"limit": 5}, {"describe": ["status"]}, {"group_by": {"field": "parent"}}, {"group_by": {"organization": True}},
    {"where": [{"field": "parent", "missing": True}]}, {"where": [{"linked_to": {"ids": ["r1"]}}]},
    {"where": [{"organization": {"ids": ["o"]}}]}, {"where": [{"entity": {"type": "topic", "id": "t"}}]},
    {"where": [{"not": {"person": {"role": "assignee", "missing": True}}}]},
])
def test_any_other_question_is_read_record_by_record(asked: dict[str, Any]) -> None:
    assert not folds(RecordQuery.model_validate({"limit": 0, **asked}))


# --- the engine -----------------------------------------------------------------------------------------------------------

class Many(GrantsProvider):
    """A store with many tickets of few kinds, whose scan says at first that it was cut."""

    def __init__(self, n: int, *, cut_at: int = 0, twice: int = 0) -> None:
        super().__init__([])
        self.n, self.cut_at, self.twice, self.asked = n, cut_at, twice, []
        self.model = row(next(r for r in w.generate(7) if r.kind == "TICKET"))

    async def get_record_query_candidates(self, org_id: str, *, scan_cap: int, **_: Any) -> RecordCandidates:  # noqa: ANN401
        capped = 0 < self.cut_at and scan_cap <= self.cut_at
        return RecordCandidates([CandidateKey(f"r{i}", i) for i in range(self.cut_at if capped else self.n)], capped=capped)

    async def check_access(self, user_key: str, org_id: str, *, node_ids: Any, **_: Any) -> Any:  # noqa: ANN401
        from app.services.graph_db.interface.graph_db_provider import AccessCheck

        self.asked.append(list(node_ids))
        return AccessCheck(node_ids=frozenset(node_ids))

    async def get_record_query_rows(self, org_id: str, *, admitted: Any, pushdown: Any = None, **_: Any) -> list[Row]:  # noqa: ANN401
        return [{**self.model, "_key": i, "ticket": {**self.model["ticket"], "priority": ("HIGH", "LOW")[int(i[1:]) % 2]}}
                for i in [*admitted.ids, *list(admitted.ids)[:self.twice]]]


async def counted(store: Many, *, folded: bool = True, **more: Any) -> Any:  # noqa: ANN401
    query = RecordQuery.model_validate({"group_by": {"field": "priority"}, "limit": 0})
    return await run_record_query(store, context(w.ADMIN), query, folded=folded, **more)


async def test_many_records_come_back_as_few_rows_and_each_is_checked_once() -> None:
    folded, whole = Many(1300), Many(1300)
    a, b = await counted(folded), await counted(whole, folded=False)
    assert (a.total, [(g.key, g.count) for g in a.groups], a.stopped, a.checked_all) == (
        b.total, [(g.key, g.count) for g in b.groups], b.stopped, b.checked_all) == (1300, [("HIGH", 650), ("LOW", 650)], None, True)
    assert folded.asked == whole.asked
    assert folded.counters.combinations == [2, 2, 2]


async def test_the_closing_line_says_how_many_records_there_were(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("INFO"):
        await counted(Many(1300))
    assert "admitted=1300 total=1300" in caplog.text


async def test_the_result_says_that_it_names_no_record() -> None:
    result = await counted(Many(3))
    assert (result.total, result.matched_ids, result.matched_virtual_ids) == (3, None, None)
    assert result.told_ids is None  # and so not that whoever can open those it names may read the answer
    each = await counted(Many(3), folded=False)
    assert len(each.matched_ids) == len(each.told_ids) == 3


async def test_a_caller_that_wants_the_records_in_order_gets_them() -> None:
    result = await counted(Many(3), rows_in_order=2)
    assert (result.total, len(result.in_order), len(result.matched_ids)) == (3, 2, 3)


async def test_a_scan_read_again_counts_no_record_twice() -> None:
    # 300 of the first 700 are closed to the reader: it is read again, and only what is new is asked about
    for n, said in ((900, (600, None, True)), (1300, (900, "limit", False))):  # the second stops after a whole window
        store = Many(n, cut_at=700)
        store.check_access = _none_of_the_first(store, 300)  # type: ignore[method-assign]
        result = await counted(store, scan_cap=700)
        assert (result.total, result.stopped, result.checked_all) == said
        asked = [i for ids in store.asked for i in ids]
        assert len(asked) == len(set(asked))


def _none_of_the_first(store: Many, hidden: int) -> Any:  # noqa: ANN401
    async def check_access(user_key: str, org_id: str, *, node_ids: Any, **_: Any) -> Any:  # noqa: ANN401
        from app.services.graph_db.interface.graph_db_provider import AccessCheck

        store.asked.append(list(node_ids))
        return AccessCheck(node_ids=frozenset(i for i in node_ids if int(i[1:]) >= hidden))
    return check_access


async def test_a_store_that_counts_a_record_twice_is_an_error_and_no_number() -> None:
    with pytest.raises(engine.EntityAccessError):
        await counted(Many(10, twice=1))
