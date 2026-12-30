"""Jira Cloud commenters: read at sync from the comments the issue's text shows, and from nothing else.

A commenter edge says "this person wrote a comment on the issue that everyone who can read the issue can see". So the
commenters come from the same list the text builder takes (``JiraConnector._comments_the_text_shows``): a comment
restricted to a role or a group, and a Service Management internal note, never count. A person is linked only when the
text names them. A change in which comments the text shows changes the issue's revision, so the text is indexed again
with the commenters the sync wrote.
"""

from __future__ import annotations

import ast
import inspect
import json
import logging
import random
import textwrap
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.core.base.data_processor.commenter_backfill import (
    SETTLED,
    CommentersRead,
)
from app.connectors.sources.atlassian.jira_cloud import connector as jira_module
from app.connectors.sources.atlassian.jira_cloud.connector import JiraConnector
from app.ee.permission_sync.jira_issue_security import (
    IssueSecurityContext,
    SchemeKnowledge,
)
from app.models.entities import OriginTypes, Record, RecordType, TicketRecord

UPDATED = "2024-01-20T00:00:00.000+0000"
UPDATED_MS = 1705708800000


def _comment(cid: str, account: str | None, name: str | None = "Name", *, at: str = "2024-01-15T10:00:00.000+0000",
             **extra: object) -> dict[str, Any]:
    author: dict[str, Any] = {}
    if account:
        author["accountId"] = account
    if name is not None:
        author["displayName"] = name
    return {"id": cid, "author": author, "created": at, "updated": at, **extra}


PUBLIC = _comment("1", "acc-pat", "Pat", at="2024-01-15T10:00:00.000+0000")
PUBLIC_LATER = _comment("2", "acc-pat", "Pat", at="2024-01-18T10:00:00.000+0000", jsdPublic=True)
ROLE = _comment("3", "acc-rae", "Rae", visibility={"type": "role", "value": "Administrators", "identifier": "Administrators"})
GROUP = _comment("4", "acc-gus", "Gus", visibility={"type": "group", "value": "jira-admins", "identifier": "g-1"})
NOTE = _comment("5", "acc-sam", "Sam", jsdPublic=False)
APP = _comment("6", "acc-bot", "Automation")
APP["author"]["accountType"] = "app"
UNNAMED = _comment("7", "acc-uma", None)


def _connector() -> JiraConnector:
    dep = MagicMock()
    dep.skips_permission_writes = AsyncMock(return_value=False)
    dep.principal_is_stored = AsyncMock(return_value=True)
    dep.org_id = "org-1"
    dep.get_record_by_external_id = AsyncMock(return_value=None)
    dep.get_typed_record_by_external_id = AsyncMock(return_value=MagicMock())
    dep.get_records_by_parent = AsyncMock(return_value=[])
    config = MagicMock()
    config.get_config = AsyncMock()
    connector = JiraConnector(logging.getLogger("test.jira.commenters"), dep, MagicMock(), config, "conn-1", "team", "u-1")
    connector._load_issue_security = AsyncMock(return_value=IssueSecurityContext(knowledge=SchemeKnowledge.NONE))
    connector.site_url = "https://site.atlassian.net"
    connector._role_ids = {"Administrators": "10002"}
    connector._group_ids_by_name = {"jira-admins": "g-1"}
    connector._app_roles_mapping = {"jira-software": [{"groupId": "g-sw"}]}
    return connector


def _issue(comments: list[dict[str, Any]] | None, *, total: int | None = None) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "summary": "Broken login", "description": None, "issuetype": {"name": "Task", "hierarchyLevel": 0},
        "status": {"name": "Open"}, "priority": {"name": "High"}, "creator": None, "reporter": None, "assignee": None,
        "created": "2024-01-01T00:00:00.000+0000", "updated": UPDATED, "parent": None,
        "attachment": [], "issuelinks": [], "project": {"id": "10000", "key": "PROJ"},
    }
    if comments is not None:
        fields["comment"] = {"comments": comments, "total": len(comments) if total is None else total}
    return {"id": "100", "key": "PROJ-1", "fields": fields}


def _stored(revision: str | None, *, updated: int = UPDATED_MS) -> TicketRecord:
    return TicketRecord(
        id="t-1", org_id="org-1", record_name="[PROJ-1] Broken login", record_type=RecordType.TICKET,
        external_record_id="100", external_revision_id=revision, version=3, connector_id="conn-1",
        mime_type="text/html", origin=OriginTypes.CONNECTOR, connector_name=Connectors.JIRA,
        source_updated_at=updated, external_record_group_id="10000",
    )


async def _ticket(connector: JiraConnector, issue: dict[str, Any], *, full: bool = False) -> tuple[TicketRecord, bool]:
    records, _, _ = await connector._build_records_for_issue(issue, "10000", {}, "https://site.atlassian.net", full)
    ticket, _, changed = next(r for r in records if isinstance(r[0], TicketRecord))
    return ticket, changed


async def test_only_comments_every_reader_of_the_issue_sees_make_commenters() -> None:
    ticket, _ = await _ticket(_connector(), _issue([PUBLIC, ROLE, GROUP, NOTE, APP, PUBLIC_LATER]))
    assert [c.source_id for c in ticket.commenters] == ["acc-pat"]
    # One person who commented twice is one commenter, at their latest visible comment.
    assert ticket.commenters[0].last_commented_at == 1705572000000
    assert ticket.commenters_unlinked == 0


async def test_a_person_the_text_does_not_name_is_counted_and_never_linked() -> None:
    ticket, _ = await _ticket(_connector(), _issue([PUBLIC, UNNAMED]))
    assert [c.source_id for c in ticket.commenters] == ["acc-pat"]
    assert ticket.commenters_unlinked == 1


async def test_an_issue_with_no_comment_says_nobody_commented() -> None:
    ticket, _ = await _ticket(_connector(), _issue([]))
    assert ticket.commenters == []


async def test_a_payload_without_the_comment_field_reads_no_commenters() -> None:
    ticket, _ = await _ticket(_connector(), _issue(None))
    assert ticket.commenters is None


async def test_comments_that_could_not_be_read_leave_the_commenters_unknown() -> None:
    connector = _connector()
    connector._read_issue_comments = AsyncMock(side_effect=RuntimeError("503"))
    ticket, _ = await _ticket(connector, _issue([PUBLIC], total=150))
    assert ticket.commenters is None


async def test_every_comment_page_is_read_before_the_commenters_are_taken() -> None:
    connector = _connector()
    connector._read_issue_comments = AsyncMock(return_value=[PUBLIC, _comment("9", "acc-lee", "Lee")])
    ticket, _ = await _ticket(connector, _issue([PUBLIC], total=2))
    assert [c.source_id for c in ticket.commenters] == ["acc-pat", "acc-lee"]
    # The attachment and restricted-comment step reuses the same read.
    assert connector._read_issue_comments.await_count == 1


@pytest.mark.parametrize("seed", range(20))
async def test_the_text_and_the_commenters_take_the_same_comments(seed: int) -> None:
    """Any mix of comments: the people the commenters name, plus those counted unlinked, are exactly the authors of
    the comments the issue's text is built from."""
    rng = random.Random(seed)
    pool = [PUBLIC, PUBLIC_LATER, ROLE, GROUP, NOTE, APP, UNNAMED, _comment("8", "acc-ivy", "Ivy")]
    comments = [{**c, "id": str(i), "renderedBody": f"<p>{i}</p>"} for i, c in enumerate(rng.sample(pool, rng.randint(0, len(pool))))]
    connector = _connector()
    issue = {**_issue(comments), "renderedFields": {"description": ""}}
    ds = MagicMock()
    response = MagicMock(status=200)
    response.json = MagicMock(return_value=issue)
    ds.get_issue = AsyncMock(return_value=response)
    connector._get_fresh_datasource = AsyncMock(return_value=ds)
    shown_to_text: list[dict[str, Any]] = []
    real = connector._parse_issue_to_blocks

    async def capture(**kwargs: object) -> object:
        shown_to_text.extend(kwargs["comments_data"])
        return await real(**kwargs)

    connector._parse_issue_to_blocks = capture  # type: ignore[method-assign]
    ticket = TicketRecord(id="t-1", org_id="org-1", record_name="i", record_type=RecordType.TICKET,
                          external_record_id="100", version=0, connector_id="conn-1", mime_type="text/html",
                          external_record_group_id="10000", origin=OriginTypes.CONNECTOR, connector_name=Connectors.JIRA)
    body = json.loads(await connector._process_issue_blockgroups_for_streaming(ticket))

    commenters, unlinked = connector._commenters_shown(issue["fields"])
    text_authors = {c["author"]["accountId"] for c in shown_to_text if c["author"].get("accountType") != "app"}
    assert {c.source_id for c in commenters} <= text_authors
    assert len(commenters) + unlinked == len(text_authors)
    named_in_text = {g["name"] for g in body["block_groups"] if g.get("sub_type") == "comment"}
    assert {f"Comment by {c.display_name}" for c in commenters} <= named_in_text


async def test_a_changed_set_of_shown_comments_changes_the_revision_and_indexes_the_text_again() -> None:
    connector = _connector()
    connector.data_entities_processor.get_record_by_external_id = AsyncMock(
        return_value=_stored(f"{UPDATED_MS}:{jira_module.comment_set_digest([PUBLIC, PUBLIC_LATER])}"))
    # A full sync reads it again with its `updated` unchanged; one comment was deleted since.
    ticket, changed = await _ticket(connector, _issue([PUBLIC]), full=True)
    assert ticket.external_revision_id == f"{UPDATED_MS}:{jira_module.comment_set_digest([PUBLIC])}"
    assert changed and ticket.version == 4


async def test_restricting_a_comment_changes_the_revision_too() -> None:
    connector = _connector()
    connector.data_entities_processor.get_record_by_external_id = AsyncMock(
        return_value=_stored(f"{UPDATED_MS}:{jira_module.comment_set_digest([PUBLIC, PUBLIC_LATER])}"))
    restricted = {**PUBLIC_LATER, "visibility": {"type": "role", "value": "Administrators"}}
    ticket, changed = await _ticket(connector, _issue([PUBLIC, restricted]), full=True)
    assert changed and ticket.commenters[0].last_commented_at == 1705312800000


async def test_the_same_shown_comments_keep_the_revision() -> None:
    connector = _connector()
    digest = jira_module.comment_set_digest([PUBLIC])
    connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=_stored(f"{UPDATED_MS}:{digest}"))
    # A restricted comment added or removed is not in the text: nothing to index again.
    ticket, changed = await _ticket(connector, _issue([PUBLIC, ROLE]), full=True)
    assert ticket.external_revision_id == f"{UPDATED_MS}:{digest}" and not changed


async def test_an_issue_stored_before_commenters_keeps_its_revision_while_it_does_not_change() -> None:
    connector = _connector()
    connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=_stored(str(UPDATED_MS)))
    ticket, changed = await _ticket(connector, _issue([PUBLIC]), full=True)
    # Turning the writer on indexes no unchanged issue again; its commenters are still written.
    assert ticket.external_revision_id == str(UPDATED_MS) and not changed
    assert [c.source_id for c in ticket.commenters] == ["acc-pat"]


async def test_comments_not_read_keep_the_stored_revision() -> None:
    connector = _connector()
    held = f"{UPDATED_MS}:{jira_module.comment_set_digest([PUBLIC])}"
    connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=_stored(held))
    connector._read_issue_comments = AsyncMock(side_effect=RuntimeError("503"))
    ticket, _ = await _ticket(connector, _issue([PUBLIC], total=150), full=True)
    assert ticket.external_revision_id == held and ticket.commenters is None


# ---- the backfill's reader ----

def _bulk(issues: list[dict[str, Any]], errors: list[dict[str, Any]] | None = None) -> MagicMock:
    response = MagicMock(status=200)
    body = {"issues": issues, "issueErrors": errors or []}
    response.json = MagicMock(return_value=body)
    response.text = MagicMock(return_value=json.dumps(body))
    return response


def _record(rid: str, external: str, revision: str | None, updated: int = UPDATED_MS) -> Record:
    return Record(id=rid, org_id="org-1", record_name="r", record_type=RecordType.TICKET, external_record_id=external,
                  external_revision_id=revision, version=1, connector_id="conn-1", mime_type="text/html",
                  origin=OriginTypes.CONNECTOR, connector_name=Connectors.JIRA, source_updated_at=updated)


async def test_the_backfill_reads_issues_stored_before_commenters_in_one_call_per_page() -> None:
    connector = _connector()
    ds = MagicMock()
    ds.bulk_fetch_issues = AsyncMock(return_value=_bulk([
        {"id": "1", "fields": {"updated": UPDATED, "comment": {"comments": [PUBLIC, ROLE], "total": 2}}},
        {"id": "2", "fields": {"updated": "2024-02-01T00:00:00.000+0000", "comment": {"comments": [], "total": 0}}},
        {"id": "5", "fields": {"updated": UPDATED, "comment": {"comments": [ROLE], "total": 1}}},
    ], errors=[{"id": "3"}]))
    connector._get_fresh_datasource = AsyncMock(return_value=ds)
    records = [
        _record("r1", "1", str(UPDATED_MS)), _record("r2", "2", str(UPDATED_MS)), _record("r3", "3", None),
        _record("r4", "4", str(UPDATED_MS)), _record("r5", "5", f"{UPDATED_MS}:abc"),
    ]
    answers = await connector._read_backfill_commenters(records)

    assert ds.bulk_fetch_issues.await_count == 1
    assert ds.bulk_fetch_issues.await_args.kwargs == {"issueIdsOrKeys": ["1", "2", "3", "4", "5"], "fields": ["comment", "updated"]}
    assert isinstance(answers["r1"], CommentersRead) and [c.source_id for c in answers["r1"].commenters] == ["acc-pat"]
    assert answers["r2"] == SETTLED  # changed since stored: the next sync reads it with its text
    assert "r3" not in answers  # Jira could not answer it: left unread
    assert answers["r4"] == SETTLED  # gone
    # The newer revision's shape proves nothing: a connector that writes it without commenters (the personal one, or
    # any while the writer is off) leaves no count, and the backfill asks only for records with none.
    assert answers["r5"] == CommentersRead([], 0)


# ---- the guard: authors come only from the shown comments ----

def _module_tree() -> ast.Module:
    return ast.parse(inspect.getsource(jira_module))


def _function(name: str) -> ast.AST:
    return next(n for n in ast.walk(_module_tree()) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)


def test_the_commenters_are_taken_only_from_the_comments_the_text_shows() -> None:
    """``jira_commenters`` is called in one place, on ``_comments_the_text_shows``'s answer; that list is the
    visibility classifier's; and the stream builds the text from the same function. A new caller that reads
    authors from ``fields["comment"]`` itself fails here."""
    calls = [n for n in ast.walk(_module_tree()) if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "jira_commenters"]
    assert len(calls) == 1
    assert _assigned_only_from_shown_comments(_function("_commenters_shown"), calls[0].args[0])
    assert ast.unparse(_function("_comments_the_text_shows")).count("public_comments(") == 1
    stream = ast.unparse(_function("_process_issue_blockgroups_for_streaming"))
    assert "comments_data = self._comments_the_text_shows(fields)" in stream


def _assigned_only_from_shown_comments(func: ast.AST, value: ast.expr) -> bool:
    """``value`` is a name every assignment of which in ``func`` takes ``self._comments_the_text_shows(fields)``."""
    if not isinstance(value, ast.Name):
        return False
    sources = [
        ast.unparse(a.value) for a in ast.walk(func) if isinstance(a, ast.Assign)
        and any(value.id in {getattr(e, "id", None) for e in ast.walk(t)} for t in a.targets)
    ]
    return bool(sources) and all("self._comments_the_text_shows(fields)" in s for s in sources)


def test_comment_links_are_taken_only_from_the_comments_the_text_shows() -> None:
    """The link targets a comment names come from the same list as the text and the commenters: every caller that
    hands ``_related_records`` comments hands it a name taken from ``_comments_the_text_shows``, and
    ``_related_records`` reads bodies from that argument alone, never from ``fields["comment"]``."""
    callers = 0
    for func in (n for n in ast.walk(_module_tree()) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
        for call in (n for n in ast.walk(func) if isinstance(n, ast.Call) and getattr(n.func, "attr", None) == "_related_records"):
            assert not call.keywords, ast.unparse(call)
            if len(call.args) < 2:
                continue
            callers += 1
            assert _assigned_only_from_shown_comments(func, call.args[1]), (func.name, ast.unparse(call))
    assert callers == 2  # the sync and the reindex
    related = ast.unparse(_function("_related_records"))
    assert '"comment"' not in related and "'comment'" not in related
    assert "public_comments(" not in related


def test_every_commenters_value_on_a_ticket_comes_from_the_shown_comments() -> None:
    tree = _module_tree()
    for func in (n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
        for call in (n for n in ast.walk(func) if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "TicketRecord"):
            for kw in call.keywords:
                if kw.arg not in ("commenters", "commenters_unlinked"):
                    continue
                assert isinstance(kw.value, ast.Name), ast.unparse(kw.value)
                sources = [
                    ast.unparse(a.value) for a in ast.walk(func) if isinstance(a, ast.Assign)
                    and any(kw.value.id in {getattr(e, "id", None) for e in ast.walk(t)} for t in a.targets)
                ]
                assert sources and all("self._commenters_shown(fields)" in s for s in sources), (func.name, sources)


def test_no_author_is_read_from_a_comment_outside_the_text_and_its_restricted_records() -> None:
    """The only function that reads a comment's ``author`` is the text's header; the others read an attachment's.
    Commenters are read in the shared helper, from the shown comments. A new reader needs a reason, and this list."""
    readers = set()
    for func in (n for n in ast.walk(_module_tree()) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
        if any(isinstance(n, ast.Constant) and n.value == "author" for n in ast.walk(func)):
            readers.add(func.name)
    assert readers <= {
        "_build_comment_block_groups", "_fetch_issue_attachments", "_process_issue_attachments_for_children",
        "_check_and_fetch_updated_attachment",
    }, readers


def test_the_shared_helper_reads_authors_only_from_the_list_it_is_given() -> None:
    from app.connectors.sources.atlassian.core import commenters as helper
    source = textwrap.dedent(inspect.getsource(helper))
    assert '["comment"]' not in source and "get(\"comment\")" not in source
