"""Records counted by what they have in common (``record_query/folded.py``): the same answer as counted one by one, and an
error, never a number, when a value is read that nobody asked the store for."""

from __future__ import annotations

import contextlib
import itertools
import json
import logging
from dataclasses import replace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from app.config.constants.arangodb import Connectors
from app.connectors.core.base.data_processor import commenters
from app.connectors.core.base.data_processor.commenters import (
    COMMENTERS_BACKFILL_VERSION,
)
from app.models.entities import Priority
from app.models.page_labels import PAGE_LABELS_FRESH_MS
from app.modules.retrieval import carried_fields, record_fields
from app.modules.retrieval.entity_permissions import AdmittedIds
from app.modules.retrieval.record_fields import (
    FIELDS,
    MAIL_CUT_LISTS,
    MAIL_LIST_CUT_AT,
    ROW_NODES,
    ROW_SECTIONS,
    FieldKind,
    Store,
)
from app.modules.retrieval.record_query import engine, policy
from app.modules.retrieval.record_query.engine import run_record_query
from app.modules.retrieval.record_query.evaluate import POSTING_APP
from app.modules.retrieval.record_query.folded import (
    _DERIVED,
    _OF_A_PULL_REQUEST,
    AskedRow,
    NotAsked,
    RowFields,
    fold_rows,
    folds,
    row_fields,
)
from app.modules.retrieval.record_query.model import RecordQuery
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.common.record_query_rows import (
    CandidateKey,
    RecordCandidates,
)
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.graph_db.postgres import record_query as postgres
from app.utils import clock
from app.utils.logger import log_record_fields
from tests.support.log_capture import (
    assert_event_absent,
    assert_not_logged,
    logged_line,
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
    "mail": {"subject": "Report", "fromAddress": "ada@example.com", "fromDomain": "example.com", "toAddresses": ["bob@example.org", "ada@example.com"],
             "ccAddresses": [], "recipientDomains": ["example.org", "example.com"], "hasAttachments": True, "isDraft": True, "mailboxId": "m1", "threadId": "t1",
             "recipientsPartial": False},
    "message": {"inThread": True, "hasAttachments": True, "hasLinks": False, "hasEdits": True,
                "writerKind": "MIXED", "appIds": ["a1"], "appNames": ["Deploys"]},
    "webpage": {"labels": ["a", "d"], "labelsReadAt": clock.now_ms() - DAY},
    "channel": {"channelType": "PUBLIC", "channelSharing": "EXTERNAL"},
}
PEOPLE = [{"role": "ASSIGNED_TO", "id": "u1", "collection": "users", "name": "Ada", "email": "ada@example.com"},
          {"role": "REPORTED_BY", "id": "u2", "collection": "users", "name": "Bob", "email": None},
          {"role": "COMMENTED_BY", "id": "u1", "collection": "users", "name": "Ada", "email": "ada@example.com"}]
# Sources that differ in what a missing value means: of a milestone, of a mail's subject, of who commented.
SOURCES = {"pullRequest": (Connectors.GITHUB, Connectors.GITLAB), "mail": (Connectors.OUTLOOK, Connectors.GOOGLE_MAIL),
           "ticket": (Connectors.JIRA, Connectors.SERVICENOW), "message": (Connectors.SLACK,), "channel": (Connectors.SLACK,),
           "webpage": (Connectors.CONFLUENCE, Connectors.CONFLUENCE_DATA_CENTER)}
# The sources above whose pages store their labels, once one does.
PAGE_LABELS_STORED = frozenset({Connectors.CONFLUENCE.value})
WANTED = {FieldKind.DATE: {"from": "1970-01-05"}, FieldKind.NUMBER: {"from": 1}}
# Of a field that takes a value of one form only.
OF_ITS_FORM = {"sender_address": ["ada@example.com"], "sender_domain": ["example.com"], "recipient_address": ["ada@example.com"],
               "recipient_domain": ["example.com"], "thread": ["m1:t1"], "channel_type": ["PUBLIC"], "shared_channel": ["EXTERNAL"], "in_thread": ["TRUE"],
               "has_file": ["TRUE"], "has_link": ["TRUE"], "edited": ["TRUE"]}
STORED = [name for name, spec in FIELDS.items() if spec.store not in (Store.EDGE, Store.PARENT) and name != POSTING_APP]


def records() -> list[Row]:
    """A record of each type with each node, without it, and with a node that holds nothing; a folder; chat messages; and mails."""
    out = []
    of_type = {"ticket": "TICKET", "project": "PROJECT", "pullRequest": "PULL_REQUEST", "deal": "DEAL", "file": "FILE",
               "mail": "MAIL", "message": "MESSAGE", "channel": "MESSAGE", "webpage": "CONFLUENCE_PAGE"}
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
            "assigneeStated": n % 4 != 0 if node in ("ticket", "pullRequest") and held != "none" else None,
            "attachedFile": of_type[node] == "MESSAGE" and n % 2 == 0,
            "authorsPartial": (None, True, False)[n % 3] if of_type[node] == "MESSAGE" else None,
            "recordGroupId": "c", "createdAt": 2 * DAY if held == "full" else None, "updatedAt": 3 * DAY, "contentState": state[2],
            "indexingStatus": state[0], "hasIndexedCopy": state[1], "extractionStatus": "COMPLETED", **nodes,
            "people": PEOPLE if n % 2 else [], "organizations": [], "links": []})
    folder = next(r for r in out if r["file"])
    bare = {**folder, **dict.fromkeys(NODES), "recordType": "MESSAGE", "connectorName": Connectors.SLACK.value}
    mail = {**next(r for r in out if r["mail"] and r["connectorName"] == Connectors.OUTLOOK.value), "contentState": None}
    # One whose list is as long as a writer keeps, one whose list was not read, one with nobody to name, a draft whose flag is not
    # stored, and one that has a file too.
    long = [f"p{i}@example.com" for i in range(MAIL_LIST_CUT_AT)]
    held = {"cut": {"toAddresses": long}, "unread": {"ccAddresses": None}, "to nobody": {"toAddresses": [], "recipientDomains": []}, "unflagged": {"isDraft": None},
            "sent": {"isDraft": False, "threadId": ""}, "unparsed": {"recipientsPartial": True}, "unmarked": {"recipientsPartial": None}}
    mails = [{**mail, "_key": k, "mail": {**NODES["mail"], **said}} for k, said in held.items()] + [{**mail, "_key": "both", "mail": dict.fromkeys(NODES["mail"]), "file": NODES["file"]}]
    # Chat: one outside a thread in a channel that is not shared, one with a file and nothing known of it, and a file sent in a channel,
    # whose channel says nothing of the file.
    chats = [{**bare, "_key": "top", "message": {**dict.fromkeys(NODES["message"]), "inThread": False}, "channel": {"channelType": "DM", "channelSharing": "NONE"}, "people": []},
             {**bare, "_key": "with a file", "file": NODES["file"], "people": []}, {**folder, "_key": "sent file", "attachedFile": False, "channel": NODES["channel"]}]
    # An older build of one connector stored a word for "no priority", which is none only for its own tickets.
    ticket = next(r for r in out if r["ticket"])
    worded = [{**ticket, "_key": f"worded {c.value}", "connectorName": c.value, "ticket": {**NODES["ticket"], "priority": Priority.UNKNOWN.value}}
              for c in (Connectors.ZENDESK, Connectors.JIRA)]
    # Pages: whose labels were read too long ago or at no stated time, that have none, whose were not read; a blog post; and two that
    # hold a ticket or a pull request, whose labels are read first.
    page = {**bare, "recordType": "CONFLUENCE_PAGE", "connectorName": Connectors.CONFLUENCE.value, "people": [], "webpage": NODES["webpage"]}
    of_page = {"stale": {"labelsReadAt": clock.now_ms() // DAY * DAY - PAGE_LABELS_FRESH_MS - 2 * DAY}, "unstamped": {"labelsReadAt": None}, "no labels": {"labels": []}, "unread": {"labels": None}}
    pages = [*({**page, "_key": k, "webpage": {**NODES["webpage"], **said}} for k, said in of_page.items()), {**page, "_key": "post", "recordType": "CONFLUENCE_BLOGPOST"},
             *({**page, "_key": f"page and {node}", node: NODES[node]} for node in ("ticket", "pullRequest"))]
    return [*out, *mails, *chats, *worded, *pages, {**folder, "_key": "folder", "mimeType": None, "sizeInBytes": 5, "file": {**NODES["file"], "isFile": False}},
            *({**bare, "_key": f"{key} {mark}", "people": people, "authorsPartial": mark} for mark in (None, True, False)
              for key, people in (("written", [{**PEOPLE[0], "role": "AUTHORED_BY"}]), ("unwritten", [])))]


def queries(name: str) -> list[RecordQuery]:
    """The ways a question can use the field ``name``."""
    spec = FIELDS[name]
    wanted = {"field": name, **WANTED.get(spec.kind, {"in": OF_ITS_FORM.get(name) or list(spec.values[:2]) or ["BUG", "a", "1.0", "S1", "core", "M1", "In review", "c", "TICKET"]})}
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
    page_notes = [engine.page_labels_read_note(query, kept), engine.page_labels_not_known_note(query, kept)]
    return json.loads(json.dumps({**said, "page notes": page_notes, "archived": len(engine.tally(query, archived).matched)}, sort_keys=True))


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


@pytest.mark.parametrize("asked", [{"group_by": {"field": "posting_app"}}, {"where": [{"field": "posting_app", "in": ["Deploys"]}]},
                                   {"where": [{"not": {"field": "posting_app", "missing": True}}]}])
def test_who_posted_is_read_record_by_record(asked: dict[str, Any]) -> None:
    """A group of an app takes the name on its newest record, which a combination cannot tell."""
    assert not folds(RecordQuery.model_validate({**asked, "limit": 0}))


@pytest.fixture
def pages_have_labels(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(carried_fields, "PAGE_LABEL_CONNECTORS", PAGE_LABELS_STORED)


@pytest.mark.usefixtures("pages_have_labels")
def test_a_pages_labels_are_counted_from_its_own_node_once_a_source_stores_them() -> None:
    rows = records() * 3
    notes = set()
    for query in queries("labels"):
        fields = row_fields(query)
        assert folds(query)
        assert fields.sections["webpage"] == (("labels", "labels"), ("labelsReadAt", "labelsReadAt"))
        said = ordered(answered(query, combined(fields, rows), named=False))
        assert said == ordered(answered(query, rows, named=True)), query
        notes.update(said["page notes"])
    # Said of as many pages folded as not: each combination stands for three.
    assert any(note and note.endswith(policy.PAGE_LABELS_NOT_KNOWN.removeprefix("{count}")) for note in notes)
    untold_of("labels")


def test_while_no_source_stores_a_pages_labels_its_node_is_not_asked_for() -> None:
    assert not any("webpage" in row_fields(query).sections for name in STORED for query in queries(name))


def test_every_node_a_row_is_read_from_is_in_the_records_of_this_file() -> None:
    """So a field that is read from one more node is asked about a record that has it, and is red until the count asks for it too."""
    assert set(NODES) == set(ROW_NODES)
    assert all(any(r[node] for r in records()) for node in ROW_NODES)
    of_its_type = set(ROW_NODES) - {"channel"}
    assert set(postgres._TYPED) == set(Neo4jProvider._RECORD_QUERY_NODES) == of_its_type
    assert set(Neo4jProvider._RECORD_QUERY_VALUES) == set(ROW_NODES)


@pytest.mark.parametrize("name", STORED)
def test_a_value_left_out_of_the_question_to_the_store_is_an_error(name: str) -> None:
    """Whichever of them it is: so each one asked for is needed too."""
    untold_of(name)


def untold_of(name: str) -> None:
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


def test_the_table_of_the_row_reads_and_the_registry_of_fields_name_one_property() -> None:
    """The conditions a store prunes by take it from the registry, the rows and their count from the table."""
    for spec in FIELDS.values():
        if spec.store in ROW_SECTIONS:
            assert ROW_NODES[ROW_SECTIONS[spec.store]].get(spec.row_name) == spec.property or spec.property is None, spec.name
        elif spec.store is Store.RECORD:
            assert postgres._RECORD[spec.row_name] == spec.property, spec.name


@pytest.mark.parametrize("stored", [True, False])
@pytest.mark.parametrize("name", sorted(MAIL_CUT_LISTS))
def test_the_mark_of_an_unread_recipient_is_read_once_it_is_stored(name: str, stored: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(record_fields, "RECIPIENTS_PARTIAL_STORED", stored)
    rows = [{**r, "mail": {**r["mail"], "recipientsPartial": n % 2 == 0}} if r["mail"] else r for n, r in enumerate(records())]
    for query in queries(name):
        assert ordered(answered(query, combined(row_fields(query), rows), named=False)) == ordered(answered(query, rows, named=True)), query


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


@pytest.mark.parametrize("by", [{"person_role": "author"}, {"by_person": True}])
def test_a_chat_record_says_itself_whether_an_author_of_it_may_be_missing(by: dict[str, Any]) -> None:
    query = RecordQuery.model_validate({"group_by": by, "limit": 0})
    fields = row_fields(query)
    written = {row["authorsPartial"]: row for row in records() if row["_key"].startswith("written")}
    for mark, at_least in ((None, True), (True, True), (False, False)):
        rows = [written[mark]] * 2
        said = answered(query, combined(fields, rows), named=False)
        assert said == answered(query, rows, named=True)
        assert said["other_groups_at_least"] is at_least, mark
    with pytest.raises(NotAsked):
        answered(query, combined(replace(fields, record=tuple(p for p in fields.record if p[0] != "authorsPartial")), [written[True]]), named=False)
    assert "authorsPartial" not in dict(row_fields(RecordQuery.model_validate({"group_by": {"person_role": "assignee"}, "limit": 0})).record)


@pytest.mark.parametrize("by", [{"person_role": "assignee"}, {"by_person": True}])
def test_an_assignee_that_is_named_and_not_linked_is_told_apart_from_nobody(by: dict[str, Any]) -> None:
    rows = records()
    query = RecordQuery.model_validate({"group_by": by, "limit": 0})
    for known in (True, False):
        read = rows if known else [engine.without_people(r) for r in rows]
        fields = row_fields(query, people_known=known)
        said = answered(query, combined(fields, read), named=False)
        assert ordered(said) == ordered(answered(query, read, named=True))
        assert "named_only" in {g["key"] for g in said["unassigned"]}
        with pytest.raises(NotAsked):
            answered(query, combined(replace(fields, assignee_stated=False), read), named=False)


def test_whether_an_assignee_is_named_is_asked_only_where_it_is_told() -> None:
    for asked in ({"group_by": {"person_role": "author"}}, {"group_by": {"field": "priority"}},
                  {"where": [{"person": {"role": "assignee", "ids": ["u1"]}}]}):
        assert not row_fields(RecordQuery.model_validate({**asked, "limit": 0})).assignee_stated


def test_a_chat_record_saved_before_its_flag_has_the_file_that_is_stored_with_it() -> None:
    rows = records()
    for query in queries("has_file"):
        fields = row_fields(query)
        assert fields.attached_file
        with pytest.raises(NotAsked):
            answered(query, combined(replace(fields, attached_file=False), rows), named=False)
    for name in ("has_link", "edited", "in_thread", "has_attachment"):
        assert not any(row_fields(query).attached_file for query in queries(name))


@pytest.mark.parametrize(("table", "key", "name"), [
    (ROW_SECTIONS, Store.MESSAGE, "edited"), (ROW_NODES, "message", "edited"), (ROW_NODES["message"], "hasEdits", "edited"),
    (_DERIVED, "resolution_days", "resolution_days"), (_OF_A_PULL_REQUEST, "labels", "labels")])
async def test_a_field_whose_place_nobody_entered_is_read_record_by_record(table: dict[Any, Any], key: Any, name: str, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN401
    """A new field, or one of a new kind of node, costs time and no answer until its place is in the tables."""
    asked = [query for query in queries(name) if not query.aggregate.field]
    assert all(folds(query) for query in asked)
    monkeypatch.delitem(table, key)
    for query in asked:
        assert not folds(query)
        said = [await run_record_query(Many(3), context(w.ADMIN), query, folded=folded) for folded in (True, False)]
        assert said[0].matched_ids is not None
        assert said[0].model_dump(mode="json") == said[1].model_dump(mode="json")


async def test_a_store_without_a_statement_reads_the_rows_and_says_the_same() -> None:
    """ArangoDB has none of its own."""
    store = object.__new__(ArangoHTTPProvider)
    assert type(store).count_record_query_rows is IGraphDBProvider.count_record_query_rows
    rows, admitted = records(), AdmittedIds.for_system_job("org", ["r0"])
    store.get_record_query_rows = AsyncMock(return_value=rows)
    for query in (q for name in STORED for q in queries(name)):
        fields = row_fields(query)
        found = await store.count_record_query_rows("org", admitted=admitted, pushdown={}, fields=fields, timeout_seconds=3)
        classes = [fields.asked_row(row, times) for row, times in found]
        assert ordered(answered(query, classes, named=False)) == ordered(answered(query, rows, named=True)), query
    store.get_record_query_rows.assert_awaited_with("org", admitted=admitted, pushdown={}, timeout_seconds=3)


def test_questions_about_the_same_nodes_are_one_text_to_a_store() -> None:
    """A store plans each new text once, which takes longer than reading: Neo4j half a second to one and a half."""
    provider = object.__new__(Neo4jProvider)
    asked = [row_fields(q) for name in STORED for q in queries(name)]
    texts = {provider._count_record_query_cypher(fields) for fields in asked}
    # The record alone, one for each set of nodes that a field is told by, and one for whether a chat record has a file.
    assert len(texts) == len({(*fields.sections, fields.attached_file) for fields in asked}) <= 12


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


class Commented(Many):
    """A source that writes who commented. Of the records that may lack a commenter, ``marked``, the reader can open those in ``open_ones``."""

    def __init__(self, *, stamp: int | None, marked: tuple[str, ...], open_ones: tuple[str, ...]) -> None:
        super().__init__(3)
        self.stamp, self.marked, self.open_ones = stamp, marked, open_ones

    async def get_commenter_backfill_stamps(self, org_id: str, app_ids: list[str]) -> dict[str, int | None]:
        return dict.fromkeys(app_ids, self.stamp)

    async def get_record_query_candidates(self, org_id: str, *, scan_cap: int, pushdown: Any = None, **more: Any) -> RecordCandidates:  # noqa: ANN401
        if (pushdown or {}).get("partial_mark"):
            return RecordCandidates([CandidateKey(i, 0) for i in self.marked])
        return await super().get_record_query_candidates(org_id, scan_cap=scan_cap, **more)

    async def check_access(self, user_key: str, org_id: str, *, node_ids: Any, **more: Any) -> Any:  # noqa: ANN401
        return await super().check_access(user_key, org_id, node_ids=[i for i in node_ids if i not in self.marked or i in self.open_ones], **more)


@pytest.mark.parametrize(("stamp", "marked", "open_ones", "at_least"), [
    (COMMENTERS_BACKFILL_VERSION, (), (), False), (COMMENTERS_BACKFILL_VERSION, ("m1",), (), False),
    (COMMENTERS_BACKFILL_VERSION, ("m1", "m2"), ("m2",), True), (COMMENTERS_BACKFILL_VERSION - 1, (), (), True), (None, (), (), True),
], ids=["every commenter is known", "the one that may lack some is closed", "one that may lack some is open", "an older read", "not read yet"])
async def test_a_named_person_is_at_least_in_the_same_cases_folded_and_not(
        stamp: int | None, marked: tuple[str, ...], open_ones: tuple[str, ...], at_least: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(commenters, "COMMENTER_WRITERS", frozenset(Connectors))
    asker = context(w.ADMIN)
    asker = replace(asker, app_types=dict.fromkeys({*asker.app_level_app_ids, *asker.record_level_app_ids, *asker.app_names}, Connectors.JIRA.value))
    query = RecordQuery.model_validate({"where": [{"person": {"ids": ["u1"]}}], "limit": 0})
    said = [await run_record_query(Commented(stamp=stamp, marked=marked, open_ones=open_ones), asker, query, folded=folded) for folded in (True, False)]
    assert [r.matched_ids is None for r in said] == [True, False]
    assert [policy.COMMENTERS_NOT_ALL_READ in r.not_exact for r in said] == [at_least] * 2
    assert ordered(said[0].model_dump(mode="json")) == ordered(said[1].model_dump(mode="json"))


class Chats(Many):
    """Their source has not said yet that every author is known."""

    async def get_chat_author_stamps(self, org_id: str, app_ids: list[str]) -> dict[str, int | None]:
        return dict.fromkeys(app_ids)

    async def get_record_query_rows(self, org_id: str, **asked: Any) -> list[Row]:  # noqa: ANN401
        return [{**r, "indexingStatus": "COMPLETED"} for r in await super().get_record_query_rows(org_id, **asked)]


_BY_U1 = {"person": {"role": "author", "ids": ["u1"]}}


@pytest.mark.parametrize("unread", ["said by the store", "an app to be read one by one, which is not read", "the same app, read", "nothing"])
@pytest.mark.parametrize(("asked", "authors"), [
    ({}, None), ({"group_by": {"field": "priority"}}, None), ({"where": [_BY_U1]}, policy.CHAT_AUTHORS_NOT_ALL_READ),
    ({"group_by": {"person_role": "author"}}, policy.CHAT_AUTHORS_NOT_ALL_READ), ({"where": [{"not": _BY_U1}]}, policy.CHAT_AUTHORS_NOT_ALL_READ_NO_BOUND),
], ids=["all", "by priority", "written by", "by author", "not written by"])
async def test_a_source_left_out_is_said_in_the_same_words_folded_and_not(asked: dict[str, Any], authors: str | None, unread: str) -> None:
    """And where the number may be too high already, neither way calls it a least number because of a source that is missing."""
    asker = context(w.ADMIN)
    asker = replace(asker, app_types=dict.fromkeys(asker.app_ids, Connectors.SLACK_WORKSPACE.value))
    if unread == "said by the store":
        asker = replace(asker, left_out=True)
    elif unread != "nothing":
        asker = replace(asker, by_record_app_ids=frozenset({"apart"}))
        asker = asker.reading_by_record() if unread == "the same app, read" else asker
    query = RecordQuery.model_validate({**asked, "limit": 0})
    said = [await run_record_query(Chats(3), asker, query, folded=folded) for folded in (True, False)]
    assert [r.matched_ids is None for r in said] == [True, False]
    assert ordered(said[0].model_dump(mode="json")) == ordered(said[1].model_dump(mode="json"))
    missing = unread not in ("the same app, read", "nothing")
    line = policy.SOURCES_LEFT_OUT_NO_BOUND if authors in policy.NO_LOWER_BOUND else policy.SOURCES_LEFT_OUT
    for r in said:
        assert r.not_exact == [*([authors] if authors else []), *([line] if missing else [])]
        assert (r.sources_left_out, r.checked_all, r.rest_checked) == (missing, not missing, missing)
        assert not missing or r.other_groups_at_least is ("group_by" in asked)


class Assigned(Many):
    """Each ticket has somebody, who holds it."""

    async def get_record_query_rows(self, org_id: str, **asked: Any) -> list[Row]:  # noqa: ANN401
        return [{**r, "indexingStatus": "COMPLETED", "people": PEOPLE[:1], "assigneeStated": True} for r in await super().get_record_query_rows(org_id, **asked)]


@pytest.mark.parametrize("asked", [{"group_by": {"person_role": "assignee"}}, {"where": [{"person": {"role": "assignee", "ids": ["u1"]}}]}])
async def test_a_request_that_may_not_see_people_is_told_of_none_either_way(asked: dict[str, Any]) -> None:
    query = RecordQuery.model_validate({**asked, "limit": 0})
    hidden, seen = [[await run_record_query(Assigned(3), context(w.ADMIN), query, people_and_companies=known, folded=folded) for folded in (True, False)]
                    for known in (False, True)]
    for folded, whole in (hidden, seen):
        assert (folded.matched_ids is None, whole.matched_ids is None) == (True, False)
        assert ordered(folded.model_dump(mode="json")) == ordered(whole.model_dump(mode="json"))
    assert "Ada" not in hidden[0].model_dump_json()
    assert ("Ada" in seen[0].model_dump_json()) == ("group_by" in asked)
    assert hidden[0].model_dump_json() != seen[0].model_dump_json()


async def test_the_store_has_the_time_that_is_left_to_count(monkeypatch: pytest.MonkeyPatch) -> None:
    now, given = [100.0], []
    monkeypatch.setattr(clock, "monotonic", lambda: now[0])

    class Slow(Many):
        async def count_record_query_rows(self, *args: Any, timeout_seconds: float | None = None, **kw: Any) -> Any:  # noqa: ANN401
            given.append(timeout_seconds)
            now[0] += 3
            return await super().count_record_query_rows(*args, **kw)

    result = await counted(Slow(1300), deadline_seconds=5.0)
    assert given == [5.0 + engine._SERVER_GRACE_SECONDS, 2.0 + engine._SERVER_GRACE_SECONDS]  # and no third window
    assert (result.total, result.stopped, result.checked_all) == (1000, "incomplete", False)


async def test_the_closing_line_says_how_many_records_there_were(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("INFO"):
        await counted(Many(1300))
    logged_line(caplog.records, logging.INFO, "admitted=1300 total=1300")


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


# --- a value that the store was not asked for ---------------------------------------------------------------------------------

@pytest.fixture
def forgotten(monkeypatch: pytest.MonkeyPatch) -> None:
    """``row_fields`` as if nobody had told it that a ticket's priority is judged."""
    def without(query: RecordQuery, **known: bool) -> RowFields:
        fields = row_fields(query, **known)
        return replace(fields, sections={**fields.sections, "ticket": tuple(p for p in fields.sections["ticket"] if p[0] != "priority")})
    monkeypatch.setattr(engine, "row_fields", without)


@pytest.mark.usefixtures("forgotten")
async def test_a_question_that_meets_a_value_not_asked_for_is_read_record_by_record(caplog: pytest.LogCaptureFixture) -> None:
    store = Many(1300)
    result = await counted(store)
    assert (result.total, [(g.key, g.count) for g in result.groups], result.checked_all) == (1300, [("HIGH", 650), ("LOW", 650)], True)
    assert len(result.matched_ids) == 1300  # and says that these are known
    assert result.not_asked is None
    line = logged_line(caplog.records, logging.WARNING, "record_query.counted_one_by_one")
    said = log_record_fields(line)
    assert said["field"] == "priority"
    assert_not_logged(caplog.records, "HIGH", "LOW", "r0")


@pytest.mark.usefixtures("forgotten")
async def test_where_no_line_may_tell_how_much_was_read_the_caller_is_told_what_was_not_asked_for(caplog: pytest.LogCaptureFixture) -> None:
    result = await counted(Many(3), closing_line=False)
    assert (result.total, result.not_asked) == (3, "priority")
    assert_event_absent(caplog.records, "record_query.counted_one_by_one")


async def test_a_question_that_asked_for_all_it_needs_is_counted_once(caplog: pytest.LogCaptureFixture) -> None:
    result = await counted(Many(3), closing_line=False)
    assert (result.matched_ids, result.not_asked) == (None, None)
    assert_event_absent(caplog.records, "record_query.counted_one_by_one")


async def test_the_second_reading_has_the_time_that_is_left(monkeypatch: pytest.MonkeyPatch) -> None:
    now, asked = [100.0], []
    monkeypatch.setattr(clock, "monotonic", lambda: now[0])

    async def run(*, folded: bool, deadline_seconds: float) -> engine.RecordQueryResult:
        asked.append((folded, deadline_seconds))
        now[0] += 3
        if folded:
            raise NotAsked("priority")
        return engine.RecordQueryResult(total=1)

    either = engine._else_record_by_record(run)
    for given, left in ((5.0, 2.0), (2.0, 0.0)):
        asked.clear()
        await either(folded=True, deadline_seconds=given)
        assert asked == [(True, given), (False, left)]


async def test_a_second_reading_that_fails_too_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    store = Many(3)

    async def down(*_: Any, **__: Any) -> list[Row]:  # noqa: ANN401
        raise ConnectionError

    async def odd(*_: Any, **__: Any) -> None:  # noqa: ANN401
        raise NotAsked("priority")

    monkeypatch.setattr(engine, "_counted", odd)
    monkeypatch.setattr(store, "get_record_query_rows", down)
    with pytest.raises(engine.EntityAccessError):
        await counted(store)
