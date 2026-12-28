"""Jira Cloud issue sync, driven over a fake Atlassian API with its real OAuth client.

The connector, Jira client, request builder and HTTP client are real; every HTTP
request is answered by an in-memory stub and our databases are in-memory fakes.
Retry waits are recorded rather than slept (see conftest ``backoff_sleeps``).
"""

import contextlib
import json
import logging
from collections.abc import Callable, Iterator
from datetime import datetime
from typing import Any, Optional
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest
from atlassian_behaviour_fakes import (
    AtlassianApiStub,
    FakeCheckpointStore,
    FakeConfigService,
    StoredGrantLists,
    json_response,
    run_full_sync,
)
from atlassian_cloud_fakes import (
    CLOUD_ID,
    SITE,
    CloudRecordsDb,
    RecordingNotifications,
    bearer,
    drain_notifications,
    oauth_config,
    one_site,
    route_every_http_client,
)
from fastapi import HTTPException

from app.config.constants.arangodb import Connectors
from app.connectors.core.base.connector.connector_service import BaseConnector
from app.connectors.core.base.connector.failure_notices import ReconnectRequiredError
from app.connectors.core.sync.run_context import (
    SyncRunStats,
    bind_run_stats,
    reset_run_stats,
    unread_parts,
)
from app.connectors.core.sync.sync_errors import classify_sync_error
from app.connectors.sources.atlassian.core.people import WITHDRAW_HOLD_KEY
from app.connectors.sources.atlassian.core.read_outcome import StoredAccessReadError
from app.connectors.sources.atlassian.jira_cloud.connector import (
    IncompleteSyncError,
    JiraConnector,
)
from app.connectors.utils.record_ids import new_record_id
from app.models.entities import (
    AppUser,
    FileRecord,
    Record,
    RecordGroup,
    RecordGroupType,
    RecordType,
    TicketRecord,
)
from app.models.permission import EntityType, Permission, PermissionType
from app.sources.client.jira.jira import JiraRESTClientViaToken
from app.sources.external.jira.jira import JiraDataSource
from tests.support.log_capture import assert_not_logged, logged_line

CONNECTOR_ID = "jira-cloud-1"
JIRA = f"/ex/jira/{CLOUD_ID}/rest/api/3"
SEARCH = f"{JIRA}/search/jql"


def issue(num: int, updated: str, project: str = "ENG", attachments: Optional[list] = None) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "summary": f"Issue {num}",
        "issuetype": {"name": "Task"},
        "status": {"name": "To Do"},
        "priority": {"name": "Medium"},
        "created": "2024-05-01T09:00:00.000+0000",
        "updated": updated,
        "project": {"id": "10000", "key": project},
    }
    if attachments:
        fields["attachment"] = attachments
    return {"id": str(num), "key": f"{project}-{num}", "fields": fields}


def project(key: str, pid: str) -> tuple[RecordGroup, list]:
    group = RecordGroup(
        org_id="org-1", name=key, short_name=key, external_group_id=pid,
        connector_name=Connectors.JIRA, connector_id=CONNECTOR_ID, group_type=RecordGroupType.PROJECT,
    )
    return group, []


class IssueSearch:
    """Answers the JQL search per project and page token; remembers each request body."""

    def __init__(self) -> None:
        self.pages: dict[tuple[str, Optional[str]], Any] = {}
        self.issues_by_id: dict[str, dict[str, Any]] = {}
        self.bodies: list[dict[str, Any]] = []
        self.tokens: list[str] = []

    def add(self, project_key: str, token: Optional[str], response: object) -> None:
        self.pages[(project_key, token)] = response
        for page in response if isinstance(response, list) else [response]:
            for found in page.get("issues", []) if isinstance(page, dict) else []:
                self.issues_by_id[str(found.get("id"))] = found

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        key = body["jql"].split('project = "')[1].split('"')[0]
        if body.get("fields") == ID_FIELDS:
            # As Jira does: the ids of all the project's issues, whatever page of changes is queued.
            return json_response({"issues": [{"id": i} for i, found in self.issues_by_id.items()
                                             if found["fields"]["project"]["key"] == key], "isLast": True})
        self.bodies.append(body)
        self.tokens.append(bearer(request))
        if "id in (" in body["jql"]:
            # As Jira does: only the named issues, as last queued for the project, without using up its pages.
            ids = {i.strip() for i in body["jql"].split("id in (")[1].split(")")[0].split(",")}
            return json_response({"issues": [i for i in self.issues_by_id.values() if str(i.get("id")) in ids]})
        if "parent in (" in body["jql"]:
            # As Jira does: only the children of the named issues, without using up the
            # pages queued for the project's own search.
            ids = {i.strip() for i in body["jql"].split("parent in (")[1].split(")")[0].split(",")}
            pool = self.pages.get((key, None), {"issues": []})
            pool = pool[0] if isinstance(pool, list) else pool
            issues = pool.get("issues", []) if isinstance(pool, dict) else []
            return json_response({"issues": [
                i for i in issues if str(((i.get("fields") or {}).get("parent") or {}).get("id")) in ids]})
        answer = self.pages.get((key, body.get("nextPageToken")), {"issues": []})
        if isinstance(answer, list):
            answer = answer.pop(0) if len(answer) > 1 else answer[0]
        return answer if isinstance(answer, httpx.Response) else json_response(answer)


@pytest.fixture
def db() -> CloudRecordsDb:
    return CloudRecordsDb()


class JiraSiteStub(AtlassianApiStub):
    """The connector's own account ("me") has Jira product access, as on any site it syncs: it is a member of every
    group the application role answer names, on that group's last member page (so paging is left as staged). A test that takes its access away sets
    ``own_account_licensed`` False and answers /myself with no application role."""

    def __init__(self) -> None:
        super().__init__()
        self.own_account_licensed = True
        self._product_groups: set[str] = set()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        response = super().__call__(request)
        if not self.own_account_licensed or response.status_code != 200:
            return response
        if request.url.path == f"{JIRA}/applicationrole" and isinstance(roles := response.json(), list):
            self._product_groups |= {
                g.get("groupId") for role in roles if isinstance(role, dict)
                for g in role.get("groupDetails") or [] if isinstance(g, dict)
            }
        query = AtlassianApiStub.query(request)
        if (request.url.path == f"{JIRA}/group/member" and query.get("groupId") in self._product_groups
                and isinstance(page := response.json(), dict) and page.get("isLast") is True
                and isinstance(page.get("values"), list)):
            return json_response({**page, "values": [*page["values"], {"accountId": "me"}]})
        return response


MYSELF = {"accountId": "me", "emailAddress": "sync@acme.com", "timeZone": "America/New_York",
          "applicationRoles": {"size": 1, "items": [{"key": "jira-software"}]}}


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> JiraSiteStub:
    stub = JiraSiteStub()
    route_every_http_client(monkeypatch, stub)
    one_site(stub)
    stub.on("GET", f"{JIRA}/myself", MYSELF)
    return stub


@pytest.fixture
def search(api: AtlassianApiStub) -> IssueSearch:
    handler = IssueSearch()
    api.on("POST", SEARCH, handler)
    return handler


async def ready_connector(db, checkpoints: FakeCheckpointStore) -> tuple[JiraConnector, FakeConfigService]:
    config_service = FakeConfigService(CONNECTOR_ID, oauth_config())
    connector = JiraConnector(logging.getLogger("test.jira_cloud"), db, checkpoints, config_service, CONNECTOR_ID, "team", "creator-1")
    connector._notification_service = RecordingNotifications()
    assert await connector.init() is True
    return connector, config_service


def tickets(db: CloudRecordsDb) -> dict[str, Any]:
    return {k: r for k, r in db.records.items() if isinstance(r, TicketRecord)}


class TestOAuthClient:
    async def test_init_uses_the_real_client_and_learns_the_account_timezone(self, api, db, checkpoints) -> None:
        connector, _ = await ready_connector(db, checkpoints)

        assert type(connector.data_source) is JiraDataSource
        assert type(connector.external_client.get_client()) is JiraRESTClientViaToken
        assert connector.site_url == SITE
        assert connector._jql_timezone == ZoneInfo("America/New_York")
        assert bearer(api.calls("GET", f"{JIRA}/myself")[0]) == "Bearer fake-access-1"

    async def test_a_refreshed_token_is_used_for_the_next_search(self, api, db, checkpoints, search) -> None:
        connector, config_service = await ready_connector(db, checkpoints)
        config_service.config["credentials"]["access_token"] = "fake-access-2"

        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)

        assert search.tokens == ["Bearer fake-access-2"]

    async def test_a_lost_token_fails_the_project_without_calling_jira(self, api, db, checkpoints, search) -> None:
        connector, config_service = await ready_connector(db, checkpoints)
        config_service.config["credentials"]["access_token"] = ""

        stats = await connector._sync_all_project_issues([project("ENG", "10000")], [], None)

        assert stats["failed_project_keys"] == ["ENG"]
        assert search.bodies == []
        with pytest.raises(HTTPException) as err:
            await connector._get_fresh_datasource()
        assert err.value.status_code == 409 and "Check its settings" in err.value.detail


class TestIssuePagination:
    async def test_all_pages_are_read_and_the_next_run_starts_after_the_last_issue(self, api, db, checkpoints, search) -> None:
        subtask = issue(4, "2024-05-02T09:00:00.000+0000")
        subtask["fields"]["issuetype"] = {"name": "Sub-task", "subtask": True, "hierarchyLevel": -1}
        subtask["fields"]["parent"] = {"id": "1", "key": "ENG-1"}
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000"), issue(2, "2024-05-01T11:00:00.000+0000")], "nextPageToken": "T2"})
        search.add("ENG", "T2", {"issues": [subtask, issue(3, "2024-05-02T15:30:00.000+0000", attachments=[
            {"id": "900", "filename": "log.txt", "mimeType": "text/plain", "size": 12, "created": "2024-05-02T15:00:00.000+0000"},
        ])]})
        connector, _ = await ready_connector(db, checkpoints)

        stats = await connector._sync_all_project_issues([project("ENG", "10000")], [], None)

        assert set(tickets(db)) == {"1", "2", "3", "4"}
        assert stats["total_synced"] >= 4 and stats["failed_project_keys"] == []
        assert [b.get("nextPageToken") for b in search.bodies if "parent in (" not in b["jql"]] == [None, "T2"]
        assert search.bodies[0]["jql"] == 'project = "ENG" ORDER BY updated ASC, id ASC'
        # A project's first read reaches every sub-task itself, so none is read a second time.
        assert not [b for b in search.bodies if "parent in (" in b["jql"]]
        assert tickets(db)["4"].parent_external_record_id == "1"
        assert sum(r.external_record_id == "4" for batch in db.record_batches for r in batch) == 1
        attachment = db.records["attachment_900"]
        assert isinstance(attachment, FileRecord) and attachment.parent_external_record_id == "3"
        assert db.records["1"].weburl == f"{SITE}/browse/ENG-1"

        saved = checkpoints.values_for("project_ENG")
        last = int(datetime.fromisoformat("2024-05-02T15:30:00+00:00").timestamp() * 1000)
        assert saved["last_issue_updated"] == last

        search.bodies.clear()
        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)
        assert search.bodies[0]["jql"] == 'project = "ENG" AND updated > "2024-05-02 11:28" ORDER BY updated ASC, id ASC', (
            "the cut is written in the Jira account's timezone (New York), not UTC, "
            "and reads 2 minutes back for issues the search index returned late"
        )

    async def test_an_unchanged_issue_seen_again_is_not_rewritten(self, api, db, checkpoints, search) -> None:
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, _ = await ready_connector(db, checkpoints)
        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)
        batches_after_first = len(db.record_batches)
        first_id = db.records["1"].id

        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)

        assert db.records["1"].id == first_id
        assert len(db.record_batches) == batches_after_first, "nothing re-saved for an unchanged issue"
        assert db.content_updates == []

    async def test_an_edited_issue_is_sent_as_an_update(self, api, db, checkpoints, search) -> None:
        search.add("ENG", None, [
            {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]},
            {"issues": [issue(1, "2024-05-03T10:00:00.000+0000")]},
        ])
        connector, _ = await ready_connector(db, checkpoints)
        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)
        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)

        (updated,) = db.content_updates
        assert updated.external_record_id == "1" and updated.version == 1

    async def test_one_malformed_issue_does_not_drop_the_page(self, api, db, checkpoints, search) -> None:
        broken = {"id": "2", "key": "ENG-2", "fields": {"summary": "x", "issuetype": "not-an-object", "updated": "2024-05-01T10:00:00.000+0000"}}
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000"), broken, issue(3, "2024-05-01T10:01:00.000+0000")]})
        connector, _ = await ready_connector(db, checkpoints)

        stats = await connector._sync_all_project_issues([project("ENG", "10000")], [], None)

        assert set(tickets(db)) == {"1", "3"}
        assert stats["failed_project_keys"] == []

    async def test_a_page_that_times_out_is_asked_for_in_halves(self, api, db, checkpoints, search) -> None:
        sizes = slow_above(api, search, 25)
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, _ = await ready_connector(db, checkpoints)

        stats = await connector._sync_all_project_issues([project("ENG", "10000")], [], None)

        assert stats["failed_project_keys"] == [] and "1" in db.records
        assert list(dict.fromkeys(sizes)) == [100, 50, 25]

    async def test_a_page_that_never_arrives_fails_the_project_at_the_smallest_page_size(
        self, api, db, checkpoints, search
    ) -> None:
        sizes = slow_above(api, search, 0)
        connector, _ = await ready_connector(db, checkpoints)

        stats = await connector._sync_all_project_issues([project("ENG", "10000")], [], None)

        assert stats["failed_project_keys"] == ["ENG"]
        assert list(dict.fromkeys(sizes)) == [100, 50, 25, 12, 10]


def slow_above(api: AtlassianApiStub, search: "IssueSearch", page_size: int) -> list[int]:
    """Searches for more than ``page_size`` issues time out; returns every page size asked for."""
    sizes: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sizes.append(json.loads(request.content)["maxResults"])
        if sizes[-1] > page_size:
            raise httpx.ReadTimeout("timed out", request=request)
        return search(request)

    api.on("POST", SEARCH, handler)
    return sizes


class TestRateLimits:
    async def test_retry_after_is_honoured_then_the_search_succeeds(self, api, db, checkpoints, search, backoff_sleeps) -> None:
        search.add("ENG", None, [
            json_response({"message": "slow down"}, status=429, headers={"Retry-After": "7"}),
            {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]},
        ])
        connector, _ = await ready_connector(db, checkpoints)

        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)

        assert backoff_sleeps == [7.0]
        assert "1" in db.records

    async def test_a_huge_retry_after_is_capped_so_the_sync_does_not_stall(self, api, db, checkpoints, search, backoff_sleeps) -> None:
        search.add("ENG", None, [
            json_response({}, status=429, headers={"Retry-After": "3600"}),
            {"issues": []},
        ])
        connector, _ = await ready_connector(db, checkpoints)

        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)

        assert backoff_sleeps == [60.0]

    async def test_persistent_throttling_fails_only_that_project_and_keeps_its_checkpoint(
        self, api, db, checkpoints, search, backoff_sleeps
    ) -> None:
        search.add("ENG", None, json_response({}, status=429))
        search.add("OPS", None, {"issues": [issue(5, "2024-05-01T10:00:00.000+0000", project="OPS")]})
        connector, _ = await ready_connector(db, checkpoints)

        stats = await connector._sync_all_project_issues([project("ENG", "10000"), project("OPS", "10001")], [], None)

        assert stats["failed_project_keys"] == ["ENG"]
        assert "5" in db.records
        eng_attempts = [b for b in search.bodies if '"ENG"' in b["jql"]]
        assert len(eng_attempts) == 4, "gives up after the retry cap"
        assert len(backoff_sleeps) == 3 and all(0 < s <= 60 for s in backoff_sleeps)
        # No cursor is saved, so the next sync reads the project from the start; the holders it could not read are
        # marked unknown before the walk.
        saved = checkpoints.values_for("project_ENG")
        assert saved["last_sync_time"] is None and saved["last_issue_updated"] is None
        assert saved["browse_holders"] == "?"

    async def test_a_failure_part_way_resumes_from_the_last_saved_page(self, api, db, checkpoints, search) -> None:
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")], "nextPageToken": "T2"})
        search.add("ENG", "T2", json_response({"errorMessages": ["boom"]}, status=500))
        connector, _ = await ready_connector(db, checkpoints)

        stats = await connector._sync_all_project_issues([project("ENG", "10000")], [], None)

        assert stats["failed_project_keys"] == ["ENG"]
        assert "1" in db.records
        resume_at = checkpoints.values_for("project_ENG")["last_issue_updated"]
        assert resume_at == int(datetime.fromisoformat("2024-05-01T10:00:00+00:00").timestamp() * 1000)

        search.bodies.clear()
        search.add("ENG", None, {"issues": []})
        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)
        assert 'updated > "2024-05-01 05:58"' in search.bodies[0]["jql"], "the saved cursor, less the 2-minute overlap"

    async def test_network_drops_are_retried(self, api, db, checkpoints, search, backoff_sleeps) -> None:
        calls = {"n": 0}

        def flaky(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] == 1:
                raise httpx.ReadError("connection reset", request=request)
            return search(request)

        api.on("POST", SEARCH, flaky)
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, _ = await ready_connector(db, checkpoints)

        stats = await connector._sync_all_project_issues([project("ENG", "10000")], [], None)

        assert stats["failed_project_keys"] == [] and "1" in db.records
        assert backoff_sleeps == [0.5]

    @pytest.mark.parametrize("status", [502, 503, 504])
    async def test_a_gateway_error_is_retried_like_a_rate_limit(self, api, site_db, checkpoints, search, status) -> None:
        stub_site(api)
        api.on("GET", f"{JIRA}/group/bulk", [
            json_response({"message": "gateway"}, status=status),
            {"values": [{"groupId": "grp-dev", "name": "devs"}], "isLast": True},
        ])
        connector, _ = await ready_connector(site_db, checkpoints)

        await connector.run_sync()

        assert len(api.calls("GET", f"{JIRA}/group/bulk")) == 2
        assert saved_members(site_db, "grp-dev") == ["ana@acme.com"]


class SiteDb(StoredGrantLists, CloudRecordsDb):
    """Adds the role writes and the PipesHub user a full Jira Cloud sync needs."""

    def __init__(self) -> None:
        super().__init__()
        self.active_users = [type("U", (), {"email": "ana@acme.com"})()]
        self.app_roles: dict[str, list[Any]] = {}

    async def on_new_app_roles(self, roles: list[tuple[Any, list[Any]]]) -> None:
        for role, members in roles:
            self.app_roles[role.source_role_id] = list(members)

    async def withdraw_team_app_edge(self, connector_id: str) -> None:
        self.team_gate_open = False

    async def unlink_authenticator(self, connector_id: str) -> None:
        # The connector's own account is not confirmed on this site (no /myself answer): its link goes.
        self.authenticator_unlinked = True

    async def get_nodes_by_filters(
        self, collection: str, filters: dict[str, Any], return_fields: list[str] | None = None, *,
        raise_on_error: bool = False,
    ) -> list[dict[str, Any]]:
        """The stored project and role nodes, with the fields the connector asks for."""
        if collection == "roles":
            return [{"externalRoleId": role_id} for role_id in self.app_roles]
        assert collection == "recordGroups", collection
        return [{"externalGroupId": g.external_group_id, "shortName": g.short_name} for g in self.record_groups.values()]

    async def on_app_role_deleted(self, external_role_id: str, connector_id: str) -> None:
        self.app_roles.pop(external_role_id, None)


def stub_site(api: AtlassianApiStub) -> None:
    """One project (ENG) readable by one group (devs, whose only member is Ana), also its Developers role."""
    ana = {"accountId": "acc-ana", "accountType": "atlassian", "active": True, "emailAddress": "ana@acme.com", "displayName": "Ana"}
    api.on("GET", f"{JIRA}/users/search", lambda r: json_response([ana] if AtlassianApiStub.query(r).get("startAt") == "0" else []))
    api.on("GET", f"{JIRA}/group/bulk", {"values": [{"groupId": "grp-dev", "name": "devs"}], "isLast": True})
    api.on("GET", f"{JIRA}/group/member", {"values": [{"accountId": "acc-ana"}], "isLast": True})
    api.on("GET", f"{JIRA}/project/search", {"values": [{"id": "10000", "key": "ENG", "name": "Engineering"}], "isLast": True})
    api.on("GET", f"{JIRA}/project/ENG/permissionscheme", {"id": 1})
    api.on("GET", f"{JIRA}/permissionscheme/1/permission", {"permissions": [
        {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "parameter": "devs", "value": "grp-dev"}},
    ]})
    api.on("GET", f"{JIRA}/project/ENG/role", {"Developers": f"{SITE}{JIRA}/project/ENG/role/10002"})
    # Jira product access: one role, granted through one group (whose members the group/member route answers).
    api.on("GET", f"{JIRA}/applicationrole", json_response([{"key": "jira-software", "groupDetails": [
        {"groupId": "grp-sw", "name": "jira-software-users"}]}]))
    api.on("GET", f"{JIRA}/project/ENG/role/10002", {
        "name": "Developers", "actors": [{"type": "atlassian-group-role-actor", "name": "devs", "groupId": "grp-dev"}],
    })


def groups_in_two_pages(api: AtlassianApiStub, second_page: object) -> None:
    """A full first page of other groups; devs (the Developers role's group) is on the second."""
    first = {"values": [{"groupId": f"grp-{i}", "name": f"team-{i}"} for i in range(50)], "isLast": False}

    def bulk(request: httpx.Request) -> httpx.Response:
        if AtlassianApiStub.query(request).get("startAt") == "0":
            return json_response(first)
        return second_page if isinstance(second_page, httpx.Response) else json_response(second_page)

    api.on("GET", f"{JIRA}/group/bulk", bulk)


def by_start(pages: dict[str, object]) -> Callable[[httpx.Request], httpx.Response]:
    """Answer each startAt with its page; a page may be a payload or a prepared response."""
    def handler(request: httpx.Request) -> httpx.Response:
        page = pages[AtlassianApiStub.query(request).get("startAt", "0")]
        return page if isinstance(page, httpx.Response) else json_response(page)
    return handler


def two_users(api: AtlassianApiStub) -> None:
    people = [
        {"accountId": "acc-ana", "accountType": "atlassian", "active": True, "emailAddress": "ana@acme.com", "displayName": "Ana"},
        {"accountId": "acc-bo", "accountType": "atlassian", "active": True, "emailAddress": "bo@acme.com", "displayName": "Bo"},
    ]
    api.on("GET", f"{JIRA}/users/search", lambda r: json_response(people if AtlassianApiStub.query(r).get("startAt") == "0" else []))


@pytest.fixture
def site_db() -> SiteDb:
    return SiteDb()


def acl(db: SiteDb, group: str = "10000") -> list[tuple[str, Optional[str], Optional[str]]]:
    return sorted(((str(p.entity_type), p.external_id, p.email) for p in db.record_group_permissions[group]), key=str)


def saved_members(db: SiteDb, group_id: str) -> list[str]:
    """Members from the last time the group was saved."""
    return [[u.email for u in members] for g, members in db.user_groups if g.source_user_group_id == group_id][-1]


class TestAccessControlSafety:
    async def test_a_failed_permission_scheme_read_does_not_wipe_the_project_acl(self, api, site_db, checkpoints, search) -> None:
        stub_site(api)
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        before = acl(site_db)
        assert before, "the first sync grants access"

        api.on("GET", f"{JIRA}/project/ENG/permissionscheme", json_response({"errorMessages": ["oops"]}, status=500))
        await connector.run_sync()

        assert acl(site_db) == before

    @pytest.mark.parametrize("path", ["project/ENG/permissionscheme", "permissionscheme/1/permission"])
    @pytest.mark.parametrize("roles_refused", [False, True])
    async def test_a_refused_scheme_keeps_the_stored_access_until_it_is_read_again(
        self, api, site_db, checkpoints, search, fresh_notification_memory, path, roles_refused
    ) -> None:
        stub_site(api)
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        # Ana holds a grant of her own too: with the scheme refused, nothing says it is gone.
        site_db.record_group_permissions["10000"].append(
            Permission(entity_type=EntityType.USER, external_id="acc-ana", email="ana@acme.com", type=PermissionType.READ))
        before = acl(site_db)
        api.on("GET", f"{JIRA}/{path}", json_response({"errorMessages": ["no"]}, status=403))
        if roles_refused:
            api.on("GET", f"{JIRA}/applicationrole", json_response({"errorMessages": ["no"]}, status=403))

        token = bind_run_stats(SyncRunStats())
        try:
            await connector.run_sync()
            assert unread_parts() == 1 + roles_refused, "the run ends partial, not succeeded"
        finally:
            reset_run_stats(token)
        assert acl(site_db) == before, "a refusal doesn't say who left the project"
        await drain_notifications(connector)
        [notice] = [n for n in connector._notification_service.sent if "permissions for project ENG" in n["title"]]
        assert "keeps the access it last read, even for someone since removed" in notice["message"]

        checkpoints.sync_points.clear()
        await run_full_sync(connector, site_db)
        assert acl(site_db) == before, "kept through a full sync's unlink"

        stub_site(api)
        api.on("GET", f"{JIRA}/permissionscheme/1/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "parameter": "ops", "value": "grp-ops"}}]})
        await connector.run_sync()
        assert acl(site_db) == [("EntityType.GROUP", "grp-ops", None)], "the real access, removals included"

    async def test_a_forbidden_scheme_with_no_jira_account_email_keeps_the_project_acl(self, api, site_db, checkpoints, search) -> None:
        stub_site(api)
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        before = acl(site_db)

        connector._authenticated_jira_email = None
        api.on("GET", f"{JIRA}/project/ENG/permissionscheme", json_response({"errorMessages": ["no"]}, status=403))
        await connector.run_sync()

        assert acl(site_db) == before, "a 403 doesn't mean no one can see the project"

    async def test_a_forbidden_scheme_falls_back_to_the_jira_account_when_its_email_is_known(self, api, site_db, checkpoints, search) -> None:
        stub_site(api)
        api.on("GET", f"{JIRA}/project/ENG/permissionscheme", json_response({"errorMessages": ["no"]}, status=403))
        connector, _ = await ready_connector(site_db, checkpoints)

        await connector.run_sync()

        assert acl(site_db) == [("EntityType.USER", "me", "sync@acme.com")], "the Jira account, named by its id and address"

    async def test_an_unreadable_permission_scheme_still_syncs_the_projects_issues(self, api, site_db, checkpoints, search) -> None:
        stub_site(api)
        api.on("GET", f"{JIRA}/project/ENG/permissionscheme", json_response({"errorMessages": ["oops"]}, status=500))
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, _ = await ready_connector(site_db, checkpoints)

        await connector.run_sync()

        assert "10000" not in site_db.record_group_permissions, "no empty access list is written"
        assert "1" in tickets(site_db)

    async def test_a_failed_member_read_keeps_the_group_and_the_roles_that_include_it(self, api, site_db, checkpoints, search) -> None:
        stub_site(api)
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        assert saved_members(site_db, "grp-dev") == ["ana@acme.com"]
        assert [m.email for m in site_db.app_roles["ENG_10002"]] == ["ana@acme.com"], "Ana is in the role only through devs"

        api.on("GET", f"{JIRA}/group/member", json_response({"errorMessages": ["busy"]}, status=503))
        await connector.run_sync()

        assert saved_members(site_db, "grp-dev") == ["ana@acme.com"]
        assert [m.email for m in site_db.app_roles["ENG_10002"]] == ["ana@acme.com"]

    async def test_a_failed_later_page_of_groups_keeps_the_roles(self, api, site_db, checkpoints, search) -> None:
        stub_site(api)
        groups_in_two_pages(api, {"values": [{"groupId": "grp-dev", "name": "devs"}], "isLast": True})
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        assert [m.email for m in site_db.app_roles["ENG_10002"]] == ["ana@acme.com"], "Ana is in the role only through devs"

        groups_in_two_pages(api, json_response({"errorMessages": ["busy"]}, status=503))
        await connector.run_sync()

        assert [m.email for m in site_db.app_roles["ENG_10002"]] == ["ana@acme.com"]

    async def test_an_unreadable_group_list_skips_role_sync(self, api, site_db, checkpoints, search) -> None:
        stub_site(api)
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        role_reads = len(api.calls("GET", f"{JIRA}/project/ENG/role"))

        api.on("GET", f"{JIRA}/group/bulk", json_response({"errorMessages": ["busy"]}, status=503))
        await connector.run_sync()

        assert [m.email for m in site_db.app_roles["ENG_10002"]] == ["ana@acme.com"]
        assert len(api.calls("GET", f"{JIRA}/project/ENG/role")) == role_reads, "roles are not synced this run"

    async def test_a_group_that_fails_to_process_keeps_the_roles_that_include_it(self, api, site_db, checkpoints, search) -> None:
        stub_site(api)
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()

        api.on("GET", f"{JIRA}/group/bulk", {"values": [{"groupId": "grp-dev", "name": 404}], "isLast": True})
        await connector.run_sync()

        assert [m.email for m in site_db.app_roles["ENG_10002"]] == ["ana@acme.com"]
        assert saved_members(site_db, "grp-dev") == ["ana@acme.com"], "the group is not saved again"

    async def test_a_left_out_addons_group_does_not_hold_back_the_role(self, api, site_db, checkpoints, search) -> None:
        stub_site(api)
        api.on("GET", f"{JIRA}/group/bulk", {"values": [
            {"groupId": "grp-dev", "name": "devs"}, {"groupId": "grp-addons", "name": "atlassian-addons-admin"},
        ], "isLast": True})
        api.on("GET", f"{JIRA}/project/ENG/role/10002", {"name": "Developers", "actors": [
            {"type": "atlassian-group-role-actor", "name": "devs", "groupId": "grp-dev"},
            {"type": "atlassian-group-role-actor", "name": "atlassian-addons-admin", "groupId": "grp-addons"},
        ]})
        connector, _ = await ready_connector(site_db, checkpoints)

        await connector.run_sync()

        assert [m.email for m in site_db.app_roles["ENG_10002"]] == ["ana@acme.com"]

    async def test_a_short_group_page_that_is_not_the_last_is_followed(self, api, site_db, checkpoints, search) -> None:
        stub_site(api)
        api.on("GET", f"{JIRA}/group/bulk", by_start({
            "0": {"values": [{"groupId": "grp-ops", "name": "ops"}], "isLast": False},
            "1": {"values": [{"groupId": "grp-dev", "name": "devs"}], "isLast": True},
        }))
        connector, _ = await ready_connector(site_db, checkpoints)

        await connector.run_sync()

        assert [m.email for m in site_db.app_roles["ENG_10002"]] == ["ana@acme.com"], "devs, on the second page, is read"

    async def test_a_short_member_page_that_is_not_the_last_is_followed(self, api, site_db, checkpoints, search) -> None:
        stub_site(api)
        two_users(api)
        api.on("GET", f"{JIRA}/group/member", by_start({
            "0": {"values": [{"accountId": "acc-ana"}], "isLast": False},
            "1": {"values": [{"accountId": "acc-bo"}], "isLast": True},
        }))
        connector, _ = await ready_connector(site_db, checkpoints)

        await connector.run_sync()

        assert sorted(saved_members(site_db, "grp-dev")) == ["ana@acme.com", "bo@acme.com"]

    async def test_a_failure_after_a_short_page_keeps_the_stored_roles_and_members(self, api, site_db, checkpoints, search) -> None:
        stub_site(api)
        two_users(api)
        api.on("GET", f"{JIRA}/group/member", {"values": [{"accountId": "acc-ana"}, {"accountId": "acc-bo"}], "isLast": True})
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        assert sorted(m.email for m in site_db.app_roles["ENG_10002"]) == ["ana@acme.com", "bo@acme.com"]

        busy = json_response({"errorMessages": ["busy"]}, status=503)
        api.on("GET", f"{JIRA}/group/bulk", by_start({
            "0": {"values": [{"groupId": "grp-dev", "name": "devs"}], "isLast": False}, "1": busy,
        }))
        api.on("GET", f"{JIRA}/group/member", by_start({
            "0": {"values": [{"accountId": "acc-ana"}], "isLast": False}, "1": busy,
        }))
        await connector.run_sync()

        assert sorted(m.email for m in site_db.app_roles["ENG_10002"]) == ["ana@acme.com", "bo@acme.com"]
        assert sorted(saved_members(site_db, "grp-dev")) == ["ana@acme.com", "bo@acme.com"]

    async def test_a_group_that_disappears_part_way_through_its_members_ends_up_empty(self, api, site_db, checkpoints, search) -> None:
        stub_site(api)
        first_page = {"values": [{"accountId": "acc-ana"}] * 50, "isLast": False}
        api.on("GET", f"{JIRA}/group/member", lambda r: (
            json_response(first_page) if AtlassianApiStub.query(r).get("startAt") == "0"
            else json_response({"errorMessages": ["no group"]}, status=404)
        ))
        connector, _ = await ready_connector(site_db, checkpoints)

        await connector.run_sync()

        assert saved_members(site_db, "grp-dev") == [], "a deleted group keeps no members"


AUDIT = f"{JIRA}/auditing/record"
FREE_PLAN_REFUSAL = {
    "errorMessages": [
        "Audit logs aren't available for this site as all of its Jira Cloud products are on Free plans."
    ],
    "errors": {},
}
LAST_SYNC_MS = 1_717_000_000_000


@pytest.fixture
def fresh_notification_memory() -> Iterator[Callable[[], None]]:
    """The suppression cache is class-wide; clearing it is what a connector service restart does."""
    BaseConnector._notification_cache.clear()
    yield BaseConnector._notification_cache.clear
    BaseConnector._notification_cache.clear()


class TestDeletedIssuesOnAFreePlan:
    async def test_a_free_plan_refusal_says_deletions_are_found_by_comparison_with_nothing_to_do(
        self, api, db, checkpoints, fresh_notification_memory
    ) -> None:
        api.on("GET", AUDIT, json_response(FREE_PLAN_REFUSAL, status=403))
        connector, _ = await ready_connector(db, checkpoints)

        await connector._handle_issue_deletions(LAST_SYNC_MS)
        await drain_notifications(connector)

        (note,) = connector._notification_service.sent
        assert "Free plan" in note["title"]
        assert "permission" not in note["title"] + note["message"]
        assert "compares the issues in each synced project" in note["message"]
        assert "slower" in note["message"]
        assert "No action is needed." in note["message"]
        assert "remove this connector" not in note["message"]
        assert checkpoints.values_for("issues_audit_deletions") is None, "the deletion window is kept for a later upgrade"

    async def test_the_free_plan_notice_is_sent_once_even_across_syncs_and_restarts(
        self, api, db, checkpoints, fresh_notification_memory
    ) -> None:
        api.on("GET", AUDIT, json_response(FREE_PLAN_REFUSAL, status=403))
        connector, _ = await ready_connector(db, checkpoints)
        await connector._handle_issue_deletions(LAST_SYNC_MS)
        await connector._handle_issue_deletions(LAST_SYNC_MS)
        await drain_notifications(connector)

        fresh_notification_memory()
        restarted, _ = await ready_connector(db, checkpoints)
        await restarted._handle_issue_deletions(LAST_SYNC_MS)
        await drain_notifications(restarted)

        assert len(api.calls("GET", AUDIT)) == 3, "every sync still asks Jira"
        assert len(connector._notification_service.sent) + len(restarted._notification_service.sent) == 1

    async def test_the_marker_is_written_only_once_the_notice_is_sent(
        self, api, db, checkpoints, fresh_notification_memory
    ) -> None:
        api.on("GET", AUDIT, json_response(FREE_PLAN_REFUSAL, status=403))
        connector, _ = await ready_connector(db, checkpoints)

        await connector._handle_issue_deletions(LAST_SYNC_MS)

        assert len(connector._notification_service.sent) == 1
        assert (checkpoints.values_for("issues_audit_free_plan_notice") or {}).get("sent") is True

    async def test_a_notice_the_broker_refused_is_sent_again_later(
        self, api, db, checkpoints, fresh_notification_memory
    ) -> None:
        api.on("GET", AUDIT, json_response(FREE_PLAN_REFUSAL, status=403))
        connector, _ = await ready_connector(db, checkpoints)
        connector._notification_service = RecordingNotifications(broker_answers=[False])

        await connector._handle_issue_deletions(LAST_SYNC_MS)
        await drain_notifications(connector)
        assert checkpoints.values_for("issues_audit_free_plan_notice") is None

        fresh_notification_memory()
        await connector._handle_issue_deletions(LAST_SYNC_MS)
        await drain_notifications(connector)

        assert len(connector._notification_service.refused) == 1
        assert len(connector._notification_service.sent) == 1

    async def test_a_refused_notice_does_not_hold_back_the_next_sync(
        self, api, db, checkpoints, fresh_notification_memory
    ) -> None:
        api.on("GET", AUDIT, json_response(FREE_PLAN_REFUSAL, status=403))
        connector, _ = await ready_connector(db, checkpoints)
        connector._notification_service = RecordingNotifications(broker_answers=[False])

        await connector._handle_issue_deletions(LAST_SYNC_MS)
        await connector._handle_issue_deletions(LAST_SYNC_MS)

        assert len(connector._notification_service.refused) == 1
        assert len(connector._notification_service.sent) == 1, "the backoff only starts once a notice is out"
        assert (checkpoints.values_for("issues_audit_free_plan_notice") or {}).get("sent") is True

    async def test_a_suppressed_notice_is_not_marked_sent(
        self, api, db, checkpoints, fresh_notification_memory
    ) -> None:
        api.on("GET", AUDIT, json_response(FREE_PLAN_REFUSAL, status=403))
        connector, _ = await ready_connector(db, checkpoints)
        await connector._handle_issue_deletions(LAST_SYNC_MS)
        await drain_notifications(connector)

        checkpoints.sync_points.clear()  # a full resync deletes every sync point
        resynced, _ = await ready_connector(db, checkpoints)
        await resynced._handle_issue_deletions(LAST_SYNC_MS)
        await drain_notifications(resynced)
        assert resynced._notification_service.sent == [], "the in-memory backoff still holds it back"
        assert checkpoints.values_for("issues_audit_free_plan_notice") is None

        fresh_notification_memory()
        await resynced._handle_issue_deletions(LAST_SYNC_MS)
        await drain_notifications(resynced)
        assert len(resynced._notification_service.sent) == 1

    async def test_a_real_permission_refusal_still_asks_for_the_permission(
        self, api, db, checkpoints, fresh_notification_memory
    ) -> None:
        api.on("GET", AUDIT, json_response(
            {"errorMessages": ["You do not have permission to view the audit log."], "errors": {}}, status=403,
        ))
        connector, _ = await ready_connector(db, checkpoints)

        await connector._handle_issue_deletions(LAST_SYNC_MS)
        await drain_notifications(connector)

        (note,) = connector._notification_service.sent
        assert note["title"].endswith("is missing the audit log permission")


ID_FIELDS = ["id"]
ATTACHMENT = {"id": "900", "filename": "log.txt", "mimeType": "text/plain", "size": 12, "created": "2024-05-02T15:00:00.000+0000"}


class IssueSearchWithIdListing(IssueSearch):
    """The issue search, plus the id-only listing answered by page token from ``id_pages``."""

    def __init__(self) -> None:
        super().__init__()
        self.id_pages: dict[str | None, Any] = {}
        self.id_bodies: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body.get("fields") != ID_FIELDS:
            return super().__call__(request)
        self.id_bodies.append(body)
        answer = self.id_pages.get(body.get("nextPageToken"), {"issues": []})
        return answer if isinstance(answer, httpx.Response) else json_response(answer)


def ids(*nums: int) -> list[dict[str, str]]:
    return [{"id": str(n)} for n in nums]


def created_on(num: int, created: str) -> dict[str, Any]:
    ticket = issue(num, "2024-05-01T10:00:00.000+0000")
    ticket["fields"]["created"] = created
    return ticket


class SiteDbWithIssueKeys(SiteDb):
    async def get_record_by_issue_key(self, connector_id: str, issue_key: str) -> TicketRecord | None:
        """Matches the stores: the ticket whose web URL contains ``/browse/<key>``."""
        for record in self.records.values():
            if isinstance(record, TicketRecord) and f"/browse/{issue_key}" in (record.weburl or ""):
                return record
        return None


@pytest.fixture
def listing(api: AtlassianApiStub) -> IssueSearchWithIdListing:
    handler = IssueSearchWithIdListing()
    api.on("POST", SEARCH, handler)
    return handler


@pytest.fixture
def keyed_db() -> SiteDbWithIssueKeys:
    return SiteDbWithIssueKeys()


async def synced_three_issues(
    api: AtlassianApiStub, db: SiteDb, checkpoints: FakeCheckpointStore, listing: IssueSearchWithIdListing,
) -> JiraConnector:
    """A first sync stores ENG-1, ENG-2 (with an attachment) and ENG-3; later searches find no changes."""
    stub_site(api)
    listing.add("ENG", None, {"issues": [
        issue(1, "2024-05-01T10:00:00.000+0000"),
        issue(2, "2024-05-01T11:00:00.000+0000", attachments=[ATTACHMENT]),
        issue(3, "2024-05-01T12:00:00.000+0000"),
    ]})
    listing.id_pages[None] = {"issues": ids(1, 2, 3), "isLast": True}
    connector, _ = await ready_connector(db, checkpoints)
    await connector.run_sync()
    assert set(tickets(db)) == {"1", "2", "3"} and "attachment_900" in db.records
    listing.add("ENG", None, {"issues": []})
    return connector


def issue_reads(api: AtlassianApiStub, ref: int | str) -> int:
    return len(api.calls("GET", f"{JIRA}/issue/{ref}"))


def gone(api: AtlassianApiStub, *refs: int | str) -> None:
    for ref in refs:
        api.on("GET", f"{JIRA}/issue/{ref}", json_response(
            {"errorMessages": ["Issue does not exist or you do not have permission to see it."]}, status=404,
        ))


ENG_2_DELETED = {
    "records": [{"objectItem": {"typeName": "ISSUE_DELETE", "name": "ENG-2"}, "created": "2024-05-03T10:00:00.000+0000"}],
    "total": 1,
}


class TestDeletedIssuesFoundByComparingIds:
    async def test_an_issue_deleted_in_jira_is_removed_by_the_next_sync(
        self, api, site_db, checkpoints, listing, fresh_notification_memory
    ) -> None:
        api.on("GET", AUDIT, json_response(FREE_PLAN_REFUSAL, status=403))
        connector = await synced_three_issues(api, site_db, checkpoints, listing)
        stub = site_db.records["1"].model_copy(update={"id": "stub-9", "external_record_id": "9", "is_placeholder": True})
        site_db.records["9"] = stub
        listing.id_pages[None] = {"issues": ids(1), "isLast": True}
        gone(api, 2)
        api.on("GET", f"{JIRA}/issue/3", {"id": "3", "key": "OPS-3"})

        await connector.run_sync()

        assert set(tickets(site_db)) == {"1", "3", "9"}
        assert "attachment_900" not in site_db.records, "the attachment goes with its issue"
        assert issue_reads(api, 3) == 1 and "3" in tickets(site_db), "an issue Jira still has (moved, or not yet searchable) stays"
        assert issue_reads(api, 1) == 0 and issue_reads(api, 9) == 0, "listed issues and placeholders are not checked"
        assert len(listing.id_bodies) == 2, "one listing per sync"
        body = listing.id_bodies[-1]
        assert body["jql"] == 'project = "ENG" ORDER BY id ASC'
        assert body["maxResults"] == 5000 and "expand" not in body

    async def test_the_first_sync_after_a_full_resync_still_removes_deleted_issues(
        self, api, site_db, checkpoints, listing, fresh_notification_memory
    ) -> None:
        api.on("GET", AUDIT, json_response(FREE_PLAN_REFUSAL, status=403))
        connector = await synced_three_issues(api, site_db, checkpoints, listing)
        checkpoints.sync_points.clear()  # a full resync deletes every sync point, not the records
        listing.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000"), issue(3, "2024-05-01T12:00:00.000+0000")]})
        listing.id_pages[None] = {"issues": ids(1, 3), "isLast": True}
        gone(api, 2)

        await connector.run_sync()

        assert set(tickets(site_db)) == {"1", "3"}
        assert checkpoints.values_for("issues_audit_deletions") is None

    @pytest.mark.parametrize("broken_listing", [
        pytest.param({None: {"issues": ids(1), "nextPageToken": "T2"}, "T2": json_response({"errorMessages": ["boom"]}, status=500)}, id="a-later-page-fails"),
        pytest.param({None: {"issues": ids(1), "nextPageToken": "T2"}, "T2": {"issues": ids(1), "nextPageToken": "T3"}}, id="the-pages-repeat"),
        pytest.param({None: {"issues": ids(1), "isLast": False}}, id="more-pages-but-no-token"),
        pytest.param({None: {"issues": [{"key": "ENG-1"}], "isLast": True}}, id="an-issue-without-an-id"),
        pytest.param({None: json_response({"errorMessages": ["no"]}, status=400)}, id="the-first-page-fails"),
    ])
    async def test_an_unfinished_listing_removes_nothing_and_a_later_full_one_does(
        self, api, site_db, checkpoints, listing, fresh_notification_memory, broken_listing
    ) -> None:
        api.on("GET", AUDIT, json_response(FREE_PLAN_REFUSAL, status=403))
        connector = await synced_three_issues(api, site_db, checkpoints, listing)
        gone(api, 2, 3)
        listing.id_pages = dict(broken_listing)

        await connector.run_sync()

        assert set(tickets(site_db)) == {"1", "2", "3"}
        assert issue_reads(api, 2) == issue_reads(api, 3) == 0

        listing.id_pages = {None: {"issues": ids(1), "nextPageToken": "T2"}, "T2": {"issues": ids(3), "isLast": True}}
        api.on("GET", f"{JIRA}/issue/3", {"id": "3", "key": "ENG-3"})
        await connector.run_sync()

        assert set(tickets(site_db)) == {"1", "3"}

    async def test_a_paid_plan_site_acts_on_the_audit_log_in_the_first_sync_after_a_full_resync(
        self, api, keyed_db, checkpoints, listing, fresh_notification_memory
    ) -> None:
        api.on("GET", AUDIT, {"records": [], "total": 0})
        connector = await synced_three_issues(api, keyed_db, checkpoints, listing)
        api.on("GET", AUDIT, ENG_2_DELETED)
        checkpoints.sync_points.clear()  # a full resync deletes every sync point, not the records
        listing.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000"), issue(3, "2024-05-01T12:00:00.000+0000")]})
        gone(api, "ENG-2")

        await connector.run_sync()

        assert set(tickets(keyed_db)) == {"1", "3"}
        assert checkpoints.values_for("issues_audit_deletions"), "the next sync's audit window starts here"

def person(account_id: str, email: Optional[str]) -> dict[str, Any]:
    row: dict[str, Any] = {"accountId": account_id, "accountType": "atlassian", "active": True, "displayName": account_id}
    if email:
        row["emailAddress"] = email
    return row



class TestUnfinishedUserRead:
    """A user list that stops part-way must not shrink who can see what.

    Bo is on the second page of ``/users/search``. He is in the devs group, in the
    Developers role by name, he leads ENG and the ENG scheme names him directly.
    """

    FIRST_PAGE = [person("acc-ana", "ana@acme.com")] + [person(f"acc-{i}", f"u{i}@elsewhere.example") for i in range(49)]

    @staticmethod
    def _stub_bo_everywhere(api: AtlassianApiStub) -> None:
        stub_site(api)
        api.on("GET", f"{JIRA}/group/member", {"values": [{"accountId": "acc-ana"}, {"accountId": "acc-bo"}], "isLast": True})
        api.on("GET", f"{JIRA}/project/search", {"values": [
            {"id": "10000", "key": "ENG", "name": "Engineering", "lead": {"accountId": "acc-bo", "displayName": "Bo"}},
        ], "isLast": True})
        api.on("GET", f"{JIRA}/permissionscheme/1/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "parameter": "devs", "value": "grp-dev"}},
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "user", "parameter": "acc-bo"}},
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "projectLead"}},
        ]})
        api.on("GET", f"{JIRA}/project/ENG/role/10002", {"name": "Developers", "actors": [
            {"type": "atlassian-user-role-actor", "actorUser": {"accountId": "acc-bo"}},
        ]})
        api.on("GET", f"{JIRA}/user/search", json_response([]))

    def _second_page(self, api: AtlassianApiStub, answer: Callable[[], httpx.Response]) -> None:
        def users(request: httpx.Request) -> httpx.Response:
            start = AtlassianApiStub.query(request).get("startAt")
            if start == "0":
                return json_response(self.FIRST_PAGE)
            if start == "50":
                return answer()
            return json_response([])

        api.on("GET", f"{JIRA}/users/search", users)

    @staticmethod
    def _access(db: SiteDb) -> dict[str, Any]:
        return {
            "devs": saved_members(db, "grp-dev"),
            "developers": sorted(m.email for m in db.app_roles["ENG_10002"]),
            "lead": [m.email for m in db.app_roles["ENG_projectLead"]],
            "project": acl(db),
        }

    @pytest.mark.parametrize(
        "answer",
        [
            pytest.param(lambda: json_response({"errorMessages": ["expired"]}, status=401), id="401"),
            pytest.param(lambda: json_response({"errorMessages": ["denied"]}, status=403), id="403"),
            pytest.param(lambda: httpx.Response(200, content=b"<html>proxy error</html>"), id="unparseable"),
            pytest.param(lambda: json_response({"unexpected": True}), id="not-a-page"),
        ],
    )
    async def test_a_user_page_failing_part_way_leaves_groups_roles_and_grants_unchanged(
        self, api, site_db, checkpoints, search, answer
    ) -> None:
        self._stub_bo_everywhere(api)
        self._second_page(api, lambda: json_response([person("acc-bo", "bo@acme.com")]))
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        before = self._access(site_db)
        assert before["devs"] == ["ana@acme.com", "bo@acme.com"]
        assert before["developers"] == ["bo@acme.com"]
        assert before["lead"] == ["bo@acme.com"]
        assert ("EntityType.USER", "acc-bo", "bo@acme.com") in before["project"]

        self._second_page(api, answer)
        groups_saved = len(site_db.user_groups)
        await connector.run_sync()

        assert self._access(site_db) == before
        assert len(site_db.user_groups) == groups_saved, "no group is saved again"
        assert "1" in tickets(site_db), "issues are still synced"

    @pytest.mark.parametrize("status", [503, 408])
    async def test_a_failed_reverse_lookup_leaves_the_group_unchanged(self, api, site_db, checkpoints, search, status) -> None:
        self._stub_bo_everywhere(api)
        site_db.active_users.append(type("U", (), {"email": "bo@acme.com"})())
        # Bo's email is hidden, so only the lookup by his PipesHub email finds him.
        self._second_page(api, lambda: json_response([person("acc-bo", None)]))
        api.on("GET", f"{JIRA}/user/search", lambda r: json_response(
            [person("acc-bo", None)] if AtlassianApiStub.query(r).get("query") == "bo@acme.com" else []
        ))
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        assert saved_members(site_db, "grp-dev") == ["ana@acme.com", "bo@acme.com"]

        site_db.app_users.clear()  # nothing cached from the last sync, so the lookup is needed again
        api.on("GET", f"{JIRA}/user/search", json_response({"errorMessages": ["busy"]}, status=status))
        await connector.run_sync()

        assert saved_members(site_db, "grp-dev") == ["ana@acme.com", "bo@acme.com"]

    async def test_a_complete_read_that_drops_a_user_removes_them(self, api, site_db, checkpoints, search) -> None:
        self._stub_bo_everywhere(api)
        self._second_page(api, lambda: json_response([person("acc-bo", "bo@acme.com")]))
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        assert "bo@acme.com" in self._access(site_db)["devs"]

        # Bo leaves Jira: the user list no longer has him, though older answers still name him.
        self._second_page(api, lambda: json_response([]))
        await connector.run_sync()

        after = self._access(site_db)
        assert after["devs"] == ["ana@acme.com"]
        assert after["developers"] == []
        assert after["lead"] == []
        # No user grant may name Bo, by account or by address alone.
        assert not [g for g in after["project"] if g[0] == "EntityType.USER" and (g[1] == "acc-bo" or g[2] == "bo@acme.com")]

    async def test_a_short_read_that_shows_a_user_deactivated_withdraws_them(self, api, site_db, checkpoints, search) -> None:
        """Absence from a list cut short says nothing, but a row marked inactive does: Bo is withdrawn with his own
        grants, so a later read listing him active again finds him newly listed and reads his issues again."""
        self._stub_bo_everywhere(api)
        self._second_page(api, lambda: json_response([person("acc-bo", "bo@acme.com")]))
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()

        bo_inactive = {**person("acc-bo", "bo@acme.com"), "active": False}

        def users(request: httpx.Request) -> httpx.Response:
            if AtlassianApiStub.query(request).get("startAt") == "0":
                return json_response([bo_inactive, *self.FIRST_PAGE[:49]])
            return json_response({"errorMessages": ["expired"]}, status=401)

        api.on("GET", f"{JIRA}/users/search", users)
        await connector.run_sync()
        assert connector._user_read_unfinished is True
        assert [u.source_user_id for u in site_db.withdrawn_users] == ["acc-bo"]

    async def test_a_user_list_refused_from_the_first_page_fails_closed(self, api, site_db, checkpoints, search) -> None:
        self._stub_bo_everywhere(api)
        self._second_page(api, lambda: json_response([person("acc-bo", "bo@acme.com")]))
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        assert saved_members(site_db, "grp-dev") == ["ana@acme.com", "bo@acme.com"]

        # The account cannot list users at all, so no one is kept on stale access.
        api.on("GET", f"{JIRA}/users/search", json_response({"errorMessages": ["denied"]}, status=403))
        await connector.run_sync()

        assert saved_members(site_db, "grp-dev") == []
        # A refused list says nothing about who left Jira: nobody is withdrawn, nor loses their own grants.
        assert site_db.withdrawn_users == []

    async def test_a_short_user_read_still_withdraws_an_account_it_reports_deactivated(
        self, api, site_db, checkpoints, search,
    ) -> None:
        """Bo's account is listed deactivated ("active": false) on a page that was read, then a later page fails: Bo
        loses the connector all the same; only access by absence waits for a complete read."""
        self._stub_bo_everywhere(api)
        self._second_page(api, lambda: json_response([person("acc-bo", "bo@acme.com")]))
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        assert site_db.withdrawn_users == []

        off = {**person("acc-bo", "bo@acme.com"), "active": False}
        first = [*self.FIRST_PAGE[:-1], off]

        def users(request: httpx.Request) -> httpx.Response:
            start = AtlassianApiStub.query(request).get("startAt")
            return json_response(first) if start == "0" else json_response({"errorMessages": ["expired"]}, status=401)

        api.on("GET", f"{JIRA}/users/search", users)
        await connector.run_sync()

        assert "acc-bo" in [u.source_user_id for u in site_db.withdrawn_users]

    async def test_a_first_sync_with_a_short_user_read_saves_what_was_read(self, api, site_db, checkpoints, search) -> None:
        self._stub_bo_everywhere(api)
        self._second_page(api, lambda: json_response({"errorMessages": ["expired"]}, status=401))
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, _ = await ready_connector(site_db, checkpoints)

        await connector.run_sync()

        # Nothing was stored before, so holding back would leave everyone without access.
        access = self._access(site_db)
        assert access["devs"] == ["ana@acme.com"]
        assert access["developers"] == []
        assert access["lead"] == []
        assert ("EntityType.GROUP", "grp-dev", None) in access["project"], "the grants that were read are saved"

    async def test_a_full_sync_whose_prep_deleted_the_grants_saves_what_was_read(self, api, site_db, checkpoints, search) -> None:
        self._stub_bo_everywhere(api)
        self._second_page(api, lambda: json_response([person("acc-bo", "bo@acme.com")]))
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        assert "bo@acme.com" in self._access(site_db)["devs"]

        # A full sync's prep deletes the sync points and every stored grant before the connector runs.
        checkpoints.sync_points.clear()
        site_db.user_groups.clear()
        site_db.app_roles.clear()
        site_db.record_group_permissions.clear()
        self._second_page(api, lambda: json_response({"errorMessages": ["expired"]}, status=401))
        await connector.run_sync()

        access = self._access(site_db)
        assert access["devs"] == ["ana@acme.com"]
        assert ("EntityType.GROUP", "grp-dev", None) in access["project"]

    async def test_a_failed_lookup_after_the_user_list_is_refused_outright_still_fails_closed(
        self, api, site_db, checkpoints, search
    ) -> None:
        self._stub_bo_everywhere(api)
        self._second_page(api, lambda: json_response([person("acc-bo", "bo@acme.com")]))
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        assert saved_members(site_db, "grp-dev") == ["ana@acme.com", "bo@acme.com"]

        api.on("GET", f"{JIRA}/users/search", json_response({"errorMessages": ["denied"]}, status=403))
        api.on("GET", f"{JIRA}/user/search", json_response({"errorMessages": ["busy"]}, status=503))
        await connector.run_sync()

        assert saved_members(site_db, "grp-dev") == [], "a refused user list is not kept open by a lookup that failed"

    async def test_a_first_sync_cut_short_after_saving_groups_keeps_them_on_a_later_short_read(
        self, api, site_db, checkpoints, search
    ) -> None:
        self._stub_bo_everywhere(api)
        self._second_page(api, lambda: json_response([person("acc-bo", "bo@acme.com")]))
        api.on("GET", f"{JIRA}/project/search", json_response({"errorMessages": ["boom"]}, status=500))
        connector, _ = await ready_connector(site_db, checkpoints)
        with pytest.raises(Exception):  # noqa: B017 - any failure that stops the sync after the groups are saved
            await connector.run_sync()
        assert saved_members(site_db, "grp-dev") == ["ana@acme.com", "bo@acme.com"]
        assert checkpoints.values_for("issues_global") is None, "the sync stopped before its checkpoint"

        self._stub_bo_everywhere(api)
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        groups_saved = len(site_db.user_groups)
        self._second_page(api, lambda: json_response({"errorMessages": ["expired"]}, status=401))
        await connector.run_sync()

        assert len(site_db.user_groups) == groups_saved, "groups the first sync saved are kept"
        assert ("EntityType.GROUP", "grp-dev", None) in acl(site_db), "a project it never saved is saved with what was read"

    async def test_a_group_list_that_fails_on_the_first_sync_is_saved_from_a_later_short_read(
        self, api, site_db, checkpoints, search
    ) -> None:
        self._stub_bo_everywhere(api)
        self._second_page(api, lambda: json_response([person("acc-bo", "bo@acme.com")]))
        api.on("GET", f"{JIRA}/group/bulk", json_response({"errorMessages": ["busy"]}, status=503))
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        assert site_db.user_groups == [], "the group list could not be read, so no group is saved"

        api.on("GET", f"{JIRA}/group/bulk", {"values": [{"groupId": "grp-dev", "name": "devs"}], "isLast": True})
        self._second_page(api, lambda: json_response({"errorMessages": ["expired"]}, status=401))
        await connector.run_sync()

        assert saved_members(site_db, "grp-dev") == ["ana@acme.com"], "nothing was stored, so what was read is saved"

    async def test_a_project_whose_access_was_never_saved_is_saved_from_a_short_read(
        self, api, site_db, checkpoints, search
    ) -> None:
        self._stub_bo_everywhere(api)
        api.on("GET", f"{JIRA}/project/search", {"values": [
            {"id": "10000", "key": "ENG", "name": "Engineering", "lead": {"accountId": "acc-bo", "displayName": "Bo"}},
            {"id": "20000", "key": "OPS", "name": "Operations"},
        ], "isLast": True})
        api.on("GET", f"{JIRA}/project/OPS/role", {})
        api.on("GET", f"{JIRA}/project/OPS/permissionscheme", json_response({"errorMessages": ["oops"]}, status=500))
        self._second_page(api, lambda: json_response([person("acc-bo", "bo@acme.com")]))
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        eng_before = acl(site_db)
        assert "20000" not in site_db.record_group_permissions, "OPS's scheme could not be read, so nothing is saved"

        api.on("GET", f"{JIRA}/project/OPS/permissionscheme", {"id": 2})
        api.on("GET", f"{JIRA}/permissionscheme/2/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "parameter": "devs", "value": "grp-dev"}},
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "user", "parameter": "acc-bo"}},
        ]})
        self._second_page(api, lambda: json_response({"errorMessages": ["expired"]}, status=401))
        await connector.run_sync()

        assert acl(site_db) == eng_before, "ENG's saved access is kept"
        assert acl(site_db, "20000") == [("EntityType.GROUP", "grp-dev", None)], "OPS had nothing stored, so the grants that were read are saved"

    async def test_a_renamed_project_keeps_its_saved_access_on_a_short_read(self, api, site_db, checkpoints, search) -> None:
        self._stub_bo_everywhere(api)
        self._second_page(api, lambda: json_response([person("acc-bo", "bo@acme.com")]))
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        before = acl(site_db)
        assert ("EntityType.USER", "acc-bo", "bo@acme.com") in before

        # The same project (id 10000) now has the key NEW.
        api.on("GET", f"{JIRA}/project/search", {"values": [{"id": "10000", "key": "NEW", "name": "Engineering"}], "isLast": True})
        api.on("GET", f"{JIRA}/project/NEW/permissionscheme", {"id": 1})
        api.on("GET", f"{JIRA}/project/NEW/role", {})
        self._second_page(api, lambda: json_response({"errorMessages": ["expired"]}, status=401))
        await connector.run_sync()

        assert acl(site_db) == before, "the project is known by its id, so its saved access is kept"

    @pytest.mark.parametrize(
        ("holder", "grant"),
        [
            pytest.param({"type": "projectRole", "parameter": "10002"}, "ENG_10002", id="role"),
            pytest.param({"type": "projectLead"}, "ENG_projectLead", id="lead"),
        ],
    )
    async def test_a_renamed_project_granted_through_a_role_or_its_lead_keeps_its_access_on_a_short_read(
        self, api, site_db, checkpoints, search, holder, grant
    ) -> None:
        self._stub_bo_everywhere(api)
        self._second_page(api, lambda: json_response([person("acc-bo", "bo@acme.com")]))
        api.on("GET", f"{JIRA}/permissionscheme/1/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": holder},
        ]})
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        assert [p.external_id for p in site_db.record_group_permissions["10000"]] == [grant]

        # The same project (id 10000) now has the key NEW; its roles under NEW are not synced on a short read.
        api.on("GET", f"{JIRA}/project/search", {"values": [
            {"id": "10000", "key": "NEW", "name": "Engineering", "lead": {"accountId": "acc-ana", "displayName": "Ana"}},
        ], "isLast": True})
        api.on("GET", f"{JIRA}/project/NEW/permissionscheme", {"id": 1})
        api.on("GET", f"{JIRA}/project/NEW/role", {})
        self._second_page(api, lambda: json_response({"errorMessages": ["expired"]}, status=401))
        await connector.run_sync()

        assert [p.external_id for p in site_db.record_group_permissions["10000"]] == [grant], (
            "the access list saved under the old key, whose roles have members, is kept"
        )

    async def test_a_renamed_project_granted_through_groups_a_role_and_its_lead_keeps_its_access_on_a_short_read(
        self, api, site_db, checkpoints, search
    ) -> None:
        self._stub_bo_everywhere(api)
        self._second_page(api, lambda: json_response([person("acc-bo", "bo@acme.com")]))
        api.on("GET", f"{JIRA}/permissionscheme/1/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "parameter": "devs", "value": "grp-dev"}},
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "projectRole", "parameter": "10002"}},
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "projectLead"}},
        ]})
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        before = acl(site_db)
        assert before == [("EntityType.GROUP", "grp-dev", None), ("EntityType.ROLE", "ENG_10002", None), ("EntityType.ROLE", "ENG_projectLead", None)]
        assert [m.email for m in site_db.app_roles["ENG_projectLead"]] == ["bo@acme.com"]

        # The same project (id 10000) now has the key NEW; Bo, its lead, is on the page that fails.
        api.on("GET", f"{JIRA}/project/search", {"values": [
            {"id": "10000", "key": "NEW", "name": "Engineering", "lead": {"accountId": "acc-bo", "displayName": "Bo"}},
        ], "isLast": True})
        api.on("GET", f"{JIRA}/project/NEW/permissionscheme", {"id": 1})
        api.on("GET", f"{JIRA}/project/NEW/role", {"Developers": f"{SITE}{JIRA}/project/NEW/role/10002"})
        self._second_page(api, lambda: json_response({"errorMessages": ["expired"]}, status=401))
        await connector.run_sync()

        assert acl(site_db) == before, "the Developers and project-lead grants under the old key stay"
        assert [m.email for m in site_db.app_roles["ENG_projectLead"]] == ["bo@acme.com"]
        assert "NEW_projectLead" not in site_db.app_roles, "no empty lead is saved for a project whose access is stored"

    async def test_a_full_sync_after_its_prep_kept_the_grants_keeps_them_on_a_short_read(
        self, api, site_db, checkpoints, search
    ) -> None:
        self._stub_bo_everywhere(api)
        self._second_page(api, lambda: json_response([person("acc-bo", "bo@acme.com")]))
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        before = self._access(site_db)

        # A full sync's prep deletes the sync points but leaves the stored grants in place (#4119).
        checkpoints.sync_points.clear()
        self._second_page(api, lambda: json_response({"errorMessages": ["expired"]}, status=401))
        await connector.run_sync()

        assert self._access(site_db) == before, "stored members, roles, lead and project access are kept"

    async def test_a_stored_access_read_that_fails_stops_the_sync_before_replacing_anything(
        self, api, site_db, checkpoints, search
    ) -> None:
        self._stub_bo_everywhere(api)
        self._second_page(api, lambda: json_response([person("acc-bo", "bo@acme.com")]))
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        before = self._access(site_db)
        groups_saved = len(site_db.user_groups)

        site_db.fail_stored_permission_reads = True
        self._second_page(api, lambda: json_response({"errorMessages": ["expired"]}, status=401))
        with pytest.raises(StoredAccessReadError):
            await connector.run_sync()

        assert self._access(site_db) == before, "a failed read is not taken for 'nothing stored'"
        assert len(site_db.user_groups) == groups_saved

    async def test_a_full_sync_with_a_short_read_keeps_what_it_held_after_the_unlink(
        self, api, site_db, checkpoints, search
    ) -> None:
        self._stub_bo_everywhere(api)
        self._second_page(api, lambda: json_response([person("acc-bo", "bo@acme.com")]))
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        before = self._access(site_db)
        assert "bo@acme.com" in before["devs"] and before["lead"] == ["bo@acme.com"]

        # A full sync (#4119): sync points go, stored edges stay, and after the sync returns
        # whatever it did not write is unlinked, unless it reports an incomplete read.
        checkpoints.sync_points.clear()
        self._second_page(api, lambda: json_response({"errorMessages": ["expired"]}, status=401))
        await run_full_sync(connector, site_db)

        assert self._access(site_db) == before, "devs, Developers, the lead and the project keep what they had"

    async def test_a_complete_full_sync_still_unlinks_what_it_did_not_see(self, api, site_db, checkpoints, search) -> None:
        self._stub_bo_everywhere(api)
        self._second_page(api, lambda: json_response([person("acc-bo", "bo@acme.com")]))
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()

        graph = await run_full_sync(connector, site_db)

        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()
        assert connector.full_sync_coverage().complete is True
        assert connector.kept_unread_access is False

    async def test_a_full_sync_with_an_unreadable_scheme_keeps_the_project_access_after_the_unlink(
        self, api, site_db, checkpoints, search
    ) -> None:
        self._stub_bo_everywhere(api)  # ENG has no issues, so nothing but the kept project marks it seen
        self._second_page(api, lambda: json_response([person("acc-bo", "bo@acme.com")]))
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        before = acl(site_db)

        checkpoints.sync_points.clear()
        api.on("GET", f"{JIRA}/project/ENG/permissionscheme", json_response({"errorMessages": ["oops"]}, status=500))
        await run_full_sync(connector, site_db)

        assert acl(site_db) == before, "the stored grants survive the unlink"

    async def test_a_full_sync_with_a_short_read_still_unlinks_what_is_gone(self, api, site_db, checkpoints, search) -> None:
        self._stub_bo_everywhere(api)
        self._second_page(api, lambda: json_response([person("acc-bo", "bo@acme.com")]))
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()

        checkpoints.sync_points.clear()
        self._second_page(api, lambda: json_response({"errorMessages": ["expired"]}, status=401))
        graph = await run_full_sync(connector, site_db)

        # What this sync held is noted as seen, so the unlink still runs for what Jira no longer has.
        assert connector.full_sync_coverage().complete is True
        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()

    async def test_a_renamed_project_keeps_its_old_key_roles_through_a_full_sync_unlink(
        self, api, site_db, checkpoints, search
    ) -> None:
        self._stub_bo_everywhere(api)
        self._second_page(api, lambda: json_response([person("acc-bo", "bo@acme.com")]))
        api.on("GET", f"{JIRA}/permissionscheme/1/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "parameter": "devs", "value": "grp-dev"}},
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "projectRole", "parameter": "10002"}},
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "projectLead"}},
        ]})
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        before = acl(site_db)
        assert before == [("EntityType.GROUP", "grp-dev", None), ("EntityType.ROLE", "ENG_10002", None), ("EntityType.ROLE", "ENG_projectLead", None)]

        # The same project (id 10000) now has the key NEW; a full sync (#4119) with a short read.
        api.on("GET", f"{JIRA}/project/search", {"values": [
            {"id": "10000", "key": "NEW", "name": "Engineering", "lead": {"accountId": "acc-bo", "displayName": "Bo"}},
        ], "isLast": True})
        api.on("GET", f"{JIRA}/project/NEW/permissionscheme", {"id": 1})
        api.on("GET", f"{JIRA}/project/NEW/role", {"Developers": f"{SITE}{JIRA}/project/NEW/role/10002"})
        checkpoints.sync_points.clear()
        self._second_page(api, lambda: json_response({"errorMessages": ["expired"]}, status=401))
        await run_full_sync(connector, site_db)

        assert acl(site_db) == before, "the project still grants the old-key roles"
        assert [m.email for m in site_db.app_roles["ENG_10002"]] == ["bo@acme.com"], "the old-key role keeps its members"
        assert [m.email for m in site_db.app_roles["ENG_projectLead"]] == ["bo@acme.com"]

    async def test_a_full_sync_whose_group_list_fails_keeps_the_stored_members(
        self, api, site_db, checkpoints, search
    ) -> None:
        self._stub_bo_everywhere(api)
        self._second_page(api, lambda: json_response([person("acc-bo", "bo@acme.com")]))
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        before = self._access(site_db)

        # A full sync (#4119) with a short user read whose group list then fails: the groups and the
        # roles that need them are kept unread, so they look no different from ones Jira removed.
        checkpoints.sync_points.clear()
        self._second_page(api, lambda: json_response({"errorMessages": ["expired"]}, status=401))
        api.on("GET", f"{JIRA}/group/bulk", json_response({"errorMessages": ["busy"]}, status=503))
        graph = await run_full_sync(connector, site_db)

        assert connector.full_sync_coverage().complete is False
        graph.unlink_nodes_missed_by_full_sync.assert_not_awaited()
        assert self._access(site_db) == before, "the stored group members and role members survive"

    async def test_a_full_sync_whose_role_list_is_refused_keeps_the_roles_and_still_unlinks(
        self, api, site_db, checkpoints, search
    ) -> None:
        self._stub_bo_everywhere(api)
        self._second_page(api, lambda: json_response([person("acc-bo", "bo@acme.com")]))
        api.on("GET", f"{JIRA}/permissionscheme/1/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "projectRole", "parameter": "10002"}},
        ]})
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        assert [m.email for m in site_db.app_roles["ENG_10002"]] == ["bo@acme.com"]

        # A lasting refusal (403, no Administer Projects) repeats on every full sync.
        checkpoints.sync_points.clear()
        api.on("GET", f"{JIRA}/project/ENG/role", json_response({"errorMessages": ["denied"]}, status=403))
        graph = await run_full_sync(connector, site_db)

        assert connector.full_sync_coverage().complete is True, "a refusal does not make every full sync incomplete"
        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()
        assert [m.email for m in site_db.app_roles["ENG_10002"]] == ["bo@acme.com"], "the kept role keeps its members"
        assert ("EntityType.ROLE", "ENG_10002", None) in acl(site_db)

    async def test_a_full_sync_with_one_unreadable_role_keeps_it_and_reports_incomplete(
        self, api, site_db, checkpoints, search
    ) -> None:
        self._stub_bo_everywhere(api)
        self._second_page(api, lambda: json_response([person("acc-bo", "bo@acme.com")]))
        api.on("GET", f"{JIRA}/project/ENG/role", {
            "Developers": f"{SITE}{JIRA}/project/ENG/role/10002",
            "Testers": f"{SITE}{JIRA}/project/ENG/role/10003",
        })
        api.on("GET", f"{JIRA}/project/ENG/role/10003", {"name": "Testers", "actors": [
            {"type": "atlassian-user-role-actor", "actorUser": {"accountId": "acc-ana"}},
        ]})
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        assert [m.email for m in site_db.app_roles["ENG_10003"]] == ["ana@acme.com"]

        checkpoints.sync_points.clear()
        api.on("GET", f"{JIRA}/project/ENG/role/10003", json_response({"errorMessages": ["boom"]}, status=500))
        graph = await run_full_sync(connector, site_db)

        assert connector.full_sync_coverage().complete is False
        graph.unlink_nodes_missed_by_full_sync.assert_not_awaited()
        assert [m.email for m in site_db.app_roles["ENG_10003"]] == ["ana@acme.com"], "the unread role keeps its members"
        assert [m.email for m in site_db.app_roles["ENG_10002"]] == ["bo@acme.com"], "the other role is read as usual"

    async def test_a_full_sync_whose_group_members_are_refused_keeps_the_group_and_still_unlinks(
        self, api, site_db, checkpoints, search
    ) -> None:
        self._stub_bo_everywhere(api)
        self._second_page(api, lambda: json_response([person("acc-bo", "bo@acme.com")]))
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        before = saved_members(site_db, "grp-dev")

        checkpoints.sync_points.clear()
        api.on("GET", f"{JIRA}/group/member", json_response({"errorMessages": ["denied"]}, status=403))
        graph = await run_full_sync(connector, site_db)

        assert connector.full_sync_coverage().complete is True
        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()
        assert saved_members(site_db, "grp-dev") == before, "the kept group keeps its members"

    async def test_a_full_sync_whose_group_list_is_refused_keeps_what_projects_grant_and_still_unlinks(
        self, api, site_db, checkpoints, search
    ) -> None:
        self._stub_bo_everywhere(api)
        self._second_page(api, lambda: json_response([person("acc-bo", "bo@acme.com")]))
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        before = self._access(site_db)

        # A refusal repeats on every full sync; the groups are unknown, so what the projects grant is kept.
        checkpoints.sync_points.clear()
        api.on("GET", f"{JIRA}/group/bulk", json_response({"errorMessages": ["denied"]}, status=403))
        graph = await run_full_sync(connector, site_db)

        assert connector.full_sync_coverage().complete is True
        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()
        assert self._access(site_db)["devs"] == before["devs"], "the group the project grants keeps its members"
        assert self._access(site_db)["project"] == before["project"]

    @pytest.mark.parametrize(
        "failing", [None, "group listing", "role list", "role list refused", "role list not a mapping", "role with no URL"]
    )
    async def test_a_refused_group_list_keeps_stored_groups_and_roles_no_grant_names(
        self, api, site_db, checkpoints, search, failing
    ) -> None:
        self._stub_bo_everywhere(api)
        self._second_page(api, lambda: json_response([person("acc-bo", "bo@acme.com")]))
        api.on("GET", f"{JIRA}/group/bulk", {"values": [
            {"groupId": "grp-dev", "name": "devs"}, {"groupId": "grp-qa", "name": "qa"},
        ], "isLast": True})
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        granted = [p.external_id for p in site_db.record_group_permissions["10000"]]
        assert "grp-qa" not in granted and "ENG_10002" not in granted, "no grant names qa or Developers"
        before = self._access(site_db)
        qa = saved_members(site_db, "grp-qa")
        assert qa and before["developers"]

        checkpoints.sync_points.clear()
        site_db.fail_group_listing = failing == "group listing"
        if failing == "role list":
            api.on("GET", f"{JIRA}/project/ENG/role", json_response({"errorMessages": ["busy"]}, status=503))
        elif failing == "role list refused":
            api.on("GET", f"{JIRA}/project/ENG/role", json_response({"errorMessages": ["denied"]}, status=403))
        elif failing == "role list not a mapping":
            api.on("GET", f"{JIRA}/project/ENG/role", json_response([]))
        elif failing == "role with no URL":
            api.on("GET", f"{JIRA}/project/ENG/role", {"Developers": f"{SITE}{JIRA}/project/ENG/role/10002", "Testers": None})
        api.on("GET", f"{JIRA}/group/bulk", json_response({"errorMessages": ["denied"]}, status=403))
        graph = await run_full_sync(connector, site_db)

        after = self._access(site_db)
        if failing in ("group listing", "role list", "role list not a mapping", "role with no URL"):
            # What could not be listed cannot be kept by name, so nothing is unlinked.
            assert connector.full_sync_coverage().complete is False
            graph.unlink_nodes_missed_by_full_sync.assert_not_awaited()
        else:
            # A refused role list is lasting; a role no grant names gives no one access.
            assert connector.full_sync_coverage().complete is True
            graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()
        assert saved_members(site_db, "grp-qa") == qa, "the stored group keeps its members"
        if failing != "role list refused":
            assert after["developers"] == before["developers"], "so does the stored role"
        assert after["devs"] == before["devs"]
        assert after["project"] == before["project"]

    async def test_a_refused_group_list_keeps_a_stored_group_this_sync_grants_for_the_first_time(
        self, api, site_db, checkpoints, search
    ) -> None:
        self._stub_bo_everywhere(api)
        self._second_page(api, lambda: json_response([person("acc-bo", "bo@acme.com")]))
        api.on("GET", f"{JIRA}/group/bulk", {"values": [
            {"groupId": "grp-dev", "name": "devs"}, {"groupId": "grp-qa", "name": "qa"},
        ], "isLast": True})
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        assert "grp-qa" not in [p.external_id for p in site_db.record_group_permissions["10000"]]
        qa = saved_members(site_db, "grp-qa")
        assert qa

        # The scheme now grants qa, and the group list is refused.
        checkpoints.sync_points.clear()
        api.on("GET", f"{JIRA}/permissionscheme/1/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "parameter": "devs", "value": "grp-dev"}},
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "parameter": "qa", "value": "grp-qa"}},
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "user", "parameter": "acc-bo"}},
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "projectLead"}},
        ]})
        api.on("GET", f"{JIRA}/group/bulk", json_response({"errorMessages": ["denied"]}, status=403))
        graph = await run_full_sync(connector, site_db)

        assert connector.full_sync_coverage().complete is True
        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()
        assert "grp-qa" in [p.external_id for p in site_db.record_group_permissions["10000"]], "the new grant stays"
        assert saved_members(site_db, "grp-qa") == qa, "and so do the group's members"

    @pytest.mark.parametrize("refused", ["role list", "group list and role list"])
    async def test_a_role_the_scheme_newly_grants_keeps_its_grant_and_members_when_roles_are_not_synced(
        self, api, site_db, checkpoints, search, refused
    ) -> None:
        self._stub_bo_everywhere(api)
        self._second_page(api, lambda: json_response([person("acc-bo", "bo@acme.com")]))
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        assert "ENG_10002" not in [p.external_id for p in site_db.record_group_permissions["10000"]]
        developers = self._access(site_db)["developers"]
        assert developers

        # The scheme now grants Developers, and its role list is refused, so roles are not synced.
        checkpoints.sync_points.clear()
        api.on("GET", f"{JIRA}/permissionscheme/1/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "parameter": "devs", "value": "grp-dev"}},
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "projectRole", "parameter": "10002"}},
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "user", "parameter": "acc-bo"}},
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "projectLead"}},
        ]})
        api.on("GET", f"{JIRA}/project/ENG/role", json_response({"errorMessages": ["denied"]}, status=403))
        if refused == "group list and role list":
            api.on("GET", f"{JIRA}/group/bulk", json_response({"errorMessages": ["denied"]}, status=403))
        graph = await run_full_sync(connector, site_db)

        assert connector.full_sync_coverage().complete is True
        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()
        assert "ENG_10002" in [p.external_id for p in site_db.record_group_permissions["10000"]], "the new grant stays"
        assert self._access(site_db)["developers"] == developers, "and so do the role's members"

    async def test_a_role_list_that_is_not_a_mapping_is_an_incomplete_read(
        self, api, site_db, checkpoints, search
    ) -> None:
        self._stub_bo_everywhere(api)
        self._second_page(api, lambda: json_response([person("acc-bo", "bo@acme.com")]))
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        developers = self._access(site_db)["developers"]
        assert developers

        checkpoints.sync_points.clear()
        api.on("GET", f"{JIRA}/project/ENG/role", json_response([]))
        graph = await run_full_sync(connector, site_db)

        assert connector.full_sync_coverage().complete is False, "an empty list is not a project with no roles"
        graph.unlink_nodes_missed_by_full_sync.assert_not_awaited()
        assert self._access(site_db)["developers"] == developers

    @pytest.mark.parametrize(
        "page",
        [
            pytest.param({"values": None, "isLast": True}, id="null list"),
            pytest.param({"isLast": True}, id="no list"),
            pytest.param({"values": [{"groupId": "grp-dev", "name": "devs"}, {"name": "qa"}], "isLast": True}, id="row without an id"),
            pytest.param({"values": [{"groupId": "grp-dev", "name": "devs"}, "qa"], "isLast": True}, id="row not an object"),
            pytest.param([{"groupId": "grp-dev", "name": "devs"}], id="not a page"),
        ],
    )
    async def test_a_malformed_group_page_is_an_incomplete_read(self, api, site_db, checkpoints, search, page) -> None:
        self._stub_bo_everywhere(api)
        self._second_page(api, lambda: json_response([person("acc-bo", "bo@acme.com")]))
        api.on("GET", f"{JIRA}/group/bulk", {"values": [
            {"groupId": "grp-dev", "name": "devs"}, {"groupId": "grp-qa", "name": "qa"},
        ], "isLast": True})
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        qa = saved_members(site_db, "grp-qa")
        assert qa

        checkpoints.sync_points.clear()
        api.on("GET", f"{JIRA}/group/bulk", json_response(page))
        graph = await run_full_sync(connector, site_db)

        assert connector.full_sync_coverage().complete is False, "a group left out is not a group Jira removed"
        graph.unlink_nodes_missed_by_full_sync.assert_not_awaited()
        assert saved_members(site_db, "grp-qa") == qa

    async def test_a_refused_issue_search_keeps_the_project_its_records_belong_to(
        self, api, site_db, checkpoints, search
    ) -> None:
        self._stub_bo_everywhere(api)
        self._second_page(api, lambda: json_response([person("acc-bo", "bo@acme.com")]))
        api.on("GET", f"{JIRA}/permissionscheme/1/permission", {"permissions": []})  # no grants of its own
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        assert site_db.record_group_permissions["10000"] == []

        checkpoints.sync_points.clear()
        api.on("GET", f"{JIRA}/project/ENG/permissionscheme", json_response({"errorMessages": ["oops"]}, status=500))
        search.add("ENG", None, json_response({"errorMessages": ["denied"]}, status=403))
        graph = await run_full_sync(connector, site_db)

        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()
        assert site_db.kept_records, "the project's records are kept"
        assert "10000" not in site_db.unlinked_record_groups, "so is the project, so the records keep their link into it"

    async def test_a_full_sync_whose_issue_search_is_refused_keeps_the_projects_records_and_still_unlinks(
        self, api, site_db, checkpoints, search
    ) -> None:
        self._stub_bo_everywhere(api)
        self._second_page(api, lambda: json_response([person("acc-bo", "bo@acme.com")]))
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        stored = sorted(r.id for r in site_db.records.values() if r.external_record_group_id == "10000")
        assert stored

        checkpoints.sync_points.clear()
        search.add("ENG", None, json_response({"errorMessages": ["denied"]}, status=403))
        graph = await run_full_sync(connector, site_db)

        assert connector.full_sync_coverage().complete is True
        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()
        assert sorted(site_db.kept_records) == stored, "the project's stored records are noted as seen"

    @pytest.mark.parametrize(("status", "kept"), [(500, True), (400, False), (404, False)])
    async def test_a_full_sync_whose_issue_search_fails_keeps_the_records_only_when_the_read_may_pass(
        self, api, site_db, checkpoints, search, status, kept
    ) -> None:
        self._stub_bo_everywhere(api)
        self._second_page(api, lambda: json_response([person("acc-bo", "bo@acme.com")]))
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        stored = sorted(r.id for r in site_db.records.values() if r.external_record_group_id == "10000")

        checkpoints.sync_points.clear()
        search.add("ENG", None, json_response({"errorMessages": ["no"]}, status=status))
        if status == 500:
            # The run fails, but the removal after it still runs: the project's records are noted as seen.
            with pytest.raises(IncompleteSyncError):
                await run_full_sync(connector, site_db)
        else:
            await run_full_sync(connector, site_db)

        assert connector.full_sync_coverage().complete is True
        assert (sorted(site_db.kept_records) == stored) if kept else (site_db.kept_records == [])

    def test_the_connector_class_keeps_its_registration(self) -> None:
        # The helpers live in the same module; the builder decorator must still land on the connector.
        assert "_connector_metadata" in JiraConnector.__dict__

class TestUnreadApplicationRoles:
    """ENG's scheme also grants the jira-software application role, which Jira maps to grp-sw."""

    @staticmethod
    def _stub_application_role(api: AtlassianApiStub) -> None:
        stub_site(api)
        api.on("GET", f"{JIRA}/applicationrole", json_response([{"key": "jira-software", "groupDetails": [{"groupId": "grp-sw", "name": "jira-software-users"}]}]))
        api.on("GET", f"{JIRA}/permissionscheme/1/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "parameter": "devs", "value": "grp-dev"}},
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "applicationRole", "parameter": "jira-software"}},
        ]})

    @pytest.mark.parametrize(
        "answer",
        [
            pytest.param(json_response({"errorMessages": ["busy"]}, status=503), id="5xx"),
            pytest.param(json_response({"errorMessages": ["timeout"]}, status=408), id="408"),
            pytest.param(httpx.ConnectError("reset"), id="network"),
            pytest.param(httpx.Response(200, content=b"<html>proxy error</html>"), id="unparseable"),
            pytest.param(json_response({"roles": []}), id="wrong-shape"),
            pytest.param(json_response(["jira-software"]), id="malformed-entry"),
            pytest.param(json_response([{"groupDetails": [{"groupId": "grp-sw"}]}]), id="role-without-key"),
        ],
    )
    async def test_an_unread_application_role_list_keeps_the_project_access(self, api, site_db, checkpoints, search, answer) -> None:
        self._stub_application_role(api)
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        before = acl(site_db)
        assert ("EntityType.GROUP", "grp-sw", None) in before

        def roles(request: httpx.Request) -> httpx.Response:
            if isinstance(answer, Exception):
                raise answer
            return answer

        api.on("GET", f"{JIRA}/applicationrole", roles)
        await connector.run_sync()

        assert acl(site_db) == before
        assert "1" in tickets(site_db), "the project's issues are still synced"

    @pytest.mark.parametrize("answer", [
        pytest.param(json_response({"errorMessages": ["busy"]}, status=503), id="roles unread"),
        pytest.param(json_response({"errorMessages": ["no"]}, status=403), id="roles refused"),
    ])
    async def test_while_product_access_is_unknown_no_new_account_is_linked_and_none_is_withdrawn(
        self, api, site_db, checkpoints, search, answer,
    ) -> None:
        """Bo joins the site while the application roles cannot be read: Jira may not license him, so he is not
        linked (and reads nothing); Ana, linked before, keeps the connector; nobody is withdrawn as unlicensed."""
        stub_site(api)
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        assert [u.source_user_id for u in site_db.app_users] == ["acc-ana"]

        two_users(api)
        api.on("GET", f"{JIRA}/group/member", {"values": [{"accountId": "acc-ana"}, {"accountId": "acc-bo"}], "isLast": True})
        api.on("GET", f"{JIRA}/applicationrole", answer)
        await connector.run_sync()

        assert "acc-bo" not in {u.source_user_id for u in site_db.app_users}
        assert site_db.withdrawn_users == []

        api.on("GET", f"{JIRA}/applicationrole", json_response([{"key": "jira-software", "groupDetails": [
            {"groupId": "grp-sw", "name": "jira-software-users"}]}]))
        await connector.run_sync()
        assert "acc-bo" in {u.source_user_id for u in site_db.app_users}, "linked once his product access is read"

    @pytest.mark.parametrize("names_a_role", [True, False])
    async def test_a_run_that_could_not_read_the_roles_a_project_names_ends_partial(
        self, api, site_db, checkpoints, search, names_a_role
    ) -> None:
        self._stub_application_role(api)
        if not names_a_role:
            api.on("GET", f"{JIRA}/permissionscheme/1/permission", {"permissions": [
                {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "parameter": "qa", "value": "grp-qa"}}]})
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        before = acl(site_db)
        api.on("GET", f"{JIRA}/applicationrole", json_response({"errorMessages": ["busy"]}, status=503))
        token = bind_run_stats(SyncRunStats())
        try:
            await connector.run_sync()
            assert unread_parts() == int(names_a_role)
        finally:
            reset_run_stats(token)
        assert acl(site_db) == before

    async def test_an_unread_application_role_list_still_updates_projects_that_do_not_use_one(
        self, api, site_db, checkpoints, search
    ) -> None:
        stub_site(api)
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()

        api.on("GET", f"{JIRA}/applicationrole", json_response({"errorMessages": ["busy"]}, status=503))
        api.on("GET", f"{JIRA}/permissionscheme/1/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "parameter": "qa", "value": "grp-qa"}},
        ]})
        await connector.run_sync()

        assert acl(site_db) == [("EntityType.GROUP", "grp-qa", None)]

    async def test_a_first_sync_with_unread_application_roles_saves_the_grants_that_were_read(
        self, api, site_db, checkpoints, search
    ) -> None:
        self._stub_application_role(api)
        api.on("GET", f"{JIRA}/applicationrole", json_response({"errorMessages": ["busy"]}, status=503))
        connector, _ = await ready_connector(site_db, checkpoints)

        await connector.run_sync()

        # Nothing was stored before, so holding the project back would leave it with no access.
        assert acl(site_db) == [("EntityType.GROUP", "grp-dev", None)]

    async def test_a_first_sync_cut_short_after_saving_the_project_keeps_its_access(
        self, api, site_db, checkpoints, search, monkeypatch
    ) -> None:
        self._stub_application_role(api)
        connector, _ = await ready_connector(site_db, checkpoints)

        async def stopped(*_: object) -> None:
            raise RuntimeError("sync stopped")

        monkeypatch.setattr(connector, "_update_issues_sync_checkpoint", stopped)
        with pytest.raises(RuntimeError, match="sync stopped"):
            await connector.run_sync()
        before = acl(site_db)
        assert checkpoints.values_for("issues_global") is None, "the sync stopped before its checkpoint"
        monkeypatch.undo()

        api.on("GET", f"{JIRA}/applicationrole", json_response({"errorMessages": ["busy"]}, status=503))
        await connector.run_sync()

        assert acl(site_db) == before

    async def test_a_project_whose_access_was_never_saved_is_saved_with_what_was_read(
        self, api, site_db, checkpoints, search
    ) -> None:
        self._stub_application_role(api)
        api.on("GET", f"{JIRA}/project/search", {"values": [
            {"id": "10000", "key": "ENG", "name": "Engineering"},
            {"id": "20000", "key": "OPS", "name": "Operations"},
        ], "isLast": True})
        api.on("GET", f"{JIRA}/project/OPS/role", {})
        api.on("GET", f"{JIRA}/project/OPS/permissionscheme", json_response({"errorMessages": ["oops"]}, status=500))
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        eng_before = acl(site_db)
        assert "20000" not in site_db.record_group_permissions, "OPS's scheme could not be read, so nothing is saved"

        api.on("GET", f"{JIRA}/project/OPS/permissionscheme", {"id": 2})
        api.on("GET", f"{JIRA}/permissionscheme/2/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "parameter": "devs", "value": "grp-dev"}},
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "applicationRole", "parameter": "jira-software"}},
        ]})
        api.on("GET", f"{JIRA}/applicationrole", json_response({"errorMessages": ["busy"]}, status=503))
        await connector.run_sync()

        assert acl(site_db) == eng_before, "ENG's saved access is kept"
        assert acl(site_db, "20000") == [("EntityType.GROUP", "grp-dev", None)], "OPS had nothing stored, so the grants that were read are saved"

    async def test_a_full_sync_after_its_prep_kept_the_grants_keeps_the_roles_groups(
        self, api, site_db, checkpoints, search
    ) -> None:
        self._stub_application_role(api)
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        before = acl(site_db)

        # A full sync's prep deletes the sync points but leaves the stored grants in place (#4119).
        checkpoints.sync_points.clear()
        api.on("GET", f"{JIRA}/applicationrole", json_response({"errorMessages": ["busy"]}, status=503))
        await connector.run_sync()

        assert acl(site_db) == before, "the role's group stays"

    async def test_a_stored_access_read_that_fails_stops_the_sync_before_the_project_is_saved(
        self, api, site_db, checkpoints, search
    ) -> None:
        self._stub_application_role(api)
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        before = acl(site_db)

        site_db.fail_stored_permission_reads = True
        api.on("GET", f"{JIRA}/applicationrole", json_response({"errorMessages": ["busy"]}, status=503))
        with pytest.raises(StoredAccessReadError):
            await connector.run_sync()

        assert acl(site_db) == before, "a failed read is not taken for 'nothing stored'"

    async def test_a_full_sync_with_unread_roles_keeps_the_project_access_after_the_unlink(
        self, api, site_db, checkpoints, search
    ) -> None:
        self._stub_application_role(api)  # ENG has no issues, so nothing but the held project marks it seen
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        before = acl(site_db)
        assert ("EntityType.GROUP", "grp-sw", None) in before

        # A full sync (#4119): sync points go, stored edges stay, and after the sync returns
        # whatever it did not write is unlinked, unless it reports an incomplete read.
        checkpoints.sync_points.clear()
        api.on("GET", f"{JIRA}/applicationrole", json_response({"errorMessages": ["busy"]}, status=503))
        await run_full_sync(connector, site_db)

        assert acl(site_db) == before, "the role's group stays"
        assert connector.full_sync_coverage().complete is True, "the unlink still runs for what is really gone"

    async def test_a_complete_full_sync_still_unlinks_what_it_did_not_see(self, api, site_db, checkpoints, search) -> None:
        self._stub_application_role(api)
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()

        graph = await run_full_sync(connector, site_db)

        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()
        assert connector.full_sync_coverage().complete is True
        assert connector.kept_unread_access is False

    async def test_a_full_sync_with_an_unreadable_scheme_keeps_the_project_access_after_the_unlink(
        self, api, site_db, checkpoints, search
    ) -> None:
        self._stub_application_role(api)  # ENG has no issues, so nothing but the kept project marks it seen
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        before = acl(site_db)

        checkpoints.sync_points.clear()
        api.on("GET", f"{JIRA}/project/ENG/permissionscheme", json_response({"errorMessages": ["oops"]}, status=500))
        await run_full_sync(connector, site_db)

        assert acl(site_db) == before, "the stored grants survive the unlink"

    async def test_a_complete_application_role_list_rewrites_the_project_access(self, api, site_db, checkpoints, search) -> None:
        self._stub_application_role(api)
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()

        api.on("GET", f"{JIRA}/applicationrole", json_response([{"key": "jira-software", "groupDetails": [{"groupId": "grp-new", "name": "new-licensees"}]}]))
        await connector.run_sync()

        assert acl(site_db) == [("EntityType.GROUP", "grp-dev", None), ("EntityType.GROUP", "grp-new", None)]

    async def test_a_forbidden_application_role_list_keeps_the_project_access_until_it_is_read_again(
        self, api, site_db, checkpoints, search
    ) -> None:
        self._stub_application_role(api)
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        before = acl(site_db)
        assert ("EntityType.GROUP", "grp-sw", None) in before

        api.on("GET", f"{JIRA}/applicationrole", json_response({"errorMessages": ["no"]}, status=403))
        await connector.run_sync()
        assert acl(site_db) == before, "a refused list doesn't mean the role has no groups"

        checkpoints.sync_points.clear()
        await run_full_sync(connector, site_db)
        assert acl(site_db) == before, "the role's group survives a full sync's unlink"

        # Readable again, and meanwhile the role lost its group and the project its other one.
        api.on("GET", f"{JIRA}/applicationrole", json_response([
            {"key": "jira-software", "groupDetails": [{"groupId": "grp-new", "name": "new-licensees"}]}]))
        api.on("GET", f"{JIRA}/permissionscheme/1/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "applicationRole", "parameter": "jira-software"}},
        ]})
        await connector.run_sync()
        assert acl(site_db) == [("EntityType.GROUP", "grp-new", None)], "the real access, removals included"

    async def test_a_first_sync_with_forbidden_application_roles_adds_only_the_jira_account(
        self, api, site_db, checkpoints, search
    ) -> None:
        self._stub_application_role(api)
        api.on("GET", f"{JIRA}/applicationrole", json_response({"errorMessages": ["no"]}, status=403))
        connector, _ = await ready_connector(site_db, checkpoints)

        await connector.run_sync()

        assert acl(site_db) == [("EntityType.GROUP", "grp-dev", None), ("EntityType.USER", "me", "sync@acme.com")]

    async def test_a_group_removal_still_applies_while_application_roles_are_forbidden(
        self, api, site_db, checkpoints, search
    ) -> None:
        self._stub_application_role(api)
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        before = acl(site_db)
        assert saved_members(site_db, "grp-dev") == ["ana@acme.com"]

        api.on("GET", f"{JIRA}/applicationrole", json_response({"errorMessages": ["no"]}, status=403))
        api.on("GET", f"{JIRA}/group/member", {"values": [], "isLast": True})
        await connector.run_sync()

        assert saved_members(site_db, "grp-dev") == [], "Jira answered this one"
        assert acl(site_db) == before

    @staticmethod
    def _grants(*holders: dict[str, Any]) -> dict[str, Any]:
        return {"permissions": [{"permission": "BROWSE_PROJECTS", "holder": h} for h in holders]}

    @pytest.mark.parametrize("person_goes_through", ["the project", "a group too"])
    async def test_a_person_taken_off_the_project_loses_that_grant_while_application_roles_are_forbidden(
        self, api, site_db, checkpoints, search, person_goes_through
    ) -> None:
        self._stub_application_role(api)
        role = {"type": "applicationRole", "parameter": "jira-software"}
        devs = {"type": "group", "parameter": "devs", "value": "grp-dev"}
        ana = {"type": "user", "parameter": "acc-ana"}
        if person_goes_through == "the project":
            api.on("GET", f"{JIRA}/group/member", lambda r: json_response({
                "values": [{"accountId": "acc-ana"}] if AtlassianApiStub.query(r).get("groupId") == "grp-sw" else [],
                "isLast": True}))
        api.on("GET", f"{JIRA}/permissionscheme/1/permission", self._grants(devs, role, ana))
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        groups = [("EntityType.GROUP", "grp-dev", None), ("EntityType.GROUP", "grp-sw", None)]
        assert acl(site_db) == [*groups, ("EntityType.USER", "acc-ana", "ana@acme.com")]

        api.on("GET", f"{JIRA}/applicationrole", json_response({"errorMessages": ["no"]}, status=403))
        await connector.run_sync()
        assert ("EntityType.USER", "acc-ana", "ana@acme.com") in acl(site_db), "Jira still names her"

        api.on("GET", f"{JIRA}/permissionscheme/1/permission", self._grants(devs, role))
        await connector.run_sync()

        assert acl(site_db) == groups, "her own grant goes, and the connected account is not added"
        in_devs = person_goes_through == "a group too"
        assert saved_members(site_db, "grp-dev") == (["ana@acme.com"] if in_devs else [])
        assert connector.kept_unread_access is True, "a kept group was not confirmed"

    async def test_a_group_taken_off_the_project_stays_while_application_roles_are_forbidden(
        self, api, site_db, checkpoints, search
    ) -> None:
        """The known gap: a stored group may come from the refused role, so none is removed."""
        self._stub_application_role(api)
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()

        api.on("GET", f"{JIRA}/applicationrole", json_response({"errorMessages": ["no"]}, status=403))
        api.on("GET", f"{JIRA}/permissionscheme/1/permission", self._grants(
            {"type": "applicationRole", "parameter": "jira-software"}, {"type": "group", "parameter": "qa", "value": "grp-qa"}))
        await connector.run_sync()

        assert acl(site_db) == [("EntityType.GROUP", g, None) for g in ("grp-dev", "grp-qa", "grp-sw")]

    async def test_a_project_already_cut_down_keeps_the_jira_account_while_application_roles_are_forbidden(
        self, api, site_db, checkpoints, search
    ) -> None:
        self._stub_application_role(api)
        api.on("GET", f"{JIRA}/applicationrole", json_response({"errorMessages": ["no"]}, status=403))
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        cut_down = acl(site_db)
        assert ("EntityType.USER", "me", "sync@acme.com") in cut_down

        await connector.run_sync()

        assert acl(site_db) == cut_down

    async def test_the_jira_accounts_only_grant_stays_when_its_email_becomes_hidden_while_roles_are_forbidden(
        self, api, site_db, checkpoints, search
    ) -> None:
        self._stub_application_role(api)
        api.on("GET", f"{JIRA}/permissionscheme/1/permission", self._grants(
            {"type": "applicationRole", "parameter": "jira-software"}))
        api.on("GET", f"{JIRA}/applicationrole", json_response({"errorMessages": ["no"]}, status=403))
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        only = [("EntityType.USER", "me", "sync@acme.com")]
        assert acl(site_db) == only

        me = {"accountId": "me", "accountType": "atlassian", "active": True, "displayName": "Sync"}
        api.on("GET", f"{JIRA}/users/search", lambda r: json_response([me] if AtlassianApiStub.query(r).get("startAt") == "0" else []))
        connector._authenticated_jira_email = None
        site_db.get_all_app_users = AsyncMock(return_value=[AppUser(
            app_name=Connectors.JIRA, connector_id=CONNECTOR_ID, source_user_id="me", email="sync@acme.com", full_name="Sync")])
        await connector.run_sync()

        assert acl(site_db) == only

    async def test_a_grant_jira_names_for_the_jira_account_is_added_while_application_roles_are_forbidden(
        self, api, site_db, checkpoints, search
    ) -> None:
        self._stub_application_role(api)
        role = {"type": "applicationRole", "parameter": "jira-software"}
        me = {"accountId": "me", "accountType": "atlassian", "active": True, "emailAddress": "sync@acme.com", "displayName": "Sync"}
        api.on("GET", f"{JIRA}/users/search", lambda r: json_response([me] if AtlassianApiStub.query(r).get("startAt") == "0" else []))
        api.on("GET", f"{JIRA}/permissionscheme/1/permission", self._grants(role))
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        assert acl(site_db) == [("EntityType.GROUP", "grp-sw", None)]

        api.on("GET", f"{JIRA}/applicationrole", json_response({"errorMessages": ["no"]}, status=403))
        api.on("GET", f"{JIRA}/permissionscheme/1/permission", self._grants(role, {"type": "user", "parameter": "me"}))
        await connector.run_sync()

        assert acl(site_db) == [("EntityType.GROUP", "grp-sw", None), ("EntityType.USER", "me", "sync@acme.com")]

    @pytest.mark.parametrize("unread", ["user list", "stored groups"])
    async def test_a_forbidden_application_role_list_with_something_else_unread_changes_no_grant(
        self, api, site_db, checkpoints, search, monkeypatch, unread
    ) -> None:
        self._stub_application_role(api)
        role = {"type": "applicationRole", "parameter": "jira-software"}
        api.on("GET", f"{JIRA}/permissionscheme/1/permission", self._grants(role, {"type": "user", "parameter": "acc-ana"}))
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        before = acl(site_db)

        api.on("GET", f"{JIRA}/applicationrole", json_response({"errorMessages": ["no"]}, status=403))
        api.on("GET", f"{JIRA}/permissionscheme/1/permission", self._grants(role))
        if unread == "user list":
            monkeypatch.setattr(connector, "_directory_read_complete", lambda: False)
            await connector.run_sync()
        else:
            site_db.fail_stored_grant_lists = True
            with pytest.raises(StoredAccessReadError):
                await connector.run_sync()

        assert acl(site_db) == before

    async def test_a_forbidden_application_role_list_finishes_in_part_with_one_warning(
        self, api, site_db, checkpoints, search, fresh_notification_memory, caplog
    ) -> None:
        self._stub_application_role(api)
        connector, _ = await ready_connector(site_db, checkpoints)
        token = bind_run_stats(SyncRunStats())
        try:
            await connector.run_sync()
            assert unread_parts() == 0

            api.on("GET", f"{JIRA}/applicationrole", json_response({"errorMessages": ["no"]}, status=403))
            caplog.clear()
            with caplog.at_level(logging.INFO):
                await connector.run_sync()
            assert unread_parts() == 1, "the run ends partial, not succeeded"
        finally:
            reset_run_stats(token)

        # The stub leaves other routes out, and those warn on their own.
        warnings = [m for r in caplog.records if r.levelno >= logging.WARNING
                    and ("role" in (m := r.getMessage()) or "stored access" in m)]
        assert len(warnings) == 1, warnings
        assert "Administer Jira" in warnings[0]
        line = logged_line(caplog.records, logging.WARNING, "Administer Jira")
        assert_not_logged([line], "sync@acme.com", "ana@acme.com", "Ana")
        assert "Jira sync finished in part" in caplog.text
        await drain_notifications(connector)
        [notice] = [n for n in connector._notification_service.sent if "application roles" in n["title"]]
        assert "finish only in part" in notice["message"]
        assert "even a group since taken off the project" in notice["message"]
        assert '"Administer Jira" global permission' in notice["message"]

    @pytest.mark.parametrize("holder", [
        pytest.param({"type": "applicationRole", "parameter": "jira-software"}, id="named role"),
        pytest.param({"type": "applicationRole"}, id="any logged in user"),
    ])
    async def test_a_forbidden_application_role_list_with_a_hidden_account_email_keeps_the_project_access(
        self, api, site_db, checkpoints, search, holder
    ) -> None:
        self._stub_application_role(api)
        api.on("GET", f"{JIRA}/permissionscheme/1/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "parameter": "devs", "value": "grp-dev"}},
            {"permission": "BROWSE_PROJECTS", "holder": holder},
        ]})
        api.on("GET", f"{JIRA}/myself", {"accountId": "me", "timeZone": "America/New_York"})
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        before = acl(site_db)
        assert ("EntityType.GROUP", "grp-sw", None) in before

        api.on("GET", f"{JIRA}/applicationrole", json_response({"errorMessages": ["no"]}, status=403))
        await connector.run_sync()
        assert acl(site_db) == before, "a 403 doesn't mean the role has no groups"

        checkpoints.sync_points.clear()
        await run_full_sync(connector, site_db)
        assert acl(site_db) == before, "the role's group survives a full sync's unlink"

    async def test_a_first_sync_with_forbidden_application_roles_and_a_hidden_email_saves_the_grants_that_were_read(
        self, api, site_db, checkpoints, search
    ) -> None:
        self._stub_application_role(api)
        api.on("GET", f"{JIRA}/myself", {"accountId": "me", "timeZone": "America/New_York"})
        api.on("GET", f"{JIRA}/applicationrole", json_response({"errorMessages": ["no"]}, status=403))
        connector, _ = await ready_connector(site_db, checkpoints)

        await connector.run_sync()

        assert acl(site_db) == [("EntityType.GROUP", "grp-dev", None)], "never widened, and not held back"

    def test_the_connector_class_keeps_its_registration(self) -> None:
        # The helper exception lives in the same module; the builder decorator must still land on the connector.
        assert "_connector_metadata" in JiraConnector.__dict__



def now_in_project(api: AtlassianApiStub, ref: int, project_id: str, key: str) -> None:
    """Jira still has the issue, and says which project it is in now."""
    api.on("GET", f"{JIRA}/issue/{ref}", {
        "id": str(ref), "key": key, "fields": {"project": {"id": project_id, "key": key.split("-")[0]}},
    })


class TestIssuesThatMovedOutOfTheSyncedProjects:
    async def test_an_issue_the_search_does_not_list_yet_is_kept(
        self, api, site_db, checkpoints, listing, fresh_notification_memory
    ) -> None:
        api.on("GET", AUDIT, {"records": [], "total": 0})
        connector = await synced_three_issues(api, site_db, checkpoints, listing)
        listing.id_pages[None] = {"issues": ids(1, 3), "isLast": True}
        now_in_project(api, 2, "10000", "ENG-2")

        await connector.run_sync()

        assert set(tickets(site_db)) == {"1", "2", "3"}

    async def test_an_issue_that_moved_is_not_served_under_its_old_project(
        self, api, site_db, checkpoints, listing, fresh_notification_memory
    ) -> None:
        api.on("GET", AUDIT, {"records": [], "total": 0})
        connector = await synced_three_issues(api, site_db, checkpoints, listing)
        api.on("GET", f"{JIRA}/issue/1", opened_issue(1, project_id="20000"))

        with pytest.raises(HTTPException) as err:
            await connector._process_issue_blockgroups_for_streaming(site_db.records["1"])

        assert err.value.status_code == 404
        assert await connector._check_and_fetch_updated_issue(site_db.records["1"]) is None, "a reindex leaves it to the sync"


SALARIES = {"id": "901", "filename": "salaries.txt", "mimeType": "text/plain", "size": 20, "created": "2024-05-02T15:00:00.000+0000"}
NOTES = {"id": "902", "filename": "notes.txt", "mimeType": "text/plain", "size": 20, "created": "2024-05-02T15:00:00.000+0000"}
ADMINS_ONLY = {"visibility": {"type": "role", "value": "Administrators", "identifier": "Administrators"}}


def comment(comment_id: str, text: str, *, file: dict[str, Any] | None = None, **restriction: object) -> dict[str, Any]:
    """A comment as Jira returns it with ``expand=renderedBody``; ``file`` is an attachment shown in it.

    As on a real site, the ADF names the file by a media id only: the attachment id is in the rendered HTML.
    """
    content: list[dict[str, Any]] = [{"type": "paragraph", "content": [{"type": "text", "text": text}]}]
    html = f"<p>{text}</p>"
    if file:
        content.append({"type": "mediaGroup", "content": [
            {"type": "media", "attrs": {"type": "file", "id": f"media-uuid-{file['id']}", "collection": ""}},
        ]})
        html += (
            f'<p><a href="/rest/api/3/attachment/content/{file["id"]}" data-attachment-type="file" '
            f'data-attachment-name="{file["filename"]}">{file["filename"]}</a></p>'
        )
    return {
        "id": comment_id, "author": {"displayName": "Ana"}, "created": "2024-05-02T10:00:00.000+0000",
        "jsdPublic": True, "body": {"type": "doc", "version": 1, "content": content}, "renderedBody": html, **restriction,
    }


def embedded(comments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The same comments as an issue embeds them: without the rendered HTML."""
    return [{k: v for k, v in c.items() if k != "renderedBody"} for c in comments]


def commented(num: int, updated: str, comments: list[dict[str, Any]], *, total: int | None = None) -> dict[str, Any]:
    """An issue as the search returns it: two attachments and the comments Jira embeds."""
    ticket = issue(num, updated, attachments=[SALARIES, NOTES])
    ticket["fields"]["comment"] = {"comments": embedded(comments), "total": len(comments) if total is None else total}
    return ticket


def under(db: CloudRecordsDb, external_id: str) -> str | None:
    """The external id of the record a stored record is filed under."""
    return db.records[external_id].parent_external_record_id


def jira_has_comments(api: AtlassianApiStub, num: int, comments: list[dict[str, Any]]) -> None:
    """The comment listing of an issue, and its rendered description."""
    api.on("GET", f"{JIRA}/issue/{num}/comment", {"comments": comments, "total": len(comments)})
    api.on("GET", f"{JIRA}/issue/{num}", {"id": str(num), "key": f"ENG-{num}", "renderedFields": {"description": "<p>the description</p>"}})


def opened_issue(num: int, comments: list[dict[str, Any]] | None = None, *, project_id: str = "10000") -> dict[str, Any]:
    """An issue as GET issue returns it when a record is opened."""
    comments = comments or []
    return {
        "id": str(num), "key": f"ENG-{num}",
        "fields": {
            "summary": f"Issue {num}", "project": {"id": project_id, "key": "ENG"}, "updated": "2024-05-03T10:00:00.000+0000",
            "attachment": [SALARIES, NOTES], "comment": {"comments": embedded(comments), "total": len(comments)},
        },
        "renderedFields": {
            "description": "<p>the description</p>",
            "comment": {"comments": [{"id": c["id"], "body": c["renderedBody"]} for c in comments]},
        },
    }


class TestRestrictedComments:
    async def test_restricted_comments_and_internal_notes_are_left_out_of_what_is_served(
        self, api, db, checkpoints, search
    ) -> None:
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, _ = await ready_connector(db, checkpoints)
        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)
        api.on("GET", f"{JIRA}/issue/1", opened_issue(1, [
            comment("c1", "public update"),
            comment("c2", "ROOT CAUSE: one engineer", **ADMINS_ONLY),
            comment("c3", "INTERNAL: customer is overdue", jsdPublic=False),
            comment("c4", "reply to the customer"),
        ]))

        served = (await connector._process_issue_blockgroups_for_streaming(db.records["1"])).decode()

        assert "public update" in served and "reply to the customer" in served and "the description" in served
        assert "ROOT CAUSE" not in served, "a comment for Administrators only is served to every reader of the issue"
        assert "INTERNAL" not in served, "an internal note is served to every reader of the issue"

    async def test_a_file_attached_in_a_restricted_comment_is_filed_under_that_comment(
        self, api, db, checkpoints, search
    ) -> None:
        """Jira shows it only to those who can read the comment (JRACLOUD-80445)."""
        comments = [comment("c1", "see the figures", file=SALARIES, **ADMINS_ONLY)]
        search.add("ENG", None, {"issues": [commented(1, "2024-05-01T10:00:00.000+0000", comments)]})
        jira_has_comments(api, 1, comments)
        connector, _ = await ready_connector(db, checkpoints)

        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)

        assert "1" in tickets(db) and "comment_c1" in db.records
        assert under(db, "attachment_901") == "comment_c1", "readable by those who read the comment, not the whole issue"
        assert under(db, "attachment_902") == "1", "a file attached to the issue itself stays on the issue"

    async def test_an_issue_without_restricted_comments_costs_no_extra_request(self, api, db, checkpoints, search) -> None:
        search.add("ENG", None, {"issues": [commented(1, "2024-05-01T10:00:00.000+0000", [comment("c1", "figures", file=SALARIES)])]})
        connector, _ = await ready_connector(db, checkpoints)

        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)

        assert "attachment_901" in db.records and "attachment_902" in db.records
        assert api.calls("GET", f"{JIRA}/issue/1/comment") == [] and api.calls("GET", f"{JIRA}/issue/1") == []

    async def test_a_file_a_public_comment_also_shows_keeps_its_record(self, api, db, checkpoints, search) -> None:
        comments = [
            comment("c1", "see the figures", file=SALARIES, **ADMINS_ONLY),
            comment("c2", "shared with everyone", file=SALARIES),
        ]
        search.add("ENG", None, {"issues": [commented(1, "2024-05-01T10:00:00.000+0000", comments)]})
        jira_has_comments(api, 1, comments)
        connector, _ = await ready_connector(db, checkpoints)

        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)

        assert "attachment_901" in db.records

    async def test_a_file_stored_before_its_comment_was_restricted_moves_under_that_comment(
        self, api, db, checkpoints, search
    ) -> None:
        restricted = [comment("c1", "figures", file=SALARIES, **ADMINS_ONLY)]
        search.add("ENG", None, [
            {"issues": [commented(1, "2024-05-01T10:00:00.000+0000", [comment("c1", "figures", file=SALARIES)])]},
            {"issues": [commented(1, "2024-05-02T10:00:00.000+0000", restricted)]},
        ])
        jira_has_comments(api, 1, restricted)
        connector, _ = await ready_connector(db, checkpoints)
        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)
        stored_id = db.records["attachment_901"].id
        assert under(db, "attachment_901") == "1"

        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)

        assert under(db, "attachment_901") == "comment_c1" and db.records["attachment_901"].id == stored_id
        assert under(db, "attachment_902") == "1"

    async def test_a_restricted_comment_the_search_did_not_embed_is_still_read(self, api, db, checkpoints, search) -> None:
        restricted = comment("c1", "figures", file=SALARIES, **ADMINS_ONLY)
        latest = comment("c2", "thanks")
        search.add("ENG", None, {"issues": [commented(1, "2024-05-01T10:00:00.000+0000", [latest], total=2)]})
        jira_has_comments(api, 1, [restricted, latest])
        connector, _ = await ready_connector(db, checkpoints)

        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)

        (listing_call,) = api.calls("GET", f"{JIRA}/issue/1/comment")
        assert AtlassianApiStub.query(listing_call)["expand"] == "renderedBody"
        assert under(db, "attachment_901") == "comment_c1" and under(db, "attachment_902") == "1"

    async def test_comments_that_cannot_be_read_leave_the_attachments_as_they_are(self, api, db, checkpoints, search) -> None:
        search.add("ENG", None, {"issues": [commented(1, "2024-05-01T10:00:00.000+0000", [comment("c2", "thanks")], total=2)]})
        api.on("GET", f"{JIRA}/issue/1/comment", json_response({"errorMessages": ["boom"]}, status=500))
        connector, _ = await ready_connector(db, checkpoints)

        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)

        assert "1" in tickets(db), "the issue itself is still synced"
        assert "attachment_901" not in db.records and "attachment_902" not in db.records, (
            "no attachment is given a record while it is unknown which of them a restricted comment holds"
        )

    async def test_an_issue_whose_comments_could_not_be_read_is_read_again_by_the_next_sync_though_the_cursor_passed_it(
        self, api, db, checkpoints, search
    ) -> None:
        """The comment list fails, so the restricted comment has no record and the issue is left to retry. The next incremental
        sync's search starts after the issue's `updated` (the cursor moved past it), yet the issue is read again by id and its
        restricted comment gets its record; once it does, nothing is left to retry."""
        restricted = comment("c1", "figures", visibility={"type": "group", "value": "admins", "identifier": "g-admins"})
        latest = comment("c2", "thanks")
        search.add("ENG", None, [{"issues": [commented(1, "2024-05-01T10:00:00.000+0000", [latest], total=2)]}, {"issues": []}])
        api.on("GET", f"{JIRA}/issue/1/comment", json_response({"errorMessages": ["boom"]}, status=500))
        connector, _ = await ready_connector(db, checkpoints)
        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)
        assert "comment_c1" not in db.records and "1" in tickets(db)

        jira_has_comments(api, 1, [restricted, latest])
        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)

        assert "comment_c1" in db.records, "the issue is read again although the incremental search no longer lists it"
        assert any("id in (1)" in b["jql"] for b in search.bodies)
        reads = len(search.bodies)
        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)
        assert not any("id in (" in b["jql"] for b in search.bodies[reads:]), "nothing is left to retry"

    async def test_an_issue_that_failed_to_build_is_read_again_by_the_next_sync_though_the_cursor_passed_it(
        self, api, db, checkpoints, search
    ) -> None:
        """Building the issue raises (the page goes on without it, and the cursor moves past it). The next incremental sync's search
        no longer lists it, yet it is read again by id and written; then nothing is left to retry."""
        search.add("ENG", None, [{"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]}, {"issues": []}])
        connector, _ = await ready_connector(db, checkpoints)
        build = connector._build_records_for_issue
        calls = {"n": 0}

        async def fails_once(*args: object, **kwargs: object) -> object:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("malformed issue")
            return await build(*args, **kwargs)
        connector._build_records_for_issue = fails_once
        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)
        assert "1" not in tickets(db)

        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)

        assert "1" in tickets(db), "the issue is read again although the incremental search no longer lists it"
        reads = len(search.bodies)
        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)
        assert not any("id in (" in b["jql"] for b in search.bodies[reads:]), "nothing is left to retry"

    async def test_an_issue_that_failed_to_build_on_a_page_that_wrote_nothing_is_saved_with_the_cursor(
        self, api, db, checkpoints, search
    ) -> None:
        """The only issue of the first page fails to build, so the page writes nothing but still moves the cursor past it; then the
        next page's search fails and the sync stops. The issue was saved with that cursor, so the next sync reads it by id."""
        search.add("ENG", None, [{"issues": [issue(1, "2024-05-01T10:00:00.000+0000")], "nextPageToken": "T2"}, {"issues": []}])
        search.add("ENG", "T2", json_response({"errorMessages": ["bad request"]}, status=400))
        connector, _ = await ready_connector(db, checkpoints)
        build = connector._build_records_for_issue
        calls = {"n": 0}

        async def fails_once(*args: object, **kwargs: object) -> object:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("malformed issue")
            return await build(*args, **kwargs)
        connector._build_records_for_issue = fails_once
        with contextlib.suppress(Exception):
            await connector._sync_all_project_issues([project("ENG", "10000")], [], None)
        assert "1" not in tickets(db)

        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)

        assert "1" in tickets(db), "the issue the cursor passed is read again by id"

    async def test_an_issue_read_again_by_id_reads_its_sub_tasks_again(self, api, db, checkpoints, search) -> None:
        """The parent failed to build, so the next sync reads it by id. Its level may be new, which Jira copies onto its sub-tasks
        without moving their `updated`, so its stored sub-tasks are read again with it."""
        child = issue(2, "2024-05-01T10:00:00.000+0000")
        child["fields"]["issuetype"] = {"name": "Sub-task", "subtask": True}
        child["fields"]["parent"] = {"id": "1", "key": "ENG-1", "fields": {"summary": "Issue 1"}}
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000"), child]})
        connector, _ = await ready_connector(db, checkpoints)
        build = connector._build_records_for_issue
        calls = {"n": 0}

        async def fails_once(*args: object, **kwargs: object) -> object:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("malformed issue")
            return await build(*args, **kwargs)
        connector._build_records_for_issue = fails_once
        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)
        assert "1" not in tickets(db) and "2" in tickets(db)
        reads = len(search.bodies)

        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)

        jql = [b["jql"] for b in search.bodies[reads:]]
        replay = next(i for i, q in enumerate(jql) if "id in (1)" in q)
        assert any("parent in (1)" in q for q in jql[replay + 1:]), "the replayed issue's sub-tasks are read again"

    async def test_an_attachment_that_failed_to_build_keeps_the_issue_to_be_read_again(self, api, db, checkpoints, search) -> None:
        """The file's record could not be built this read, so it is left out; the issue stays changed and the next sync reads it by
        id (the incremental search no longer lists it) and writes the file."""
        search.add("ENG", None, [{"issues": [issue(1, "2024-05-01T10:00:00.000+0000", attachments=[NOTES])]}, {"issues": []}])
        connector, _ = await ready_connector(db, checkpoints)
        create = connector._create_attachment_file_record
        calls = {"n": 0}

        def fails_once(*args: object, **kwargs: object) -> object:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("attachment lookup timed out")
            return create(*args, **kwargs)
        connector._create_attachment_file_record = fails_once
        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)
        assert "1" in tickets(db) and "attachment_902" not in db.records

        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)

        assert "attachment_902" in db.records, "the issue is read again and its file written"

    async def test_opening_an_issue_does_not_offer_a_file_from_a_restricted_comment(self, api, db, checkpoints, search) -> None:
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, _ = await ready_connector(db, checkpoints)
        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)
        api.on("GET", f"{JIRA}/issue/1", opened_issue(1, [comment("c1", "see the figures", file=SALARIES, **ADMINS_ONLY)]))

        served = (await connector._process_issue_blockgroups_for_streaming(db.records["1"])).decode()

        assert "attachment_901" not in db.records, "opening the issue must not create the record either"
        assert "attachment_902" in db.records and "notes.txt" in served
        assert "salaries.txt" not in served

    async def test_opening_an_issue_with_more_comments_than_jira_embeds_reads_them_all_and_serves_the_public_ones(
        self, api, db, checkpoints, search
    ) -> None:
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, _ = await ready_connector(db, checkpoints)
        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)
        latest = comment("c3", "latest reply")
        jira_has_comments(api, 1, [comment("c1", "first answer"), comment("c2", "ROOT CAUSE", **ADMINS_ONLY), latest])
        opened = opened_issue(1, [latest])
        opened["fields"]["comment"]["total"] = 3
        api.on("GET", f"{JIRA}/issue/1", opened)

        served = (await connector._process_issue_blockgroups_for_streaming(db.records["1"])).decode()

        assert "first answer" in served and "latest reply" in served, "a comment Jira did not embed is still served"
        assert "ROOT CAUSE" not in served


def titles(connector: JiraConnector) -> list[str]:
    return [note["title"] for note in connector._notification_service.sent]


class TestWhatASyncKeptAsStored:
    # A kept project access or a short user read is noted as seen instead (see TestUnfinishedUserRead).
    @pytest.mark.parametrize("break_jira", [
        pytest.param(lambda api, search: groups_in_two_pages(api, json_response({}, status=503)), id="the-group-list-was-cut-short"),
        pytest.param(lambda api, search: api.on("GET", f"{JIRA}/project/ENG/role/10002", json_response({}, status=500)), id="a-role-read-failed"),
    ])
    async def test_a_full_sync_that_kept_part_of_jira_as_stored_reports_itself_incomplete(
        self, api, site_db, checkpoints, search, break_jira
    ) -> None:
        stub_site(api)
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        assert connector.full_sync_coverage().complete is True, "a clean run read everything"

        break_jira(api, search)
        await connector.run_sync()

        assert connector.full_sync_coverage().complete is False, "so nothing it did not see is unlinked"

    @pytest.mark.parametrize(("break_jira", "title"), [
        pytest.param(
            lambda api: groups_in_two_pages(api, json_response({}, status=503)),
            "couldn't read all user groups", id="the-group-list-was-cut-short",
        ),
        pytest.param(
            lambda api: api.on("GET", f"{JIRA}/project/ENG/role/10002", json_response({}, status=500)),
            "couldn't sync project roles", id="a-role-read-failed",
        ),
    ])
    async def test_the_admin_is_told_when_groups_or_roles_keep_their_stored_members(
        self, api, site_db, checkpoints, search, fresh_notification_memory, break_jira, title
    ) -> None:
        stub_site(api)
        break_jira(api)
        connector, _ = await ready_connector(site_db, checkpoints)

        await connector.run_sync()
        await drain_notifications(connector)

        assert any(t.endswith(title) for t in titles(connector)), titles(connector)


def browse_by_product_access(api: AtlassianApiStub, parameter: str | None) -> None:
    """ENG grants Browse to an application role (none: any logged-in user); two products have a group each."""
    holder: dict[str, Any] = {"type": "applicationRole", "parameter": parameter}
    api.on("GET", f"{JIRA}/permissionscheme/1/permission", {"permissions": [{"permission": "BROWSE_PROJECTS", "holder": holder}]})
    api.on("GET", f"{JIRA}/applicationrole", json_response([
        {"key": "jira-software", "groupDetails": [{"groupId": "grp-sw", "name": "jira-software-users"}]},
        {"key": "jira-servicedesk", "groupDetails": [{"groupId": "grp-sd", "name": "jira-servicedesk-users"}]},
    ]))


class TestWhoMayBrowse:
    async def test_any_logged_in_user_is_the_groups_with_product_access(self, api, site_db, checkpoints, search) -> None:
        # As on main (#4383): the union of the application roles' groups, not an org grant.
        stub_site(api)
        browse_by_product_access(api, None)
        connector, _ = await ready_connector(site_db, checkpoints)

        await connector.run_sync()

        assert acl(site_db) == [("EntityType.GROUP", "grp-sd", None), ("EntityType.GROUP", "grp-sw", None)]

    async def test_unreadable_application_roles_keep_the_access_of_a_project_granted_through_one(
        self, api, site_db, checkpoints, search
    ) -> None:
        stub_site(api)
        browse_by_product_access(api, "jira-software")
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        assert acl(site_db) == [("EntityType.GROUP", "grp-sw", None)]

        api.on("GET", f"{JIRA}/applicationrole", json_response({"errorMessages": ["boom"]}, status=500))
        await connector.run_sync()

        assert acl(site_db) == [("EntityType.GROUP", "grp-sw", None)], "not granted to nobody while the roles are unknown"

    async def test_a_deactivated_user_named_in_the_scheme_gets_no_grant(self, api, site_db, checkpoints, search) -> None:
        stub_site(api)
        api.on("GET", f"{JIRA}/permissionscheme/1/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "parameter": "devs", "value": "grp-dev"}},
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "user", "parameter": "acc-old", "user": {
                "accountId": "acc-old", "emailAddress": "old@acme.com", "active": False,
            }}},
        ]})
        connector, _ = await ready_connector(site_db, checkpoints)

        await connector.run_sync()

        assert acl(site_db) == [("EntityType.GROUP", "grp-dev", None)]


class TestAccountTimezone:
    async def test_an_unknown_timezone_widens_the_date_bounds_so_nothing_is_cut_off(
        self, api, site_db, checkpoints, search
    ) -> None:
        stub_site(api)
        api.on("GET", f"{JIRA}/myself", {"accountId": "me", "emailAddress": "sync@acme.com"})
        connector, config_service = await ready_connector(site_db, checkpoints)
        start = int(datetime.fromisoformat("2024-05-15T00:00:00+00:00").timestamp() * 1000)
        end = int(datetime.fromisoformat("2024-05-20T00:00:00+00:00").timestamp() * 1000)
        config_service.config["filters"] = {"sync": {"values": {
            "created": {"operator": "is_between", "type": "datetime", "value": {"start": start, "end": end}},
        }}}

        await connector.run_sync()

        jql = search.bodies[0]["jql"]
        assert 'created >= "2024-05-14 12:00"' in jql, "12 hours earlier: the furthest west a zone can be"
        assert 'created <= "2024-05-20 14:00"' in jql, "14 hours later: the furthest east"

    async def test_a_timezone_changed_in_jira_applies_from_the_next_issue_sync(self, api, db, checkpoints, search) -> None:
        search.add("ENG", None, {"issues": [issue(1, "2024-05-02T15:30:00.000+0000")]})
        connector, _ = await ready_connector(db, checkpoints)
        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)

        api.on("GET", f"{JIRA}/myself", {"accountId": "me", "emailAddress": "sync@acme.com", "timeZone": "Asia/Kolkata"})
        search.bodies.clear()
        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)

        assert 'updated > "2024-05-02 20:58"' in search.bodies[0]["jql"], "15:28 UTC written in Kolkata time"


OPS_ONLY = {"values": [{"id": "10001", "key": "OPS", "name": "Operations"}], "isLast": True}


class TestProjectsThatLeftTheSync:
    @pytest.mark.parametrize(("answer", "selected"), [
        pytest.param(json_response({"errorMessages": ["No project could be found"]}, status=404), None, id="gone"),
        pytest.param({"id": "10000", "key": "ENG", "archived": True}, None, id="archived"),
    ])
    async def test_a_project_the_sync_no_longer_covers_is_removed_with_its_issues(
        self, api, site_db, checkpoints, search, fresh_notification_memory, answer, selected
    ) -> None:
        stub_site(api)
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, config_service = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        assert "1" in tickets(site_db) and "10000" in site_db.record_groups

        api.on("GET", f"{JIRA}/project/search", OPS_ONLY)
        api.on("GET", f"{JIRA}/project/10000", answer)
        if selected:
            config_service.config["filters"] = {"sync": {"values": {
                "project_keys": {"operator": "in", "type": "list", "value": selected},
            }}}
        await connector.run_sync()
        await drain_notifications(connector)

        assert "1" not in tickets(site_db) and "10000" not in site_db.record_groups
        assert any(t.endswith("removed projects it no longer syncs") for t in titles(connector))

    async def test_a_removed_projects_epic_takes_no_story_of_a_synced_project_with_it(
        self, api, site_db, checkpoints, search, fresh_notification_memory
    ) -> None:
        stub_site(api)
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        # A story in OPS stored under the ENG epic while both were synced.
        site_db.records["2"] = site_db.records["1"].model_copy(update={
            "id": "story-2", "external_record_id": "2", "external_record_group_id": "10001",
            "parent_external_record_id": "1", "parent_record_type": RecordType.TICKET,
        })
        search.issues_by_id["2"] = issue(2, "2024-05-01T10:00:00.000+0000", project="OPS")

        api.on("GET", f"{JIRA}/project/search", OPS_ONLY)
        api.on("GET", f"{JIRA}/project/10000", json_response({"errorMessages": ["No project could be found"]}, status=404))
        await connector.run_sync()

        assert "1" not in tickets(site_db) and "2" in tickets(site_db), "the story is in a project still synced"

    async def test_a_project_the_filter_leaves_out_is_kept_and_only_unlinked_by_the_full_sync(
        self, api, site_db, checkpoints, search
    ) -> None:
        stub_site(api)
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, config_service = await ready_connector(site_db, checkpoints)
        await connector.run_sync()

        api.on("GET", f"{JIRA}/project/search", OPS_ONLY)
        config_service.config["filters"] = {"sync": {"values": {
            "project_keys": {"operator": "in", "type": "list", "value": ["OPS"]},
        }}}
        checkpoints.sync_points.clear()
        await run_full_sync(connector, site_db)

        assert "1" in tickets(site_db) and "10000" in site_db.record_groups, "kept for when it is selected again"
        assert "ENG_10002" in site_db.app_roles, "its roles are kept with it"
        assert "10000" in site_db.unlinked_record_groups, "the full sync unlinks it, so it is not shown"

    async def test_a_selected_key_that_was_renamed_is_followed_to_the_new_key(
        self, api, site_db, checkpoints, search, fresh_notification_memory
    ) -> None:
        stub_site(api)
        api.on("GET", f"{JIRA}/project/search", {"values": [], "isLast": True})
        api.on("GET", f"{JIRA}/project/OLD", {"id": "10000", "key": "ENG", "name": "Engineering"})
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, config_service = await ready_connector(site_db, checkpoints)
        config_service.config["filters"] = {"sync": {"values": {
            "project_keys": {"operator": "in", "type": "list", "value": ["OLD"]},
        }}}

        await connector.run_sync()
        await drain_notifications(connector)

        assert "1" in tickets(site_db) and acl(site_db) == [("EntityType.GROUP", "grp-dev", None)]
        assert any(t.endswith("found selected projects under new keys") for t in titles(connector))

    async def test_roles_of_a_project_the_sync_no_longer_covers_are_removed(self, api, site_db, checkpoints, search) -> None:
        stub_site(api)
        site_db.app_roles["OLD_10002"] = []
        connector, _ = await ready_connector(site_db, checkpoints)

        await connector.run_sync()

        assert "OLD_10002" not in site_db.app_roles and "ENG_10002" in site_db.app_roles

    async def test_no_project_is_removed_while_a_selected_key_cannot_be_looked_up(
        self, api, site_db, checkpoints, search
    ) -> None:
        stub_site(api)
        api.on("GET", f"{JIRA}/project/search", OPS_ONLY)
        api.on("GET", f"{JIRA}/project/OLD", {"id": "10000", "key": "ENG", "name": "Engineering"})
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, config_service = await ready_connector(site_db, checkpoints)
        config_service.config["filters"] = {"sync": {"values": {
            "project_keys": {"operator": "in", "type": "list", "value": ["OLD", "OPS"]},
        }}}
        await connector.run_sync()
        assert "1" in tickets(site_db) and "10000" in site_db.record_groups

        api.on("GET", f"{JIRA}/project/OLD", json_response({"errorMessages": ["boom"]}, status=500))
        api.on("GET", f"{JIRA}/project/10000", {"id": "10000", "key": "ENG", "name": "Engineering"})
        await connector.run_sync()

        assert "1" in tickets(site_db) and "10000" in site_db.record_groups, "ENG may be what OLD is called now"


CHART = {"id": "903", "filename": "chart.png", "mimeType": "image/png", "size": 2048, "created": "2024-05-02T15:00:00.000+0000"}


class TestAttachments:
    async def test_a_file_removed_beyond_the_embedded_changelog_is_found_by_comparing_ids(
        self, api, db, checkpoints, search
    ) -> None:
        edited = issue(1, "2024-05-03T10:00:00.000+0000", attachments=[NOTES])
        edited["changelog"] = {"total": 41, "histories": [{"items": [{"field": "status", "fromString": "To Do", "toString": "Done"}]}]}
        search.add("ENG", None, [
            {"issues": [issue(1, "2024-05-01T10:00:00.000+0000", attachments=[SALARIES, NOTES])]},
            {"issues": [edited]},
        ])
        connector, _ = await ready_connector(db, checkpoints)
        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)
        assert "attachment_901" in db.records

        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)

        assert "attachment_901" not in db.records, "its removal is among the changelog entries Jira left out"
        assert "attachment_902" in db.records

    async def test_a_removal_both_in_the_changelog_and_found_by_comparing_ids_is_deleted_once(
        self, api, db, checkpoints, search
    ) -> None:
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000", attachments=[SALARIES, NOTES])]})
        connector, _ = await ready_connector(db, checkpoints)
        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)
        edited = issue(1, "2024-05-03T10:00:00.000+0000", attachments=[NOTES])
        edited["changelog"] = {"total": 41, "histories": [{"items": [
            {"field": "Attachment", "fieldId": "attachment", "from": "901", "to": None}]}]}

        delete_ids = await connector._handle_attachment_deletions_from_changelog(edited)

        assert delete_ids == [db.records["attachment_901"].id]

    async def test_an_image_only_the_rendered_description_shows_is_inlined_not_given_a_record(
        self, api, db, checkpoints, search
    ) -> None:
        ticket = issue(1, "2024-05-01T10:00:00.000+0000", attachments=[CHART, NOTES])
        ticket["fields"]["description"] = {"type": "doc", "version": 1, "content": [{"type": "mediaSingle", "content": [
            {"type": "media", "attrs": {"type": "file", "id": "media-uuid-903", "collection": ""}},
        ]}]}
        ticket["renderedFields"] = {"description": '<p><img src="/rest/api/3/attachment/content/903" alt="chart.png"></p>'}
        search.add("ENG", None, {"issues": [ticket]})
        connector, _ = await ready_connector(db, checkpoints)

        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)

        assert search.bodies[0]["expand"] == "changelog,renderedFields"
        assert "attachment_903" not in db.records and "attachment_902" in db.records


class TestPlaceholderParents:
    async def test_a_parent_in_a_project_that_is_not_synced_stays_a_bare_stub(self, api, db, checkpoints, search) -> None:
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        connector, _ = await ready_connector(db, checkpoints)
        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)
        stub = db.records["1"].model_copy(update={
            "id": "stub-77", "external_record_id": "77", "record_name": "77", "external_revision_id": None, "is_placeholder": True,
        })
        db.records["77"] = stub
        db.placeholders = [stub]
        api.on("POST", f"{JIRA}/issue/bulkfetch", {"issues": [{"id": "77", "key": "OPS-77", "fields": {
            "summary": "Confidential roadmap", "project": {"id": "20000", "key": "OPS"}, "updated": "2024-05-01T10:00:00.000+0000",
        }}]})

        await connector._sweep_placeholder_records(synced_project_ids={"10000"})

        assert len(api.calls("POST", f"{JIRA}/issue/bulkfetch")) == 1
        assert db.records["77"].record_name == "77" and db.records["77"].is_placeholder
        assert "Confidential" not in db.records["77"].model_dump_json()

    async def test_an_issue_whose_parent_is_in_a_project_this_sync_does_not_cover_hangs_off_its_project(
        self, api, db, checkpoints, search,
    ) -> None:
        # A placeholder for that parent would never sync and would hide the issue for good.
        child = issue(1, "2024-05-01T10:00:00.000+0000")
        child["fields"]["parent"] = {"id": "77", "key": "OPS-77", "fields": {"summary": "Roadmap"}}
        search.add("ENG", None, {"issues": [child]})
        connector, _ = await ready_connector(db, checkpoints)
        connector._synced_project_keys = {"ENG"}

        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)

        assert db.records["1"].parent_external_record_id is None
        assert "77" not in db.records, "no placeholder is made for a parent nobody syncs"

    async def test_the_synced_projects_are_forgotten_once_the_sync_ends(self, api, site_db, checkpoints, search) -> None:
        stub_site(api)
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        assert connector._synced_project_keys is None, "a reindex afterwards goes by what is stored, not a stale project set"

    async def test_a_sub_task_stays_under_its_parent(self, api, db, checkpoints, search) -> None:
        child = issue(1, "2024-05-01T10:00:00.000+0000")
        child["fields"]["issuetype"] = {"name": "Sub-task", "subtask": True}
        child["fields"]["parent"] = {"id": "77", "key": "ENG-77", "fields": {"summary": "Roadmap"}}
        search.add("ENG", None, {"issues": [child]})
        connector, _ = await ready_connector(db, checkpoints)
        connector._synced_project_keys = {"ENG"}

        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)

        assert db.records["1"].parent_external_record_id == "77"

    @pytest.mark.parametrize("parent_key", ["ENG-77", "OPS-77"])
    async def test_a_story_under_an_epic_in_any_synced_project_hangs_off_its_own_project(
        self, api, db, checkpoints, search, parent_key,
    ) -> None:
        """Jira does not give a story its epic's level, so it is not filed under the epic."""
        child = issue(1, "2024-05-01T10:00:00.000+0000")
        child["fields"]["parent"] = {"id": "77", "key": parent_key, "fields": {"summary": "Roadmap"}}
        search.add("ENG", None, {"issues": [child]})
        connector, _ = await ready_connector(db, checkpoints)
        connector._synced_project_keys = {"ENG", "OPS"}

        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)

        assert db.records["1"].parent_external_record_id is None


class LookupsBeforeEitherStores(CloudRecordsDb):
    """The sync and the stream of an issue each look for its attachment before either
    has stored it, and every record either one writes is kept, as the graph keeps it."""

    def __init__(self) -> None:
        super().__init__()
        self.ids_written: dict[str, set[str]] = {}

    async def get_record_by_external_id(self, connector_id: str, external_record_id: str) -> Optional[Record]:
        if external_record_id.startswith("attachment_"):
            return None
        return await super().get_record_by_external_id(connector_id, external_record_id)

    async def on_new_records(self, records_with_permissions: list[tuple[Any, list[Any]]]) -> None:
        await super().on_new_records(records_with_permissions)
        for record, _ in records_with_permissions:
            self.ids_written.setdefault(record.external_record_id, set()).add(record.id)


async def children_of_streamed(connector: JiraConnector, record: TicketRecord) -> set[str]:
    container = json.loads(await connector._process_issue_blockgroups_for_streaming(record))
    return {c["child_id"] for g in container["block_groups"] for c in g.get("children_records") or []}


class TestAttachmentMetByTwoWritersAtOnce:
    """Each writer that found the attachment unstored created its own record, so the
    graph held two records for one attachment. The next full sync rewrote the one its
    lookup found and unlinked the other, which lost its issue and the access it inherits."""

    COMMENTS = [comment("c1", "see the notes", file=NOTES)]

    async def test_the_sync_and_the_stream_store_one_record(self, api, checkpoints, search) -> None:
        db = LookupsBeforeEitherStores()
        search.add("ENG", None, {"issues": [commented(1, "2024-05-01T10:00:00.000+0000", self.COMMENTS)]})
        api.on("GET", f"{JIRA}/issue/1", opened_issue(1, self.COMMENTS))
        connector, _ = await ready_connector(db, checkpoints)

        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)
        linked = await children_of_streamed(connector, db.records["1"])

        assert sum(r.external_record_id == "attachment_902" for b in db.record_batches for r in b) == 2, (
            "both writers created the attachment")
        doubled = {ext: ids for ext, ids in db.ids_written.items() if len(ids) > 1}
        assert set(db.ids_written) >= {"attachment_901", "attachment_902"} and not doubled, (
            f"attachments stored as more than one record: {doubled}")
        assert linked == {db.records["attachment_901"].id, db.records["attachment_902"].id}, (
            "the blocks link the records that are stored")

    async def test_a_stored_attachment_keeps_its_id(self, api, db, checkpoints, search) -> None:
        search.add("ENG", None, {"issues": [commented(1, "2024-05-01T10:00:00.000+0000", self.COMMENTS)]})
        api.on("GET", f"{JIRA}/issue/1", opened_issue(1, self.COMMENTS))
        connector, _ = await ready_connector(db, checkpoints)
        stored = connector._create_attachment_file_record(
            attachment_id="902", filename="notes.txt", mime_type="text/plain", file_size=20, created_at=0,
            parent_issue_id="1", parent_node_id=None, project_id="10000", weburl=None, record_id="f-902",
        )
        db.records["attachment_902"] = stored

        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)
        linked = await children_of_streamed(connector, db.records["1"])

        assert db.records["attachment_902"].id == "f-902"
        assert linked == {db.records["attachment_901"].id, "f-902"}

    async def test_a_new_attachment_gets_the_same_id_from_every_writer(self, api, checkpoints) -> None:
        async def new_id() -> str:
            connector, _ = await ready_connector(CloudRecordsDb(), checkpoints)
            return connector._create_attachment_file_record(
                attachment_id="902", filename="notes.txt", mime_type="text/plain", file_size=20, created_at=0,
                parent_issue_id="1", parent_node_id=None, project_id="10000", weburl=None,
            ).id

        assert await new_id() == await new_id() == new_record_id(CONNECTOR_ID, "attachment_902")



async def _no_licence(connector_id: str | None) -> bool:
    return True  # what the processor's licence gate answers for a company-wide connector with no key


def _access_reads(api: AtlassianApiStub, *parts: str) -> list[str]:
    return sorted({r.url.path for r in api.requests if any(part in r.url.path for part in parts)})


class TestWithoutALicenceKey:
    """The licence gate holds: the connector still syncs the content, and reads no access from the source."""

    async def test_a_gated_sync_stores_the_issues_and_reads_no_access_from_jira(self, api, site_db, checkpoints, search) -> None:
        stub_site(api)
        search.add("ENG", None, {"issues": [issue(1, "2024-05-01T10:00:00.000+0000")]})
        site_db.skips_permission_writes = _no_licence
        connector, _ = await ready_connector(site_db, checkpoints)

        await connector.run_sync()

        assert len(tickets(site_db)) == 1
        assert acl(site_db) == [], "the project carries no grant of its own"
        assert site_db.user_groups == [] and site_db.app_roles == {}
        assert _access_reads(api, "permissionscheme", "/role", "group/bulk", "issuesecurity") == []


def missed_by_full_sync(db: CloudRecordsDb, graph: Any, stored: dict[str, str]) -> set[str]:  # noqa: ANN401
    """External ids of the stored records the unlink after a full sync takes the edges of: still stored,
    neither written by the sync nor noted as kept. Nothing is unlinked when the sync reports an incomplete read."""
    from app.config.constants.arangodb import CollectionNames

    if not graph.unlink_nodes_missed_by_full_sync.await_count:
        return set()
    seen = graph.unlink_nodes_missed_by_full_sync.await_args.args[1][CollectionNames.RECORDS.value]
    return {ext for ext, record_id in stored.items()
            if ext in db.records and ext not in seen and record_id not in db.kept_records}


def ops_issue(num: int) -> dict[str, Any]:
    ticket = issue(num, "2024-05-01T10:00:00.000+0000", project="OPS")
    ticket["fields"]["project"] = {"id": "10001", "key": "OPS"}
    return ticket


class TestAFullSyncKeepsWhatItCouldNotWrite:
    """A full sync unlinks every stored record it neither wrote nor noted as kept. An issue still in
    Jira that it could not write in full must keep its edges, and so must its files. OPS-8, removed
    in Jira from a project read in full, still loses them."""

    @staticmethod
    async def _synced(
        api, site_db, checkpoints, search, eng_1: dict[str, Any] | None = None, also: tuple[dict[str, Any], ...] = (),
    ) -> tuple[JiraConnector, dict[str, str]]:
        stub_site(api)
        api.on("GET", f"{JIRA}/project/search", {"values": [
            {"id": "10000", "key": "ENG", "name": "Engineering"}, {"id": "10001", "key": "OPS", "name": "Operations"},
        ], "isLast": True})
        api.on("GET", f"{JIRA}/project/OPS/permissionscheme", {"id": 1})
        api.on("GET", f"{JIRA}/project/OPS/role", {})
        search.add("ENG", None, {"issues": [
            eng_1 or commented(1, "2024-05-01T10:00:00.000+0000", []),
            issue(2, "2024-05-01T10:00:00.000+0000"),
            issue(3, "2024-05-01T10:00:00.000+0000"),
            *also,
        ]})
        search.add("OPS", None, {"issues": [ops_issue(7), ops_issue(8)]})
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        stored = {ext: r.id for ext, r in site_db.records.items()}
        assert set(stored) >= {"1", "2", "3", "7", "8", "attachment_901", "attachment_902"}
        checkpoints.sync_points.clear()
        site_db.kept_records.clear()
        search.add("OPS", None, {"issues": [ops_issue(7)]})
        return connector, stored

    @staticmethod
    def _gone_unlinked(site_db: CloudRecordsDb, missed: set[str]) -> set[str]:
        """The issues removed in Jira that the full sync unlinked, or deleted outright."""
        return {ext for ext in ("3", "8") if ext in missed or ext not in site_db.records}

    async def test_an_issue_that_fails_to_build_keeps_itself_and_its_files(self, api, site_db, checkpoints, search) -> None:
        connector, stored = await self._synced(api, site_db, checkpoints, search)
        search.add("ENG", None, {"issues": [commented(1, "2024-05-01T10:00:00.000+0000", []),
                                            issue(2, "2024-05-01T10:00:00.000+0000")]})
        site_db.fail_lookup_for = {"1"}

        graph = await run_full_sync(connector, site_db)

        missed = missed_by_full_sync(site_db, graph, stored)
        assert missed - {"3", "8"} == set(), "ENG-1 is still in Jira: it and its files keep their edges"
        assert {"3", "8"} <= missed, "ENG-3 and OPS-8 are gone: only what the sync could not write is kept"
        assert connector.full_sync_coverage().complete is True
        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()

    async def test_an_issue_whose_comments_cannot_be_read_keeps_its_files(self, api, site_db, checkpoints, search) -> None:
        connector, stored = await self._synced(api, site_db, checkpoints, search)
        search.add("ENG", None, {"issues": [commented(1, "2024-05-01T10:00:00.000+0000", [], total=60),
                                            issue(2, "2024-05-01T10:00:00.000+0000")]})
        api.on("GET", f"{JIRA}/issue/1/comment", json_response({"errorMessages": ["oops"]}, status=500))

        graph = await run_full_sync(connector, site_db)

        missed = missed_by_full_sync(site_db, graph, stored)
        assert missed - {"3", "8"} == set(), "the files of ENG-1 are still in Jira"
        assert {"3", "8"} <= missed, "ENG-3 and OPS-8 are gone: only what the sync could not write is kept"
        assert connector.full_sync_coverage().complete is True
        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()

    async def test_a_file_whose_record_fails_to_build_keeps_its_edges(self, api, site_db, checkpoints, search) -> None:
        connector, stored = await self._synced(api, site_db, checkpoints, search)
        search.add("ENG", None, {"issues": [commented(1, "2024-05-01T10:00:00.000+0000", []),
                                            issue(2, "2024-05-01T10:00:00.000+0000")]})
        site_db.fail_lookup_for = {"attachment_901"}

        graph = await run_full_sync(connector, site_db)

        missed = missed_by_full_sync(site_db, graph, stored)
        assert missed - {"3", "8"} == set(), "salaries.txt is still on ENG-1"
        assert {"3", "8"} <= missed, "ENG-3 and OPS-8 are gone: only what the sync could not write is kept"
        assert connector.full_sync_coverage().complete is True
        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()

    @pytest.mark.parametrize("answer", [
        pytest.param({"warnings": ["The result set was truncated"]}, id="warned"),
        pytest.param({"isLast": False}, id="more-without-a-token"),
    ])
    async def test_a_search_cut_short_keeps_the_issues_it_did_not_list(
        self, api, site_db, checkpoints, search, answer
    ) -> None:
        connector, stored = await self._synced(api, site_db, checkpoints, search)
        search.add("ENG", None, {"issues": [commented(1, "2024-05-01T10:00:00.000+0000", [])], **answer})

        graph = await run_full_sync(connector, site_db)

        missed = missed_by_full_sync(site_db, graph, stored)
        assert missed - {"3", "8"} == set(), "ENG-2 may be past where Jira stopped"
        assert "8" in self._gone_unlinked(site_db, missed), "OPS-8 is gone from a project read in full"
        assert "3" not in missed, "which issues Jira left out is unknown, so all of ENG stays for this sync"
        assert connector.full_sync_coverage().complete is True

    async def test_a_page_token_repeated_on_an_empty_page_keeps_the_issues_it_did_not_list(
        self, api, site_db, checkpoints, search
    ) -> None:
        connector, stored = await self._synced(api, site_db, checkpoints, search)
        search.add("ENG", None, {"issues": [commented(1, "2024-05-01T10:00:00.000+0000", [])], "nextPageToken": "T2"})
        search.add("ENG", "T2", {"issues": [], "isLast": False, "nextPageToken": "T2"})

        graph = await run_full_sync(connector, site_db)

        assert missed_by_full_sync(site_db, graph, stored) == {"8"}
        assert connector.full_sync_coverage().complete is True

    async def test_an_empty_page_with_more_but_no_token_keeps_the_issues_it_did_not_list(
        self, api, site_db, checkpoints, search
    ) -> None:
        connector, stored = await self._synced(api, site_db, checkpoints, search)
        search.add("ENG", None, {"issues": [commented(1, "2024-05-01T10:00:00.000+0000", [])], "nextPageToken": "T2"})
        search.add("ENG", "T2", {"issues": [], "isLast": False})

        graph = await run_full_sync(connector, site_db)

        assert missed_by_full_sync(site_db, graph, stored) == {"8"}
        assert connector.full_sync_coverage().complete is True

    async def test_a_search_cut_short_keeps_only_its_own_project(self, api, site_db, checkpoints, search) -> None:
        connector, stored = await self._synced(api, site_db, checkpoints, search)
        search.add("ENG", None, {"issues": [commented(1, "2024-05-01T10:00:00.000+0000", [])],
                                 "warnings": ["The result set was truncated"]})
        keeps: list[tuple[str, set[str] | None]] = []
        keep = connector._keep_stored_records

        async def spy(project_id: str, issue_ids: set[str] | None = None, **kwargs: Any) -> None:  # noqa: ANN401
            keeps.append((project_id, issue_ids))
            await keep(project_id, issue_ids, **kwargs)
        connector._keep_stored_records = spy

        graph = await run_full_sync(connector, site_db)

        assert keeps == [("10000", None)]
        assert missed_by_full_sync(site_db, graph, stored) == {"8"}

    async def test_a_full_sync_that_reads_everything_keeps_nothing(self, api, site_db, checkpoints, search) -> None:
        connector, stored = await self._synced(api, site_db, checkpoints, search)
        search.add("ENG", None, {"issues": [commented(1, "2024-05-01T10:00:00.000+0000", []),
                                            issue(2, "2024-05-01T10:00:00.000+0000")]})

        graph = await run_full_sync(connector, site_db)

        assert site_db.kept_records == []
        assert missed_by_full_sync(site_db, graph, stored) == {"3", "8"}

    @staticmethod
    def _restricted_eng_1(api: AtlassianApiStub) -> dict[str, Any]:
        """ENG-1 with a comment for Administrators only, which shows salaries.txt."""
        restricted = [comment("c1", "see the figures", file=SALARIES, **ADMINS_ONLY)]
        jira_has_comments(api, 1, restricted)
        return commented(1, "2024-05-01T10:00:00.000+0000", restricted)

    @staticmethod
    def _sub_task_of_eng_1() -> dict[str, Any]:
        child = issue(9, "2024-05-01T10:00:00.000+0000")
        child["fields"]["issuetype"] = {"name": "Sub-task", "subtask": True}
        child["fields"]["parent"] = {"id": "1", "key": "ENG-1", "fields": {"summary": "Issue 1"}}
        return child

    async def test_restricted_comments_a_failed_comment_read_removed_stay_removed(
        self, api, site_db, checkpoints, search
    ) -> None:
        eng_1 = self._restricted_eng_1(api)
        connector, stored = await self._synced(api, site_db, checkpoints, search, eng_1=eng_1)
        assert under(site_db, "attachment_901") == "comment_c1"
        search.add("ENG", None, {"issues": [eng_1, issue(2, "2024-05-01T10:00:00.000+0000")]})
        api.on("GET", f"{JIRA}/issue/1/comment", json_response({"errorMessages": ["oops"]}, status=500))

        graph = await run_full_sync(connector, site_db)

        assert "comment_c1" not in site_db.records and "attachment_901" not in site_db.records
        assert {stored["comment_c1"], stored["attachment_901"]}.isdisjoint(site_db.kept_records)
        assert missed_by_full_sync(site_db, graph, stored) == {"3", "8"}, "the issue's own file keeps its edges"

    async def test_an_issue_that_fails_to_build_keeps_its_restricted_comment_and_the_file_under_it(
        self, api, site_db, checkpoints, search
    ) -> None:
        eng_1 = self._restricted_eng_1(api)
        connector, stored = await self._synced(api, site_db, checkpoints, search, eng_1=eng_1)
        assert {"comment_c1", "attachment_901"} <= set(stored)
        search.add("ENG", None, {"issues": [eng_1, issue(2, "2024-05-01T10:00:00.000+0000")]})
        site_db.fail_lookup_for = {"1"}

        graph = await run_full_sync(connector, site_db)

        assert missed_by_full_sync(site_db, graph, stored) == {"3", "8"}

    async def test_an_attachment_fetch_that_raises_keeps_the_issues_files(self, api, site_db, checkpoints, search) -> None:
        connector, stored = await self._synced(api, site_db, checkpoints, search)
        search.add("ENG", None, {"issues": [commented(1, "2024-05-01T10:00:00.000+0000", []),
                                            issue(2, "2024-05-01T10:00:00.000+0000")]})
        fetch = connector._fetch_issue_attachments

        async def fails_on_eng_1(issue_id: str, *args: object, **kwargs: object) -> object:
            if str(issue_id) == "1":
                raise RuntimeError("attachment listing failed")
            return await fetch(issue_id, *args, **kwargs)
        connector._fetch_issue_attachments = fails_on_eng_1

        graph = await run_full_sync(connector, site_db)

        assert missed_by_full_sync(site_db, graph, stored) == {"3", "8"}
        assert connector.full_sync_coverage().complete is True

    async def test_a_sub_task_removed_under_an_issue_that_fails_to_build_is_unlinked(
        self, api, site_db, checkpoints, search
    ) -> None:
        connector, stored = await self._synced(api, site_db, checkpoints, search, also=(self._sub_task_of_eng_1(),))
        assert "9" in stored
        search.add("ENG", None, {"issues": [commented(1, "2024-05-01T10:00:00.000+0000", []),
                                            issue(2, "2024-05-01T10:00:00.000+0000")]})
        site_db.fail_lookup_for = {"1"}

        graph = await run_full_sync(connector, site_db)

        assert missed_by_full_sync(site_db, graph, stored) == {"3", "8", "9"}, "only the issue and its files are kept"

    async def test_a_sub_task_still_in_jira_is_written_and_its_parent_that_fails_to_build_kept(
        self, api, site_db, checkpoints, search
    ) -> None:
        from app.config.constants.arangodb import CollectionNames

        connector, stored = await self._synced(api, site_db, checkpoints, search, also=(self._sub_task_of_eng_1(),))
        search.add("ENG", None, {"issues": [commented(1, "2024-05-01T10:00:00.000+0000", []),
                                            issue(2, "2024-05-01T10:00:00.000+0000"), self._sub_task_of_eng_1()]})
        site_db.fail_lookup_for = {"1"}

        graph = await run_full_sync(connector, site_db)

        assert "9" in graph.unlink_nodes_missed_by_full_sync.await_args.args[1][CollectionNames.RECORDS.value]
        assert stored["1"] in site_db.kept_records, "so the sub-task's edges into it stay"
        assert missed_by_full_sync(site_db, graph, stored) == {"3", "8"}

    async def test_a_soft_deleted_file_under_a_kept_comment_is_kept(self, api, site_db, checkpoints, search) -> None:
        eng_1 = self._restricted_eng_1(api)
        connector, stored = await self._synced(api, site_db, checkpoints, search, eng_1=eng_1)
        assert under(site_db, "attachment_901") == "comment_c1"
        site_db.records["attachment_901"].is_deleted = True  # in the trash: a restored file must come back with its edges
        search.add("ENG", None, {"issues": [eng_1, issue(2, "2024-05-01T10:00:00.000+0000")]})
        site_db.fail_lookup_for = {"1"}

        await run_full_sync(connector, site_db)

        assert stored["attachment_901"] in site_db.kept_records

    @staticmethod
    def _no_security_schemes(api: AtlassianApiStub) -> None:
        """No issue security scheme: the issues are open to their project."""
        for key in ("ENG", "OPS"):
            api.on("GET", f"{JIRA}/project/{key}/issuesecuritylevelscheme", json_response(
                {"errorMessages": [f"Security level for project {key} does not exist."]}, status=404))

    @staticmethod
    def _granted(site_db: CloudRecordsDb, external_id: str) -> None:
        from app.models.permission import EntityType, Permission, PermissionType

        site_db.record_permissions[external_id] = [
            Permission(entity_type=EntityType.USER, email="dave@example.com", type=PermissionType.READ)]

    async def test_an_issue_that_fails_to_build_is_kept_closed(self, api, site_db, checkpoints, search) -> None:
        from app.config.constants.arangodb import AccessRule

        connector, stored = await self._synced(api, site_db, checkpoints, search)
        self._granted(site_db, "1")  # grants Jira may no longer give: its access was not read again
        search.add("ENG", None, {"issues": [commented(1, "2024-05-01T10:00:00.000+0000", []),
                                            issue(2, "2024-05-01T10:00:00.000+0000")]})
        site_db.fail_lookup_for = {"1"}

        graph = await run_full_sync(connector, site_db)

        eng_1 = site_db.records["1"]
        assert eng_1.access_rule == AccessRule.RESTRICTED and eng_1.rewrite_permissions is True
        assert site_db.record_permissions["1"] == [], "no one reads it, nor its files, until a sync builds it"
        assert eng_1.id == stored["1"], "the same record: its links stay"
        assert missed_by_full_sync(site_db, graph, stored) == {"3", "8"}, "it and its files keep their edges"

    async def test_an_issue_closed_after_a_failed_build_keeps_its_links(self, api, site_db, checkpoints, search) -> None:
        from app.config.constants.arangodb import AccessRule

        connector, _ = await self._synced(api, site_db, checkpoints, search)
        site_db.records["1"].related_external_records = []  # as the scan loads it: the links are not read
        search.add("ENG", None, {"issues": [commented(1, "2024-05-01T10:00:00.000+0000", []),
                                            issue(2, "2024-05-01T10:00:00.000+0000")]})
        site_db.fail_lookup_for = {"1"}
        closes: list[Any] = []
        write = site_db.on_new_records

        async def spy(records: list[tuple[Any, list[Any]]]) -> None:
            closes.extend(r for r, _ in records if r.external_record_id == "1" and r.access_rule == AccessRule.RESTRICTED)
            await write(records)
        site_db.on_new_records = spy

        await run_full_sync(connector, site_db)

        assert len(closes) == 1
        assert closes[0].related_external_records is None, "not read, so the processor keeps its stored link edges"

    async def _owned_file_fails_its_lookup(self, api, site_db, checkpoints, search) -> tuple[JiraConnector, dict[str, str]]:
        """ENG-1's salaries.txt, stored on the issue, is now shown only in a comment for Administrators,
        and its record lookup fails in a full sync."""
        connector, stored = await self._synced(api, site_db, checkpoints, search)
        assert under(site_db, "attachment_901") == "1"
        self._granted(site_db, "attachment_901")
        search.add("ENG", None, {"issues": [self._restricted_eng_1(api), issue(2, "2024-05-01T10:00:00.000+0000")]})
        site_db.fail_lookup_for = {"attachment_901"}
        return connector, stored

    async def test_a_file_whose_record_fails_to_build_is_kept_closed(self, api, site_db, checkpoints, search) -> None:
        from app.config.constants.arangodb import AccessRule

        connector, stored = await self._owned_file_fails_its_lookup(api, site_db, checkpoints, search)
        before = (site_db.records["1"].access_rule, list(site_db.record_permissions["1"]))

        graph = await run_full_sync(connector, site_db)

        salaries = site_db.records["attachment_901"]
        assert salaries.access_rule == AccessRule.RESTRICTED and salaries.rewrite_permissions is True
        assert site_db.record_permissions["attachment_901"] == [], "the project's readers no longer read it"
        assert salaries.id == stored["attachment_901"] and salaries.related_external_records is None
        assert stored["attachment_901"] in site_db.kept_records
        assert (site_db.records["1"].access_rule, site_db.record_permissions["1"]) == before, "ENG-1 was built"
        assert site_db.records["attachment_902"].access_rule != AccessRule.RESTRICTED, "built: it keeps its access"
        assert missed_by_full_sync(site_db, graph, stored) == {"3", "8"}

    async def test_a_file_whose_record_fails_to_build_and_cannot_be_closed_is_not_kept(
        self, api, site_db, checkpoints, search
    ) -> None:
        from app.config.constants.arangodb import AccessRule

        connector, stored = await self._owned_file_fails_its_lookup(api, site_db, checkpoints, search)
        write = site_db.on_new_records

        async def closing_fails(records: list[tuple[Any, list[Any]]]) -> None:
            if any(r.external_record_id == "attachment_901" and r.access_rule == AccessRule.RESTRICTED for r, _ in records):
                raise RuntimeError("graph unavailable")
            await write(records)
        site_db.on_new_records = closing_fails

        graph = await run_full_sync(connector, site_db)

        assert stored["attachment_901"] not in site_db.kept_records
        assert stored["1"] in site_db.kept_records, "ENG-1 is still kept: it is read first by the next sync"
        assert missed_by_full_sync(site_db, graph, stored) == {"attachment_901", "3", "8"}, (
            "its access cannot be shown to match Jira, so the unlink takes its edges")
        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()

    async def test_a_file_closed_after_a_failed_build_opens_again_next_sync(
        self, api, site_db, checkpoints, search
    ) -> None:
        from app.config.constants.arangodb import AccessRule

        connector, stored = await self._owned_file_fails_its_lookup(api, site_db, checkpoints, search)
        await run_full_sync(connector, site_db)
        assert site_db.records["attachment_901"].access_rule == AccessRule.RESTRICTED, "closed"
        site_db.fail_lookup_for = set()

        await connector.run_sync()  # incremental: ENG-1 is unchanged in Jira, and read first

        salaries = site_db.records["attachment_901"]
        assert salaries.access_rule != AccessRule.RESTRICTED and salaries.id == stored["attachment_901"]
        assert under(site_db, "attachment_901") == "comment_c1", "filed under the comment that shows it"

    @staticmethod
    def _closing_fails_for(site_db: CloudRecordsDb, external_id: str) -> None:
        from app.config.constants.arangodb import AccessRule

        write = site_db.on_new_records

        async def closing_fails(records: list[tuple[Any, list[Any]]]) -> None:
            if any(r.external_record_id == external_id and r.access_rule == AccessRule.RESTRICTED for r, _ in records):
                raise RuntimeError("graph unavailable")
            await write(records)
        site_db.on_new_records = closing_fails

    async def test_a_search_cut_short_keeps_a_file_whose_record_fails_to_build_closed(
        self, api, site_db, checkpoints, search
    ) -> None:
        from app.config.constants.arangodb import AccessRule

        connector, stored = await self._owned_file_fails_its_lookup(api, site_db, checkpoints, search)
        search.add("ENG", None, {"issues": [self._restricted_eng_1(api)], "warnings": ["The result set was truncated"]})
        before = (site_db.records["1"].access_rule, list(site_db.record_permissions["1"]))

        graph = await run_full_sync(connector, site_db)

        salaries = site_db.records["attachment_901"]
        assert salaries.access_rule == AccessRule.RESTRICTED and salaries.source_updated_at == 0
        assert site_db.record_permissions["attachment_901"] == [], "the project's readers no longer read it"
        assert stored["attachment_901"] in site_db.kept_records
        assert (site_db.records["1"].access_rule, site_db.record_permissions["1"]) == before, "ENG-1 was built"
        assert site_db.records["attachment_902"].access_rule != AccessRule.RESTRICTED, "built: it keeps its access"
        assert missed_by_full_sync(site_db, graph, stored) == {"8"}

    async def test_a_search_cut_short_does_not_keep_a_failed_file_that_cannot_be_closed(
        self, api, site_db, checkpoints, search
    ) -> None:
        connector, stored = await self._owned_file_fails_its_lookup(api, site_db, checkpoints, search)
        search.add("ENG", None, {"issues": [self._restricted_eng_1(api)], "warnings": ["The result set was truncated"]})
        self._closing_fails_for(site_db, "attachment_901")

        graph = await run_full_sync(connector, site_db)

        assert stored["attachment_901"] not in site_db.kept_records
        assert missed_by_full_sync(site_db, graph, stored) == {"attachment_901", "8"}, "only the file is unlinked"

    async def _comment_file_fails_its_lookup(self, api, site_db, checkpoints, search) -> tuple[JiraConnector, dict[str, str]]:
        """salaries.txt, already filed under ENG-1's restricted comment, fails its record lookup in a full sync."""
        eng_1 = self._restricted_eng_1(api)
        connector, stored = await self._synced(api, site_db, checkpoints, search, eng_1=eng_1)
        assert under(site_db, "attachment_901") == "comment_c1"
        self._granted(site_db, "attachment_901")
        search.add("ENG", None, {"issues": [eng_1, issue(2, "2024-05-01T10:00:00.000+0000")]})
        site_db.fail_lookup_for = {"attachment_901"}
        return connector, stored

    async def test_a_file_under_a_comment_whose_record_fails_to_build_is_kept_closed(
        self, api, site_db, checkpoints, search
    ) -> None:
        from app.config.constants.arangodb import AccessRule

        connector, stored = await self._comment_file_fails_its_lookup(api, site_db, checkpoints, search)

        graph = await run_full_sync(connector, site_db)

        salaries = site_db.records["attachment_901"]
        assert salaries.access_rule == AccessRule.RESTRICTED and site_db.record_permissions["attachment_901"] == []
        assert stored["attachment_901"] in site_db.kept_records
        assert missed_by_full_sync(site_db, graph, stored) == {"3", "8"}

    async def test_a_file_under_a_comment_that_cannot_be_closed_is_not_kept_with_the_comment(
        self, api, site_db, checkpoints, search
    ) -> None:
        connector, stored = await self._comment_file_fails_its_lookup(api, site_db, checkpoints, search)
        self._closing_fails_for(site_db, "attachment_901")

        graph = await run_full_sync(connector, site_db)

        assert stored["comment_c1"] in site_db.kept_records
        assert stored["attachment_901"] not in site_db.kept_records
        assert missed_by_full_sync(site_db, graph, stored) == {"attachment_901", "3", "8"}

    async def test_a_file_that_fails_on_the_retry_read_and_builds_on_the_search_is_not_closed(
        self, api, site_db, checkpoints, search
    ) -> None:
        from app.config.constants.arangodb import AccessRule

        connector, stored = await self._owned_file_fails_its_lookup(api, site_db, checkpoints, search)
        await run_full_sync(connector, site_db)  # ENG-1 goes on the retry list
        site_db.kept_records.clear()
        fetch = connector._fetch_issues_batched

        async def the_search_reads_it(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            if not kwargs.get("issue_ids"):  # the retry read fails it; the search after it builds it
                site_db.fail_lookup_for = set()
            async for batch in fetch(*args, **kwargs):
                yield batch
        connector._fetch_issues_batched = the_search_reads_it

        await run_full_sync(connector, site_db)

        salaries = site_db.records["attachment_901"]
        assert salaries.access_rule != AccessRule.RESTRICTED, "built on the later read: not closed"
        assert salaries.id == stored["attachment_901"] and under(site_db, "attachment_901") == "comment_c1"

    async def test_an_issue_that_fails_to_build_and_cannot_be_closed_is_not_kept(
        self, api, site_db, checkpoints, search
    ) -> None:
        from app.config.constants.arangodb import AccessRule

        connector, stored = await self._synced(api, site_db, checkpoints, search)
        search.add("ENG", None, {"issues": [commented(1, "2024-05-01T10:00:00.000+0000", []),
                                            issue(2, "2024-05-01T10:00:00.000+0000")]})
        site_db.fail_lookup_for = {"1"}
        write = site_db.on_new_records

        async def closing_fails(records: list[tuple[Any, list[Any]]]) -> None:
            if any(r.external_record_id == "1" and r.access_rule == AccessRule.RESTRICTED for r, _ in records):
                raise RuntimeError("graph unavailable")
            await write(records)
        site_db.on_new_records = closing_fails

        graph = await run_full_sync(connector, site_db)

        assert missed_by_full_sync(site_db, graph, stored) == {"1", "attachment_901", "attachment_902", "3", "8"}, (
            "its access cannot be shown to match Jira, so the unlink takes its edges, as before the keep")
        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()

    async def test_an_issue_whose_close_is_quarantined_is_not_kept(self, api, site_db, checkpoints, search) -> None:
        from app.config.constants.arangodb import AccessRule

        connector, stored = await self._synced(api, site_db, checkpoints, search)
        unclosed = site_db.records["1"].model_copy()
        assert unclosed.source_updated_at, "a close would change it"
        search.add("ENG", None, {"issues": [commented(1, "2024-05-01T10:00:00.000+0000", []),
                                            issue(2, "2024-05-01T10:00:00.000+0000")]})
        site_db.fail_lookup_for = {"1"}
        write = site_db.on_new_records

        async def schema_rejects_the_close(records: list[tuple[Any, list[Any]]]) -> None:
            if any(r.external_record_id == "1" and r.access_rule == AccessRule.RESTRICTED for r, _ in records):
                # The processor quarantines a write the schema refuses: nothing is stored and nothing is raised.
                site_db.records["1"] = unclosed
                site_db.fail_lookup_for = set()
                site_db.quarantined.add("1")
                return
            await write(records)
        site_db.on_new_records = schema_rejects_the_close

        graph = await run_full_sync(connector, site_db)

        assert stored["1"] not in site_db.kept_records
        assert missed_by_full_sync(site_db, graph, stored) == {"1", "attachment_901", "attachment_902", "3", "8"}, (
            "still stored with its old grants, so the unlink takes its edges")

    async def test_a_closed_looking_issue_with_grants_whose_close_is_quarantined_is_not_kept(
        self, api, site_db, checkpoints, search,
    ) -> None:
        from app.config.constants.arangodb import AccessRule

        connector, stored = await self._synced(api, site_db, checkpoints, search)
        # A leveled issue whose dependent read failed: RESTRICTED, no source time, and its level's grants.
        unclosed = site_db.records["1"].model_copy(update={"access_rule": AccessRule.RESTRICTED, "source_updated_at": 0})
        site_db.records["1"] = unclosed
        self._granted(site_db, "1")
        search.add("ENG", None, {"issues": [commented(1, "2024-05-01T10:00:00.000+0000", []),
                                            issue(2, "2024-05-01T10:00:00.000+0000")]})
        site_db.fail_lookup_for = {"1"}
        write = site_db.on_new_records

        async def schema_rejects_the_close(records: list[tuple[Any, list[Any]]]) -> None:
            if any(r.external_record_id == "1" and r.rewrite_permissions for r, _ in records):
                site_db.records["1"] = unclosed
                site_db.fail_lookup_for = set()
                site_db.quarantined.add("1")
                return
            await write(records)
        site_db.on_new_records = schema_rejects_the_close

        graph = await run_full_sync(connector, site_db)

        assert site_db.record_permissions["1"], "the quarantined close left its grants"
        assert stored["1"] not in site_db.kept_records, "reads back closed, but still has grants"
        assert missed_by_full_sync(site_db, graph, stored) == {"1", "attachment_901", "attachment_902", "3", "8"}

    async def test_an_issue_whose_close_cannot_be_read_back_is_not_kept(self, api, site_db, checkpoints, search) -> None:
        connector, stored = await self._synced(api, site_db, checkpoints, search)
        search.add("ENG", None, {"issues": [commented(1, "2024-05-01T10:00:00.000+0000", []),
                                            issue(2, "2024-05-01T10:00:00.000+0000")]})
        site_db.fail_lookup_for = {"1"}
        site_db.data_store_provider.fail = True

        await run_full_sync(connector, site_db)

        assert stored["1"] not in site_db.kept_records, "its grants could not be read, so the close is not confirmed"

    async def test_an_issue_built_this_sync_keeps_its_access(self, api, site_db, checkpoints, search) -> None:
        from app.config.constants.arangodb import AccessRule

        self._no_security_schemes(api)
        connector, stored = await self._synced(api, site_db, checkpoints, search)
        before = (site_db.records["1"].access_rule, list(site_db.record_permissions["1"]))
        assert before[0] != AccessRule.RESTRICTED, "a close would change it"
        # ENG-1 is built, but its comments cannot be read: it is kept as it is. ENG-2 fails to build.
        search.add("ENG", None, {"issues": [commented(1, "2024-05-01T10:00:00.000+0000", [], total=60),
                                            issue(2, "2024-05-01T10:00:00.000+0000")]})
        api.on("GET", f"{JIRA}/issue/1/comment", json_response({"errorMessages": ["oops"]}, status=500))
        site_db.fail_lookup_for = {"2"}

        graph = await run_full_sync(connector, site_db)

        assert stored["1"] in site_db.kept_records, "ENG-1 is kept: its comments are read again by the next sync"
        assert (site_db.records["1"].access_rule, site_db.record_permissions["1"]) == before, "as its build wrote it"
        assert site_db.records["2"].access_rule == AccessRule.RESTRICTED and site_db.record_permissions["2"] == []
        assert missed_by_full_sync(site_db, graph, stored) == {"3", "8"}

    async def test_a_search_cut_short_closes_an_issue_that_fails_to_build(self, api, site_db, checkpoints, search) -> None:
        from app.config.constants.arangodb import AccessRule

        self._no_security_schemes(api)
        connector, stored = await self._synced(api, site_db, checkpoints, search)
        self._granted(site_db, "1")  # grants Jira may no longer give: its access was not read again
        search.add("ENG", None, {"issues": [commented(1, "2024-05-01T10:00:00.000+0000", []),
                                            issue(2, "2024-05-01T10:00:00.000+0000")],
                                 "warnings": ["The result set was truncated"]})
        site_db.fail_lookup_for = {"1"}

        graph = await run_full_sync(connector, site_db)

        eng_1 = site_db.records["1"]
        assert eng_1.access_rule == AccessRule.RESTRICTED and site_db.record_permissions["1"] == []
        assert stored["1"] in site_db.kept_records, "closed, then kept with the rest of ENG"
        assert site_db.records["2"].access_rule != AccessRule.RESTRICTED, "ENG-2 was built: it keeps its access"
        assert missed_by_full_sync(site_db, graph, stored) == {"8"}, "the rest of ENG, ENG-3 too, keeps its edges"

    async def test_a_search_cut_short_does_not_keep_an_issue_that_cannot_be_closed(
        self, api, site_db, checkpoints, search
    ) -> None:
        from app.config.constants.arangodb import AccessRule

        eng_1 = self._restricted_eng_1(api)
        connector, stored = await self._synced(api, site_db, checkpoints, search, eng_1=eng_1)
        assert under(site_db, "attachment_901") == "comment_c1" and under(site_db, "attachment_902") == "1"
        search.add("ENG", None, {"issues": [eng_1, issue(2, "2024-05-01T10:00:00.000+0000")],
                                 "warnings": ["The result set was truncated"]})
        site_db.fail_lookup_for = {"1"}
        write = site_db.on_new_records

        async def closing_fails(records: list[tuple[Any, list[Any]]]) -> None:
            if any(r.external_record_id == "1" and r.access_rule == AccessRule.RESTRICTED for r, _ in records):
                raise RuntimeError("graph unavailable")
            await write(records)
        site_db.on_new_records = closing_fails

        graph = await run_full_sync(connector, site_db)

        assert missed_by_full_sync(site_db, graph, stored) == {
            "1", "comment_c1", "attachment_901", "attachment_902", "8",
        }, "ENG-1, its comment and their files lose their edges; the rest of ENG, ENG-3 too, is kept"

    async def test_an_issue_closed_after_a_failed_build_opens_again_next_sync(
        self, api, site_db, checkpoints, search
    ) -> None:
        self._no_security_schemes(api)
        connector, stored = await self._synced(api, site_db, checkpoints, search)
        before = (site_db.records["1"].access_rule, list(site_db.record_permissions["1"]))
        search.add("ENG", None, {"issues": [commented(1, "2024-05-01T10:00:00.000+0000", []),
                                            issue(2, "2024-05-01T10:00:00.000+0000")]})
        site_db.fail_lookup_for = {"1"}
        await run_full_sync(connector, site_db)
        assert site_db.records["1"].access_rule != before[0], "closed"
        site_db.fail_lookup_for = set()

        await connector.run_sync()  # incremental: ENG-1 is unchanged in Jira

        assert (site_db.records["1"].access_rule, site_db.record_permissions["1"]) == before, "built with its access"
        assert site_db.records["1"].id == stored["1"]
        assert not any("1" in json.loads(point.get("issues_to_retry") or "[]")
                       for point in checkpoints.sync_points.values()), "it leaves the retry list once written"

    async def test_a_sync_that_is_not_a_full_sync_keeps_nothing(self, api, site_db, checkpoints, search) -> None:
        connector, _ = await self._synced(api, site_db, checkpoints, search)
        search.add("ENG", None, {"issues": [commented(1, "2024-05-02T10:00:00.000+0000", []),
                                            issue(2, "2024-05-01T10:00:00.000+0000")]})
        site_db.fail_lookup_for = {"1"}
        scanned: list[str] = []
        scan = site_db.get_records_in_record_group

        async def spy(connector_id: str, group_id: str, *args: object, **kwargs: object) -> list[Any]:
            if kwargs.get("visibility") == "ALL":  # what is kept is read with the trash
                scanned.append(group_id)
            return await scan(connector_id, group_id, *args, **kwargs)
        site_db.get_records_in_record_group = spy

        await connector.run_sync()

        assert "10000" not in scanned and site_db.kept_records == []
        assert any("1" in json.loads(point.get("issues_to_retry") or "[]") for point in checkpoints.sync_points.values()), \
            "the issue is still read first by the next sync"

    async def test_a_keep_whose_scan_fails_unlinks_nothing(self, api, site_db, checkpoints, search) -> None:
        connector, _ = await self._synced(api, site_db, checkpoints, search)
        search.add("ENG", None, {"issues": [commented(1, "2024-05-01T10:00:00.000+0000", []),
                                            issue(2, "2024-05-01T10:00:00.000+0000")]})
        site_db.fail_lookup_for = {"1"}
        site_db.fail_record_scan = True

        with pytest.raises(RuntimeError, match="graph unavailable"):
            await run_full_sync(connector, site_db)  # a failed sync is not followed by the unlink


CUSTOM_TYPE = "com.atlassian.jira.plugin.system.customfieldtypes:"
SITE_FIELDS = [
    {"id": "customfield_10016", "name": "Story point estimate", "custom": True,
     "schema": {"type": "number", "custom": CUSTOM_TYPE + "float"}},
    {"id": "customfield_10050", "name": "Support level", "custom": True,
     "schema": {"type": "option", "custom": CUSTOM_TYPE + "select"}},
    {"id": "customfield_10060", "name": "Notes", "custom": True, "schema": {"type": "string", "custom": CUSTOM_TYPE + "textarea"}},
]
KEPT = {f"{CONNECTOR_ID}/customfield_10016": 8, f"{CONNECTOR_ID}/customfield_10050": "Gold"}


def with_custom_fields(num: int, updated: str) -> dict[str, Any]:
    found = issue(num, updated)
    found["fields"].update({"customfield_10016": 8, "customfield_10050": {"value": "Gold"}, "customfield_10060": "long text"})
    return found


class TestCustomFields:
    """Once records store attribute values, a sync asks Jira for the site's filterable custom fields with every
    issue and keeps their values on the ticket."""

    @pytest.fixture(autouse=True)
    def _values_written(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.models import entities

        monkeypatch.setattr(entities, "SOURCE_ATTRIBUTES_WRITE", True)

    async def test_a_sync_asks_for_the_custom_fields_and_the_ticket_keeps_their_values(
        self, api, site_db, checkpoints, search
    ) -> None:
        stub_site(api)
        api.on("GET", f"{JIRA}/field", json_response(SITE_FIELDS))
        search.add("ENG", None, {"issues": [with_custom_fields(1, "2024-05-01T10:00:00.000+0000")]})
        connector, _ = await ready_connector(site_db, checkpoints)

        await connector.run_sync()

        issue_searches = [b for b in search.bodies if 'project = "ENG"' in b["jql"]]
        assert issue_searches
        for body in issue_searches:
            assert {"customfield_10016", "customfield_10050"} <= set(body["fields"]), "the catalog fields are asked for"
            assert "customfield_10060" not in body["fields"], "long text is left to text search"
            assert len(body["fields"]) == len(set(body["fields"]))
        assert getattr(tickets(site_db)["1"], "source_attributes", None) == KEPT

    async def test_a_field_list_that_cannot_be_read_keeps_the_values_a_ticket_holds(
        self, api, site_db, checkpoints, search
    ) -> None:
        stub_site(api)
        api.on("GET", f"{JIRA}/field", json_response(SITE_FIELDS))
        search.add("ENG", None, [
            {"issues": [with_custom_fields(1, "2024-05-01T10:00:00.000+0000")]},
            {"issues": [with_custom_fields(1, "2024-05-03T10:00:00.000+0000")]},
        ])
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        assert tickets(site_db)["1"].source_attributes == KEPT

        api.on("GET", f"{JIRA}/field", json_response({"errorMessages": ["down"]}, status=503))
        await connector.run_sync()

        assert tickets(site_db)["1"].version == 1, "the issue was written again"
        assert tickets(site_db)["1"].source_attributes == KEPT, "an unread field list is not taken for empty fields"



SPRINT_SCHEMA = "com.pyxis.greenhopper.jira:gh-sprint"
ESTIMATE_SCHEMA = "com.pyxis.greenhopper.jira:jsw-story-points"
FLOAT_SCHEMA = "com.atlassian.jira.plugin.system.customfieldtypes:float"


def field_list(sprint_id: str, points_id: str, points_name: str, points_schema: str) -> list[dict[str, Any]]:
    """GET /field as a Jira Cloud site answers it: system fields, then this site's custom ones.

    Routed through ``json_response``: the stub takes a bare list as one answer per call.
    """
    return [
        {"id": "summary", "key": "summary", "name": "Summary", "custom": False, "schema": {"type": "string", "system": "summary"}},
        {"id": "labels", "key": "labels", "name": "Labels", "custom": False,
         "schema": {"type": "array", "items": "string", "system": "labels"}},
        {"id": "customfield_10019", "key": "customfield_10019", "name": "Rank", "custom": True,
         "schema": {"type": "any", "custom": "com.pyxis.greenhopper.jira:gh-lexo-rank", "customId": 10019}},
        {"id": sprint_id, "key": sprint_id, "name": "Sprint", "custom": True,
         "schema": {"type": "array", "items": "json", "custom": SPRINT_SCHEMA, "customId": int(sprint_id.split("_")[1])}},
        {"id": points_id, "key": points_id, "name": points_name, "custom": True,
         "schema": {"type": "number", "custom": points_schema, "customId": int(points_id.split("_")[1])}},
    ]


def wont_do_issue(num: int, updated: str, sprint_id: str, points_id: str) -> dict[str, Any]:
    """An issue closed as Won't Do, in two releases and two components, carried over from a closed sprint."""
    ticket = issue(num, updated)
    ticket["fields"].update({
        "status": {"name": "Won't Do", "id": "10004", "statusCategory": {"id": 3, "key": "done", "colorName": "green", "name": "Done"}},
        "resolution": {"id": "10001", "name": "Won't Do", "description": "This issue won't be actioned."},
        "resolutiondate": "2026-10-29T12:00:00.000+0000",
        "labels": ["backend", "q4-goal"],
        "components": [{"id": "10000", "name": "API"}, {"id": "10001", "name": "Search"}],
        "fixVersions": [
            {"id": "10010", "name": "2.4.0", "released": False, "releaseDate": "2026-12-01"},
            {"id": "10011", "name": "2.5.0", "released": False},
        ],
        sprint_id: [
            {"id": 3, "name": "ENG Sprint 3", "state": "closed", "boardId": 1, "goal": "",
             "startDate": "2026-10-01T09:00:00.000Z", "endDate": "2026-10-14T17:00:00.000Z",
             "completeDate": "2026-10-14T16:30:00.000Z"},
            {"id": 5, "name": "ENG Sprint 5", "state": "active", "boardId": 1, "goal": "Search beta",
             "startDate": "2026-10-28T09:00:00.000Z", "endDate": "2026-11-11T17:00:00.000Z"},
        ],
        points_id: 5,
    })
    return ticket


def plain_issue(num: int, updated: str, sprint_id: str, points_id: str) -> dict[str, Any]:
    """An issue with none of them: Jira sends empty lists and nulls."""
    ticket = issue(num, updated)
    ticket["fields"].update({
        "status": {"name": "To Do", "id": "10000", "statusCategory": {"id": 2, "key": "new", "colorName": "blue-gray", "name": "To Do"}},
        "resolution": None, "labels": [], "components": [], "fixVersions": [], sprint_id: None, points_id: None,
    })
    return ticket


class TestWorkStatusFields:
    """State category, releases, components, labels, sprints and story points are kept from the search answer."""

    @pytest.mark.parametrize(("sprint_id", "points_id", "points_name", "points_schema"), [
        ("customfield_10020", "customfield_10016", "Story point estimate", ESTIMATE_SCHEMA),
        ("customfield_10104", "customfield_10106", "Story Points", FLOAT_SCHEMA),
    ])
    async def test_a_sync_stores_them_from_this_sites_own_fields(
        self, api, site_db, checkpoints, search, sprint_id, points_id, points_name, points_schema
    ) -> None:
        stub_site(api)
        api.on("GET", f"{JIRA}/field", json_response(field_list(sprint_id, points_id, points_name, points_schema)))
        search.add("ENG", None, {"issues": [
            wont_do_issue(1, "2026-10-29T12:00:00.000+0000", sprint_id, points_id),
            plain_issue(2, "2026-10-29T13:00:00.000+0000", sprint_id, points_id),
        ]})
        connector, _ = await ready_connector(site_db, checkpoints)

        await connector.run_sync()

        closed, plain = tickets(site_db)["1"], tickets(site_db)["2"]
        assert closed.state_category == "cancelled"
        assert closed.fix_versions == ["2.4.0", "2.5.0"]
        assert closed.components == ["API", "Search"]
        assert closed.labels == ["backend", "q4-goal"]
        assert closed.iterations == ["ENG Sprint 5", "ENG Sprint 3"], "the active sprint first"
        assert closed.story_points == 5.0
        assert closed.to_arango_record()["stateCategory"] == "cancelled"
        assert plain.state_category == "not_started"
        assert (plain.fix_versions, plain.components, plain.labels, plain.iterations) == ([], [], [], [])
        assert plain.story_points is None

        asked = search.bodies[0]["fields"]
        assert {"labels", "components", "fixVersions", "resolution", sprint_id, points_id} <= set(asked)
        assert "*all" not in asked and "customfield_10019" not in asked

    async def test_the_field_list_is_read_once_per_run_however_many_issues(self, api, site_db, checkpoints, search) -> None:
        stub_site(api)
        api.on("GET", f"{JIRA}/field", json_response(field_list("customfield_10020", "customfield_10016", "Story point estimate", ESTIMATE_SCHEMA)))
        search.add("ENG", None, {"issues": [
            plain_issue(n, f"2026-10-29T1{n}:00:00.000+0000", "customfield_10020", "customfield_10016") for n in range(1, 5)
        ], "nextPageToken": "T2"})
        search.add("ENG", "T2", {"issues": [plain_issue(5, "2026-10-29T15:00:00.000+0000", "customfield_10020", "customfield_10016")]})
        connector, _ = await ready_connector(site_db, checkpoints)

        await connector.run_sync()
        await connector.run_sync()

        assert len(tickets(site_db)) == 5
        assert len(api.calls("GET", f"{JIRA}/field")) == 2, "one read per run, none per issue or page"
        assert not [r for r in api.requests if r.url.path.startswith(f"{JIRA}/issue/")], "no issue is read on its own"

    async def test_a_sprint_or_estimate_change_is_saved_on_the_next_sync(self, api, db, checkpoints, search) -> None:
        api.on("GET", f"{JIRA}/field", json_response(field_list("customfield_10020", "customfield_10016", "Story point estimate", ESTIMATE_SCHEMA)))
        search.add("ENG", None, [
            {"issues": [plain_issue(1, "2026-10-29T12:00:00.000+0000", "customfield_10020", "customfield_10016")]},
            {"issues": [wont_do_issue(1, "2026-10-30T12:00:00.000+0000", "customfield_10020", "customfield_10016")]},
        ])
        connector, _ = await ready_connector(db, checkpoints)
        await connector._discover_work_field_ids()
        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)
        assert db.records["1"].iterations == []

        await connector._sync_all_project_issues([project("ENG", "10000")], [], None)

        (updated,) = db.content_updates
        assert updated.version == 1
        assert db.records["1"].iterations == ["ENG Sprint 5", "ENG Sprint 3"]
        assert db.records["1"].story_points == 5.0
        assert db.records["1"].fix_versions == ["2.4.0", "2.5.0"]
        assert db.records["1"].state_category == "cancelled"

    async def test_an_unreadable_field_list_keeps_the_stored_sprints_and_points(self, api, db, checkpoints, search) -> None:
        api.on("GET", f"{JIRA}/field", [
            json_response(field_list("customfield_10020", "customfield_10016", "Story point estimate", ESTIMATE_SCHEMA)),
            json_response({"errorMessages": ["Internal server error"]}, status=500),
        ])
        edited = plain_issue(1, "2026-10-30T12:00:00.000+0000", "customfield_10020", "customfield_10016")
        edited["fields"]["labels"] = ["triaged"]
        search.add("ENG", None, [
            {"issues": [wont_do_issue(1, "2026-10-29T12:00:00.000+0000", "customfield_10020", "customfield_10016")]},
            {"issues": [edited]},
        ])
        first, _ = await ready_connector(db, checkpoints)
        await first._discover_work_field_ids()
        await first._sync_all_project_issues([project("ENG", "10000")], [], None)

        second, _ = await ready_connector(db, checkpoints)
        await second._discover_work_field_ids()
        await second._sync_all_project_issues([project("ENG", "10000")], [], None)

        assert second._work_field_ids is None
        assert db.records["1"].iterations == ["ENG Sprint 5", "ENG Sprint 3"], "unknown is not empty"
        assert db.records["1"].story_points == 5.0
        assert db.records["1"].labels == ["triaged"], "fields the search returned are still saved"

    async def test_a_stored_ticket_the_typed_read_cannot_build_is_not_overwritten(
        self, api, db, checkpoints, search,
    ) -> None:
        """The sprint field is unread, so the stored ticket must supply the sprints and points; the store answers None
        for a ticket it cannot build. Written anyway, the update would clear them: the issue waits for a later read."""
        api.on("GET", f"{JIRA}/field", [
            json_response(field_list("customfield_10020", "customfield_10016", "Story point estimate", ESTIMATE_SCHEMA)),
            json_response({"errorMessages": ["Internal server error"]}, status=500),
        ])
        edited = plain_issue(1, "2026-10-30T12:00:00.000+0000", "customfield_10020", "customfield_10016")
        edited["fields"]["labels"] = ["triaged"]
        search.add("ENG", None, [
            {"issues": [wont_do_issue(1, "2026-10-29T12:00:00.000+0000", "customfield_10020", "customfield_10016")]},
            {"issues": [edited]},
        ])
        first, _ = await ready_connector(db, checkpoints)
        await first._discover_work_field_ids()
        await first._sync_all_project_issues([project("ENG", "10000")], [], None)
        db.typed_unbuildable.add("1")

        second, _ = await ready_connector(db, checkpoints)
        await second._discover_work_field_ids()
        await second._sync_all_project_issues([project("ENG", "10000")], [], None)

        assert db.records["1"].iterations == ["ENG Sprint 5", "ENG Sprint 3"]
        assert db.records["1"].story_points == 5.0
        assert db.records["1"].labels != ["triaged"], "the write waits until the stored ticket can be read"

    async def test_a_field_created_between_runs_is_read_by_the_next_run(self, api, site_db, checkpoints, search) -> None:
        stub_site(api)
        without_points = [f for f in field_list("customfield_10020", "customfield_10016", "Story point estimate", ESTIMATE_SCHEMA)
                          if f["id"] != "customfield_10016"]
        api.on("GET", f"{JIRA}/field", [
            json_response(without_points),
            json_response(field_list("customfield_10020", "customfield_10016", "Story point estimate", ESTIMATE_SCHEMA)),
        ])
        search.add("ENG", None, [
            {"issues": [plain_issue(1, "2026-10-29T12:00:00.000+0000", "customfield_10020", "customfield_10016")]},
            {"issues": [wont_do_issue(1, "2026-10-30T12:00:00.000+0000", "customfield_10020", "customfield_10016")]},
        ])
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        assert "customfield_10016" not in search.bodies[0]["fields"]

        await connector.run_sync()

        assert "customfield_10016" in search.bodies[-1]["fields"], "the same connector instance reads the new field"
        assert tickets(site_db)["1"].story_points == 5.0

    async def test_a_failed_read_keeps_the_last_good_field_list(self, api, site_db, checkpoints, search) -> None:
        stub_site(api)
        api.on("GET", f"{JIRA}/field", [
            json_response(field_list("customfield_10020", "customfield_10016", "Story point estimate", ESTIMATE_SCHEMA)),
            json_response({"errorMessages": ["Internal server error"]}, status=500),
        ])
        search.add("ENG", None, [
            {"issues": [plain_issue(1, "2026-10-29T12:00:00.000+0000", "customfield_10020", "customfield_10016")]},
            {"issues": [wont_do_issue(1, "2026-10-30T12:00:00.000+0000", "customfield_10020", "customfield_10016")]},
        ])
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()

        await connector.run_sync()

        assert len(api.calls("GET", f"{JIRA}/field")) == 2
        assert {"customfield_10020", "customfield_10016"} <= set(search.bodies[-1]["fields"])
        assert tickets(site_db)["1"].iterations == ["ENG Sprint 5", "ENG Sprint 3"]
        assert tickets(site_db)["1"].story_points == 5.0


# What Jira Cloud answers an account without Jira product access, by shape (names, ids and emails invented): /myself
# still answers 200, active, with no application role; the site's only role is one the account does not hold; every
# project is still listed and readable by id; and the issue search finds nothing.
DISCOVERY_ROLE = {
    "key": "jira-product-discovery", "name": "Jira Product Discovery", "groups": ["discovery-users"],
    "groupDetails": [{"name": "discovery-users", "groupId": "grp-jpd", "self": f"{SITE}{JIRA}/group?groupId=grp-jpd"}],
    "defaultGroups": ["discovery-users"],
    "defaultGroupsDetails": [{"name": "discovery-users", "groupId": "grp-jpd", "self": f"{SITE}{JIRA}/group?groupId=grp-jpd"}],
    "selectedByDefault": False, "defined": True, "numberOfSeats": 3, "remainingSeats": 0, "userCount": 3,
    "userCountDescription": "users", "hasUnlimitedSeats": False, "platform": False,
}
DISCOVERY_MEMBERS = ("acc-d1", "acc-d2", "acc-d3")
UNLICENSED_MYSELF = {
    "self": f"{SITE}{JIRA}/user?accountId=me", "accountId": "me", "accountType": "atlassian",
    "emailAddress": "sync@acme.com", "displayName": "Sync", "active": True, "timeZone": "America/New_York",
    "locale": "en_US", "groups": {"size": 9, "items": []}, "applicationRoles": {"size": 0, "items": []},
    "expand": "groups,applicationRoles",
}


def listed_project(pid: str, key: str) -> dict[str, Any]:
    return {"expand": "description,lead,issueTypes,url,projectKeys,permissions,insight",
            "self": f"{SITE}{JIRA}/project/{pid}", "id": pid, "key": key, "name": f"Project {key}",
            "projectTypeKey": "software", "simplified": False, "style": "classic", "isPrivate": True, "properties": {}}


def lose_product_access(api: JiraSiteStub, *, myself: object = UNLICENSED_MYSELF) -> None:
    """The connector's account loses Jira: product access is read as the discovery role's three members, and the
    issue search finds nothing (``search`` must be routed already). Other groups keep their members (Ana)."""
    api.own_account_licensed = False
    api.on("GET", f"{JIRA}/applicationrole", json_response([DISCOVERY_ROLE]))

    def members(request: httpx.Request) -> httpx.Response:
        if AtlassianApiStub.query(request).get("groupId") == "grp-jpd":
            return json_response({"values": [{"accountId": a} for a in DISCOVERY_MEMBERS], "isLast": True})
        return json_response({"values": [{"accountId": "acc-ana"}], "isLast": True})

    api.on("GET", f"{JIRA}/group/member", members)
    api.on("GET", f"{JIRA}/myself", myself)
    api.on("POST", SEARCH, lambda r: json_response({"issues": [], "isLast": True}))


def many_users(api: JiraSiteStub, count: int) -> list[str]:
    """``count`` active users with an email, listed by the user search; returns their account ids."""
    people = [{"accountId": f"acc-u{i}", "accountType": "atlassian", "active": True,
               "emailAddress": f"u{i}@acme.com", "displayName": f"U{i}"} for i in range(count)]
    api.on("GET", f"{JIRA}/users/search",
           lambda r: json_response(people if AtlassianApiStub.query(r).get("startAt") == "0" else []))
    return [p["accountId"] for p in people]


def product_group_answers(api: JiraSiteStub, *answers: list[str]) -> None:
    """The product group's members, one answer per read (the last repeats); other groups have Ana."""
    queue = list(answers)

    def members(request: httpx.Request) -> httpx.Response:
        if AtlassianApiStub.query(request).get("groupId") == "grp-sw":
            ids = queue.pop(0) if len(queue) > 1 else queue[0]
            return json_response({"values": [{"accountId": a} for a in ids], "isLast": True})
        return json_response({"values": [{"accountId": "acc-ana"}], "isLast": True})

    api.on("GET", f"{JIRA}/group/member", members)


def expand_reads(api: JiraSiteStub, since: int) -> list[httpx.Request]:
    return [r for r in api.requests[since:]
            if r.url.path == f"{JIRA}/myself" and AtlassianApiStub.query(r).get("expand") == "applicationRoles"]


def mass_drop_notices(connector: JiraConnector) -> list[dict[str, Any]]:
    return [n for n in connector._notification_service.sent if "removed users without Jira access" in str(n.get("title"))]


def event_records(caplog: pytest.LogCaptureFixture, event: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, "event_name", None) == event]


class TestTheConnectorsAccountLosesProductAccess:
    """Jira answers an account without product access 200 with empty lists. A product access read that takes the
    connector's own account out, or many linked accounts at once, is confirmed in the same sync by /myself and a
    second read; once confirmed, access is withdrawn at once and, for the connector's own account, the sync stops
    before it reads or removes any content."""

    async def _licensed_then_unlicensed(self, api, site_db, checkpoints, search) -> tuple[JiraConnector, int]:
        stub_site(api)
        search.add("ENG", None, {"issues": [issue(1, "2024-05-02T10:00:00.000+0000")], "isLast": True})
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        assert "acc-ana" in {u.source_user_id for u in site_db.app_users}, "linked while the site is licensed"
        lose_product_access(api)
        await drain_notifications(connector)
        connector._notification_service.sent.clear()
        site_db.authenticator_unlinked = False
        return connector, len(api.requests)

    async def test_a_confirmed_loss_withdraws_access_then_stops_before_reading_content(
        self, api, site_db, checkpoints, search, fresh_notification_memory,
    ) -> None:
        connector, since = await self._licensed_then_unlicensed(api, site_db, checkpoints, search)
        checkpoint = dict(checkpoints.values_for("issues_global") or {})
        issues_before = dict(site_db.records)

        with pytest.raises(ReconnectRequiredError) as stopped:
            await connector.run_sync()
        await drain_notifications(connector)

        assert [u.source_user_id for u in site_db.withdrawn_users] == ["acc-ana"]
        assert site_db.withdrawals_dropping_grants == [True], "their own grants go too"
        assert site_db.authenticator_unlinked
        later = [r.url.path for r in api.requests[since:]]
        assert f"{JIRA}/project/search" not in later, "no project is listed"
        assert SEARCH not in later, "no issue is read"
        assert f"{JIRA}/group/bulk" not in later, "no group is rewritten"
        assert dict(checkpoints.values_for("issues_global") or {}) == checkpoint, "the checkpoint does not move"
        assert site_db.records == issues_before, "records stay"
        (notice,) = connector._notification_service.sent
        assert "Jira product access" in notice["message"] and "reconnect" in notice["message"]
        assert "expired" not in notice["message"]
        assert classify_sync_error(stopped.value)["code"] == "permission"

    async def test_a_listed_project_with_the_others_gone_deletes_nothing(
        self, api, site_db, checkpoints, search, fresh_notification_memory,
    ) -> None:
        connector, _ = await self._licensed_then_unlicensed(api, site_db, checkpoints, search)
        for key, pid in (("PA", "10039"), ("PP", "10336")):
            site_db.record_groups[pid] = project(key, pid)[0]
        api.on("GET", f"{JIRA}/project/search",
               {"self": f"{SITE}{JIRA}/project/search", "maxResults": 50, "startAt": 0, "total": 1, "isLast": True,
                "values": [listed_project("10000", "ENG")]})
        for pid in ("10039", "10336"):
            api.on("GET", f"{JIRA}/project/{pid}", json_response({"errorMessages": ["No project could be found"]}, status=404))
        deleted: list[str] = []
        original = connector._delete_project

        async def spy(project_id: str, project_key: str) -> bool:
            deleted.append(project_key)
            return await original(project_id, project_key)

        connector._delete_project = spy

        with contextlib.suppress(ReconnectRequiredError):
            await connector.run_sync()

        assert deleted == []
        assert {"10039", "10336"} <= set(site_db.record_groups)

    async def test_myself_showing_a_role_the_groups_do_not_is_read_as_unread(
        self, api, site_db, checkpoints, search, fresh_notification_memory, caplog,
    ) -> None:
        connector, since = await self._licensed_then_unlicensed(api, site_db, checkpoints, search)
        lose_product_access(api, myself=MYSELF)
        newcomer = {"accountId": "acc-d1", "accountType": "atlassian", "active": True, "emailAddress": "d1@acme.com",
                    "displayName": "D1"}
        ana = {"accountId": "acc-ana", "accountType": "atlassian", "active": True, "emailAddress": "ana@acme.com",
               "displayName": "Ana"}
        api.on("GET", f"{JIRA}/users/search",
               lambda r: json_response([ana, newcomer] if AtlassianApiStub.query(r).get("startAt") == "0" else []))
        caplog.set_level(logging.WARNING)

        await connector.run_sync()

        assert site_db.withdrawn_users == []
        assert "acc-d1" not in {u.source_user_id for u in site_db.app_users}, "no new link while unread"
        assert f"{JIRA}/project/search" in [r.url.path for r in api.requests[since:]], "the sync carries on"
        (line,) = event_records(caplog, "jira.product_access.read_disagrees")
        assert line.linked_count == 1 and line.licensed_count == 3
        assert connector.full_sync_coverage().complete is False

    async def test_a_second_read_that_differs_withdraws_nobody(
        self, api, site_db, checkpoints, search, fresh_notification_memory,
    ) -> None:
        stub_site(api)
        users = many_users(api, 12)
        product_group_answers(api, users)
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        product_group_answers(api, [], users)

        await connector.run_sync()

        assert site_db.withdrawn_users == []

    async def test_a_confirmed_mass_drop_withdraws_at_once_and_warns_once(
        self, api, site_db, checkpoints, search, fresh_notification_memory, caplog,
    ) -> None:
        stub_site(api)
        users = many_users(api, 12)
        product_group_answers(api, users)
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        connector._notification_service.sent.clear()
        product_group_answers(api, [])
        caplog.set_level(logging.WARNING)

        await connector.run_sync()
        await drain_notifications(connector)

        assert sorted(u.source_user_id for u in site_db.withdrawn_users) == sorted(users)
        (notice,) = mass_drop_notices(connector)
        assert "12 of 12 linked Jira users no longer have Jira product access" in notice["message"]
        (line,) = event_records(caplog, "jira.product_access.mass_withdrawal")
        assert (line.linked_count, line.withdrawn_count, line.licensed_count) == (12, 12, 1)

    async def test_a_small_drop_is_withdrawn_without_a_second_read_or_a_notice(
        self, api, site_db, checkpoints, search, fresh_notification_memory,
    ) -> None:
        stub_site(api)
        two_users(api)
        product_group_answers(api, ["acc-ana", "acc-bo"])
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        connector._notification_service.sent.clear()
        product_group_answers(api, ["acc-ana"])
        since = len(api.requests)

        await connector.run_sync()
        await drain_notifications(connector)

        assert [u.source_user_id for u in site_db.withdrawn_users] == ["acc-bo"]
        assert expand_reads(api, since) == []
        assert len([r for r in api.requests[since:] if r.url.path == f"{JIRA}/applicationrole"]) == 1
        assert mass_drop_notices(connector) == []

    async def test_an_unreadable_myself_during_a_mass_drop_withdraws_nobody(
        self, api, site_db, checkpoints, search, fresh_notification_memory,
    ) -> None:
        stub_site(api)
        users = many_users(api, 12)
        product_group_answers(api, users)
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        product_group_answers(api, [])
        api.on("GET", f"{JIRA}/myself", lambda r: json_response({"errorMessages": ["boom"]}, status=500)
               if AtlassianApiStub.query(r).get("expand") == "applicationRoles" else json_response(MYSELF))

        await connector.run_sync()

        assert site_db.withdrawn_users == []

    async def test_access_comes_back_with_the_licence(
        self, api, site_db, checkpoints, search, fresh_notification_memory,
    ) -> None:
        connector, _ = await self._licensed_then_unlicensed(api, site_db, checkpoints, search)
        with pytest.raises(ReconnectRequiredError):
            await connector.run_sync()
        assert "acc-ana" in {u.source_user_id for u in site_db.withdrawn_users}
        generation = int((checkpoints.values_for("people_reread") or {}).get("generation") or 0)
        links = [u.source_user_id for u in site_db.app_users].count("acc-ana")

        api.own_account_licensed = True
        api.on("GET", f"{JIRA}/applicationrole", json_response([{"key": "jira-software", "groupDetails": [
            {"groupId": "grp-sw", "name": "jira-software-users"}]}]))
        api.on("GET", f"{JIRA}/group/member", {"values": [{"accountId": "acc-ana"}], "isLast": True})
        api.on("GET", f"{JIRA}/myself", MYSELF)
        api.on("POST", SEARCH, search)
        linked: list[str | None] = []
        original = connector.register_authenticated_source_user

        async def spy(email: str | None, source_user_id: str | None, **kwargs: object) -> None:
            linked.append(source_user_id)
            await original(email, source_user_id, **kwargs)

        connector.register_authenticated_source_user = spy

        await connector.run_sync()

        assert [u.source_user_id for u in site_db.app_users].count("acc-ana") > links, "linked again"
        assert "acc-ana" in connector._newly_listed_account_ids, "their issues are read again"
        assert int(checkpoints.values_for("people_reread")["generation"]) > generation
        assert linked == ["me"], "the authenticator is linked again"

    async def test_the_link_pass_stops_too(self, api, site_db, checkpoints, search, fresh_notification_memory) -> None:
        connector, since = await self._licensed_then_unlicensed(api, site_db, checkpoints, search)
        groups_saved = len(site_db.user_groups)
        licensed_before = connector._licensed_account_ids

        with pytest.raises(ReconnectRequiredError):
            await connector._link_users_groups_and_roles()

        later = [r.url.path for r in api.requests[since:]]
        assert f"{JIRA}/project/search" not in later and f"{JIRA}/group/bulk" not in later
        assert len(site_db.user_groups) == groups_saved
        assert connector._licensed_account_ids == licensed_before, "the link pass leaves the sync's bookkeeping as it found it"

    async def test_the_log_lines_carry_counts_and_the_connector_id_only(
        self, api, site_db, checkpoints, search, fresh_notification_memory, caplog,
    ) -> None:
        connector, _ = await self._licensed_then_unlicensed(api, site_db, checkpoints, search)
        caplog.set_level(logging.WARNING)
        with pytest.raises(ReconnectRequiredError):
            await connector.run_sync()

        (line,) = event_records(caplog, "jira.product_access.connector_account_unlicensed")
        assert (line.connector_id, line.linked_count, line.withdrawn_count, line.licensed_count) == (CONNECTOR_ID, 1, 1, 3)
        text = json.dumps({k: v for k, v in vars(line).items() if k not in ("args", "exc_info")}, default=str)
        for private in ("acc-ana", "acc-d1", "ana@acme.com", "sync@acme.com", '"me"'):
            assert private not in text

    async def test_a_confirmed_loss_withdraws_linked_accounts_an_empty_user_list_does_not_show(
        self, api, site_db, checkpoints, search, fresh_notification_memory,
    ) -> None:
        connector, _ = await self._licensed_then_unlicensed(api, site_db, checkpoints, search)
        api.on("GET", f"{JIRA}/users/search", lambda r: json_response([]))

        with pytest.raises(ReconnectRequiredError):
            await connector.run_sync()

        assert [u.source_user_id for u in site_db.withdrawn_users] == ["acc-ana"]
        assert site_db.withdrawals_dropping_grants == [True]

    async def test_a_confirmed_mass_drop_takes_out_unlisted_accounts_at_once_not_after_held_reads(
        self, api, site_db, checkpoints, search, fresh_notification_memory,
    ) -> None:
        stub_site(api)
        users = many_users(api, 12)
        product_group_answers(api, users)
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        still = {"accountId": users[0], "accountType": "atlassian", "active": True,
                 "emailAddress": "u0@acme.com", "displayName": "U0"}
        api.on("GET", f"{JIRA}/users/search",
               lambda r: json_response([still] if AtlassianApiStub.query(r).get("startAt") == "0" else []))
        product_group_answers(api, [users[0]])

        await connector.run_sync()

        assert sorted(u.source_user_id for u in site_db.withdrawn_users) == sorted(users[1:])

    async def test_project_grants_follow_the_role_mapping_the_second_read_confirmed(
        self, api, site_db, checkpoints, search, fresh_notification_memory,
    ) -> None:
        stub_site(api)
        api.on("GET", f"{JIRA}/permissionscheme/1/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "parameter": "devs", "value": "grp-dev"}},
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "applicationRole", "parameter": "jira-software"}},
        ]})
        users = many_users(api, 12)
        product_group_answers(api, users)
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()

        def software_role(*extra: str) -> dict[str, Any]:
            return {"key": "jira-software", "groupDetails": [
                {"groupId": "grp-sw", "name": "jira-software-users"}, *({"groupId": g, "name": g} for g in extra)]}

        answers = [[software_role("grp-old")], [software_role("grp-new")]]
        api.on("GET", f"{JIRA}/applicationrole",
               lambda r: json_response(answers.pop(0) if len(answers) > 1 else answers[0]))
        product_group_answers(api, [])

        await connector.run_sync()

        assert sorted(u.source_user_id for u in site_db.withdrawn_users) == sorted(users), "confirmed, so withdrawn"
        assert ("EntityType.GROUP", "grp-old", None) not in acl(site_db)
        assert ("EntityType.GROUP", "grp-new", None) in acl(site_db)

    async def test_the_link_pass_withdraws_access_and_unlinks_the_authenticator_before_it_stops(
        self, api, site_db, checkpoints, search, fresh_notification_memory,
    ) -> None:
        connector, _ = await self._licensed_then_unlicensed(api, site_db, checkpoints, search)
        # A hold a full sync left pending, written where ``absent_accounts_due`` reads it: a pass that counted it would
        # clear it (nobody it holds is missing here).
        hold = {"accounts": json.dumps(["acc-gone-1", "acc-gone-2"]), "seen": 1, "since": 1_700_000_000_000}
        await connector.issues_sync_point.update_sync_point(WITHDRAW_HOLD_KEY, hold)
        connector._notification_service.sent.clear()

        with pytest.raises(ReconnectRequiredError):
            await connector._link_users_groups_and_roles()
        await drain_notifications(connector)

        assert [u.source_user_id for u in site_db.withdrawn_users] == ["acc-ana"]
        assert site_db.withdrawals_dropping_grants == [True]
        assert site_db.authenticator_unlinked
        stored = checkpoints.values_for(WITHDRAW_HOLD_KEY) or {}
        assert {k: stored.get(k) for k in hold} == hold, "the hold counts full syncs only"
        (notice,) = connector._notification_service.sent
        assert "Jira product access" in notice["message"] and "reconnect" in notice["message"]

    async def test_the_link_pass_withdraws_an_unlicensed_account_while_the_connector_keeps_access(
        self, api, site_db, checkpoints, search, fresh_notification_memory,
    ) -> None:
        stub_site(api)
        two_users(api)
        product_group_answers(api, ["acc-ana", "acc-bo"])
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        product_group_answers(api, ["acc-ana"])

        await connector._link_users_groups_and_roles()

        assert [u.source_user_id for u in site_db.withdrawn_users] == ["acc-bo"]
        assert site_db.withdrawals_dropping_grants == [True]

    async def test_a_confirmed_mass_drop_in_the_link_pass_warns_once(
        self, api, site_db, checkpoints, search, fresh_notification_memory,
    ) -> None:
        stub_site(api)
        users = many_users(api, 12)
        product_group_answers(api, users)
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        connector._notification_service.sent.clear()
        product_group_answers(api, [])

        await connector._link_users_groups_and_roles()
        await drain_notifications(connector)

        assert sorted(u.source_user_id for u in site_db.withdrawn_users) == sorted(users)
        (notice,) = mass_drop_notices(connector)
        assert "12 of 12 linked Jira users no longer have Jira product access" in notice["message"]

    async def test_an_unconfirmed_read_that_left_the_connectors_account_out_makes_no_new_link_for_it(
        self, api, site_db, checkpoints, search, fresh_notification_memory,
    ) -> None:
        stub_site(api)
        api.own_account_licensed = False
        product_group_answers(api, ["acc-ana"])
        own = {"accountId": "me", "accountType": "atlassian", "active": True, "emailAddress": "sync@acme.com",
               "displayName": "Sync"}
        ana = {"accountId": "acc-ana", "accountType": "atlassian", "active": True, "emailAddress": "ana@acme.com",
               "displayName": "Ana"}
        api.on("GET", f"{JIRA}/users/search",
               lambda r: json_response([ana, own] if AtlassianApiStub.query(r).get("startAt") == "0" else []))
        connector, _ = await ready_connector(site_db, checkpoints)
        linked: list[str | None] = []
        original = connector.register_authenticated_source_user

        async def spy(email: str | None, source_user_id: str | None, **kwargs: object) -> None:
            linked.append(source_user_id)
            await original(email, source_user_id, **kwargs)

        connector.register_authenticated_source_user = spy

        # /myself shows a Jira role the product groups do not: the read is unread.
        await connector.run_sync()

        assert "me" not in {u.source_user_id for u in site_db.app_users}
        assert linked == []

    async def test_a_confirming_role_read_that_fails_leaves_project_grants_to_the_first_read(
        self, api, site_db, checkpoints, search, fresh_notification_memory,
    ) -> None:
        stub_site(api)
        api.on("GET", f"{JIRA}/permissionscheme/1/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "parameter": "devs", "value": "grp-dev"}},
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "applicationRole", "parameter": "jira-software"}},
        ]})
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        before = acl(site_db)
        api.own_account_licensed = False
        product_group_answers(api, ["acc-ana"])
        api.on("GET", f"{JIRA}/myself", UNLICENSED_MYSELF)
        role = [{"key": "jira-software", "groupDetails": [{"groupId": "grp-sw", "name": "jira-software-users"}]}]
        answers = [json_response(role), json_response({"errorMessages": ["forbidden"]}, status=403)]
        api.on("GET", f"{JIRA}/applicationrole", lambda r: answers.pop(0) if len(answers) > 1 else answers[0])

        await connector.run_sync()

        assert site_db.withdrawn_users == [], "unconfirmed: nobody withdrawn"
        assert acl(site_db) == before

    async def test_a_link_pass_whose_authenticator_unlink_fails_still_tells_the_owner(
        self, api, site_db, checkpoints, search, fresh_notification_memory,
    ) -> None:
        connector, _ = await self._licensed_then_unlicensed(api, site_db, checkpoints, search)
        connector.data_entities_processor.unlink_authenticator = AsyncMock(side_effect=RuntimeError("store down"))

        with pytest.raises(ReconnectRequiredError):
            await connector._link_users_groups_and_roles()
        await drain_notifications(connector)

        (notice,) = connector._notification_service.sent
        assert "Jira product access" in notice["message"]

    async def test_a_directory_row_showing_the_connectors_account_inactive_unlinks_it_on_an_unconfirmed_read(
        self, api, site_db, checkpoints, search, fresh_notification_memory,
    ) -> None:
        stub_site(api)
        api.own_account_licensed = False
        product_group_answers(api, ["acc-ana"])
        own = {"accountId": "me", "accountType": "atlassian", "active": False, "emailAddress": "sync@acme.com",
               "displayName": "Sync"}
        ana = {"accountId": "acc-ana", "accountType": "atlassian", "active": True, "emailAddress": "ana@acme.com",
               "displayName": "Ana"}
        api.on("GET", f"{JIRA}/users/search",
               lambda r: json_response([ana, own] if AtlassianApiStub.query(r).get("startAt") == "0" else []))
        connector, _ = await ready_connector(site_db, checkpoints)
        site_db.authenticator_unlinked = False

        # /myself shows a Jira role the product groups do not: the product access read is unread.
        await connector.run_sync()

        assert site_db.authenticator_unlinked, "the directory's inactive row still unlinks"

    async def test_a_withdrawal_the_permission_write_gate_skips_is_not_reported(
        self, api, site_db, checkpoints, search, fresh_notification_memory, caplog,
    ) -> None:
        stub_site(api)
        users = many_users(api, 12)
        product_group_answers(api, users)
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        connector._notification_service.sent.clear()
        product_group_answers(api, [])
        site_db.skip_permission_writes = True
        caplog.set_level(logging.WARNING)

        await connector.run_sync()
        await drain_notifications(connector)

        assert mass_drop_notices(connector) == []
        assert event_records(caplog, "jira.product_access.mass_withdrawal") == []

    async def test_the_mass_withdrawal_warning_counts_only_product_access_losses(
        self, api, site_db, checkpoints, search, fresh_notification_memory, caplog,
    ) -> None:
        stub_site(api)
        users = many_users(api, 12)
        product_group_answers(api, users)
        connector, _ = await ready_connector(site_db, checkpoints)
        await connector.run_sync()
        connector._notification_service.sent.clear()
        listed = [{"accountId": a, "accountType": "atlassian", "active": True, "emailAddress": f"u{i}@acme.com",
                   "displayName": f"U{i}"} for i, a in enumerate(users) if i]
        # u0 keeps product access but the user list no longer shows it; the other eleven lose product access.
        api.on("GET", f"{JIRA}/users/search",
               lambda r: json_response(listed if AtlassianApiStub.query(r).get("startAt") == "0" else []))
        product_group_answers(api, [users[0]])
        caplog.set_level(logging.WARNING)

        await connector.run_sync()
        await drain_notifications(connector)

        assert sorted(u.source_user_id for u in site_db.withdrawn_users) == sorted(users)
        (notice,) = mass_drop_notices(connector)
        assert "11 of 12 linked Jira users no longer have Jira product access" in notice["message"]
        (line,) = event_records(caplog, "jira.product_access.mass_withdrawal")
        assert (line.withdrawn_count, line.directory_withdrawn_count) == (11, 1)
