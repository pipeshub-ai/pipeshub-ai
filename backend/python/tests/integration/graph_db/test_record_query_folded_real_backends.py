"""``count_record_query_rows`` on Neo4j 5.26 and PostgreSQL 17 and 18, the stores that have a statement for it: it says of the admitted records what their rows say, each
combination once with its count; values that a tile can tell apart are never one; and the plan is the one it was written for.

Started as ``test_record_query_real_backends.py`` is, whose records it reads.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames as C
from app.config.constants.arangodb import (
    Connectors,
    OriginTypes,
    ProgressStatus,
    RecordRelations,
)
from app.connectors.core.base.data_processor import commenters
from app.connectors.core.base.data_processor.chat_authors import (
    CHAT_AUTHORS_VERSION,
    CHAT_AUTHORS_VERSION_FIELD,
)
from app.models.entities import (
    FileRecord,
    MessageRecord,
    PullRequestRecord,
    RecordGroup,
    RecordGroupType,
    RecordType,
    TicketRecord,
    WebpageRecord,
)
from app.models.page_labels import PAGE_LABELS_FRESH_MS
from app.modules.retrieval import carried_fields
from app.modules.retrieval.entity_permissions import _MINT, AdmittedIds
from app.modules.retrieval.record_fields import ROW_NODES
from app.modules.retrieval.record_query import policy
from app.modules.retrieval.record_query.engine import run_record_query
from app.modules.retrieval.record_query.folded import (
    RowFields,
    _typed,
    fold_rows,
    folds,
    row_fields,
)
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_query.pushdown import Pushdown, pushdown
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.utils import clock
from tests.integration.graph_db.test_record_query_real_backends import (
    _MAIL_FIELDS,
    SPECS,
    WORK_SPECS,
    Graph,
    _add_to_jira,
    _commenter_edges,
    _context,
    _operators,
    _seed_mail_fields,
    _writer_context,
    seeded,  # noqa: F401 - the fixture
)
from tests.unit.modules.retrieval.test_record_query_folded import (
    STORED,
    answered,
    ordered,
    queries,
)

if TYPE_CHECKING:
    from app.modules.retrieval.record_query.evaluate import Row

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]
every_store = pytest.mark.parametrize("seeded", ["neo4j", "postgres"], indirect=True)


def admitted(g: Graph, ids: list[str]) -> AdmittedIds:
    return AdmittedIds(g.org, g.rid("nobody"), tuple(ids), _MINT)


def as_counts(found: list[tuple[Row, int]]) -> Counter[Any]:
    out: Counter[Any] = Counter()
    for row, n in found:
        out[_typed(row)] += n
    return out


async def counted(g: Graph, query: RecordQuery, fields: RowFields, ids: list[str]) -> list[tuple[Row, int]]:
    return await g.graph.count_record_query_rows(g.org, admitted=admitted(g, ids), pushdown=pushdown(query), fields=fields)


DAY = 86_400_000
# A pull request of each source as a row shows it: no two of its values alike, so that one read in the place of another is seen.
PULLS: dict[str, tuple[Connectors, dict[str, Any]]] = {
    "pull-merged": (Connectors.GITHUB_TEAMS, {"status": "MERGED", "stateCategory": "done", "labels": ["Bug", "web"], "milestone": "v2.0", "closedAt": 40 * DAY, "mergedAt": 75 * DAY}),
    "pull-open": (Connectors.GITHUB_TEAMS, {"status": "OPEN", "stateCategory": "open", "labels": [], "milestone": None, "closedAt": None, "mergedAt": None}),
    "request-merged": (Connectors.GITLAB, {"status": "merged", "stateCategory": "done", "labels": ["bug"], "milestone": None, "closedAt": None, "mergedAt": 100 * DAY}),
    "request-closed": (Connectors.GITLAB, {"status": "closed", "stateCategory": "cancelled", "labels": [], "milestone": None, "closedAt": 130 * DAY, "mergedAt": None}),
}


async def _seed_pulls_and_a_folder(g: Graph) -> list[str]:
    def base(name: str, connector: Connectors) -> dict[str, Any]:
        return {"id": g.rid(name), "org_id": g.org, "external_record_id": name, "record_name": name, "origin": OriginTypes.CONNECTOR, "connector_name": connector,
                "connector_id": g.app(Connectors.JIRA), "version": 1, "source_created_at": DAY, "source_updated_at": DAY, "indexing_status": ProgressStatus.COMPLETED.value}

    made = [PullRequestRecord(**base(name, connector), record_type=RecordType.PULL_REQUEST, status=held["status"], state_category=held["stateCategory"], labels=held["labels"],
                              milestone=held["milestone"], closed_at=held["closedAt"], merged_at=held["mergedAt"]) for name, (connector, held) in PULLS.items()]
    await g.graph.batch_upsert_records([*made, FileRecord(**base("folder", Connectors.GOOGLE_DRIVE), record_type=RecordType.FILE, is_file=False, extension="pdf", size_in_bytes=5)])
    return [*PULLS, "folder"]


# Chat records: the channel each is in, by its name below (None: in none), and whether it is part of a thread (None: not stored).
CHANNELS: dict[str, dict[str, str]] = {"partners": {"channel_type": "PUBLIC", "channel_sharing": "EXTERNAL"}, "two": {"channel_type": "DM", "channel_sharing": "NONE"},
                                       "older": {}, "theirs": {"channel_type": "PRIVATE", "channel_sharing": "ORG"}}
CHATS: dict[str, tuple[str | None, bool | None]] = {
    "c-reply": ("partners", True), "c-top": ("partners", False), "c-two": ("two", False), "c-older": ("older", None), "c-theirs": ("theirs", True), "c-none": (None, None)}
# What is stored of their files, links and edits (None: not stored), and the file stored with each: one that is there, one that was deleted, or none.
FLAGS: dict[str, dict[str, bool | None]] = {
    "c-reply": {"hasAttachments": True, "hasLinks": False, "hasEdits": True}, "c-top": {"hasAttachments": False, "hasLinks": True, "hasEdits": None},
    "c-two": {"hasAttachments": None, "hasLinks": True, "hasEdits": False}, "c-older": {"hasAttachments": None, "hasLinks": None, "hasEdits": None},
    "c-theirs": {"hasAttachments": None, "hasLinks": False, "hasEdits": None}, "c-none": {"hasAttachments": None, "hasLinks": None, "hasEdits": None}}
# Who posted each, and the apps that did; of the others nothing is stored.
WRITERS: dict[str, dict[str, Any]] = {
    "c-reply": {"writerKind": "MIXED", "appIds": ["A1", "A2"], "appNames": ["Deploys", "Alerts"]}, "c-top": {"writerKind": "HUMAN", "appIds": [], "appNames": []},
    "c-two": {"writerKind": "APP", "appIds": None, "appNames": None}}
NOT_TOLD = {"writerKind": None, "appIds": None, "appNames": None}
ATTACHED = {"c-top": "live", "c-two": "live", "c-older": "deleted"}


async def _seed_chats(g: Graph) -> list[str]:
    """Those, and a file sent in a channel. The channel "theirs" is another organization's: no record of ours reads it."""
    def channel(name: str, org: str) -> RecordGroup:
        return RecordGroup(id=g.gid(name), org_id=org, name=name, external_group_id=name, connector_name=Connectors.SLACK_WORKSPACE, connector_id=g.app(Connectors.JIRA),
                           group_type=RecordGroupType.SLACK_CHANNEL, **CHANNELS[name])

    def base(name: str, kind: RecordType, root: str | None) -> dict[str, Any]:
        return {"id": g.rid(name), "org_id": g.org, "external_record_id": name, "record_name": name, "record_type": kind, "origin": OriginTypes.CONNECTOR,
                "connector_name": Connectors.SLACK_WORKSPACE, "connector_id": g.app(Connectors.JIRA), "version": 1, "source_created_at": DAY, "source_updated_at": DAY,
                "record_group_id": g.gid("jira"), "root_record_group_id": root and g.gid(root),
                "indexing_status": ProgressStatus.COMPLETED.value, "extraction_status": ProgressStatus.COMPLETED.value}

    await g.graph.batch_upsert_record_groups([channel(name, g.org) for name in CHANNELS if name != "theirs"])
    await g.of(g.other).batch_upsert_record_groups([channel("theirs", g.other)])
    def flags(name: str) -> dict[str, Any]:
        held = {"in_thread": CHATS[name][1], **{field: FLAGS[name][prop] for field, prop in (("has_attachments", "hasAttachments"), ("has_links", "hasLinks"), ("has_edits", "hasEdits"))}}
        wrote = WRITERS.get(name, NOT_TOLD)
        held |= {"writer_kind": wrote["writerKind"], "app_ids": wrote["appIds"], "app_names": wrote["appNames"]}
        return {field: value for field, value in held.items() if value is not None}

    chats = [MessageRecord(**base(name, RecordType.MESSAGE, root), **flags(name)) for name, (root, _) in CHATS.items()]
    await _add_to_jira(g, [*chats, FileRecord(**base("c-file", RecordType.FILE, "partners"), is_file=True, extension="pdf")], {*CHATS, "c-file"})
    await g.graph.batch_upsert_records([FileRecord(**base(f"{name}-sent", RecordType.FILE, None), is_file=True, extension="pdf") for name in ATTACHED])
    for name, state in ATTACHED.items():
        await g.graph.create_record_relation(g.rid(name), g.rid(f"{name}-sent"), RecordRelations.ATTACHMENT.value)
        if state == "deleted":
            await g.graph.batch_update_nodes([{"id": g.rid(f"{name}-sent"), "isDeleted": True}], C.RECORDS.value)
    return [*CHATS, "c-file"]


# Pages of a source: the labels of each and how many days ago they were read (None: nothing is stored). Two were read too long ago, at one time.
PAGES: dict[str, tuple[list[str], int] | None] = {
    "w-two": (["ops", "Release"], 1), "w-post": (["ops"], 2), "w-none": ([], 1), "w-stale": (["ops"], 32), "w-stale-too": (["ops"], 32), "w-unread": None}


async def _seed_pages(g: Graph) -> dict[str, dict[str, Any]]:
    """What the row of each is to say of its own node."""
    now = clock.now_ms()
    assert PAGE_LABELS_FRESH_MS == 30 * DAY
    base = {"org_id": g.org, "origin": OriginTypes.CONNECTOR, "connector_name": Connectors.CONFLUENCE, "connector_id": g.app(Connectors.JIRA), "version": 1, "source_created_at": DAY,
            "source_updated_at": DAY, "record_group_id": g.gid("jira"), "indexing_status": ProgressStatus.COMPLETED.value, "extraction_status": ProgressStatus.COMPLETED.value}
    await _add_to_jira(g, [WebpageRecord(**base, id=g.rid(name), external_record_id=name, record_name=name, record_type=RecordType.CONFLUENCE_BLOGPOST if name == "w-post" else RecordType.CONFLUENCE_PAGE)
                           for name in PAGES], set(PAGES))
    held = {name: {"labels": said[0], "labelsReadAt": now - said[1] * DAY} for name, said in PAGES.items() if said}
    await g.graph.batch_upsert_nodes([{"id": g.rid(name), "orgId": g.org, **said} for name, said in held.items()], C.WEBPAGES.value)
    return {**held, "w-unread": {"labels": None, "labelsReadAt": None}}


@every_store
@pytest.mark.parametrize("stored", [True, False])
async def test_a_question_about_labels_gets_one_answer_folded_and_not(seeded: Graph, stored: bool, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    """A page's labels are on a node of its own, with the time they were read. Once its source stores them they are counted from there, with what the
    answer says of their age; until then no page has any. Either way the store counts: the question is not read record by record."""
    g = seeded
    await _seed_pages(g)
    monkeypatch.setattr(carried_fields, "PAGE_LABEL_CONNECTORS", frozenset({Connectors.CONFLUENCE.value} if stored else ()))
    ops = {"field": "labels", "in": ["OPS"]}
    pages = {"field": "record_type", "in": [RecordType.CONFLUENCE_PAGE.value, RecordType.CONFLUENCE_BLOGPOST.value]}
    for asked, total in (({"where": [ops]}, 2), ({"where": [{"not": ops}, pages]}, 1), ({"where": [{"field": "labels", "missing": True}, pages]}, 1),
                         ({"group_by": {"field": "labels"}, "where": [pages]}, 6), ({"where": [ops], "group_by": {"field": "record_type"}}, 2)):
        query = RecordQuery.model_validate({**asked, "limit": 0})
        said = []
        for folded in (True, False):
            result = await run_record_query(g.graph, _context(g), query, folded=folded, window=4)
            assert (result.matched_ids is None, result.checked_all) == (folded, True), asked
            said.append(ordered(result.model_dump(exclude={"not_classified"})))
        assert said[0] == said[1], asked
        if stored:
            assert said[0]["total"] == total, asked
            # The two of one time are one combination, and two pages.
            assert policy.PAGE_LABELS_NOT_KNOWN.format(count=3) in said[0]["notes"], asked
        else:
            assert not [note for note in said[0]["notes"] if "label" in note], asked
        if "group_by" in asked and asked["where"] == [pages]:
            assert {group["label"]: group["count"] for group in said[0]["groups"]} == ({"ops": 2, "Release": 1} if stored else {})


@every_store
@pytest.mark.parametrize("pages", [True, False])
async def test_the_counts_say_what_the_rows_say_for_every_field(seeded: Graph, pages: bool, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    """``pages``: whether a source stores the labels of its pages."""
    g = seeded
    monkeypatch.setattr(carried_fields, "PAGE_LABEL_CONNECTORS", frozenset({Connectors.CONFLUENCE.value} if pages else ()))
    labelled = await _seed_pages(g)
    await _seed_mail_fields(g)  # drafts, a list as long as a writer keeps, a mail without its fields, and one of a source that answers none
    ids = [g.rid(name) for name in [*SPECS, *WORK_SPECS, *_MAIL_FIELDS, *await _seed_pulls_and_a_folder(g), *await _seed_chats(g), *PAGES]]
    rows = await g.graph.get_record_query_rows(g.org, admitted=admitted(g, ids), pushdown=Pushdown())
    assert 5 < len(rows) < len(ids)  # a deleted one and one of another organization are named too, and counted nowhere
    # The rows and their count take the names of the properties from one table: that these are the right ones is said here.
    by_id = {str(row["_key"]).removeprefix(f"{g.org}-"): row for row in rows}
    assert {name: by_id[name]["pullRequest"] for name in PULLS} == {name: held for name, (_, held) in PULLS.items()}
    # A part of a row that the table does not name would be read by a question and not asked for by its count.
    assert {part for row in rows for part, held in row.items() if isinstance(held, dict)} == set(ROW_NODES) <= set(rows[0])
    assert {name: by_id[name]["webpage"] for name in PAGES} == labelled
    assert by_id["p1"]["project"] == WORK_SPECS["p1"].project
    assert by_id["w1"]["ticket"] == WORK_SPECS["w1"].ticket
    assert by_id["d1"]["deal"] == SPECS["d1"].deal
    assert (by_id["m-ann"]["mail"]["subject"], by_id["folder"]["file"]["isFile"]) == ("About m-ann", False)
    for name, (root, in_thread) in CHATS.items():
        kind = CHANNELS[root] if root and root != "theirs" else {}
        held = by_id[name]["channel"] or {}
        assert (held.get("channelType"), held.get("channelSharing")) == (kind.get("channel_type"), kind.get("channel_sharing")), name
        assert by_id[name]["message"] == {"inThread": in_thread, **FLAGS[name], **WRITERS.get(name, NOT_TOLD)}, name
        assert by_id[name]["attachedFile"] is (ATTACHED.get(name) == "live"), name
    for name in STORED:
        for query in queries(name):
            fields = row_fields(query)
            found = await counted(g, query, fields, [*ids, *ids[:3]])
            assert as_counts(found) == as_counts(fold_rows(rows, fields)), (name, query)
            classes = [fields.asked_row(row, times) for row, times in found]
            assert ordered(answered(query, classes, named=False)) == ordered(answered(query, rows, named=True)), (name, query)


@every_store
@pytest.mark.parametrize("asked", [
    {"where": [{"person": {"role": "assignee", "ids": ["me"]}}]}, {"where": [{"not": {"person": {"ids": ["me"]}}}]},
    {"group_by": {"person_role": "assignee"}}, {"group_by": {"by_person": True}}, {"group_by": {"person_role": "reporter"}, "top": 2},
    {"where": [{"person": {"role": "commenter", "ids": ["me"]}}]}, {"group_by": {"person_role": "commenter"}},
    {"group_by": {"field": "state_category"}}, {"group_by": {"month": "created"}}, {"aggregate": {"op": "sum", "field": "amount"}},
])
async def test_a_whole_question_gets_one_answer_folded_and_not(seeded: Graph, asked: dict[str, Any]) -> None:  # noqa: F811
    g = seeded
    query = RecordQuery.model_validate({**asked, "limit": 0})
    assert folds(query)
    # Of one ticket every commenter is linked. Another counted three, and one of them is of another organization.
    for name, people in (("t1", ["ann"]), ("t4", ["ann", "pete", "zed"])):
        await g.graph.batch_create_entity_relations(_commenter_edges(g, name, *people))
        await g.graph.batch_update_nodes([{"id": g.rid(name), "commenterCount": len(people)}], C.RECORDS.value)
    said = []
    for folded in (True, False):
        result = await run_record_query(g.graph, _context(g), query, people_and_companies=True, folded=folded, window=4)
        assert (result.matched_ids is None) is folded
        said.append(ordered(result.model_dump(exclude={"not_classified"})))
    assert said[0] == said[1]
    assert said[0]["total"]


@every_store
@pytest.mark.parametrize(("name", "groups", "not_known"), [
    ("channel_type", {"PUBLIC": 2, "DM": 1}, 3), ("shared_channel", {"EXTERNAL": 2, "NONE": 1}, 3), ("in_thread", {"TRUE": 2, "FALSE": 2}, 2),
    ("has_file", {"TRUE": 2, "FALSE": 1}, 3), ("has_link", {"TRUE": 2, "FALSE": 2}, 2), ("edited", {"TRUE": 1, "FALSE": 1}, 4)])
async def test_a_question_about_chat_gets_one_answer_folded_and_not(seeded: Graph, name: str, groups: dict[str, int], not_known: int) -> None:  # noqa: F811
    """A channel of another organization is not known, as one is that was stored before its kind was; the file sent in a channel is in no group.
    A record that says nothing of its files has one when a file that is not deleted is stored with it; one that says it has none has none."""
    g = seeded
    await _seed_chats(g)
    first, *_ = groups
    for asked in ({"group_by": {"field": name}}, {"where": [{"field": name, "in": [first]}]}, {"where": [{"not": {"field": name, "in": [first]}}]},
                  {"where": [{"field": name, "missing": True}]},
                  # With what else no property of the record holds, so that one read in the place of the other is seen.
                  {"where": [{"field": name, "in": [first]}], "group_by": {"person_role": "assignee"}},
                  {"where": [{"field": name, "in": [first]}], "group_by": {"person_role": "commenter"}}):
        query = RecordQuery.model_validate({**asked, "limit": 0})
        said = []
        for folded in (True, False):
            result = await run_record_query(g.graph, _context(g), query, folded=folded, window=3)
            assert (result.matched_ids is None, result.checked_all) == (folded, True)
            said.append(ordered(result.model_dump(exclude={"not_classified"})))
        assert said[0] == said[1], asked
        if "where" not in asked:
            assert {group["label"]: group["count"] for group in said[0]["groups"]} == groups
            assert sum(line["count"] for line in said[0]["unassigned"]) == not_known
        elif "in" in asked["where"][0]:
            assert (said[0]["total"], said[0]["unknown"]) == (groups[first], {name: not_known})


@every_store
async def test_a_named_person_is_at_least_in_the_same_cases_folded_and_not(seeded: Graph, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    """While a record the reader can open may lack a commenter; one they cannot open changes nothing."""
    g = seeded
    apps = [g.app(Connectors.ZENDESK), g.app(Connectors.JIRA)]
    monkeypatch.setattr(commenters, "COMMENTER_WRITERS", frozenset({Connectors.ZENDESK, Connectors.JIRA}))
    await g.graph.batch_update_nodes([{"id": app, "commentersBackfilled": commenters.COMMENTERS_BACKFILL_VERSION} for app in apps], C.APPS.value)
    query = RecordQuery.model_validate({"where": [{"person": {"ids": [g.nid("bob")]}}], "limit": 0})
    for marks, at_least in (({}, True), ({"t1": False, "t3": False, "t4": False, "t5": False}, False), ({"t2": True}, False), ({"t4": True}, True)):
        if marks:
            await g.graph.batch_update_nodes([{"id": g.rid(name), "commentersPartial": mark} for name, mark in marks.items()], C.RECORDS.value)
        said = [await run_record_query(g.graph, _writer_context(g), query, people_and_companies=True, folded=folded, window=4) for folded in (True, False)]
        assert [r.matched_ids is None for r in said] == [True, False]
        assert [r.not_exact for r in said] == [[policy.COMMENTERS_NOT_ALL_READ] if at_least else []] * 2, marks
        assert ordered(said[0].model_dump(exclude={"not_classified"})) == ordered(said[1].model_dump(exclude={"not_classified"})), marks


NOT_BY_ME = {"not": {"person": {"role": "commenter", "ids": ["me"]}}}


@every_store
@pytest.mark.parametrize("asked", [
    {"where": [NOT_BY_ME]}, {"group_by": {"person_role": "commenter"}},
    {"where": [NOT_BY_ME], "group_by": {"person_role": "assignee"}}, {"where": [NOT_BY_ME], "group_by": {"by_person": True}},
])
async def test_a_commenter_of_another_organization_is_not_one_that_is_known(seeded: Graph, asked: dict[str, Any]) -> None:  # noqa: F811
    """Three people commented on one ticket and two of them are known, so nobody can say that I did not. On the other both are known.

    With the assignee asked for too, a count holds both facts, and one read in the place of the other is seen: the two tickets differ in them."""
    g = seeded
    for name, people in (("t3", ("bob", "pete", "zed")), ("t4", ("bob", "pete"))):
        await g.graph.batch_create_entity_relations(_commenter_edges(g, name, *people))
        await g.graph.batch_update_nodes([{"id": g.rid(name), "commenterCount": len(people)}], C.RECORDS.value)
    query = RecordQuery.model_validate({**asked, "limit": 0})
    rows = await g.graph.get_record_query_rows(g.org, admitted=admitted(g, [g.rid("t3"), g.rid("t4")]), pushdown=pushdown(query))
    assert {r["_key"]: r["commenterEdges"] for r in rows} == {g.rid("t3"): 2, g.rid("t4"): 2}
    said = [ordered((await run_record_query(g.graph, _context(g), query, people_and_companies=True, folded=folded, window=4))
                    .model_dump(exclude={"not_classified"})) for folded in (True, False)]
    assert said[0] == said[1]
    assert said[0]["total"]


@every_store
async def test_the_counts_say_as_the_rows_whether_an_assignee_is_named(seeded: Graph) -> None:  # noqa: F811
    """A ticket and a pull request that name one, by a name, an address or a source id, one that names nobody, and records that cannot."""
    g = seeded
    ticket = {"login": {"assignee": "Lee"}, "mail": {"assignee_email": "lee@example.test"}, "source": {"assignee_source_id": ["7"]}, "none": {}, "blank": {"assignee": ""}}
    pull = {"login": {"assignee": ["lee"]}, "mail": {"assignee_email": ["lee@example.test"]}, "none": {}, "blank": {"assignee": []}}
    base = {"org_id": g.org, "origin": OriginTypes.CONNECTOR, "connector_name": Connectors.JIRA, "connector_id": g.app(Connectors.JIRA), "version": 1}
    made = [TicketRecord(**base, id=g.rid(f"named-{k}"), external_record_id=f"t-{k}", record_name=k, record_type=RecordType.TICKET, **who) for k, who in ticket.items()]
    made += [PullRequestRecord(**base, id=g.rid(f"pulled-{k}"), external_record_id=f"p-{k}", record_name=k, record_type=RecordType.PULL_REQUEST, **who) for k, who in pull.items()]
    await g.graph.batch_upsert_records(made)
    ids = [*(r.id for r in made), *(g.rid(name) for name in SPECS)]
    for by in ({"person_role": "assignee"}, {"by_person": True}):
        query = RecordQuery.model_validate({"group_by": by, "limit": 0})
        fields = row_fields(query)
        rows = await g.graph.get_record_query_rows(g.org, admitted=admitted(g, ids), pushdown=pushdown(query))
        assert Counter(r["assigneeStated"] for r in rows if r["_key"] in {m.id for m in made}) == {True: 5, False: 4}
        assert None in {r["assigneeStated"] for r in rows}
        found = await counted(g, query, fields, ids)
        assert sum((Counter({row["assigneeStated"]: n}) for row, n in found), Counter()) == Counter(r["assigneeStated"] for r in rows)
        said = [ordered(answered(query, read, named=named)) for read, named in (([fields.asked_row(row, n) for row, n in found], False), (rows, True))]
        assert said[0] == said[1]
        assert next(u["count"] for u in said[0]["unassigned"] if u["key"] == "named_only") == 5


@every_store
async def test_a_question_about_authors_says_the_same_folded_before_and_after_the_older_chats_are_read(seeded: Graph) -> None:  # noqa: F811
    """Until the authors of a source's older chats are copied and every chat says whether one is missing, both ways of counting say so; after it,
    neither does, and both count the authors. A chat that says one is missing brings it back, or leaves the groups open."""
    g = seeded
    app, ann = g.rid("app-chat"), g.nid("ann")
    await g.graph.batch_upsert_nodes([{"id": app, "orgId": g.org, "name": "Chat", "type": Connectors.SLACK_WORKSPACE.value, "appGroup": "Slack", "scope": "team", "isActive": True,
                                       "createdAtTimestamp": 1, "updatedAtTimestamp": 1}], C.APPS.value)
    await g.graph.batch_create_edges([{"from_id": ann, "from_collection": C.USERS.value, "to_id": app, "to_collection": C.APPS.value, "createdAtTimestamp": 1, "syncState": "COMPLETED",
                                       "lastSyncUpdate": 1}], C.USER_APP_RELATION.value)
    chats = [MessageRecord(id=g.rid(n), org_id=g.org, record_name=n, record_type=RecordType.MESSAGE, external_record_id=n, version=1, origin=OriginTypes.CONNECTOR,
                           connector_name=Connectors.SLACK_WORKSPACE, connector_id=app, indexing_status=ProgressStatus.COMPLETED.value) for n in ("chat-old", "chat-new", "chat-nobody")]
    await g.graph.batch_upsert_records(chats)
    await g.graph.batch_create_edges([{"from_id": ann, "from_collection": C.USERS.value, "to_id": r.id, "to_collection": C.RECORDS.value, "createdAtTimestamp": 1, "type": "USER",
                                       "role": "READER"} for r in chats], C.PERMISSION.value)
    user = f"{C.USERS.value}/{ann}"
    await g.graph.batch_create_entity_relations([
        {"_from": user, "_to": f"{C.RECORDS.value}/{g.rid('chat-old')}", "edgeType": "INVOLVED_IN", "createdAtTimestamp": 1, "updatedAtTimestamp": 1},
        {"_from": f"{C.RECORDS.value}/{g.rid('chat-new')}", "_to": user, "edgeType": "AUTHORED_BY", "createdAtTimestamp": 1, "updatedAtTimestamp": 1}])
    context = replace(_context(g), record_level_app_ids=frozenset([app]), app_types={app: Connectors.SLACK_WORKSPACE.value})
    by_ann = {"person": {"role": "author", "ids": ["me"]}}
    at_least, no_bound = [policy.CHAT_AUTHORS_NOT_ALL_READ], [policy.CHAT_AUTHORS_NOT_ALL_READ_NO_BOUND]

    async def told(asked: dict[str, Any]) -> tuple[int, list[str], bool]:
        query = RecordQuery.model_validate({**asked, "limit": 0})
        assert folds(query)
        each = [await run_record_query(g.graph, context, query, people_and_companies=True, folded=folded, window=2) for folded in (True, False)]
        assert each[0].matched_ids is None
        assert each[1].matched_ids is not None
        folded, whole = (ordered(r.model_dump(exclude={"not_classified"})) for r in each)
        assert folded == whole
        # With a source left out both say so, and call the number a least one only where it is that without it too.
        line = policy.SOURCES_LEFT_OUT if policy.NO_LOWER_BOUND.isdisjoint(each[0].not_exact) else policy.SOURCES_LEFT_OUT_NO_BOUND
        for way in (True, False):
            left = await run_record_query(g.graph, replace(context, left_out=True), query, people_and_companies=True, folded=way, window=2)
            assert (left.matched_ids is None, left.total, left.sources_left_out, left.not_exact) == (way, each[0].total, True, [*each[0].not_exact, line])
            assert left.other_groups_at_least is (query.group_by is not None)
        return each[0].total, each[0].not_exact, each[0].other_groups_at_least

    async def marked(**marks: bool) -> None:
        await g.graph.batch_update_nodes([{"id": g.rid(f"chat-{name}"), "authorsPartial": mark} for name, mark in marks.items()], C.RECORDS.value)

    asked = ({"where": [by_ann]}, {"where": [{"not": by_ann}]}, {"group_by": {"person_role": "author"}}, {"where": [{"person": {"role": "involved", "ids": ["me"]}}]})
    assert [await told(a) for a in asked] == [(1, at_least, False), (2, no_bound, False), (3, at_least, True), (1, [], False)]
    while not await g.graph.backfill_chat_authors(g.org, app):
        pass
    assert [await told(a) for a in asked] == [(2, at_least, False), (1, no_bound, False), (3, at_least, True), (1, [], False)]
    await marked(old=False, new=False, nobody=False)
    assert not await g.graph.chat_records_unmarked(g.org, app)
    await g.graph.batch_update_nodes([{"id": app, CHAT_AUTHORS_VERSION_FIELD: CHAT_AUTHORS_VERSION}], C.APPS.value)
    assert [await told(a) for a in asked] == [(2, [], False), (1, [], False), (3, [], False), (1, [], False)]
    await marked(new=True)
    assert [await told(a) for a in asked] == [(2, at_least, False), (1, no_bound, False), (3, [], True), (1, [], False)]


# What a source can hold, two by two: letter case, blanks, composed and decomposed letters, a ligature, characters nobody sees.
TEXTS = [("Open", "open"), ("a", "a "), ("caf\u00e9", "cafe\u0301"), ("\ufb01", "fi"), ("ab", "a\u200bb"), ("ab", "a\u00adb"), ("a", "a\u0001"),
         ("A", "\uff21"), ("1", "1.0"), ("", " "), ("true", "True")]
LISTS = [(["a", "b"], ["b", "a"]), (["a"], ["a", "a"]), ([], None), (["a"], ["A"]), (["caf\u00e9"], ["cafe\u0301"]), ([], [""])]
NUMBERS = [(0.1 + 0.2, 0.3), (2**53, 2**53 - 1), (0, None), (1, 1.0), (0.0, -0.0)]


@every_store
async def test_values_a_tile_tells_apart_are_never_one(seeded: Graph) -> None:  # noqa: F811
    """Only the same number written in two ways is one combination, which no tile tells apart."""
    g = seeded
    one, other = _two_tickets(g)
    for prop, pairs in (("sourceStatus", TEXTS), ("labels", LISTS), ("storyPoints", NUMBERS)):
        fields = RowFields((("recordType", "recordType"),), {"ticket": ((prop, prop),)})
        for a, b in pairs:
            for record, value in ((one, a), (other, b)):
                await _set_on_ticket(g, record, prop, value)
            found = await counted(g, RecordQuery.model_validate({"limit": 0}), fields, [one, other])
            alike = prop == "storyPoints" and a == b
            assert sorted(n for _, n in found) == ([2] if alike else [1, 1]), (prop, a, b)
            if not alike:
                assert {repr(row["ticket"][prop]) for row, _ in found} == {repr(a), repr(b)}


def _two_tickets(g: Graph) -> list[str]:
    alive = [g.rid(name) for name, s in SPECS.items() if s.kind == "ticket" and not (s.deleted or s.placeholder or s.other_org)]
    return alive[:2]


async def _set_on_ticket(g: Graph, record: str, prop: str, value: Any) -> None:  # noqa: ANN401
    if isinstance(g.graph, Neo4jProvider):
        await g.graph.client.execute_query(
            f"MATCH (:Record {{id: $id}})-[:IS_OF_TYPE]->(t:Ticket) SET t.{prop} = $value", {"id": record, "value": value})
        return
    await g.sql("""UPDATE graph.nodes n SET doc = n.doc || $4::text::jsonb FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'isOfType' AND e.from_id = $2
        AND e.to_coll = $3 AND n.org_id = $1 AND n.coll = $3 AND n.id = e.to_id""", record, C.TICKETS.value, json.dumps({prop: value}))


# On PostgreSQL the plan is held by postgres/test_record_query_plans_pg.py.
@pytest.mark.parametrize("seeded", ["neo4j"], indirect=True)
@pytest.mark.parametrize("asked", [{"group_by": {"field": "priority"}}, {"group_by": {"person_role": "assignee"}}, {"group_by": {"field": "state_category"}},
                                   {"group_by": {"field": "channel_type"}}, {"group_by": {"field": "has_file"}}])
async def test_the_plan_seeks_each_record_by_its_id(seeded: Graph, asked: dict[str, Any]) -> None:  # noqa: F811
    g = seeded
    query = RecordQuery.model_validate({**asked, "limit": 0})
    fields = row_fields(query)
    names = {"org_id": g.org, "record_ids": [g.rid("t1")], "record_fields": fields.record_properties,
             **{f"fields_of_{s}": fields.section_properties(s) for s in fields.sections}}
    if fields.person:
        names |= {"person_edges": [], "fact_people": [], "fact_person_edges": []}
    if fields.attached_file:
        names |= {"attached_relations": ["ATTACHMENT"], "attached_file_types": ["MESSAGE"]}
    for statement in g.graph._generate_performance_indexes():
        if "Record" in statement:
            await g.graph.client.execute_query(statement)
    await g.graph.client.execute_query("CALL db.awaitIndexes(300)")
    async with g.graph.client.driver.session(database=g.graph.client.database) as session:
        summary = await (await session.run(f"EXPLAIN {g.graph._count_record_query_cypher(fields)}", names)).consume()
    operators = [op["operatorType"].split("@")[0] for op in _operators(summary.plan)]
    assert "NodeUniqueIndexSeek" in operators, operators
    assert not [op for op in operators if "Scan" in op], operators
