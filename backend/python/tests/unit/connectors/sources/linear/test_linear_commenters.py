"""Linear issues are written with their commenters: who wrote the comments the issue's text shows, read at sync.

Every comment on an issue is seen by everyone who can open the issue, so each one counts. A comment an app wrote
(``botActor``) is nobody; one with no user that no app wrote (an integration's external user, a deleted account) is
counted and never linked. Records stored before the connector wrote commenters get them from the commenter backfill.
"""

from __future__ import annotations

import ast
import inspect
import math
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from graphql import FieldNode, FragmentSpreadNode, IntValueNode, VariableNode, parse

from app.config.constants.arangodb import Connectors
from app.connectors.core.base.data_processor.commenter_backfill import (
    SETTLED,
    CommentersRead,
)
from app.connectors.core.base.data_processor.commenters import (
    COMMENTER_COUNT_FIELD,
    comment_record_types,
    writes_commenters,
)
from app.connectors.sources.linear import connector as linear_module
from app.connectors.sources.linear.api_gateway import LinearRateLimited
from app.connectors.sources.linear.commenters import (
    UNNAMED,
    comments_the_text_shows,
    linear_commenters,
    shown_name,
)
from app.connectors.sources.linear.connector import ISSUE_PAGE_SIZE, ISSUE_REFRESH_BATCH
from app.models.entities import Commenter, RecordType
from app.sources.client.linear.graphql_op import LinearGraphQLOperations
from tests.integration.graph_db.linear_workspace import Comment
from tests.unit.connectors.sources.linear.linear_world import LinearWorld

if TYPE_CHECKING:
    from collections.abc import Iterator


def _at(ms: int) -> str:
    return f"t{ms}"


def _time(value: str) -> int | None:
    return int(value[1:]) if value.startswith("t") else None


def _comment(body: str, user: dict[str, Any] | None, at: int, *, bot: bool = False, relayed_for: str | None = None,
             external: bool = False) -> dict[str, Any]:
    return {"id": f"c{at}", "body": body, "createdAt": _at(at), "user": user,
            "botActor": {"type": "integration", "userDisplayName": relayed_for} if bot or relayed_for else None,
            "externalUser": {"id": f"ext-{at}"} if external else None}


ANN = {"id": "u-ann", "email": "ann@acme.test", "displayName": "ann", "name": "Ann Lee"}
BOB = {"id": "u-bob", "email": "bob@acme.test", "displayName": "bob", "name": "Bob Ray"}


# ---- who the comments name ----

def test_each_user_once_in_order_of_first_comment_with_their_latest_time() -> None:
    shown = comments_the_text_shows([
        _comment("first", ANN, 10), _comment("second", BOB, 20), _comment("again", ANN, 30),
    ])
    commenters, unlinked = linear_commenters(shown, _time)
    assert commenters == [
        Commenter(source_id="u-ann", email="ann@acme.test", display_name="ann", last_commented_at=30),
        Commenter(source_id="u-bob", email="bob@acme.test", display_name="bob", last_commented_at=20),
    ]
    assert unlinked == 0


def test_an_app_is_nobody_and_a_comment_with_no_user_is_counted_but_never_linked() -> None:
    shown = comments_the_text_shows([
        _comment("from the integration", None, 10, bot=True), _comment("from a deleted account", None, 20),
    ])
    assert linear_commenters(shown, _time) == ([], 1)


def test_a_person_an_integration_relayed_is_counted_but_never_linked() -> None:
    # Linear sets botActor on a comment an integration relayed for someone too: its userDisplayName names them.
    shown = comments_the_text_shows([
        _comment("from Slack", None, 10, relayed_for="Dana", external=True),
        _comment("from Intercom", None, 20, relayed_for="Eve"),
        _comment("from a form", None, 30, external=True),
    ])
    assert linear_commenters(shown, _time) == ([], 3)


def test_an_app_account_is_nobody() -> None:
    app = {"id": "u-app", "email": "bot@acme.test", "displayName": "deploy-bot", "name": "Deploy bot", "app": True}
    assert linear_commenters(comments_the_text_shows([_comment("deployed", app, 10)]), _time) == ([], 0)


def test_a_user_the_text_cannot_name_is_counted_but_never_linked() -> None:
    nameless = {"id": "u-x", "email": "x@acme.test", "displayName": "", "name": ""}
    assert shown_name(nameless) == UNNAMED
    assert linear_commenters(comments_the_text_shows([_comment("hi", nameless, 10)]), _time) == ([], 1)


def test_a_comment_the_text_leaves_out_names_nobody() -> None:
    assert comments_the_text_shows([_comment("", ANN, 10), None, "x"]) == []
    assert linear_commenters(comments_the_text_shows([_comment("", ANN, 10)]), _time) == ([], 0)


# ---- the guard: authors come only from the comments the text shows ----

def _tree() -> ast.Module:
    return ast.parse(inspect.getsource(linear_module))


def _function(name: str) -> ast.AST:
    return next(n for n in ast.walk(_tree()) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)


def test_the_commenters_are_taken_only_from_the_comments_the_text_shows() -> None:
    """``linear_commenters`` is called in one place, on ``comments_the_text_shows``'s answer, and the issue's text is
    built from the same function and names authors with ``shown_name``. A new caller that reads authors from the
    comment payload itself fails here."""
    calls = [n for n in ast.walk(_tree()) if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "linear_commenters"]
    assert len(calls) == 1
    assert ast.unparse(calls[0].args[0]) == "comments_the_text_shows(comments)"
    text = ast.unparse(_function("_parse_issue_to_blocks"))
    assert "comments_data = comments_the_text_shows(" in text
    assert "author_name = shown_name(comment.get('user'))" in text
    assert "get('user')" not in text.replace("shown_name(comment.get('user'))", "")


def test_linear_writes_the_commenters_of_its_issues_and_declares_its_projects() -> None:
    assert writes_commenters(Connectors.LINEAR.value)
    # A project's text shows comments too; its commenters are not written, so a question on one stays unknown.
    assert comment_record_types(Connectors.LINEAR.value) == {RecordType.TICKET.value, RecordType.PROJECT.value}


# ---- the queries ----

def _points(operation: str, variables: dict[str, int]) -> int:
    """Linear's complexity of ``operation``: 0.1 a property, 1 an object, a connection's children times its ``first``
    (50 when not given), rounded up. https://linear.app/developers/rate-limiting, read 2027-01-01."""
    doc = parse(LinearGraphQLOperations.get_operation_with_fragments("query", operation))
    fragments = {d.name.value: d for d in doc.definitions if d.kind == "fragment_definition"}

    def first(node: FieldNode) -> int:
        for arg in node.arguments or ():
            if arg.name.value == "first":
                if isinstance(arg.value, IntValueNode):
                    return int(arg.value.value)
                if isinstance(arg.value, VariableNode):
                    return variables.get(arg.value.name.value, 50)
        return 50

    def cost(selections: Iterator[Any]) -> float:
        total = 0.0
        for s in selections:
            if isinstance(s, FragmentSpreadNode):
                total += cost(fragments[s.name.value].selection_set.selections)
            elif s.selection_set is None:
                total += 0.1
            elif any(isinstance(c, FieldNode) and c.name.value == "nodes" for c in s.selection_set.selections):
                for c in s.selection_set.selections:
                    inner = cost([c]) if not (isinstance(c, FieldNode) and c.name.value == "nodes") else 0.0
                    total += inner if inner else first(s) * (1 + cost(c.selection_set.selections))
            else:
                total += 1 + cost(s.selection_set.selections)
        return total

    operation_node = next(d for d in doc.definitions if d.kind == "operation_definition")
    return math.ceil(cost(operation_node.selection_set.selections))


def test_the_issue_listing_names_each_comments_author_and_stays_under_linears_cap() -> None:
    fragment = LinearGraphQLOperations.FRAGMENTS["IssueListFields"]
    comments = fragment[fragment.index("comments(first: 10)"):]
    assert "user { id name displayName email app }" in comments
    assert "botActor { type userDisplayName }" in comments and "externalUser { id }" in comments
    fields = " ".join(LinearGraphQLOperations.FRAGMENTS["CommentFields"].split())
    assert "...UserFields app }" in fields and "botActor { type userDisplayName }" in fields
    assert "externalUser { id }" in fields
    # 10,000 points is the most one query may cost; the listing and the backfill's read by id both ask this many.
    assert _points("issues", {"first": max(ISSUE_PAGE_SIZE, ISSUE_REFRESH_BATCH)}) < 9_000


# ---- the sync writes them ----

@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> LinearWorld:
    return LinearWorld(monkeypatch)


def _written(world: LinearWorld) -> dict[str, Any]:
    """The tickets the sync handed the processor, the last of each by its external id."""
    return {r.external_record_id: r for r in world.stored_tickets}


@pytest.fixture
def capture(world: LinearWorld, monkeypatch: pytest.MonkeyPatch) -> LinearWorld:
    world.stored_tickets = []  # type: ignore[attr-defined]
    real = world.trash.processor.on_new_records

    async def on_new_records(records: list[Any], *a: object, **kw: object) -> object:
        world.stored_tickets += [r for r, _ in records if r.record_type == RecordType.TICKET]  # type: ignore[attr-defined]
        return await real(records, *a, **kw)

    monkeypatch.setattr(world.trash.processor, "on_new_records", on_new_records)
    return world


async def test_a_sync_writes_each_issues_commenters(capture: LinearWorld) -> None:
    w = capture
    issue = w.ws.issue(w.team, "Login fails", comments=[
        Comment("seen it", w.alice, created_at=10), Comment("linked a PR", None, created_at=20),
        Comment("from a deleted account", None, created_at=30, by_app=False),
        Comment("from Slack", None, created_at=40, external="Dana"),
        Comment("released", w.ws.user("Deploy bot", app=True), created_at=50),
    ])
    quiet = w.ws.issue(w.team, "Nobody said anything")
    await w.sync()
    written = _written(w)
    ticket = written[issue.id]
    assert [(c.source_id, c.email) for c in ticket.commenters] == [(w.alice.id, w.alice.email)]
    assert ticket.commenters_unlinked == 2
    assert written[quiet.id].commenters == [] and written[quiet.id].commenters_unlinked == 0


async def test_more_comments_than_the_listing_carries_are_all_read(capture: LinearWorld) -> None:
    w = capture
    people = [w.ws.user(f"P{i}") for i in range(25)]
    issue = w.ws.issue(w.team, "Long thread", comments=[Comment(f"c{i}", p, created_at=i) for i, p in enumerate(people)])
    await w.sync()
    assert [c.source_id for c in _written(w)[issue.id].commenters] == [p.id for p in people]


async def test_an_issue_answer_without_a_comment_list_keeps_the_stored_commenters(world: LinearWorld) -> None:
    issue_data = {"id": "i-1", "identifier": "ENG-1", "title": "x", "team": {"id": world.team.id},
                  "createdAt": "2027-01-01T00:00:00.000Z", "updatedAt": "2027-01-01T00:00:00.000Z"}
    assert await world.connector.init() is True
    records = await world.connector._issue_to_records(issue_data, world.team.id)
    assert records[0][0].commenters is None


async def test_the_sync_writes_the_count_the_record_query_reads(world: LinearWorld) -> None:
    issue = world.ws.issue(world.team, "Login fails", comments=[Comment("seen it", world.alice)])
    await world.sync()
    assert world.trash.row(issue.id)[COMMENTER_COUNT_FIELD] == 1


# ---- the backfill reads the issues stored before ----

async def test_the_backfill_reads_the_issues_it_owes_and_leaves_changed_or_gone_ones(world: LinearWorld) -> None:
    same = world.ws.issue(world.team, "Same", comments=[Comment("hi", world.alice)])
    changed = world.ws.issue(world.team, "Changed", comments=[Comment("hi", world.alice)])
    gone = world.ws.issue(world.team, "Gone")
    await world.sync()
    stored = {i.id: await world.trash.processor.get_record_by_external_id(world.trash.connector_id, i.id)
              for i in (same, changed, gone)}
    changed.updated_at = world.ws.tick()
    world.ws.issues.remove(gone)
    answers = await world.connector._read_backfill_commenters(list(stored.values()))
    read = answers[stored[same.id].id]
    assert isinstance(read, CommentersRead) and [c.source_id for c in read.commenters] == [world.alice.id]
    assert answers[stored[changed.id].id] == SETTLED
    assert answers[stored[gone.id].id] == SETTLED


async def test_the_backfill_reads_no_more_issues_at_once_than_a_query_may_cost(world: LinearWorld) -> None:
    backfill = world.connector._commenter_backfill()
    assert backfill._chunk == ISSUE_REFRESH_BATCH


async def test_an_unread_comment_page_leaves_the_issue_unread(world: LinearWorld) -> None:
    issue = world.ws.issue(world.team, "Long", comments=[Comment(f"c{i}", world.alice) for i in range(25)])
    await world.sync()
    record = await world.trash.processor.get_record_by_external_id(world.trash.connector_id, issue.id)
    world.ws.failing["issuecomments"] = lambda _: True
    assert await world.connector._read_backfill_commenters([record]) == {}


async def test_a_refusal_that_stops_the_sync_stops_the_backfill_read(
    world: LinearWorld, monkeypatch: pytest.MonkeyPatch,
) -> None:
    issues = [world.ws.issue(world.team, f"Long {n}", comments=[Comment(f"c{i}", world.alice) for i in range(12)])
              for n in range(3)]
    await world.sync()
    records = [await world.trash.processor.get_record_by_external_id(world.trash.connector_id, i.id) for i in issues]
    complete = AsyncMock(side_effect=LinearRateLimited("rate limited"))
    monkeypatch.setattr(world.connector._api, "complete", complete)
    with pytest.raises(LinearRateLimited):
        await world.connector._read_backfill_commenters(records)
    assert complete.await_count == 1


async def test_a_first_sync_with_nothing_stored_is_stamped(world: LinearWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    stamp = AsyncMock()
    monkeypatch.setattr(world.trash.processor, "commenters_backfilled", AsyncMock(return_value=False))
    monkeypatch.setattr(world.trash.processor, "mark_commenters_backfilled", stamp)
    world.ws.issue(world.team, "First")
    await world.sync()
    stamp.assert_awaited_with(world.trash.connector_id)
