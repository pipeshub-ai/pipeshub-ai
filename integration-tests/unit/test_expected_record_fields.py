"""Expected-record builders agree with what the connectors store.

Each case here failed a nightly connector check because the builder, not the connector,
was out of step: a Jira issue's access rule, the link and times of a Linear file posted
in a comment, a Drive link that differs only by Google's owner id, an Outlook sender, and
the work fields of tickets and pull requests (state category, milestone, sprint, estimate,
due date). For the last two the connector's own mapping reads the same source object, so a
field it starts to store shows up here before a nightly run.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from app.config.constants.arangodb import AccessRule, Connectors
from app.connectors.sources.github_teams.issues import IssuesSync
from app.connectors.sources.github_teams.pull_requests import PullRequestsSync
from app.connectors.sources.linear.connector import LinearConnector
from app.connectors.sources.microsoft.common.outlook_folders import mail_sender
from app.connectors.utils.value_mapper import ValueMapper
from app.models.work_state import StateCategory
from app.sources.external.github.github_async import GhObject

from connectors.github_teams.github_expected import GitHubExpected
from connectors.jira.jira_expected import JiraExpected
from connectors.linear.linear_expected import LinearExpected
from connectors.linear.linear_test_utils import fetch_first_file_in_teams
from connectors.outlook.outlook_expected import OutlookExpected
from validation.graph_entity_validator import _field_values_equal, assert_graph_entity_matches

if TYPE_CHECKING:
    from app.models.entities import Record

pytestmark = pytest.mark.unit

_UPLOAD = "https://uploads.linear.app/org/abc/def/report.pdf"


_SPRINT, _POINTS = "customfield_10020", "customfield_10031"


class _JiraIssues:
    def __init__(self, fields: dict[str, Any]) -> None:
        self._fields = fields

    async def get_issue(self, issueIdOrKey: str) -> Any:
        body = {"id": "10001", "key": issueIdOrKey, "fields": self._fields}
        return SimpleNamespace(status=200, json=lambda: body)

    async def get_fields(self) -> SimpleNamespace:
        return SimpleNamespace(status=200, json=lambda: [
            {"id": "summary", "name": "Summary", "schema": {"type": "string", "system": "summary"}},
            {"id": _SPRINT, "name": "Sprint", "schema": {"custom": "com.pyxis.greenhopper.jira:gh-sprint"}},
            {"id": _POINTS, "name": "Story Points", "schema": {
                "custom": "com.atlassian.jira.plugin.system.customfieldtypes:float"}},
        ])


async def _ticket(fields: dict[str, Any]) -> tuple[Any, frozenset[str]]:
    base = {"summary": "s", "project": {"id": "10000"}, "issuetype": {"name": "Task", "hierarchyLevel": 0}}
    return await JiraExpected.ticket_record_and_unsettled(
        "QE-1", connector_id="c", datasource=_JiraIssues({**base, **fields}),
        site_base_url="https://example.atlassian.net",
    )


@pytest.mark.asyncio
async def test_a_jira_issue_with_a_null_security_level_is_open_to_its_project_only() -> None:
    ticket, unsettled = await _ticket({"security": None})
    assert ticket.access_rule == AccessRule.STRICT
    assert "access_rule" not in unsettled


@pytest.mark.asyncio
async def test_a_jira_issue_with_a_security_level_is_restricted() -> None:
    ticket, unsettled = await _ticket({"security": {"id": "10100", "name": "Staff"}})
    assert ticket.access_rule == AccessRule.RESTRICTED
    assert "access_rule" not in unsettled


@pytest.mark.asyncio
async def test_a_jira_issue_without_the_security_field_leaves_its_rule_uncompared() -> None:
    """A missing field is not a null level: the connector closes the issue when it
    knows of a security scheme and opens it to the project when there is none."""
    _ticket_record, unsettled = await _ticket({})
    assert "access_rule" in unsettled


@pytest.mark.asyncio
@pytest.mark.parametrize("category,resolution,expected", [
    ("new", None, StateCategory.NOT_STARTED),
    ("indeterminate", {"name": "Duplicate"}, StateCategory.IN_PROGRESS),
    ("done", {"name": "Done"}, StateCategory.DONE),
    ("done", {"name": "Won't Do"}, StateCategory.CANCELLED),
], ids=["new", "reopened-with-its-resolution", "done", "wont-do"])
async def test_a_jira_issue_takes_its_status_category(
    category: str, resolution: dict[str, str] | None, expected: StateCategory,
) -> None:
    status = {"name": "Any name", "statusCategory": {"key": category}}
    ticket, _unsettled = await _ticket({"status": status, "resolution": resolution})
    assert ticket.state_category is expected


@pytest.mark.asyncio
async def test_a_jira_issue_carries_its_labels_components_versions_sprints_and_points() -> None:
    ticket, _unsettled = await _ticket({
        "labels": ["export"], "components": [{"name": "API"}], "fixVersions": [{"name": "2.4"}], _POINTS: 5,
        _SPRINT: [{"id": 7, "name": "Sprint 7", "state": "closed"}, {"id": 8, "name": "Sprint 8", "state": "active"}],
    })
    assert (ticket.labels, ticket.components, ticket.fix_versions) == (["export"], ["API"], ["2.4"])
    assert ticket.iterations == ["Sprint 8", "Sprint 7"]
    assert ticket.iteration_ids == ["jira-sprint-10000-8", "jira-sprint-10000-7"]
    assert ticket.story_points == 5.0


def _read_back(record: Record) -> Record:
    """``record`` as the graph gives it back once stored: a category the connector left open is filled in."""
    return type(record).from_arango_record(record.to_arango_record(), record.to_arango_base_record())


_GH_REPO_ID = 77
_GH_PERSON = {"login": "octo", "id": 5}


def _github_item(kind: str, **changes: object) -> dict[str, Any]:
    return {
        "number": 3, "title": "Export fails", "body": "", "html_url": f"https://github.com/acme/widgets/{kind}/3",
        "state": "open", "created_at": "2026-10-01T08:00:00Z", "updated_at": "2026-10-02T08:00:00Z", "closed_at": None,
        "user": _GH_PERSON, "assignees": [_GH_PERSON], "labels": [{"name": "bug"}],
        "milestone": {"id": 9, "title": "v2.4 "}, **changes,
    }


def _github_sync() -> SimpleNamespace:
    """The parts of the GitHub connector its two mappings read."""
    connector = SimpleNamespace(
        logger=logging.getLogger("github-mapping"), connector_name=Connectors.GITHUB_TEAMS, connector_id="c",
        data_entities_processor=SimpleNamespace(org_id="o"), indexing_filters=None,
    )
    connector.issues = IssuesSync(connector)
    connector.issues._app_user_emails = {"5": "octo@example.com"}
    connector.pull_requests = PullRequestsSync(connector)
    return connector


_CLOSED = {"state": "closed", "closed_at": "2026-10-02T08:00:00Z"}
_PROCESSOR_FIELDS = frozenset({"created_at", "updated_at"})


@pytest.mark.asyncio
@pytest.mark.parametrize("changes,category", [
    ({}, "open"),
    ({**_CLOSED, "state_reason": "completed"}, "done"),
    ({**_CLOSED, "state_reason": "not_planned"}, "cancelled"),
    ({**_CLOSED, "state_reason": "duplicate"}, "cancelled"),
    ({**_CLOSED, "state_reason": None, "milestone": None}, "done"),
], ids=["open", "completed", "not-planned", "duplicate", "no-reason-no-milestone"])
async def test_a_github_issue_matches_what_the_connector_stores(changes: dict[str, Any], category: str) -> None:
    issue = _github_item("issues", **changes)
    sync = _github_sync()
    update = await sync.issues._process_issue_to_ticket(GhObject({"id": _GH_REPO_ID, "full_name": "acme/widgets"}),
                                                        GhObject(issue))
    stored = _read_back(update.record)
    assert stored.state_category == category
    assert_graph_entity_matches(
        GitHubExpected.ticket_record(issue, connector_id="c", repo_id=_GH_REPO_ID, emails={"5": "octo@example.com"}),
        stored, entity="ticket_record", skip_compare=_PROCESSOR_FIELDS,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("changes,category", [
    ({}, "open"),
    ({**_CLOSED, "merged_at": "2026-10-02T08:00:00Z"}, "done"),
    ({**_CLOSED, "merged_at": None, "milestone": None}, "cancelled"),
], ids=["open", "merged", "closed-unmerged-no-milestone"])
async def test_a_github_pull_request_matches_what_the_connector_stores(changes: dict[str, Any], category: str) -> None:
    pull = _github_item("pull", requested_reviewers=[_GH_PERSON], head={"sha": "abc123"}, **changes)
    sync = _github_sync()
    update = await sync.pull_requests.process_pull_request(
        GhObject({"id": _GH_REPO_ID, "full_name": "acme/widgets"}), GhObject(pull))
    stored = _read_back(update.record)
    assert stored.state_category == category
    assert_graph_entity_matches(
        GitHubExpected.pull_request_record(
            pull, connector_id="c", repo_id=_GH_REPO_ID, emails={"5": "octo@example.com"}),
        stored, entity="pull_request_record", skip_compare=_PROCESSOR_FIELDS,
    )


class _LinearIssues:
    def __init__(self, issue: dict[str, Any]) -> None:
        self._issue = issue

    async def issue(self, id: str) -> SimpleNamespace:  # noqa: A002 - the data source's own argument
        return SimpleNamespace(success=True, data={"issue": self._issue})

    async def issues(self, **_: Any) -> Any:
        return SimpleNamespace(success=True, data={"issues": {"nodes": [self._issue], "pageInfo": {}}})

    async def projects(self, **_: Any) -> Any:
        return SimpleNamespace(success=True, data={"projects": {"nodes": [], "pageInfo": {}}})


def _issue(description: str, comment_body: str) -> dict[str, Any]:
    return {
        "id": "issue-1",
        "url": "https://linear.app/org/issue/ENG-1/title",
        "createdAt": "2026-10-26T14:34:12.933Z",
        "updatedAt": "2026-10-26T14:39:08.941Z",
        "description": description,
        "comments": {"nodes": [{
            "id": "comment-1",
            "body": comment_body,
            "url": "https://linear.app/org/issue/ENG-1/title#comment-7e1106a2",
            "createdAt": "2026-10-26T14:38:41.189Z",
            "updatedAt": "2026-10-26T14:38:42.427Z",
        }]},
    }


@pytest.mark.asyncio
async def test_a_linear_file_in_a_comment_takes_the_comments_link_and_times() -> None:
    found = await fetch_first_file_in_teams(_LinearIssues(_issue("", f"[report.pdf]({_UPLOAD})")), ["t"])
    assert found is not None
    assert found["parent_external_id"] == "issue-1"
    assert found["parent_weburl"] == "https://linear.app/org/issue/ENG-1/title#comment-7e1106a2"
    assert (found["parent_created_at"], found["parent_updated_at"]) == (1793025521189, 1793025522427)


@pytest.mark.asyncio
async def test_a_linear_file_in_the_description_takes_the_issues_link_and_times() -> None:
    found = await fetch_first_file_in_teams(_LinearIssues(_issue(f"[report.pdf]({_UPLOAD})", "")), ["t"])
    assert found is not None
    assert found["parent_weburl"] == "https://linear.app/org/issue/ENG-1/title"
    assert (found["parent_created_at"], found["parent_updated_at"]) == (1793025252933, 1793025548941)


def _linear_connector() -> LinearConnector:
    connector = LinearConnector.__new__(LinearConnector)
    connector.logger = logging.getLogger("linear-mapping")
    connector.value_mapper = ValueMapper()
    connector.connector_name, connector.connector_id = Connectors.LINEAR, "c"
    connector.data_entities_processor = SimpleNamespace(org_id="o")
    return connector


_LINEAR_ISSUES = {
    "bare": {"state": {"name": "Backlog", "type": "backlog"}, "priority": 0},
    "in-a-named-cycle": {
        "state": {"name": "In Review", "type": "started"}, "priority": 2, "estimate": 3,
        "cycle": {"id": "cyc-1", "name": "Launch", "number": 12}, "dueDate": "2026-11-05",
        "projectMilestone": {"id": "m-1", "name": "Beta"}, "labels": {"nodes": [{"name": "Bug"}, {"name": "export"}]},
        "parent": {"id": "issue-0"},
    },
    "completed-in-an-unnamed-cycle": {
        "state": {"name": "Done", "type": "completed"}, "cycle": {"id": "cyc-2", "name": None, "number": 13},
        "completedAt": "2026-10-27T10:00:00.000Z",
    },
    "canceled-under-its-own-name": {
        "state": {"name": "Won't fix", "type": "canceled"}, "canceledAt": "2026-10-28T10:00:00.000Z",
    },
}


def _linear_issue(kind: str) -> dict[str, Any]:
    person = {"id": "p", "email": "ana@example.com", "displayName": "ana"}
    return {**_issue("", ""), "identifier": "ENG-1", "title": "Export fails", "team": {"id": "team-1"},
            "creator": person, "assignee": person, **_LINEAR_ISSUES[kind]}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", _LINEAR_ISSUES)
async def test_a_linear_issue_matches_what_the_connector_stores(kind: str) -> None:
    issue = _linear_issue(kind)
    stored = _read_back(_linear_connector()._transform_issue_to_ticket_record(issue, "team-1", None))
    assert stored.state_category is not None
    assert_graph_entity_matches(
        await LinearExpected.ticket_record("issue-1", connector_id="c", datasource=_LinearIssues(issue)),
        stored, entity="ticket_record", skip_compare=_PROCESSOR_FIELDS,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", _LINEAR_ISSUES)
async def test_a_linear_ancestor_stub_matches_what_the_sweep_stores(kind: str) -> None:
    issue = _linear_issue(kind)
    stub = SimpleNamespace(id="s", version=0, external_record_id="issue-1", external_record_group_id="team-1")
    stored = _read_back(_linear_connector()._build_ancestor_stub(issue, stub))
    assert_graph_entity_matches(
        await LinearExpected.placeholder_stub(
            "issue-1", connector_id="c", datasource=_LinearIssues(issue), team_id="team-1"),
        stored, entity="ticket_record", skip_compare=_PROCESSOR_FIELDS,
    )


@pytest.mark.parametrize("name,expected", [
    ("Ana Lopez", '"Ana Lopez" <ana@example.com>'),
    ('Ana "AL" Lopez', '"Ana \\"AL\\" Lopez" <ana@example.com>'),
    ("Ana@Example.com", "ana@example.com"),
    (None, "ana@example.com"),
], ids=["name", "quotes", "address-as-name", "no-name"])
def test_an_outlook_sender_is_written_as_the_connector_writes_it(name: str | None, expected: str) -> None:
    sender = SimpleNamespace(email_address=SimpleNamespace(name=name, address="ana@example.com"))
    post = SimpleNamespace(id="p", from_=sender, received_date_time=None)
    record = OutlookExpected.group_mail_record(post, "topic", "thread", connector_id="c", group_id="g")
    assert record.from_email == mail_sender(sender) == expected


_SHEET = "https://docs.google.com/spreadsheets/d/1hTeU/edit?usp=drivesdk&rtpof=true&sd=true"


def test_a_google_file_link_matches_with_or_without_the_owner_id() -> None:
    with_owner = _SHEET.replace("usp=drivesdk&", "usp=drivesdk&ouid=117598620009786072320&")
    assert _field_values_equal("weburl", with_owner, _SHEET)


def test_a_google_file_link_still_differs_on_any_other_parameter() -> None:
    assert not _field_values_equal("weburl", _SHEET, _SHEET.replace("sd=true", "sd=false"))
    assert not _field_values_equal("weburl", _SHEET, _SHEET.replace("/1hTeU/", "/other/"))


def test_other_links_compare_exactly() -> None:
    assert not _field_values_equal("weburl", "https://example.com/a?ouid=1", "https://example.com/a")
    assert not _field_values_equal(
        "weburl", "https://linear.app/org/issue/ENG-1/title#comment-1", "https://linear.app/org/issue/ENG-1/title")


def test_a_google_file_link_keeps_its_encoding_and_fragment() -> None:
    sheet = "https://docs.google.com/spreadsheets/d/1hTeU/edit?q=a%20b&ouid=1#gid=0"
    assert _field_values_equal("weburl", sheet, sheet.replace("&ouid=1", ""))
    assert not _field_values_equal("weburl", sheet, sheet.replace("a%20b", "a+b"))
    assert not _field_values_equal("weburl", sheet, sheet.replace("#gid=0", "#gid=1"))
    assert _field_values_equal(
        "weburl", "https://docs.google.com/document/d/1/edit?ouid=1", "https://docs.google.com/document/d/1/edit")


def test_edition_fields_compare_as_the_stored_record_reads_them_back() -> None:
    # A key the source stopped giving is written as None to clear it, and the read drops it.
    assert _field_values_equal("edition_fields", {"a": 1, "b": None}, {"a": 1})
    assert _field_values_equal("edition_fields", {"b": None}, None)
    assert _field_values_equal("edition_fields", None, None)
    assert not _field_values_equal("edition_fields", {"a": 1}, {"a": 2})
    assert not _field_values_equal("edition_fields", {"a": 1}, None)


_MD5 = "9e107d9d372bb6826bd81d3542a419d6"


@pytest.mark.parametrize(("expected", "stored", "same"), [
    (None, None, True),
    (None, _MD5, True),  # indexing has hashed what it read
    (None, "", False),
    (None, "not-a-checksum", False),
    (_MD5, _MD5, True),
    (_MD5, _MD5[::-1], False),
    (_MD5, None, False),
])
def test_only_a_checksum_the_source_did_not_give_may_come_from_indexing(
    expected: str | None, stored: str | None, *, same: bool,
) -> None:
    assert _field_values_equal("md5_hash", expected, stored) is same
