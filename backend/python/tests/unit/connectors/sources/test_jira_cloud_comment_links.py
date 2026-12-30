"""Jira Cloud: the records an issue's comments name are linked to the issue.

Only the comments the issue's text shows count (no group or role visibility, not a Service Management internal
note): a link edge is seen by everyone who can open the issue. Comment bodies are Atlassian Document Format, as
GET /rest/api/3/issue/{issueIdOrKey}/comment and the issue search return them.
"""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.sources.atlassian.jira_cloud.connector import JiraConnector
from app.ee.permission_sync.jira_issue_security import (
    IssueSecurityContext,
    SchemeKnowledge,
)
from app.models.entities import AppUser, TicketRecord

PROJECT_ID = "p-1"
PR = "https://github.com/acme/api/pull/3081"
PAGE = "https://acme.atlassian.net/wiki/spaces/ENG/pages/12345/Plan"
HIDDEN = "https://github.com/acme/api/pull/4040"
NOTE = "https://github.com/acme/api/pull/5050"


def _adf(url: str) -> dict:
    return {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [
        {"type": "text", "text": "see "},
        {"type": "text", "text": "this", "marks": [{"type": "link", "attrs": {"href": url}}]},
    ]}]}


def _comment(cid: str, url: str, **extra: object) -> dict:
    return {"id": cid, "author": {"accountId": "acc-1", "displayName": "R"}, "body": _adf(url),
            "created": "2024-06-01T00:00:00.000+0000", "updated": "2024-06-01T00:00:00.000+0000", **extra}


COMMENTS = [
    _comment("c1", PR),
    _comment("c2", HIDDEN, visibility={"type": "role", "value": "Developers", "identifier": "10003"}),
    _comment("c3", NOTE, jsdPublic=False),
]


def _issue(comment_field: object, description: object = None, updated: str = "2024-06-15T10:00:00.000+0000") -> dict:
    fields = {
        "summary": "s", "description": description, "status": {"name": "Open"}, "priority": {"name": "High"},
        "creator": {"accountId": "acc-1"}, "reporter": {"accountId": "acc-1", "displayName": "R"},
        "assignee": None, "created": "2024-01-01T00:00:00.000+0000", "updated": updated,
        "issuetype": {"name": "Task", "hierarchyLevel": 0}, "project": {"id": PROJECT_ID, "key": "PROJ"},
        "parent": None, "attachment": [], "issuelinks": []}
    if comment_field is not None:
        fields["comment"] = comment_field
    return {"id": "1001", "key": "PROJ-1", "fields": fields}


def _resp(status: int = 200, body: object = None) -> MagicMock:
    r = MagicMock()
    r.status = status
    r.json = MagicMock(return_value=body if body is not None else {})
    r.text = MagicMock(return_value="")
    return r


def _connector() -> JiraConnector:
    dep = MagicMock()
    dep.skips_permission_writes = AsyncMock(return_value=False)
    dep.principal_is_stored = AsyncMock(return_value=True)
    dep.org_id = "org-1"
    for name in ("on_new_records", "on_record_content_update", "on_new_record_groups"):
        setattr(dep, name, AsyncMock())
    dep.get_record_by_external_id = AsyncMock(return_value=None)
    dep.get_record_group_by_external_id = AsyncMock(return_value=None)
    dep.get_records_by_parent = AsyncMock(return_value=[])
    dep.get_typed_record_by_external_id = AsyncMock(return_value=MagicMock())
    cs = MagicMock()
    cs.get_config = AsyncMock()
    c = JiraConnector(logging.getLogger("test.jira.comment_links"), dep, MagicMock(), cs, "conn-cl", "team", "user-1")
    c.site_url = "https://x.atlassian.net"
    c.indexing_filters = None
    c._handle_attachment_deletions_from_changelog = AsyncMock(return_value=[])
    c._fetch_issue_attachments = AsyncMock(return_value=[])
    dep.get_app_user_links = AsyncMock(side_effect=lambda _cid: [
        SimpleNamespace(id=u.id, source_user_id=u.source_user_id, email=u.email) for u in c._stored_app_users])
    return c


def _users() -> list[AppUser]:
    return [AppUser(app_name="JIRA", connector_id="conn-cl", source_user_id="acc-1", org_id="org-1",
                    email="rep@x.com", full_name="R", is_active=True)]


def _stored_ticket() -> TicketRecord:
    return TicketRecord(
        id="rid", org_id="org-1", record_name="x", record_type="TICKET", external_record_id="1001", version=1,
        origin="CONNECTOR", connector_name="JIRA", connector_id="conn-cl", source_updated_at=1,
        weburl="https://x/browse/PROJ-1", external_record_group_id=PROJECT_ID, record_group_type="PROJECT")


async def _synced(connector: JiraConnector, issue: dict, existing: object = None) -> TicketRecord:
    connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)
    records, _ = await connector._build_issue_records([issue], PROJECT_ID, _users(), False)
    return next(r for r, _, _ in records if isinstance(r, TicketRecord))


def _urls(record: TicketRecord) -> list[str]:
    return [r.weburl for r in record.related_external_records or [] if r.weburl]


class TestTheSync:
    @pytest.mark.asyncio
    async def test_a_public_comment_links_what_it_names(self) -> None:
        record = await _synced(_connector(), _issue({"comments": COMMENTS, "total": 3}, description=_adf(PAGE)))
        assert _urls(record) == [PAGE, PR]

    @pytest.mark.asyncio
    async def test_a_restricted_comment_and_an_internal_note_link_nothing(self) -> None:
        record = await _synced(_connector(), _issue({"comments": COMMENTS, "total": 3}))
        assert HIDDEN not in _urls(record) and NOTE not in _urls(record)

    @pytest.mark.asyncio
    async def test_comments_past_the_embedded_ones_are_read_and_link_too(self) -> None:
        c = _connector()
        c._read_issue_comments = AsyncMock(return_value=[_comment("c0", PAGE), *COMMENTS])
        record = await _synced(c, _issue({"comments": COMMENTS[:1], "total": 4}))
        assert _urls(record) == [PAGE, PR]

    @pytest.mark.asyncio
    async def test_comments_that_cannot_be_read_keep_a_stored_issue_s_links(self) -> None:
        """None keeps the stored link edges; [] or the description's alone would drop what the comments named."""
        c = _connector()
        c._read_issue_comments = AsyncMock(side_effect=RuntimeError("boom"))
        record = await _synced(c, _issue({"comments": COMMENTS[:1], "total": 4}), existing=_stored_ticket())
        assert record.related_external_records is None

    @pytest.mark.asyncio
    async def test_comments_that_cannot_be_read_leave_a_new_issue_its_other_links(self) -> None:
        c = _connector()
        c._read_issue_comments = AsyncMock(side_effect=RuntimeError("boom"))
        record = await _synced(c, _issue({"comments": COMMENTS[:1], "total": 4}, description=_adf(PAGE)))
        assert _urls(record) == [PAGE]

    @pytest.mark.asyncio
    async def test_an_answer_without_a_comment_list_keeps_a_stored_issue_s_links(self) -> None:
        record = await _synced(_connector(), _issue(None), existing=_stored_ticket())
        assert record.related_external_records is None


def _no_scheme() -> dict[str, IssueSecurityContext]:
    return {"PROJ": IssueSecurityContext(knowledge=SchemeKnowledge.NONE)}


def _reindex_connector(issue: dict) -> JiraConnector:
    c = _connector()
    c.indexing_filters = MagicMock()
    ds = MagicMock()
    ds.get_issue = AsyncMock(return_value=_resp(200, issue))
    c._get_fresh_datasource = AsyncMock(return_value=ds)
    return c


class TestTheReindex:
    @pytest.mark.asyncio
    async def test_a_reindex_links_what_public_comments_name(self) -> None:
        c = _reindex_connector(_issue({"comments": COMMENTS, "total": 3}))
        record, _ = await c._check_and_fetch_updated_issue(_stored_ticket(), {"acc-1": _users()[0]}, _no_scheme())
        assert _urls(record) == [PR]

    @pytest.mark.asyncio
    async def test_a_reindex_reads_the_comments_past_the_embedded_ones(self) -> None:
        c = _reindex_connector(_issue({"comments": COMMENTS[:1], "total": 4}))
        c._read_issue_comments = AsyncMock(return_value=[_comment("c0", PAGE), *COMMENTS])
        record, _ = await c._check_and_fetch_updated_issue(_stored_ticket(), {"acc-1": _users()[0]}, _no_scheme())
        assert _urls(record) == [PAGE, PR]

    @pytest.mark.asyncio
    async def test_a_reindex_that_cannot_read_the_comments_keeps_the_stored_links(self) -> None:
        c = _reindex_connector(_issue({"comments": COMMENTS[:1], "total": 4}, description=_adf(PAGE)))
        c._enforces_issue_security = False
        c._read_issue_comments = AsyncMock(side_effect=RuntimeError("boom"))
        record, _ = await c._check_and_fetch_updated_issue(_stored_ticket(), {"acc-1": _users()[0]}, _no_scheme())
        assert record.related_external_records is None
