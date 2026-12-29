"""Jira Data Center sync, driven end to end over a fake Jira REST API.

The connector, its Jira client and the generated request builder are all real;
the Jira server is an in-memory stub and our databases are in-memory fakes.
"""

import base64
import json
import logging
import time
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock

import httpx
import pytest
from atlassian_behaviour_fakes import (
    AtlassianApiStub,
    FakeCheckpointStore,
    FakeConfigService,
    FakeRecordsDb,
    StoredGrantLists,
    json_response,
    logged,
    record_logs,
    run_full_sync,
)
from fastapi import HTTPException

from app.config.constants.arangodb import AccessRule, CollectionNames
from app.connectors.core.base.connector.failure_notices import ReconnectRequiredError
from app.connectors.core.sync import sync_runner
from app.connectors.core.sync.run_context import (
    SyncRunStats,
    bind_run_stats,
    reset_run_stats,
    unread_parts,
)
from app.connectors.core.sync.sync_errors import classify_sync_error
from app.ee.permission_sync.jira_issue_security import (
    IssueSecurityContext,
    SchemeKnowledge,
)
from app.connectors.sources.atlassian.core.read_outcome import StoredAccessReadError
from app.connectors.sources.atlassian.jira_data_center.connector import (
    DC_EPIC_LINK_SCHEMA_CUSTOM,
    MAX_FAILED_ISSUE_ATTEMPTS,
    JiraDataCenterConnector,
    _non_user_rows,
    _parse_jira_dc_user_list_page,
)
from app.connectors.sources.atlassian.jira_data_center_personal.connector import (
    JiraDataCenterPersonalConnector,
)
from app.connectors.utils.record_ids import new_record_id
from app.models.entities import AppUser, FileRecord, Record, RecordType, TicketRecord
from app.models.permission import EntityType, Permission, PermissionType
from app.services.graph_db.common.record_visibility import is_live_record
from app.sources.client.http.http_client import HTTPClient
from app.sources.client.jira.jira import JiraRESTClientViaToken
from app.sources.external.jira.jira import JiraDataSource
from tests.support.log_capture import logged_line

CONNECTOR_ID = "jira-dc-1"
BASE = "https://jira.example.com"
API = "/rest/api/2"
FAKE_PAT = "fake-jira-pat-for-tests"
EPIC_FIELD = "customfield_10100"


class JiraRecordsDb(StoredGrantLists, FakeRecordsDb):
    """Adds the users/roles side of ``DataSourceEntitiesProcessor`` that Jira uses."""

    def __init__(self) -> None:
        super().__init__()
        self.platform_users = [
            type("U", (), {"email": e})()
            for e in ("alice@example.com", "bob@example.com", "carol@example.com", "dave@example.com", "eve@example.com")
        ]
        self.cached_app_users: list[AppUser] = []
        self.stripped_nodes: list[str] = []  # users whose own grants were removed, their link kept
        self.app_roles: dict[str, list[Any]] = {}
        self.groups_saved: dict[str, list[Any]] = {}
        self.fail_active_users = False

    async def get_all_active_users(self, *, raise_on_error: bool = False) -> list[Any]:
        """As the stores answer: a failed read raises with ``raise_on_error``, else reads as no users."""
        if self.fail_active_users:
            if raise_on_error:
                raise RuntimeError("database unavailable")
            return []
        return self.platform_users

    async def get_all_app_users(self, connector_id: str, *, raise_on_error: bool = False) -> list[AppUser]:
        """The links an earlier sync left (``cached_app_users``) and those this one wrote, less the withdrawn."""
        gone = {u.source_user_id for u in self.withdrawn_users}
        linked = {u.source_user_id: u for u in [*self.cached_app_users, *self.app_users] if u.source_user_id not in gone}
        return list(linked.values())

    async def on_new_app_users(self, users: list[Any]) -> None:
        await super().on_new_app_users(users)
        listed = {u.source_user_id for u in users}
        self.withdrawn_users = [u for u in self.withdrawn_users if u.source_user_id not in listed]

    async def remove_user_node_access_to_connector(self, connector_id: str, user_node_id: str) -> int:
        self.stripped_nodes.append(user_node_id)
        return 0

    async def unlink_authenticator(self, connector_id: str) -> None:
        self.authenticator_unlinked = True

    async def on_new_app_roles(self, roles: list[tuple[Any, list[Any]]]) -> None:
        for role, members in roles:
            self.app_roles[role.source_role_id] = list(members)

    async def on_new_user_groups(self, groups: list[tuple[Any, list[Any]]]) -> None:
        await super().on_new_user_groups(groups)
        for group, members in groups:
            self.groups_saved[group.source_user_group_id] = list(members)

    async def get_placeholder_records(self, connector_id: str) -> list[Any]:
        return [r for r in self.records.values() if getattr(r, "is_placeholder", False)]

    async def get_record_by_issue_key(self, connector_id: str, issue_key: str) -> Optional[TicketRecord]:
        for record in self.records.values():
            if record.record_type == RecordType.TICKET and (record.weburl or "").endswith(f"/browse/{issue_key}"):
                return record
        return None

    async def on_records_deleted_cascade(
        self, record_ids: list[str], connector_id: str, cascade_children: bool = True,
        *, include_trashed_roots: bool = False,
    ) -> dict[str, Any]:
        """Deletes each root with its attachments, as the stores do; child issues only with ``cascade_children``.

        A root in the trash is left alone unless ``include_trashed_roots``.
        """
        by_id = {r.id: r for r in self.records.values()}
        doomed = [
            by_id[i] for i in record_ids
            if i in by_id and (include_trashed_roots or is_live_record(by_id[i]))
        ]
        for parent in doomed:
            doomed.extend(
                child for child in self.records.values()
                if child.parent_external_record_id == parent.external_record_id
                and (cascade_children or child.record_type == RecordType.FILE)
                and not any(child is seen for seen in doomed)
            )
        for record in doomed:
            self.records.pop(record.external_record_id, None)
        return {"success": True, "deleted_records": [r.id for r in doomed]}


def ts(day: int, hour: int = 10) -> str:
    return f"2024-05-{day:02d}T{hour:02d}:00:00.000+0000"


def user(key: str, name: str, email: Optional[str]) -> dict[str, Any]:
    row: dict[str, Any] = {"key": key, "name": name, "displayName": name.title(), "active": True}
    if email:
        row["emailAddress"] = email
    return row


def issue(
    iid: str,
    key: str,
    updated: str = ts(1),
    parent: Optional[str] = None,
    attachments: Optional[list[dict[str, Any]]] = None,
    epic: Optional[object] = None,
) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "summary": f"Summary of {key}",
        "status": {"name": "Open"},
        "priority": {"name": "High"},
        "issuetype": {"name": "Sub-task" if parent else "Task", "subtask": bool(parent)},
        "project": {"id": "10000", "key": key.split("-")[0]},
        "created": ts(1, 8),
        "updated": updated,
        "creator": {"key": "alice-key", "name": "alice", "displayName": "Alice"},
        "reporter": {"key": "carol-key", "name": "carol", "displayName": "Carol"},
        "assignee": None,
        "attachment": attachments or [],
    }
    if parent:
        fields["parent"] = {"id": parent, "key": "ENG-1"}
    if epic is not None:
        fields[EPIC_FIELD] = epic
    return {"id": iid, "key": key, "fields": fields}


def attachment(aid: str, filename: str = "diagram.png", mime: str = "image/png") -> dict[str, Any]:
    return {"id": aid, "filename": filename, "mimeType": mime, "size": 10, "created": ts(1, 9)}


class IssueSearch:
    """Answers ``POST /search`` per (project, startAt) and remembers each JQL."""

    def __init__(self) -> None:
        self.pages: dict[tuple[str, int], Any] = {}
        self.jql: list[str] = []
        self.fields_asked: list[list[str]] = []

    def add(self, project: str, start: int, issues: object, total: Optional[int] = None) -> None:
        if isinstance(issues, (httpx.Response, list)) and not (isinstance(issues, list) and issues and isinstance(issues[0], dict)):
            self.pages[(project, start)] = issues
        else:
            self.pages[(project, start)] = {"issues": issues, "total": total if total is not None else len(issues)}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        jql = body["jql"]
        self.jql.append(jql)
        self.fields_asked.append(body.get("fields") or [])
        project = jql.split('project = "')[1].split('"')[0] if 'project = "' in jql else "*"
        page = self.pages.get((project, int(body.get("startAt", 0))), {"issues": [], "total": 0})
        if isinstance(page, list):
            page = page.pop(0) if len(page) > 1 else page[0]
        return page if isinstance(page, httpx.Response) else json_response(page)


# Every user of the stub site has Jira product access: they are the members of jira-software-users.
LICENSED = ("alice-key", "bob-key", "carol-key", "dave-key")


def stub_site(api: AtlassianApiStub, search: IssueSearch) -> None:
    """A small but complete Jira DC site: users, groups, roles, one project, its ACL."""
    api.on("GET", f"{API}/field", json_response([{"id": EPIC_FIELD, "name": "Epic Link", "schema": {"custom": DC_EPIC_LINK_SCHEMA_CUSTOM}}]))
    api.on("GET", f"{API}/serverInfo", {"version": "11.3.13", "versionNumbers": [11, 3, 13], "deploymentType": "Server"})

    def user_list(request: httpx.Request) -> httpx.Response:
        if AtlassianApiStub.query(request).get("cursor") == "abc":
            return json_response({"values": [user("carol-key", "carol", "carol@example.com"), user("dave-key", "dave", None)], "isLast": True})
        return json_response({
            "values": [user("alice-key", "alice", "alice@example.com"), user("bob-key", "bob", "bob@example.com")],
            "nextPage": f"{BASE}{API}/user/list?cursor=abc&maxResults=100",
            "isLast": False,
        })

    api.on("GET", f"{API}/user/list", user_list)

    def user_search(request: httpx.Request) -> httpx.Response:
        who = AtlassianApiStub.query(request).get("username")
        if who == "dave@example.com":
            return json_response([user("dave-key", "dave", None)])
        if who == "eve@example.com":
            return json_response([user("evelyn-key", "evelyn", "evelyn@example.com")])
        return json_response([])

    api.on("GET", f"{API}/user/search", user_search)
    api.on("GET", f"{API}/groups/picker", {"groups": [{"name": "devs"}, {"name": "jira-software-users"}], "total": 2})

    def members(request: httpx.Request) -> httpx.Response:
        q = AtlassianApiStub.query(request)
        if q["groupname"] == "jira-software-users":
            return json_response({"values": [{"key": k} for k in LICENSED], "isLast": True})
        if q.get("startAt", "0") == "0":
            ghosts = [{"key": f"ghost-{i}"} for i in range(49)]
            return json_response({"values": [*ghosts, {"key": "alice-key"}], "isLast": False})
        return json_response({"values": [{"key": "carol-key"}], "isLast": True})

    api.on("GET", f"{API}/group/member", members)
    api.on("GET", f"{API}/applicationrole", json_response([{"key": "jira-software", "groups": ["jira-software-users"]}]))
    api.on("GET", f"{API}/project", json_response([{"id": "10000", "key": "ENG", "name": "Engineering", "lead": {"key": "alice-key", "displayName": "Alice"}}]))
    api.on("GET", f"{API}/project/ENG/permissionscheme", {"id": 7})
    browse = "BROWSE_PROJECTS"
    api.on("GET", f"{API}/permissionscheme/7/permission", {"permissions": [
        {"permission": browse, "holder": {"type": "group", "parameter": "devs"}},
        {"permission": browse, "holder": {"type": "group", "parameter": "devs"}},
        {"permission": browse, "holder": {"type": "applicationRole", "parameter": "jira-software"}},
        {"permission": browse, "holder": {"type": "projectRole", "parameter": "10002"}},
        {"permission": browse, "holder": {"type": "user", "parameter": "bob-key"}},
        {"permission": browse, "holder": {"type": "projectLead"}},
        {"permission": browse, "holder": {"type": "sd.customer.portal.only"}},
        {"permission": "EDIT_ISSUES", "holder": {"type": "group", "parameter": "admins"}},
    ]})
    api.on("GET", f"{API}/project/ENG/role", {
        "Developers": f"{BASE}{API}/project/ENG/role/10002",
        "atlassian-addons-project-access": f"{BASE}{API}/project/ENG/role/10003",
    })
    api.on("GET", f"{API}/project/ENG/role/10002", {"name": "Developers", "actors": [
        {"type": "atlassian-user-role-actor", "name": "carol"},
        {"type": "atlassian-group-role-actor", "name": "devs"},
    ]})
    api.on("GET", f"{API}/issue/ENG-1", {"id": "1001", "key": "ENG-1"})
    api.on("GET", f"{API}/project/ENG/issuesecuritylevelscheme", json_response(
        {"errorMessages": ["The project has no issue security scheme."], "errors": {}}, status=404))
    api.on("POST", f"{API}/search", search)


class Notifications:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def __call__(self, **kwargs: object) -> None:
        self.sent.append(kwargs)

    def titles(self) -> list[str]:
        return [n["title"] for n in self.sent]


@pytest.fixture
def db() -> JiraRecordsDb:
    return JiraRecordsDb()


@pytest.fixture
def store() -> FakeCheckpointStore:
    return FakeCheckpointStore()


@pytest.fixture
def search() -> IssueSearch:
    return IssueSearch()


@pytest.fixture
def jira(atlassian_api: AtlassianApiStub, monkeypatch: pytest.MonkeyPatch) -> AtlassianApiStub:
    """Every real ``HTTPClient`` talks to the stub (init already makes a request)."""

    async def _ensure_client(self: HTTPClient) -> httpx.AsyncClient:
        if self.client is None:
            atlassian_api.install(self)
        return self.client

    monkeypatch.setattr(HTTPClient, "_ensure_client", _ensure_client)
    return atlassian_api


async def make_connector(db: JiraRecordsDb, store: FakeCheckpointStore, filters: Optional[dict[str, Any]] = None) -> tuple[JiraDataCenterConnector, Notifications]:
    config = {"auth": {"authType": "API_TOKEN", "baseUrl": f"{BASE}/", "apiToken": FAKE_PAT}, "filters": filters or {}}
    connector = JiraDataCenterConnector(
        logging.getLogger("test.jira_dc"), db, store, FakeConfigService(CONNECTOR_ID, config),
        CONNECTOR_ID, "team", "creator-user-1",
    )
    notes = Notifications()
    connector.notify = notes  # the notification broker is outside the connector
    assert await connector.init() is True
    return connector, notes


def tickets(db: FakeRecordsDb) -> dict[str, TicketRecord]:
    return {k: r for k, r in db.records.items() if r.record_type == RecordType.TICKET}


def first_page_eng(search: IssueSearch) -> None:
    search.add("ENG", 0, [issue("1001", "ENG-1", ts(1), attachments=[attachment("200")]), issue("1002", "ENG-2", ts(2), parent="1001")], total=3)
    search.add("ENG", 2, [issue("1003", "ENG-3", ts(3), epic="ENG-1")], total=3)


class TestRealClientStack:
    async def test_connector_uses_real_jira_client_and_request_builder(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        connector, _ = await make_connector(db, store)

        assert type(connector.data_source) is JiraDataSource
        assert type(connector.external_client.get_client()) is JiraRESTClientViaToken
        assert isinstance(connector.external_client.get_client().client, httpx.AsyncClient)
        field_call = jira.calls("GET", f"{API}/field")[0]
        assert field_call.headers["Authorization"] == f"Bearer {FAKE_PAT}"
        assert str(field_call.url) == f"{BASE}{API}/field"
        assert EPIC_FIELD in connector._get_issue_search_fields()

    async def test_init_without_auth_type_fails_loudly(self, jira, db, store) -> None:
        connector = JiraDataCenterConnector(
            logging.getLogger("t"), db, store,
            FakeConfigService(CONNECTOR_ID, {"auth": {"baseUrl": BASE, "apiToken": FAKE_PAT}}),
            CONNECTOR_ID, "team", "creator-user-1",
        )
        with pytest.raises(Exception, match="authType is required"):
            await connector.init()


class TestFullSync:
    async def test_users_groups_roles_acl_and_issues_are_synced_to_the_end(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        first_page_eng(search)
        connector, _ = await make_connector(db, store)

        await connector.run_sync()

        emails = {u.email for u in db.app_users}
        assert emails == {"alice@example.com", "bob@example.com", "carol@example.com", "dave@example.com"}, (
            "second /user/list page is read, and a hidden-email user is found by reverse lookup; "
            "a fuzzy match with a different visible email (evelyn for eve) is rejected"
        )
        devs = {m.email for m in db.groups_saved["devs"]}
        assert devs == {"alice@example.com", "carol@example.com"}, "second page of group members is read"
        devs_calls = [r for r in jira.calls("GET", f"{API}/group/member") if r.url.params["groupname"] == "devs"]
        assert devs_calls[1].url.params["startAt"] == "50"

        (acl,) = db.record_group_permissions.values()
        grants = {(p.entity_type, p.external_id or p.email) for p in acl}
        assert grants == {
            (EntityType.GROUP, "devs"),
            (EntityType.GROUP, "jira-software-users"),
            (EntityType.ROLE, "ENG_10002"),
            (EntityType.USER, "bob-key"),
            (EntityType.ROLE, "ENG_projectLead"),
        }
        assert [p.email for p in acl if p.entity_type == EntityType.USER] == ["bob@example.com"], (
            "a user grant names the account by its user key as well as its address"
        )
        assert len(acl) == 5, "duplicate grants collapse; non-browse grants (EDIT_ISSUES to admins) are ignored"
        assert all(p.type == PermissionType.READ for p in acl)

        assert {m.email for m in db.app_roles["ENG_10002"]} == {"alice@example.com", "carol@example.com"}
        assert "ENG_10003" not in db.app_roles, "the add-on access role is not synced"
        assert [m.email for m in db.app_roles["ENG_projectLead"]] == ["alice@example.com"]

        synced = tickets(db)
        assert set(synced) == {"1001", "1002", "1003"}
        assert synced["1002"].parent_external_record_id == "1001"
        assert synced["1003"].parent_external_record_id == "1001", "Epic Link key is resolved to the epic's id"
        assert synced["1001"].weburl == f"{BASE}/browse/ENG-1"
        assert synced["1001"].creator_email == "alice@example.com"
        assert synced["1001"].reporter_email == "carol@example.com", "user refs without accountId resolve by key"
        file = db.records["attachment_200"]
        assert isinstance(file, FileRecord)
        assert file.parent_external_record_id == "1001"
        assert file.parent_node_id == synced["1001"].id

        starts = [json.loads(r.content)["startAt"] for r in jira.calls("POST", f"{API}/search")]
        assert starts == [0, 2]
        assert "updated >=" not in search.jql[0]
        assert search.jql[0].endswith("ORDER BY updated ASC, id ASC")

        project_cp = store.values_for("project_ENG")
        assert project_cp["last_issue_updated"] == connector._parse_jira_timestamp(ts(3))
        assert store.values_for("issues_global")["last_sync_time"] > 0

    async def test_nothing_is_synced_when_pipeshub_has_no_users(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        db.platform_users = []
        connector, _ = await make_connector(db, store)

        await connector.run_sync()

        assert jira.calls("GET", f"{API}/user/list") == []
        assert store.sync_points == {}


    async def test_a_sync_takes_the_old_accounts_grants_before_linking_a_new_account_with_its_address(
        self, jira, db, store, search,
    ) -> None:
        """alice's link names an account Jira no longer lists (deactivated, so it lost product access); her address is
        on a new account. The sync removes her grants, by her node, before it links the new account; the next sync,
        whose stored link names the new account, removes nothing."""
        stub_site(jira, search)
        first_page_eng(search)
        db.cached_app_users = [AppUser(id="node-alice", app_name="JIRA DATA CENTER", connector_id=CONNECTOR_ID,
                                       source_user_id="JIRAUSER10001", email="alice@example.com", full_name="alice")]
        events: list[tuple] = []
        link = db.on_new_app_users

        async def remove(connector_id: str, node: str) -> int:
            events.append(("remove", connector_id, node))
            return 1

        async def linked(users: list[Any]) -> None:
            events.append(("link", sorted(u.source_user_id for u in users)))
            await link(users)

        db.remove_user_node_access_to_connector = remove
        db.on_new_app_users = linked
        connector, _ = await make_connector(db, store)

        await connector.run_sync()

        assert events[0] == ("remove", CONNECTOR_ID, "node-alice")
        assert events[1][0] == "link" and "alice-key" in events[1][1]
        assert [e for e in events if e[0] == "remove"] == [events[0]]
        db.cached_app_users = []  # the store now holds the link the sync wrote
        events.clear()
        await connector.run_sync()
        assert not [e for e in events if e[0] == "remove"]


class TestIncrementalSync:
    async def test_second_run_asks_for_recent_changes_and_updates_in_place(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        first_page_eng(search)
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        before = {k: (r.id, r.version) for k, r in tickets(db).items()}
        batches_before = len(db.record_batches)

        search.pages.clear()
        search.add("ENG", 0, [issue("1002", "ENG-2", ts(2), parent="1001"), issue("1003", "ENG-3", ts(4), epic="ENG-1")])
        search.jql.clear()
        await connector.run_sync()

        assert "updated >= -" in search.jql[0]
        after = tickets(db)
        assert set(after) == {"1001", "1002", "1003"}, "no duplicates"
        assert (after["1003"].id, after["1003"].version) == (before["1003"][0], before["1003"][1] + 1)
        assert (after["1002"].id, after["1002"].version) == before["1002"]
        new_batches = db.record_batches[batches_before:]
        saved_again = {r.external_record_id for batch in new_batches for r in batch}
        assert "1002" not in saved_again, "an unchanged issue is not written again"
        assert store.values_for("project_ENG")["last_issue_updated"] == connector._parse_jira_timestamp(ts(4))

    async def test_a_failing_later_page_keeps_the_checkpoint_at_the_last_saved_page(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        search.add("ENG", 0, [issue("1001", "ENG-1", ts(1)), issue("1002", "ENG-2", ts(2))], total=3)
        search.add("ENG", 2, json_response({"errorMessages": ["boom"]}, status=500))
        connector, notes = await make_connector(db, store)

        await connector.run_sync()

        assert set(tickets(db)) == {"1001", "1002"}
        assert store.values_for("project_ENG")["last_issue_updated"] == connector._parse_jira_timestamp(ts(2))
        assert any("couldn't sync some projects" in t for t in notes.titles())

        search.pages.clear()
        search.jql.clear()
        search.add("ENG", 0, [issue("1003", "ENG-3", ts(3))])
        await connector.run_sync()
        assert "updated >= -" in search.jql[0], "the next run resumes from the saved page, not from scratch"
        assert "1003" in tickets(db)

    async def test_one_bad_issue_does_not_stop_the_rest_of_the_project(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        search.add("ENG", 0, [issue("1001", "ENG-1", ts(1)), issue("1002", "ENG-2", ts(2)), issue("1004", "ENG-4", ts(3))])
        db.fail_lookup_for = {"1002"}
        connector, _ = await make_connector(db, store)

        await connector.run_sync()

        assert {"1001", "1004"} <= set(tickets(db))
        assert store.values_for("project_ENG")["last_issue_updated"] == connector._parse_jira_timestamp(ts(2)), (
            "the checkpoint waits at the failed issue"
        )

        db.fail_lookup_for = set()
        await connector.run_sync()

        assert {"1001", "1002", "1004"} <= set(tickets(db))
        assert store.values_for("project_ENG")["last_issue_updated"] == connector._parse_jira_timestamp(ts(3))
        assert json.loads(store.values_for("project_ENG").get("failed_issue_attempts") or "{}") == {}

    async def test_an_issue_that_keeps_failing_is_given_up_on_after_five_syncs(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        search.add("ENG", 0, [issue("1001", "ENG-1", ts(1)), issue("1002", "ENG-2", ts(2)), issue("1004", "ENG-4", ts(3))])
        db.fail_lookup_for = {"1002"}
        connector, _ = await make_connector(db, store)
        logs = record_logs(connector)
        held_at = connector._parse_jira_timestamp(ts(2))

        for attempt in range(1, 5):
            await connector.run_sync()
            assert store.values_for("project_ENG")["last_issue_updated"] == held_at
            assert json.loads(store.values_for("project_ENG")["failed_issue_attempts"]) == {"1002": attempt}

        await connector.run_sync()

        assert store.values_for("project_ENG")["last_issue_updated"] == connector._parse_jira_timestamp(ts(3))
        assert any("ENG-2" in m and "after 5 syncs" in m for m in logged(logs))

        errors_before = len(logged(logs))
        await connector.run_sync()

        assert not any("ENG-2" in m for m in logged(logs)[errors_before:]), "an unchanged given-up issue is not tried again"
        assert store.values_for("project_ENG")["last_issue_updated"] == connector._parse_jira_timestamp(ts(3))
        assert json.loads(store.values_for("project_ENG")["given_up_issues"]) == {"1002": ts(2)}

        search.pages.clear()
        search.add("ENG", 0, [issue("1002", "ENG-2", ts(4))])
        db.fail_lookup_for = set()
        await connector.run_sync()

        assert "1002" in tickets(db), "once it changes it is tried afresh"
        assert json.loads(store.values_for("project_ENG")["given_up_issues"]) == {}

    async def test_a_rate_limited_issue_search_is_retried(self, jira, db, store, search, backoff_sleeps) -> None:
        stub_site(jira, search)
        limited = httpx.Response(429, headers={"Retry-After": "7"}, content=b"{}")
        search.add("ENG", 0, [limited, {"issues": [issue("1001", "ENG-1")], "total": 1}])
        connector, _ = await make_connector(db, store)

        await connector.run_sync()

        assert "1001" in tickets(db)
        assert 7.0 in backoff_sleeps, "the wait Jira asked for is respected"


def acl_summary(permissions: list[Any]) -> list[tuple[str, str, Optional[str], Optional[str]]]:
    return sorted((str(p.entity_type), str(p.type), p.external_id, p.email) for p in permissions)


class TestAccessControlSafety:
    async def test_a_failed_member_lookup_does_not_empty_the_group(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        before = sorted(m.email for m in db.groups_saved["devs"])
        assert before == ["alice@example.com", "carol@example.com"]

        jira.on("GET", f"{API}/group/member", json_response({"errorMessages": ["busy"]}, status=503))
        await connector.run_sync()

        assert sorted(m.email for m in db.groups_saved["devs"]) == before

    async def test_a_failed_member_lookup_keeps_the_roles_that_include_the_group(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        connector, notes = await make_connector(db, store)
        await connector.run_sync()
        before = sorted(m.email for m in db.app_roles["ENG_10002"])
        assert "alice@example.com" in before, "alice is in the role only through the devs group"

        jira.on("GET", f"{API}/group/member", json_response({"errorMessages": ["busy"]}, status=503))
        await connector.run_sync()

        assert sorted(m.email for m in db.app_roles["ENG_10002"]) == before
        assert any("couldn't sync project roles" in t for t in notes.titles())

    async def test_a_failed_permission_scheme_read_does_not_wipe_the_project_acl(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        before = acl_summary(db.record_group_permissions["10000"])
        assert before, "the first sync grants access"

        jira.on("GET", f"{API}/project/ENG/permissionscheme", json_response({"errorMessages": ["oops"]}, status=500))
        await connector.run_sync()

        assert acl_summary(db.record_group_permissions["10000"]) == before

    async def test_an_unreadable_permission_scheme_still_syncs_the_projects_issues(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        jira.on("GET", f"{API}/project/ENG/permissionscheme", json_response({"errorMessages": ["oops"]}, status=500))
        search.add("ENG", 0, [issue("1001", "ENG-1")])
        connector, _ = await make_connector(db, store)

        await connector.run_sync()

        assert "10000" not in db.record_group_permissions, "no empty access list is written"
        assert "1001" in db.records

    async def test_any_logged_in_user_grants_the_product_groups_and_replaces_a_stored_org_grant(
        self, jira, db, store, search
    ) -> None:
        """An earlier version stored the project for the whole organisation: the next sync, incremental too, replaces it."""
        stub_site(jira, search)
        jira.on("GET", f"{API}/permissionscheme/7/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "applicationRole"}}]})
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        product_groups = [(EntityType.GROUP, "jira-software-users")]
        assert [(p.entity_type, p.external_id) for p in db.record_group_permissions["10000"]] == product_groups

        db.record_group_permissions["10000"] = [
            Permission(entity_type=EntityType.ORG, external_id="all_licensed_users", type=PermissionType.READ)]
        await connector.run_sync()
        assert [(p.entity_type, p.external_id) for p in db.record_group_permissions["10000"]] == product_groups

    async def test_forbidden_permission_scheme_falls_back_to_the_configuring_user(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        jira.on("GET", f"{API}/project/ENG/permissionscheme", json_response({"errorMessages": ["no"]}, status=403))
        connector, _ = await make_connector(db, store)

        await connector.run_sync()

        (acl,) = db.record_group_permissions.values()
        assert [(p.entity_type, p.email) for p in acl] == [(EntityType.USER, "owner@example.com")]

    @pytest.mark.parametrize(("path", "status"), [
        ("project/ENG/permissionscheme", 403), ("project/ENG/permissionscheme", 401), ("permissionscheme/7/permission", 403),
    ])
    @pytest.mark.parametrize("roles_refused", [False, True])
    async def test_a_refused_scheme_keeps_the_stored_access_until_it_is_read_again(
        self, jira, db, store, search, path, status, roles_refused
    ) -> None:
        stub_site(jira, search)
        if status == 401:  # a refusal only once Jira confirms the sign-in still works
            jira.on("GET", f"{API}/myself", user("alice-key", "alice", "alice@example.com"))
        connector, notes = await make_connector(db, store)
        await connector.run_sync()
        before = acl_summary(db.record_group_permissions["10000"])
        assert len(before) == 5
        jira.on("GET", f"{API}/{path}", json_response({"errorMessages": ["no"]}, status=status))
        if roles_refused:
            jira.on("GET", f"{API}/applicationrole", json_response({"errorMessages": ["no"]}, status=403))

        token = bind_run_stats(SyncRunStats())
        try:
            await connector.run_sync()
            assert unread_parts() == 1 + roles_refused, "the run ends partial, not succeeded"
        finally:
            reset_run_stats(token)
        assert acl_summary(db.record_group_permissions["10000"]) == before, "a refusal doesn't say who left the project"
        [notice] = [n for n in notes.sent if "permissions for project ENG" in n["title"]]
        assert "keeps the access it last read, even for someone since removed" in notice["message"]

        store.sync_points.clear()
        await run_full_sync(connector, db)
        assert acl_summary(db.record_group_permissions["10000"]) == before, "kept through a full sync's unlink"

        stub_site(jira, search)
        jira.on("GET", f"{API}/permissionscheme/7/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "parameter": "devs"}}]})
        await connector.run_sync()
        assert [(p.entity_type, p.external_id) for p in db.record_group_permissions["10000"]] == [
            (EntityType.GROUP, "devs")], "the real access, removals included"

    async def test_a_forbidden_scheme_with_no_owner_email_keeps_the_project_acl(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        connector, notes = await make_connector(db, store)
        await connector.run_sync()
        before = acl_summary(db.record_group_permissions["10000"])

        connector.creator_email = None
        jira.on("GET", f"{API}/project/ENG/permissionscheme", json_response({"errorMessages": ["no"]}, status=403))
        await connector.run_sync()
        assert any("permissions for project ENG" in t for t in notes.titles())

        assert acl_summary(db.record_group_permissions["10000"]) == before, "a 403 doesn't mean no one can see the project"

    async def test_application_roles_forbidden_grants_only_the_configuring_user(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        jira.on("GET", f"{API}/applicationrole", json_response({}, status=403))
        # Product access is unknown, so only accounts linked before stay linked: bob, whom the scheme names.
        db.cached_app_users = [AppUser(app_name="JIRA DATA CENTER", connector_id=CONNECTOR_ID, source_user_id="bob-key",
                                       email="bob@example.com", full_name="Bob")]
        connector, notes = await make_connector(db, store)

        await connector.run_sync()

        (acl,) = db.record_group_permissions.values()
        users = {p.email for p in acl if p.entity_type == EntityType.USER}
        assert users == {"bob@example.com", "owner@example.com"}
        assert not any(p.external_id == "jira-software-users" for p in acl)
        assert not any(p.entity_type == EntityType.ORG for p in acl), "never widen to the whole org"
        assert any("admin permission" in t for t in notes.titles())

    async def test_application_roles_forbidden_keep_the_stored_access_until_they_are_read_again(
        self, jira, db, store, search, caplog
    ) -> None:
        stub_site(jira, search)
        connector, notes = await make_connector(db, store)
        token = bind_run_stats(SyncRunStats())
        try:
            await connector.run_sync()
            before = acl_summary(db.record_group_permissions["10000"])
            assert any(external_id == "jira-software-users" for _, _, external_id, _ in before)
            assert unread_parts() == 0

            jira.on("GET", f"{API}/applicationrole", json_response({"errorMessages": ["no"]}, status=403))
            caplog.clear()
            await connector.run_sync()
            assert unread_parts() == 1, "the run ends partial, not succeeded"
        finally:
            reset_run_stats(token)
        assert acl_summary(db.record_group_permissions["10000"]) == before, "a 403 doesn't mean the role has no groups"
        warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING
                    and ("application role" in r.getMessage() or "stored access" in r.getMessage())]
        assert len(warnings) == 1, warnings
        logged_line(caplog.records, logging.WARNING, "application role", "keep their stored groups")
        [notice] = [n for n in notes.sent if "application roles" in n["title"]]
        assert "finish only in part" in notice["message"]
        assert "even a group since taken off the project" in notice["message"]

        store.sync_points.clear()
        await run_full_sync(connector, db)
        assert acl_summary(db.record_group_permissions["10000"]) == before, "the role's group survives a full sync's unlink"

        # Readable again, and meanwhile the project lost every other holder.
        jira.on("GET", f"{API}/applicationrole", json_response([{"key": "jira-software", "groups": ["devs"]}]))
        jira.on("GET", f"{API}/permissionscheme/7/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "applicationRole", "parameter": "jira-software"}}]})
        await connector.run_sync()
        assert [(p.entity_type, p.external_id) for p in db.record_group_permissions["10000"]] == [
            (EntityType.GROUP, "devs")], "the real access, removals included"

    @pytest.mark.parametrize(("holder", "parts"), [
        pytest.param({"type": "applicationRole", "parameter": "jira-software"}, 1, id="named role"),
        pytest.param({"type": "applicationRole"}, 1, id="any logged-in user"),
        pytest.param({"type": "group", "parameter": "devs"}, 0, id="no role"),
    ])
    async def test_a_run_that_could_not_read_the_roles_a_project_names_ends_partial(
        self, jira, db, store, search, holder, parts
    ) -> None:
        stub_site(jira, search)
        jira.on("GET", f"{API}/permissionscheme/7/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": holder}]})
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        before = acl_summary(db.record_group_permissions["10000"])
        jira.on("GET", f"{API}/applicationrole", json_response({"errorMessages": ["busy"]}, status=503))
        token = bind_run_stats(SyncRunStats())
        try:
            await connector.run_sync()
            assert unread_parts() == parts
        finally:
            reset_run_stats(token)
        assert acl_summary(db.record_group_permissions["10000"]) == before

    @pytest.mark.parametrize(("holder", "org_stays"), [
        pytest.param({"type": "applicationRole", "parameter": "jira-software"}, False, id="named role"),
        pytest.param({"type": "applicationRole"}, True, id="any logged-in user"),
    ])
    async def test_what_was_read_still_applies_while_application_roles_are_forbidden(
        self, jira, db, store, search, holder, org_stays
    ) -> None:
        """Bob is taken off the project and goes. An organisation grant left from an earlier version goes too, unless
        the project still names any logged-in user."""
        stub_site(jira, search)
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        db.record_group_permissions["10000"].append(
            Permission(entity_type=EntityType.ORG, external_id="all_licensed_users", type=PermissionType.READ))
        jira.on("GET", f"{API}/applicationrole", json_response({"errorMessages": ["no"]}, status=403))
        jira.on("GET", f"{API}/permissionscheme/7/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": holder}]})

        await connector.run_sync()

        assert {(p.entity_type, p.external_id) for p in db.record_group_permissions["10000"]} == {
            (EntityType.GROUP, "devs"), (EntityType.GROUP, "jira-software-users"),
            *([(EntityType.ORG, "all_licensed_users")] if org_stays else [])}

    @pytest.mark.parametrize("status", [403, 503])
    async def test_a_project_stored_only_for_the_organisation_keeps_it_until_the_roles_are_read(
        self, jira, db, store, search, status
    ) -> None:
        """The first syncs after an upgrade, with the application roles refused or failing."""
        stub_site(jira, search)
        jira.on("GET", f"{API}/permissionscheme/7/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "applicationRole"}}]})
        roles = json_response([{"key": "jira-software", "groups": ["jira-software-users"]}])
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        db.record_group_permissions["10000"] = [
            Permission(entity_type=EntityType.ORG, external_id="all_licensed_users", type=PermissionType.READ)]

        jira.on("GET", f"{API}/applicationrole", json_response({"errorMessages": ["no"]}, status=status))
        token = bind_run_stats(SyncRunStats())
        try:
            await connector.run_sync()
            assert status != 403 or unread_parts() == 1, "the run ends partial"
        finally:
            reset_run_stats(token)
        await run_full_sync(connector, db)
        assert [p.entity_type for p in db.record_group_permissions["10000"]] == [EntityType.ORG]

        jira.on("GET", f"{API}/applicationrole", roles)
        await connector.run_sync()
        assert [(p.entity_type, p.external_id) for p in db.record_group_permissions["10000"]] == [
            (EntityType.GROUP, "jira-software-users")], "a readable role list removes it"

    @pytest.mark.parametrize("stored", [True, False])
    async def test_refused_application_roles_never_add_an_organisation_grant(
        self, jira, db, store, search, stored
    ) -> None:
        stub_site(jira, search)
        jira.on("GET", f"{API}/permissionscheme/7/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "applicationRole"}}]})
        connector, _ = await make_connector(db, store)
        if stored:
            await connector.run_sync()
        jira.on("GET", f"{API}/applicationrole", json_response({"errorMessages": ["no"]}, status=403))
        await connector.run_sync()
        await connector.run_sync()
        assert [p.entity_type for p in db.record_group_permissions["10000"]] == [
            EntityType.GROUP if stored else EntityType.USER]

    async def test_a_project_that_stops_naming_any_logged_in_user_loses_the_organisation_grant_while_roles_are_refused(
        self, jira, db, store, search
    ) -> None:
        stub_site(jira, search)
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        db.record_group_permissions["10000"] = [
            Permission(entity_type=EntityType.ORG, external_id="all_licensed_users", type=PermissionType.READ)]
        jira.on("GET", f"{API}/applicationrole", json_response({"errorMessages": ["no"]}, status=403))
        jira.on("GET", f"{API}/permissionscheme/7/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "parameter": "devs"}}]})

        await connector.run_sync()

        assert [(p.entity_type, p.external_id) for p in db.record_group_permissions["10000"]] == [
            (EntityType.GROUP, "devs")]

    @pytest.mark.parametrize("role_first", [True, False])
    async def test_a_grant_that_names_the_configuring_user_is_kept_while_application_roles_are_forbidden(
        self, jira, db, store, search, role_first
    ) -> None:
        """Their username is their address, as the stand-in grant for a refused role list is noted."""
        stub_site(jira, search)
        jira.on("GET", f"{API}/user/list", json_response({"values": [
            user("alice-key", "alice", "alice@example.com"), user("bob-key", "bob@example.com", "bob@example.com")],
            "isLast": True}))
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        db.record_group_permissions["10000"] = [
            Permission(entity_type=EntityType.GROUP, external_id="jira-software-users", type=PermissionType.READ)]
        connector.creator_email = "bob@example.com"
        holders = [{"type": "applicationRole", "parameter": "jira-software"}, {"type": "user", "parameter": "bob@example.com"}]
        jira.on("GET", f"{API}/applicationrole", json_response({"errorMessages": ["no"]}, status=403))
        jira.on("GET", f"{API}/permissionscheme/7/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": h} for h in (holders if role_first else holders[::-1])]})

        await connector.run_sync()

        assert {(p.entity_type, p.email or p.external_id) for p in db.record_group_permissions["10000"]} == {
            (EntityType.USER, "bob@example.com"), (EntityType.GROUP, "jira-software-users")}

    async def test_the_creators_grant_does_not_stand_for_the_connected_accounts_while_roles_are_refused(
        self, jira, db, store, search
    ) -> None:
        """Alice is the connected account, Bob set the connector up: his own grant is no reason to drop hers."""
        stub_site(jira, search)
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        connector.creator_email, connector._own_key = "bob@example.com", "alice-key"
        connector._stored_app_users = [AppUser(app_name="JIRA DATA CENTER", connector_id=CONNECTOR_ID,
                                               source_user_id="alice-key", email="alice@example.com", full_name="Alice")]
        db.record_group_permissions["10000"] = [
            Permission(entity_type=EntityType.USER, email="alice@example.com", type=PermissionType.READ)]
        project = SimpleNamespace(external_group_id="10000", short_name="ENG")
        read = [Permission(entity_type=EntityType.USER, email="bob@example.com", type=PermissionType.READ)]

        kept = await connector._with_stored_groups(project, read)

        assert {p.email for p in kept} == {"alice@example.com", "bob@example.com"}

        # Bob's stored grant is kept as his own, never under Alice's id, which would move it to her.
        db.record_group_permissions["10000"] = [
            Permission(entity_type=EntityType.USER, email="bob@example.com", type=PermissionType.READ)]
        assert [(p.email, p.external_id) for p in await connector._with_stored_groups(project, [])] == [("bob@example.com", None)]

        # Nor when no address of Alice's is known, and under his own id once that is.
        connector._stored_app_users, connector._own_email = [], None
        assert [(p.email, p.external_id) for p in await connector._with_stored_groups(project, [])] == [("bob@example.com", None)]
        connector._stored_app_users = [AppUser(app_name="JIRA DATA CENTER", connector_id=CONNECTOR_ID,
                                               source_user_id="bob-key", email="bob@example.com", full_name="Bob")]
        assert [(p.email, p.external_id) for p in await connector._with_stored_groups(project, [])] == [("bob@example.com", "bob-key")]

        # The creator is the connected account itself, not linked yet: Jira's answer about it says whose address it is.
        connector._stored_app_users, connector._own_key, connector._own_email = [], "bob-key", "Bob@example.com"
        assert [(p.email, p.external_id) for p in await connector._with_stored_groups(project, [])] == [("bob@example.com", "bob-key")]

    @pytest.mark.parametrize("unread", ["user list", "handover"])
    async def test_forbidden_application_roles_with_something_else_unread_change_no_grant(
        self, jira, db, store, search, monkeypatch, unread
    ) -> None:
        stub_site(jira, search)
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        before = acl_summary(db.record_group_permissions["10000"])
        jira.on("GET", f"{API}/applicationrole", json_response({"errorMessages": ["no"]}, status=403))
        jira.on("GET", f"{API}/permissionscheme/7/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "applicationRole", "parameter": "jira-software"}},
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "user", "parameter": "zed-key"}}]})
        if unread == "user list":
            monkeypatch.setattr(connector, "_directory_read_complete", lambda: False)
        else:
            monkeypatch.setattr(connector, "_names_unproven_handover", lambda *keys: "zed-key" in keys)

        await connector.run_sync()

        assert acl_summary(db.record_group_permissions["10000"]) == before

    async def test_application_roles_forbidden_with_no_owner_email_keeps_the_project_acl(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        before = acl_summary(db.record_group_permissions["10000"])
        assert any(external_id == "jira-software-users" for _, _, external_id, _ in before)

        connector.creator_email = None
        jira.on("GET", f"{API}/applicationrole", json_response({"errorMessages": ["no"]}, status=403))
        await connector.run_sync()
        assert acl_summary(db.record_group_permissions["10000"]) == before, "a 403 doesn't mean the role has no groups"

        store.sync_points.clear()
        await run_full_sync(connector, db)
        assert acl_summary(db.record_group_permissions["10000"]) == before, "the role's group survives a full sync's unlink"

    async def test_an_unreadable_group_list_skips_role_sync(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        before = sorted(m.email for m in db.app_roles["ENG_10002"])
        assert "alice@example.com" in before, "alice is in the role only through the devs group"
        role_reads = len(jira.calls("GET", f"{API}/project/ENG/role"))

        jira.on("GET", f"{API}/groups/picker", json_response({"errorMessages": ["busy"]}, status=503))
        await connector.run_sync()

        assert sorted(m.email for m in db.app_roles["ENG_10002"]) == before
        assert len(jira.calls("GET", f"{API}/project/ENG/role")) == role_reads, "roles are not synced this run"

    @staticmethod
    def _stub_more_roles(jira, reviewer: str) -> None:
        """Adds a role made only of the jira-software-users group and a role made only of one user."""
        jira.on("GET", f"{API}/project/ENG/role", {
            "Developers": f"{BASE}{API}/project/ENG/role/10002",
            "Testers": f"{BASE}{API}/project/ENG/role/10004",
            "Reviewers": f"{BASE}{API}/project/ENG/role/10005",
        })
        jira.on("GET", f"{API}/project/ENG/role/10004", {"name": "Testers", "actors": [
            {"type": "atlassian-group-role-actor", "name": "jira-software-users"},
        ]})
        jira.on("GET", f"{API}/project/ENG/role/10005", {"name": "Reviewers", "actors": [
            {"type": "atlassian-user-role-actor", "name": reviewer},
        ]})

    async def test_a_group_list_cut_off_at_the_picker_limit_holds_back_only_the_roles_that_need_a_missing_group(
        self, jira, db, store, search
    ) -> None:
        stub_site(jira, search)
        self._stub_more_roles(jira, reviewer="alice")
        connector, notes = await make_connector(db, store)
        await connector.run_sync()
        developers_before = sorted(m.email for m in db.app_roles["ENG_10002"])
        assert "alice@example.com" in developers_before, "alice is in the role only through the devs group"
        devs_before = sorted(m.email for m in db.groups_saved["devs"])
        assert len(db.app_roles["ENG_10004"]) == len(LICENSED)
        assert [m.email for m in db.app_roles["ENG_10005"]] == ["alice@example.com"]

        jira.on("GET", f"{API}/groups/picker", {"groups": [{"name": "jira-software-users"}], "total": 2})

        def members(request: httpx.Request) -> httpx.Response:
            assert AtlassianApiStub.query(request)["groupname"] == "jira-software-users"
            return json_response({"values": [{"key": "bob-key"}, {"key": "carol-key"}], "isLast": True})

        jira.on("GET", f"{API}/group/member", members)
        self._stub_more_roles(jira, reviewer="bob")
        await connector.run_sync()

        assert sorted(m.email for m in db.groups_saved["jira-software-users"]) == ["bob@example.com", "carol@example.com"], (
            "the group the picker returned is saved with its new members"
        )
        assert sorted(m.email for m in db.groups_saved["devs"]) == devs_before, "the group past the limit is left as stored"
        assert sorted(m.email for m in db.app_roles["ENG_10004"]) == ["bob@example.com", "carol@example.com"], (
            "a role made only of a returned group is updated"
        )
        assert [m.email for m in db.app_roles["ENG_10005"]] == ["bob@example.com"], "a role of users only is updated"
        assert sorted(m.email for m in db.app_roles["ENG_10002"]) == developers_before, (
            "a role that includes the group past the limit keeps its stored members"
        )
        assert not any("couldn't sync project roles" in t for t in notes.titles()), (
            "a group past the limit is not reported as a role-sync failure"
        )

    async def test_a_cut_off_group_list_that_normalises_to_no_groups_keeps_the_roles_that_need_a_group(
        self, jira, db, store, search
    ) -> None:
        stub_site(jira, search)
        connector, notes = await make_connector(db, store)
        await connector.run_sync()
        before = sorted(m.email for m in db.app_roles["ENG_10002"])
        assert "alice@example.com" in before

        jira.on("GET", f"{API}/groups/picker", {"groups": [{"html": "a row without a name"}], "total": 2})
        await connector.run_sync()

        assert sorted(m.email for m in db.app_roles["ENG_10002"]) == before
        assert not any("couldn't sync project roles" in t for t in notes.titles())

    async def test_a_group_list_of_unexpected_shape_keeps_the_roles(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        before = sorted(m.email for m in db.app_roles["ENG_10002"])

        jira.on("GET", f"{API}/groups/picker", json_response(["devs", "jira-software-users"]))
        await connector.run_sync()

        assert sorted(m.email for m in db.app_roles["ENG_10002"]) == before

    async def test_a_group_that_fails_to_process_keeps_the_roles_that_include_it(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        before = sorted(m.email for m in db.app_roles["ENG_10002"])
        devs_before = sorted(m.email for m in db.groups_saved["devs"])

        def members(request: httpx.Request) -> httpx.Response:
            if AtlassianApiStub.query(request)["groupname"] == "devs":
                return json_response({"values": [{"key": ["not", "a", "key"]}], "isLast": True})
            return json_response({"values": [{"key": "bob-key"}], "isLast": True})

        jira.on("GET", f"{API}/group/member", members)
        await connector.run_sync()

        assert sorted(m.email for m in db.app_roles["ENG_10002"]) == before
        assert sorted(m.email for m in db.groups_saved["devs"]) == devs_before, "the group is not saved again"

    async def test_a_group_missing_from_the_list_does_not_hold_back_the_role(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        jira.on("GET", f"{API}/project/ENG/role/10002", {"name": "Developers", "actors": [
            {"type": "atlassian-group-role-actor", "name": "devs"},
            {"type": "atlassian-group-role-actor", "name": "retired-team"},
        ]})
        connector, _ = await make_connector(db, store)

        await connector.run_sync()

        assert "alice@example.com" in {m.email for m in db.app_roles["ENG_10002"]}

    async def test_a_failed_role_keeps_the_others_and_warns(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        jira.on("GET", f"{API}/project/ENG/role", {
            "Developers": f"{BASE}{API}/project/ENG/role/10002",
            "Testers": f"{BASE}{API}/project/ENG/role/10004",
        })
        jira.on("GET", f"{API}/project/ENG/role/10004", json_response({}, status=500))
        connector, notes = await make_connector(db, store)

        await connector.run_sync()

        assert "ENG_10002" in db.app_roles
        assert "ENG_10004" not in db.app_roles, "a role that could not be read keeps its previous members"
        assert any("couldn't sync project roles" in t for t in notes.titles())


class TestProductAccess:
    """Jira treats an account without application access (no group of any application role) as
    anonymous: its groups, roles and its name on a scheme give it nothing."""

    @staticmethod
    def _stub_members(jira: AtlassianApiStub, licensed: tuple[str, ...], *, product_status: int = 200) -> None:
        def members(request: httpx.Request) -> httpx.Response:
            if AtlassianApiStub.query(request)["groupname"] == "jira-software-users":
                if product_status != 200:
                    return json_response({"errorMessages": ["busy"]}, status=product_status)
                return json_response({"values": [{"key": k} for k in licensed], "isLast": True})
            return json_response({"values": [{"key": k} for k in ("alice-key", "carol-key", "dave-key")], "isLast": True})

        jira.on("GET", f"{API}/group/member", members)

    @staticmethod
    def _grant_dave_by_name(jira: AtlassianApiStub) -> None:
        jira.on("GET", f"{API}/permissionscheme/7/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "parameter": "devs"}},
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "projectRole", "parameter": "10002"}},
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "user", "parameter": "dave-key", "user": {
                "key": "dave-key", "name": "dave", "emailAddress": "dave@example.com", "active": True}}},
        ]})

    @staticmethod
    def _dave_reaches(db: JiraRecordsDb) -> list[str]:
        how = [f"group {g}" for g, ms in db.groups_saved.items() if any(m.email == "dave@example.com" for m in ms)]
        how += [f"role {r}" for r, ms in db.app_roles.items() if any(m.email == "dave@example.com" for m in ms)]
        how += [f"grant {p.external_id}" for p in db.record_group_permissions["10000"] if p.email == "dave@example.com"]
        return how

    async def test_an_account_without_product_access_gets_no_link_group_role_or_grant(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        self._stub_members(jira, ("alice-key", "bob-key", "carol-key"))
        self._grant_dave_by_name(jira)
        connector, _ = await make_connector(db, store)

        await connector.run_sync()

        assert "dave@example.com" not in {u.email for u in db.app_users}
        assert self._dave_reaches(db) == []
        assert {m.email for m in db.groups_saved["devs"]} == {"alice@example.com", "carol@example.com"}

    async def test_the_user_link_step_leaves_out_an_account_without_product_access(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        self._stub_members(jira, ("alice-key", "bob-key", "carol-key"))
        connector, _ = await make_connector(db, store)

        await connector._link_users_and_groups()

        assert {u.email for u in db.app_users} == {"alice@example.com", "bob@example.com", "carol@example.com"}
        assert "dave@example.com" not in {m.email for m in db.groups_saved["devs"]}

    async def test_an_account_that_loses_product_access_is_withdrawn_and_one_that_regains_it_is_linked(
        self, jira, db, store, search
    ) -> None:
        stub_site(jira, search)
        self._stub_members(jira, LICENSED)
        self._grant_dave_by_name(jira)
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        assert self._dave_reaches(db), "dave has product access, so his group, role and grant reach him"
        db.cached_app_users = list(db.app_users)

        self._stub_members(jira, ("alice-key", "bob-key", "carol-key"))  # also how a deactivated account looks
        await connector.run_sync()

        assert [u.email for u in db.withdrawn_users] == ["dave@example.com"]
        assert self._dave_reaches(db) == []

        db.cached_app_users = [u for u in db.cached_app_users if u.email != "dave@example.com"]
        db.app_users.clear()
        self._stub_members(jira, LICENSED)
        await connector.run_sync()

        assert "dave@example.com" in {u.email for u in db.app_users}
        assert self._dave_reaches(db)

    async def test_a_stored_account_sharing_a_licensed_accounts_email_keeps_the_link(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        self._stub_members(jira, LICENSED)
        db.cached_app_users = [AppUser(app_name="JIRA DATA CENTER", connector_id=CONNECTOR_ID, source_user_id="old-bob-key",
                                       email="bob@example.com", full_name="Bob")]
        connector, _ = await make_connector(db, store)

        await connector.run_sync()

        assert db.withdrawn_users == []
        assert db.stripped_nodes == [db.cached_app_users[0].id], "the link stays; the old account's grants go"

    @pytest.mark.parametrize(
        "pages",
        [
            pytest.param([{"errorMessages": []}], id="first page with no values"),
            pytest.param(["not a page"], id="first page not an object"),
            pytest.param([{"values": [{"key": "alice-key"}], "isLast": False}, {"values": None, "isLast": True}],
                         id="later page with no list of values"),
        ],
    )
    async def test_a_product_group_page_that_is_not_a_page_links_no_one_new(
        self, jira, db, store, search, pages
    ) -> None:
        """Read as the end of the members, it would make the members read so far everyone with product access."""
        stub_site(jira, search)

        def members(request: httpx.Request) -> httpx.Response:
            q = AtlassianApiStub.query(request)
            if q["groupname"] == "jira-software-users":
                return json_response(pages[int(q.get("startAt", "0")) and 1])
            return json_response({"values": [{"key": "alice-key"}], "isLast": True})

        jira.on("GET", f"{API}/group/member", members)
        db.cached_app_users = [AppUser(app_name="JIRA DATA CENTER", connector_id=CONNECTOR_ID, source_user_id="bob-key",
                                       email="bob@example.com", full_name="Bob")]
        connector, _ = await make_connector(db, store)

        await connector.run_sync()

        assert {u.email for u in db.app_users} == {"bob@example.com"}, "the stored link stays; no one new is linked"
        assert db.withdrawn_users == []

    async def test_an_empty_product_group_gives_no_account_product_access(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        self._stub_members(jira, ())
        db.cached_app_users = [AppUser(app_name="JIRA DATA CENTER", connector_id=CONNECTOR_ID, source_user_id="bob-key",
                                       email="bob@example.com", full_name="Bob")]
        connector, _ = await make_connector(db, store)

        await connector.run_sync()

        assert db.app_users == [] and [u.email for u in db.withdrawn_users] == ["bob@example.com"]

    @pytest.mark.parametrize("unread", ["roles busy", "roles refused", "roles not found", "product group",
                                        "a role without a group list"])
    async def test_product_access_that_cannot_be_read_links_no_one_new(self, jira, db, store, search, unread) -> None:
        """Unknown is not no access, so the stored links stay, but neither is it access: an account not linked
        (one withdrawn earlier included) is linked only by a read that shows it has product access. The
        connector's own account can use Jira, so it is linked."""
        stub_site(jira, search)
        self._stub_members(jira, ("alice-key",), product_status=503 if unread == "product group" else 200)
        roles = {"roles busy": json_response({"errorMessages": ["busy"]}, status=503),
                 "roles refused": json_response({}, status=403), "roles not found": json_response({}, status=404),
                 "a role without a group list": json_response([{"key": "jira-software", "name": "Jira Software"}])}
        if unread in roles:
            jira.on("GET", f"{API}/applicationrole", roles[unread])
        jira.on("GET", f"{API}/myself", {"key": "carol-key", "name": "carol", "emailAddress": "carol@example.com"})
        db.cached_app_users = [AppUser(app_name="JIRA DATA CENTER", connector_id=CONNECTOR_ID, source_user_id="bob-key",
                                       email="bob@example.com", full_name="Bob")]
        connector, _ = await make_connector(db, store)

        await connector.run_sync()

        assert {u.email for u in db.app_users} == {"bob@example.com", "carol@example.com"}
        assert db.withdrawn_users == []
        assert {m.email for m in db.groups_saved["devs"]} <= {"bob@example.com", "carol@example.com"}

    @pytest.mark.parametrize(
        "groups",
        [pytest.param([None], id="null"), pytest.param([""], id="empty name"), pytest.param(["  "], id="blank name"),
         pytest.param([{"name": "jira-software-users"}], id="an object"), pytest.param([7], id="a number"),
         pytest.param(["jira-software-users", None], id="one good one bad")],
    )
    async def test_a_role_with_a_group_entry_that_is_not_a_group_name_leaves_product_access_unknown(
        self, jira, db, store, search, groups,
    ) -> None:
        """Dropping the entry would leave a role that looks read in full with fewer groups, or none."""
        stub_site(jira, search)
        jira.on("GET", f"{API}/applicationrole", json_response([{"key": "jira-software", "groups": groups}]))
        db.cached_app_users = [AppUser(app_name="JIRA DATA CENTER", connector_id=CONNECTOR_ID, source_user_id="bob-key",
                                       email="bob@example.com", full_name="Bob")]
        connector, _ = await make_connector(db, store)

        await connector.run_sync()

        assert {u.email for u in db.app_users} == {"bob@example.com"} and db.withdrawn_users == []

    @pytest.mark.parametrize(
        "row",
        [pytest.param({"displayName": "Bob"}, id="no key or name"), pytest.param({"key": ""}, id="an empty key"),
         pytest.param("bob-key", id="not an object")],
    )
    async def test_a_product_group_member_row_without_an_identifier_leaves_product_access_unknown(
        self, jira, db, store, search, row,
    ) -> None:
        """Skipping the row would leave a member list read in full without that member."""
        stub_site(jira, search)

        def members(request: httpx.Request) -> httpx.Response:
            if AtlassianApiStub.query(request)["groupname"] == "jira-software-users":
                return json_response({"values": [{"key": "alice-key"}, row], "isLast": True})
            return json_response({"values": [{"key": "alice-key"}], "isLast": True})

        jira.on("GET", f"{API}/group/member", members)
        db.cached_app_users = [AppUser(app_name="JIRA DATA CENTER", connector_id=CONNECTOR_ID, source_user_id="bob-key",
                                       email="bob@example.com", full_name="Bob")]
        connector, _ = await make_connector(db, store)

        await connector.run_sync()

        assert {u.email for u in db.app_users} == {"bob@example.com"} and db.withdrawn_users == []

    async def test_a_failed_read_of_the_linked_accounts_fails_the_sync_and_changes_no_access(
        self, jira, db, store, search,
    ) -> None:
        """Read as no accounts, it would link no one while product access is unknown, and save every group empty."""
        stub_site(jira, search)
        jira.on("GET", f"{API}/applicationrole", json_response({"errorMessages": ["busy"]}, status=503))

        async def linked(connector_id: str, *, raise_on_error: bool = False) -> list[AppUser]:
            if raise_on_error:
                raise RuntimeError("graph unavailable")
            return []  # what the store answers on a failed read without raise_on_error

        db.get_all_app_users = linked
        connector, _ = await make_connector(db, store)

        with pytest.raises(RuntimeError, match="graph unavailable"):
            await connector.run_sync()

        assert db.app_users == [] and db.groups_saved == {} and db.withdrawn_users == []

    async def test_the_groups_of_a_role_marked_not_defined_give_no_product_access(self, jira, db, store, search) -> None:
        """`defined` has no description in the Data Center REST API (ApplicationRoleBean,
        https://developer.atlassian.com/server/jira/platform/rest/v11002/api-group-applicationrole/), so a role
        marked `defined: false` is not taken to grant anything."""
        stub_site(jira, search)
        jira.on("GET", f"{API}/applicationrole", json_response([
            {"key": "jira-software", "groups": ["jira-software-users"], "defined": True},
            {"key": "jira-core", "groups": ["jira-core-users"], "defined": False},
        ]))

        def members(request: httpx.Request) -> httpx.Response:
            name = AtlassianApiStub.query(request)["groupname"]
            keys = {"jira-software-users": ["alice-key", "bob-key", "carol-key"], "jira-core-users": ["dave-key"]}.get(
                name, ["alice-key"])
            return json_response({"values": [{"key": k} for k in keys], "isLast": True})

        jira.on("GET", f"{API}/group/member", members)
        connector, _ = await make_connector(db, store)

        await connector.run_sync()

        assert {u.email for u in db.app_users} == {"alice@example.com", "bob@example.com", "carol@example.com"}

    async def test_roles_all_marked_not_defined_leave_product_access_unknown(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        jira.on("GET", f"{API}/applicationrole", json_response([
            {"key": "jira-software", "groups": ["jira-software-users"], "defined": False}]))
        db.cached_app_users = [AppUser(app_name="JIRA DATA CENTER", connector_id=CONNECTOR_ID, source_user_id="bob-key",
                                       email="bob@example.com", full_name="Bob")]
        connector, _ = await make_connector(db, store)

        await connector.run_sync()

        assert {u.email for u in db.app_users} == {"bob@example.com"} and db.withdrawn_users == []

    async def test_the_user_list_is_read_with_its_documented_parameters_only(self, jira, db, store, search) -> None:
        """GET /rest/api/2/user/list takes `cursor` and `maxResults` only (Jira DC REST 10.3 and 11.2,
        https://developer.atlassian.com/server/jira/platform/rest/v11002/api-group-user/); the connector keeps the
        active users itself."""
        stub_site(jira, search)
        connector, _ = await make_connector(db, store)

        await connector.run_sync()

        calls = jira.calls("GET", f"{API}/user/list")
        assert calls and all(set(c.url.params) <= {"cursor", "maxResults"} for c in calls)

    async def test_roles_read_in_full_with_no_groups_give_no_account_product_access(self, jira, db, store, search) -> None:
        """Only an administrator can read the roles, so the answer is the whole picture: access comes only through
        a role's groups, and no role has one."""
        stub_site(jira, search)
        jira.on("GET", f"{API}/applicationrole", json_response([{"key": "jira-software", "groups": []},
                                                                 {"key": "jira-core", "groups": []}]))
        db.cached_app_users = [AppUser(app_name="JIRA DATA CENTER", connector_id=CONNECTOR_ID, source_user_id="bob-key",
                                       email="bob@example.com", full_name="Bob")]
        connector, _ = await make_connector(db, store)

        await connector.run_sync()

        assert db.app_users == [] and [u.email for u in db.withdrawn_users] == ["bob@example.com"]


class TestCreatorWhileRolesAreRefused:
    """Dave set the connector up, which signs in as Alice; Jira refuses it the role list in the very first sync."""

    @staticmethod
    async def _first_sync(
        jira: AtlassianApiStub, db: JiraRecordsDb, store: FakeCheckpointStore, search: IssueSearch, answer: object,
        *, project_role: Optional[str] = "jira-software", creator: str = "dave@example.com",
    ) -> JiraDataCenterConnector:
        stub_site(jira, search)
        jira.on("GET", f"{API}/myself", user("alice-key", "alice", "alice@example.com"))
        jira.on("GET", f"{API}/applicationrole", json_response({"errorMessages": ["no"]}, status=403))
        jira.on("GET", f"{API}/user", answer)
        holder = {"type": "applicationRole", **({"parameter": project_role} if project_role else {})}
        jira.on("GET", f"{API}/permissionscheme/7/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": holder}]})
        connector, _ = await make_connector(db, store)
        connector.creator_email = creator
        await connector.run_sync()
        return connector

    @staticmethod
    def _holds(*roles: str) -> dict[str, Any]:
        return {**user("dave-key", "dave", None),
                "applicationRoles": {"size": len(roles), "items": [{"key": r, "name": r} for r in roles]}}

    @staticmethod
    def _granted(db: JiraRecordsDb) -> set[tuple[str, Optional[str]]]:
        return {(p.email, p.external_id) for p in db.record_group_permissions["10000"] if p.entity_type == EntityType.USER}

    @pytest.mark.parametrize("project_role", ["jira-software", None])
    async def test_an_account_jira_shows_with_the_role_is_linked_and_granted(
        self, jira, db, store, search, project_role
    ) -> None:
        connector = await self._first_sync(
            jira, db, store, search, self._holds("jira-software"), project_role=project_role)

        assert {u.email for u in db.app_users} == {"alice@example.com", "dave@example.com"}, "no one else"
        assert self._granted(db) == {("alice@example.com", "alice-key"), ("dave@example.com", "dave-key")}
        [asked] = jira.calls("GET", f"{API}/user")
        assert AtlassianApiStub.query(asked) == {"key": "dave-key", "expand": "applicationRoles"}

        await connector.run_sync()
        assert self._granted(db) == {("alice@example.com", "alice-key"), ("dave@example.com", "dave-key")}

    async def test_a_role_the_project_does_not_name_opens_nothing(self, jira, db, store, search) -> None:
        connector = await self._first_sync(
            jira, db, store, search, self._holds("jira-software"), project_role="jira-servicedesk")
        assert self._granted(db) == {("alice@example.com", "alice-key")}

        # Written by an earlier version, when the grant opened nothing because Dave was not linked.
        db.record_group_permissions["10000"].append(
            Permission(entity_type=EntityType.USER, email="dave@example.com", type=PermissionType.READ))
        await connector.run_sync()
        assert self._granted(db) == {("alice@example.com", "alice-key")}

    @pytest.mark.parametrize("answer", [
        json_response({"errorMessages": ["no"]}, status=403),
        json_response({"errorMessages": ["gone"]}, status=404),
        user("dave-key", "dave", None),
        {**user("dave-key", "dave", None), "applicationRoles": {"size": 1, "items": []}},
        {**user("someone-else", "dave", None), "applicationRoles": {"size": 1, "items": [{"key": "jira-software"}]}},
        {**user("dave-key", "dave", None), "active": False,
         "applicationRoles": {"size": 1, "items": [{"key": "jira-software"}]}},
        {**user("dave-key", "dave", None), "applicationRoles": {"size": 2, "items": [{"key": "jira-software"}, None]}},
        {**user("dave-key", "dave", None), "applicationRoles": {"size": 1, "items": [{"name": "Jira Software"}]}},
        {**user("dave-key", "dave", None), "applicationRoles": {"size": 1, "items": [{"key": []}]}},
    ], ids=["refused", "missing", "not said", "none shown", "another account", "inactive", "unreadable role", "unnamed role", "role key of another type"])
    async def test_without_a_clear_answer_no_one_new_is_linked(self, jira, db, store, search, answer) -> None:
        await self._first_sync(jira, db, store, search, answer)
        assert {u.email for u in db.app_users} == {"alice@example.com"}

    async def test_the_connected_account_and_an_unlisted_creator_are_not_asked_about(self, jira, db, store, search) -> None:
        for creator in ("alice@example.com", "nobody@example.com"):
            await self._first_sync(jira, db, store, search, self._holds("jira-software"), creator=creator)
        assert jira.calls("GET", f"{API}/user") == []


class TestVersions:
    """Behaviour per Jira Data Center version, each checked against that version's REST specification
    (developer.atlassian.com/server/jira/platform/rest/v<NNNNN>/): the oldest supported (10.2), the 10.3 LTS before
    and after /user/list was added (10.3.13), a middle release without it (10.5) and the newest (11.3)."""

    @staticmethod
    def _searchable_directory(jira: AtlassianApiStub) -> None:
        """/user/search with username "." lists the directory, as on these versions."""
        everyone = [user("alice-key", "alice", "alice@example.com"), user("bob-key", "bob", "bob@example.com"),
                    user("carol-key", "carol", "carol@example.com")]
        jira.on("GET", f"{API}/user/search", lambda request: json_response(
            everyone if AtlassianApiStub.query(request).get("username") == "." else []))

    @pytest.mark.parametrize(
        ("version", "supported", "user_list"),
        [
            pytest.param((10, 2, 1), True, False, id="10.2 oldest supported"),
            pytest.param((10, 3, 12), True, False, id="10.3 before the user list"),
            pytest.param((10, 3, 13), True, True, id="10.3 with the user list"),
            pytest.param((10, 5, 1), True, False, id="10.5 middle"),
            pytest.param((11, 0, 1), True, True, id="11.0"),
            pytest.param((11, 3, 13), True, True, id="11.3 newest"),
            pytest.param((9, 12, 20), False, False, id="9.12 out of support"),
            pytest.param((11, 4, 0), False, True, id="a release not checked yet"),
            pytest.param(None, False, True, id="unknown"),
        ],
    )
    def test_the_rest_profile_of_each_version(self, version, supported, user_list) -> None:
        from app.connectors.sources.atlassian.jira_data_center.connector import (
            dc_rest_profile,
        )

        assert dc_rest_profile(version) == (supported, user_list)

    @pytest.mark.parametrize(
        ("server_info", "lists"),
        [
            pytest.param({"version": "10.2.1", "versionNumbers": [10, 2, 1]}, False, id="10.2"),
            pytest.param({"version": "10.5.1", "versionNumbers": [10, 5, 1]}, False, id="10.5"),
            pytest.param({"version": "10.3.13", "versionNumbers": [10, 3, 13]}, True, id="10.3.13"),
            pytest.param({"version": "11.3.13"}, True, id="11.3 from the version text"),
        ],
    )
    async def test_the_user_list_is_read_only_where_its_version_documents_it(
        self, jira, db, store, search, server_info, lists,
    ) -> None:
        stub_site(jira, search)
        self._searchable_directory(jira)
        jira.on("GET", f"{API}/serverInfo", server_info)
        connector, _ = await make_connector(db, store)

        await connector.run_sync()

        assert bool(jira.calls("GET", f"{API}/user/list")) is lists
        assert "alice@example.com" in {u.email for u in db.app_users}

    @pytest.mark.parametrize(
        "server_info",
        [
            pytest.param(json_response({"version": "9.12.20", "versionNumbers": [9, 12, 20]}), id="9.12"),
            pytest.param(json_response({"version": "12.0.0", "versionNumbers": [12, 0, 0]}), id="a later release"),
            pytest.param(json_response({"errorMessages": ["busy"]}, status=503), id="unreadable"),
            pytest.param(json_response({"version": "next"}), id="no version number"),
        ],
    )
    async def test_an_unsupported_or_unknown_version_links_no_one_new_and_withdraws_no_one(
        self, jira, db, store, search, server_info,
    ) -> None:
        stub_site(jira, search)
        self._searchable_directory(jira)
        jira.on("GET", f"{API}/serverInfo", server_info)
        db.cached_app_users = [AppUser(app_name="JIRA DATA CENTER", connector_id=CONNECTOR_ID, source_user_id="bob-key",
                                       email="bob@example.com", full_name="Bob")]
        connector, _ = await make_connector(db, store)

        await connector.run_sync()

        assert {u.email for u in db.app_users} == {"bob@example.com"} and db.withdrawn_users == []


class TestUserDirectoryFallbacks:
    async def test_older_jira_without_user_list_pages_through_user_search(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        jira.on("GET", f"{API}/user/list", json_response({}, status=404))
        page1 = [user(f"u{i}-key", f"u{i}", f"u{i}@corp.example") for i in range(49)] + [user("alice-key", "alice", "alice@example.com")]

        def directory(request: httpx.Request) -> httpx.Response:
            q = AtlassianApiStub.query(request)
            if q.get("username") != ".":
                return json_response([])
            return json_response(page1 if q.get("startAt") == "0" else [user("bob-key", "bob", "bob@example.com")])

        jira.on("GET", f"{API}/user/search", directory)
        connector, _ = await make_connector(db, store)

        users = await connector._fetch_users()

        assert {"alice@example.com", "bob@example.com"} <= {u.email for u in users}

    async def test_forbidden_user_list_warns_and_still_resolves_by_email(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        jira.on("GET", f"{API}/user/list", json_response({}, status=403))
        connector, notes = await make_connector(db, store)

        users = await connector._fetch_users()

        assert {u.email for u in users} == {"dave@example.com"}
        assert any("couldn't list users" in t for t in notes.titles())

    @pytest.mark.parametrize(
        ("payload", "expected_keys", "expected_cursor"),
        [
            ([{"key": "a"}, "junk"], ["a"], None),
            ({"users": [{"key": "a"}], "nextCursor": "c1"}, ["a"], "c1"),
            ({"values": [{"key": "a"}], "nextPage": f"{BASE}{API}/user/list?cursor=c2"}, ["a"], "c2"),
            ({"values": [], "nextPage": "c3"}, [], "c3"),
            ({"values": [{"key": "a"}], "nextCursor": "c4", "isLast": True}, ["a"], None),
        ],
    )
    def test_user_list_page_shapes(self, payload, expected_keys, expected_cursor) -> None:
        assert _parse_jira_dc_user_list_page(payload) is not None
        users, cursor = _parse_jira_dc_user_list_page(payload)
        assert [u["key"] for u in users] == expected_keys
        assert cursor == expected_cursor

    def test_a_row_that_is_not_a_user_leaves_whoever_it_was_unknown(self) -> None:
        """The row is dropped and the read goes on, but it may be anyone: a listing that read it never shows an
        address it does not hold as absent."""
        from types import SimpleNamespace

        from app.connectors.core.base.connector.source_user_listing import Presence

        assert _non_user_rows([{"key": "a"}, "junk", None]) == 2
        assert _non_user_rows({"values": [{"key": "a"}, 7]}) == 1
        assert _non_user_rows({"users": [{"key": "a"}]}) == 0
        state = SimpleNamespace(
            _user_bulk_incomplete=False, _user_bulk_forbidden=False, _user_read_unfinished=False,
            _user_list_end_unsaid=False, _user_list_rows_dropped=0,
        )
        rows = [{"key": "a", "emailAddress": "a@example.com"}]
        assert JiraDataCenterConnector._listing_of(state, rows, {}).presence("x@example.com") is Presence.ABSENT
        state._user_list_rows_dropped = 1
        listing = JiraDataCenterConnector._listing_of(state, rows, {})
        assert listing.presence("x@example.com") is Presence.UNKNOWN
        assert listing.presence("a@example.com") is Presence.PRESENT


class TestDeletions:
    async def _synced(self, jira, db, store, search) -> tuple[JiraDataCenterConnector, Notifications]:
        stub_site(jira, search)
        search.add("ENG", 0, [
            issue("1001", "ENG-1", ts(1)),
            issue("1002", "ENG-2", ts(2), attachments=[attachment("201", "spec.pdf", "application/pdf")]),
            issue("1003", "ENG-3", ts(3)),
        ])
        connector, notes = await make_connector(db, store)
        await connector.run_sync()
        search.pages.clear()
        return connector, notes

    async def test_issues_deleted_in_jira_are_removed_with_their_attachments(self, jira, db, store, search) -> None:
        connector, _ = await self._synced(jira, db, store, search)
        audit_pages = [
            {"entities": [{"affectedObjects": [{"type": "ISSUE", "name": "ENG-2"}]}], "pagingInfo": {"lastPage": False, "nextPageOffset": 1}},
            {"entities": [{"affectedObjects": [{"type": "ISSUE", "name": "ENG-3"}]}], "pagingInfo": {"lastPage": True}},
        ]
        jira.on("GET", "/rest/auditing/1.0/events", audit_pages)
        jira.on("GET", f"{API}/issue/ENG-2", json_response({"errorMessages": ["Issue Does Not Exist"]}, status=404))
        jira.on("GET", f"{API}/issue/ENG-3", {"id": "1003", "key": "ENG-3"})

        await connector.run_sync()

        assert "1002" not in db.records
        assert "attachment_201" not in db.records
        assert {"1001", "1003"} <= set(db.records), "an issue that still exists (moved, not deleted) is kept"
        offsets = [AtlassianApiStub.query(r).get("offset") for r in jira.calls("GET", "/rest/auditing/1.0/events")]
        assert offsets == ["0", "1"]
        assert store.values_for("issues_audit_deletions")

    async def test_an_issue_already_in_our_trash_is_removed_when_jira_deletes_it(self, jira, db, store, search) -> None:
        connector, _ = await self._synced(jira, db, store, search)
        db.records["1002"].is_deleted = True
        jira.on("GET", "/rest/auditing/1.0/events", {
            "entities": [{"affectedObjects": [{"type": "ISSUE", "name": "ENG-2"}]}], "pagingInfo": {"lastPage": True},
        })
        jira.on("GET", f"{API}/issue/ENG-2", json_response({"errorMessages": ["Issue Does Not Exist"]}, status=404))

        await connector.run_sync()

        assert "1002" not in db.records, "the delete must take an issue that is in the trash"
        assert "attachment_201" not in db.records

    async def _synced_with_audit_checkpoint(self, jira, db, store, search, monkeypatch) -> tuple[JiraDataCenterConnector, dict[str, Any]]:
        """Sync twice so the connector itself writes an audit checkpoint, then pin later clock readings."""
        connector, _ = await self._synced(jira, db, store, search)
        jira.on("GET", "/rest/auditing/1.0/events", {"entities": [], "pagingInfo": {"lastPage": True}})
        await connector.run_sync()
        saved = dict(store.values_for("issues_audit_deletions") or {})
        assert saved.get("last_sync_time"), "a clean audit pass writes the checkpoint"
        later = saved["last_sync_time"] + 3_600_000
        monkeypatch.setattr(
            "app.connectors.sources.atlassian.jira_data_center.connector.get_epoch_timestamp_in_ms", lambda: later
        )
        return connector, saved

    async def test_audit_log_without_admin_rights_warns_the_owner(self, jira, db, store, search) -> None:
        connector, notes = await self._synced(jira, db, store, search)
        jira.on("GET", "/rest/auditing/1.0/events", json_response({}, status=403))

        await connector.run_sync()

        assert "1002" in db.records
        assert any("audit log permission" in t for t in notes.titles())

    async def test_a_failed_audit_read_does_not_skip_past_those_deletions(self, jira, db, store, search, monkeypatch) -> None:
        connector, before = await self._synced_with_audit_checkpoint(jira, db, store, search, monkeypatch)
        jira.on("GET", "/rest/auditing/1.0/events", json_response({}, status=500))

        await connector.run_sync()

        assert store.values_for("issues_audit_deletions") == before

    async def test_a_forbidden_audit_read_does_not_skip_past_those_deletions(self, jira, db, store, search, monkeypatch) -> None:
        connector, before = await self._synced_with_audit_checkpoint(jira, db, store, search, monkeypatch)
        jira.on("GET", "/rest/auditing/1.0/events", json_response({}, status=403))

        await connector.run_sync()

        assert store.values_for("issues_audit_deletions") == before


class TestPlaceholderAncestors:
    async def test_out_of_scope_parent_stub_is_filled_in_from_jira(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        stub = TicketRecord(
            id="stub-1", org_id="org-1", external_record_id="900", record_name="", record_type=RecordType.TICKET,
            origin="CONNECTOR", connector_name="JIRA DATA CENTER", connector_id=CONNECTOR_ID,
            external_record_group_id="10000", version=0, is_placeholder=True, mime_type="text/plain",
        )
        db.records["900"] = stub
        jira.on("POST", f"{API}/search", lambda r: json_response({"errorMessages": ["bad id"]}, status=400)
                if "id in" in json.loads(r.content)["jql"] else search(r))
        jira.on("GET", f"{API}/issue/900", issue("900", "ENG-900", ts(5)))
        connector, _ = await make_connector(db, store)

        await connector.run_sync()

        filled = db.records["900"]
        assert filled.id == "stub-1"
        assert filled.record_name == "[ENG-900] Summary of ENG-900"
        assert filled.is_placeholder is True
        assert filled.weburl == f"{BASE}/browse/ENG-900"


class TestStreaming:
    async def test_issue_is_streamed_with_images_inlined_and_every_comment(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        rendered = (
            '<p>See <span class="image-wrap"><a href="/secure/attachment/200/diagram.png">'
            '<img src="/secure/attachment/200/diagram.png"></a></span>'
            ' and <img src="/secure/attachment/202/broken.png">'
            ' <img class="rendericon" src="/images/icons/link.png"></p>'
        )
        jira.on("GET", f"{API}/issue/1001", {
            "id": "1001", "key": "ENG-1",
            "fields": {
                "summary": "Crash on save",
                "attachment": [attachment("200"), attachment("202", "broken.png"), attachment("203", "log.txt", "text/plain")],
                "comment": {"comments": [{"id": "c1", "author": {"displayName": "Bob"}}], "total": 2},
                "project": {"id": "10000"},
            },
            "renderedFields": {"description": rendered, "comment": {"comments": [
                {"id": "c1", "body": '<p>first, see <a href="/secure/attachment/203/log.txt">log</a></p>'},
            ]}},
        })
        jira.on("GET", f"{API}/issue/1001/comment", {"comments": [{"id": "c2", "author": {"displayName": "Carol"}, "renderedBody": "<p>second</p>"}]})
        jira.on("GET", "/secure/attachment/200/diagram.png", httpx.Response(200, content=b"PNGDATA"))
        jira.on("GET", "/secure/attachment/202/broken.png", httpx.Response(500, content=b"err"))
        connector, _ = await make_connector(db, store)
        record = TicketRecord(
            id="t-1", org_id="org-1", external_record_id="1001", record_name="[ENG-1] Crash on save", record_type=RecordType.TICKET,
            origin="CONNECTOR", connector_name="JIRA DATA CENTER", connector_id=CONNECTOR_ID, external_record_group_id="10000",
            version=0, mime_type="text/plain", weburl=f"{BASE}/browse/ENG-1",
        )

        response = await connector.stream_record(record)
        body = b"".join([chunk async for chunk in response.body_iterator])
        container = json.loads(body)

        groups = container["block_groups"]
        description = groups[0]["data"]
        assert f"data:image/png;base64,{base64.b64encode(b'PNGDATA').decode()}" in description
        assert 'alt="Image_1"' in description
        assert "image-wrap" not in description.split("broken.png")[0], "the inlined image is unwrapped"
        assert "/secure/attachment/202/broken.png" in description, "a failed image leaves the link, not a broken issue"
        assert "rendericon" not in description
        comments = [g for g in groups if g.get("sub_type") == "comment"]
        assert [c["source_group_id"] for c in comments] == ["c1", "c2"], "comments past the embedded page are fetched"
        assert comments[0]["children_records"][0]["child_name"] == "log.txt"
        assert {"attachment_200", "attachment_202", "attachment_203"} <= set(db.records), "attachments added since sync are recorded"
        image_call = jira.calls("GET", "/secure/attachment/200/diagram.png")[0]
        assert image_call.headers["Authorization"] == f"Bearer {FAKE_PAT}"

    async def test_attachment_download_and_missing_attachment(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        jira.on("GET", "/secure/attachment/300/report.pdf", httpx.Response(200, content=b"%PDF-1"))
        jira.on("GET", "/secure/attachment/301/gone.pdf", httpx.Response(404, content=b"missing"))
        connector, _ = await make_connector(db, store)

        def file_record(aid: str, name: str) -> FileRecord:
            return FileRecord(
                id=f"f-{aid}", org_id="org-1", external_record_id=f"attachment_{aid}", record_name=name, record_type=RecordType.FILE,
                origin="CONNECTOR", connector_name="JIRA DATA CENTER", connector_id=CONNECTOR_ID, version=0,
                mime_type="application/pdf", is_file=True, parent_external_record_id="1001",
            )

        response = await connector.stream_record(file_record("300", "report.pdf"))
        body = b"".join([chunk async for chunk in response.body_iterator])
        assert body == b"%PDF-1"

        with pytest.raises(HTTPException) as err:
            await connector.stream_record(file_record("301", "gone.pdf"))
        assert err.value.status_code == 404

    async def test_placeholder_records_cannot_be_opened(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        connector, _ = await make_connector(db, store)
        stub = TicketRecord(
            id="s", org_id="org-1", external_record_id="900", record_name="", record_type=RecordType.TICKET, origin="CONNECTOR",
            connector_name="JIRA DATA CENTER", connector_id=CONNECTOR_ID, version=0, is_placeholder=True, mime_type="text/plain",
        )
        with pytest.raises(HTTPException):
            await connector.stream_record(stub)


class TestReindex:
    async def test_changed_issue_is_rewritten_and_removed_attachment_is_just_reindexed(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        connector, _ = await make_connector(db, store)
        ticket = TicketRecord(
            id="t-1", org_id="org-1", external_record_id="1001", record_name="[ENG-1] old", record_type=RecordType.TICKET,
            origin="CONNECTOR", connector_name="JIRA DATA CENTER", connector_id=CONNECTOR_ID, external_record_group_id="10000",
            version=2, mime_type="text/plain", source_updated_at=connector._parse_jira_timestamp(ts(1)),
        )
        db.records["1001"] = ticket
        gone = FileRecord(
            id="f-1", org_id="org-1", external_record_id="attachment_250", record_name="old.png", record_type=RecordType.FILE,
            origin="CONNECTOR", connector_name="JIRA DATA CENTER", connector_id=CONNECTOR_ID, version=0, mime_type="image/png",
            is_file=True, parent_external_record_id="1001",
        )
        changed = FileRecord(
            id="f-2", org_id="org-1", external_record_id="attachment_200", record_name="diagram.png", record_type=RecordType.FILE,
            origin="CONNECTOR", connector_name="JIRA DATA CENTER", connector_id=CONNECTOR_ID, version=0, mime_type="image/png",
            is_file=True, parent_external_record_id="1001", source_updated_at=1,
        )
        jira.on("GET", f"{API}/issue/1001", issue("1001", "ENG-1", ts(6), attachments=[attachment("200")]))

        await connector.reindex_records([ticket, gone, changed])

        rewritten = {r.external_record_id: r for batch in db.record_batches for r in batch}
        assert rewritten["1001"].id == "t-1" and rewritten["1001"].version == 3
        assert rewritten["attachment_200"].id == "f-2" and rewritten["attachment_200"].version == 1
        assert rewritten["attachment_200"].parent_node_id == "t-1"
        assert [r.id for r in db.reindexed] == ["f-1"]


class TestHierarchyLinks:
    async def test_epic_and_parent_links_resolve_once_and_missing_targets_leave_no_parent(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        jira.on("GET", f"{API}/field", json_response([
            "junk",
            {"name": "no id"},
            {"id": EPIC_FIELD, "name": "Epic Link"},
            {"id": "customfield_10200", "name": "Parent Link", "schema": {"custom": "x"}},
        ]))
        jira.on("GET", f"{API}/issue/ENG-404", json_response({"errorMessages": ["gone"]}, status=404))
        jira.on("GET", f"{API}/issue/ENG-500", json_response({}, status=500))
        jira.on("GET", f"{API}/issue/INIT-1", {"id": "5001", "key": "INIT-1"})
        # A parent in another project is read for its level before the issue is filed under it.
        jira.on("GET", f"{API}/issue/5001", {"id": "5001", "key": "INIT-1", "fields": {
            "project": {"id": "20000", "key": "INIT"}, "security": None}})
        with_parent_link = issue("1005", "ENG-5", ts(4))
        with_parent_link["fields"]["customfield_10200"] = {"data": {"key": "INIT-1"}}
        search.add("ENG", 0, [
            issue("1003", "ENG-3", ts(1), epic="ENG-1"),
            issue("1004", "ENG-4", ts(2), epic={"key": "ENG-1"}),
            issue("1006", "ENG-6", ts(3), epic="ENG-404"),
            issue("1007", "ENG-7", ts(3), epic="ENG-500"),
            with_parent_link,
        ])
        connector, _ = await make_connector(db, store)

        await connector.run_sync()

        synced = tickets(db)
        assert synced["1003"].parent_external_record_id == synced["1004"].parent_external_record_id == "1001"
        assert len(jira.calls("GET", f"{API}/issue/ENG-1")) == 1, "the epic key is looked up once per project"
        assert synced["1005"].parent_external_record_id == "5001"
        assert synced["1006"].parent_external_record_id is None
        assert synced["1007"].parent_external_record_id is None

    async def test_filters_become_jql_date_bounds(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        day = 86_400_000
        now = time.time() * 1000
        filters = {"sync": {"values": {
            "modified": {"operator": "is_between", "type": "datetime", "value": {"start": int(now - 10 * day), "end": int(now - day)}},
            "created": {"operator": "is_between", "type": "datetime", "value": {"start": int(now - 20 * day), "end": int(now - 2 * day)}},
        }}}
        connector, _ = await make_connector(db, store, filters=filters)

        await connector.run_sync()

        jql = search.jql[0]
        for clause in ("updated >= -", "updated <= -", "created >= -", "created <= -"):
            assert clause in jql, jql


class TestRoleActors:
    async def test_every_actor_shape_resolves_to_a_synced_user(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        jira.on("GET", f"{API}/project/ENG/role/10002", {"name": "Developers", "actors": [
            {"type": "atlassian-user-role-actor", "actorUser": "not-a-dict", "key": "alice-key"},
            {"type": "atlassian-user-role-actor", "name": "Bob"},
            {"type": "atlassian-user-role-actor", "actorUser": {"key": "nobody"}},
            {"type": "atlassian-group-role-actor", "name": "grp-1"},
        ]})
        connector, _ = await make_connector(db, store)
        connector._dc_name_to_source_id = {"bob": "bob-key"}
        users = [
            AppUser(app_name="JIRA DATA CENTER", connector_id=CONNECTOR_ID, source_user_id=k, org_id="org-1", email=e, full_name=k)
            for k, e in (("alice-key", "alice@example.com"), ("bob-key", "bob@example.com"), ("carol-key", "carol@example.com"))
        ]

        await connector._sync_project_roles(["ENG"], users, {"grp-1": [users[2]]})

        assert {m.email for m in db.app_roles["ENG_10002"]} == {"alice@example.com", "bob@example.com", "carol@example.com"}

    async def test_an_actor_never_resolves_through_an_email_another_account_shares(
        self, jira, db, store, search,
    ) -> None:
        """Bob has no product access and shares Alice's email: his role must not make Alice a member."""
        stub_site(jira, search)
        jira.on("GET", f"{API}/project/ENG/role/10002", {"name": "Developers", "actors": [
            {"type": "atlassian-user-role-actor", "name": "bob", "actorUser": {"emailAddress": "shared@example.com"}},
        ]})
        connector, _ = await make_connector(db, store)
        connector._dc_name_to_source_id = {"bob": "bob-key", "alice": "alice-key"}
        alice = AppUser(app_name="JIRA DATA CENTER", connector_id=CONNECTOR_ID, source_user_id="alice-key",
                        org_id="org-1", email="shared@example.com", full_name="Alice")

        await connector._sync_project_roles(["ENG"], [alice], {})

        assert db.app_roles["ENG_10002"] == []

    async def test_a_username_resolves_to_its_own_account_not_to_a_key_equal_to_it(
        self, jira, db, store, search,
    ) -> None:
        """A renamed account keeps its first username as its key; a new account may now hold that username."""
        stub_site(jira, search)
        jira.on("GET", f"{API}/project/ENG/role/10002", {"name": "Developers", "actors": [
            {"type": "atlassian-user-role-actor", "name": "alice"},
        ]})
        connector, _ = await make_connector(db, store)
        connector._dc_name_to_source_id = {"alice": "JIRAUSER10100", "alice.smith": "alice"}
        renamed = AppUser(app_name="JIRA DATA CENTER", connector_id=CONNECTOR_ID, source_user_id="alice",
                          org_id="org-1", email="alice.smith@example.com", full_name="Alice Smith")

        await connector._sync_project_roles(["ENG"], [renamed], {})

        assert db.app_roles["ENG_10002"] == []

    @pytest.mark.parametrize("actor", [
        {"type": "atlassian-user-role-actor", "name": "alice"},
        {"type": "atlassian-user-role-actor", "actorUser": {"name": "alice"}},
    ], ids=["name", "actorUser-name"])
    async def test_a_username_the_user_list_did_not_show_is_never_taken_for_a_key(
        self, jira, db, store, search, actor: dict,
    ) -> None:
        """A user list cut short (the search fallback stops at 100 on Jira 10+) did not show "alice": the synced account
        whose key is "alice" (a renamed account keeps its first username as its key) is not that person."""
        stub_site(jira, search)
        jira.on("GET", f"{API}/project/ENG/role/10002", {"name": "Developers", "actors": [actor]})
        connector, _ = await make_connector(db, store)
        connector._dc_name_to_source_id = {"alice.smith": "alice"}
        renamed = AppUser(app_name="JIRA DATA CENTER", connector_id=CONNECTOR_ID, source_user_id="alice",
                          org_id="org-1", email="alice.smith@example.com", full_name="Alice Smith")

        await connector._sync_project_roles(["ENG"], [renamed], {})

        assert db.app_roles["ENG_10002"] == []

    async def test_unreadable_role_list_is_reported_not_fatal(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        jira.on("GET", f"{API}/project/ENG/role", httpx.Response(200, content=b"not json"))
        connector, notes = await make_connector(db, store)

        await connector._sync_project_roles(["ENG"], [])

        assert db.app_roles == {}
        assert any("couldn't sync project roles" in t for t in notes.titles())


class TestGroupMemberPaging:
    async def test_members_on_later_pages_are_read_when_jira_says_more_follow(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        pages = {
            "0": {"values": [{"key": "alice-key"}], "isLast": False},
            "1": {"values": [{"key": "carol-key"}], "isLast": True},
        }

        def members(request: httpx.Request) -> httpx.Response:
            q = AtlassianApiStub.query(request)
            if q["groupname"] != "devs":
                return json_response({"values": [{"key": k} for k in LICENSED], "isLast": True})
            return json_response(pages[q.get("startAt", "0")])

        jira.on("GET", f"{API}/group/member", members)
        connector, _ = await make_connector(db, store)

        await connector.run_sync()

        devs_calls = [r for r in jira.calls("GET", f"{API}/group/member") if AtlassianApiStub.query(r)["groupname"] == "devs"]
        assert [AtlassianApiStub.query(r).get("startAt") for r in devs_calls] == ["0", "1"]
        assert sorted(m.email for m in db.groups_saved["devs"]) == ["alice@example.com", "carol@example.com"]

    async def test_a_group_that_disappears_part_way_through_its_members_ends_up_empty(self, jira, db, store, search) -> None:
        stub_site(jira, search)

        def members(request: httpx.Request) -> httpx.Response:
            q = AtlassianApiStub.query(request)
            if q["groupname"] != "devs":
                return json_response({"values": [], "isLast": True})
            if q.get("startAt", "0") == "0":
                return json_response({"values": [{"key": "alice-key"}], "isLast": False})
            return json_response({"errorMessages": ["no group"]}, status=404)

        jira.on("GET", f"{API}/group/member", members)
        connector, _ = await make_connector(db, store)

        await connector.run_sync()

        assert db.groups_saved["devs"] == [], "a deleted group keeps no members"


class TestDirectoryEdgeCases:
    async def test_group_members_as_plain_list_and_short_pages(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        connector, _ = await make_connector(db, store)

        connector._dc_name_to_source_id = {"b": "b-key"}  # a member named by username is the account the user list gave it
        jira.on("GET", f"{API}/group/member", json_response([{"key": "a"}, {"name": "b"}]))
        assert await connector._fetch_group_members("g", "g") == ["a", "b-key"]

        jira.on("GET", f"{API}/group/member", json_response("odd"))
        assert await connector._fetch_group_members("g", "g") is None, "a body that is not a page leaves the members unknown"
        jira.on("GET", f"{API}/group/member", json_response({"values": [], "isLast": True}))
        assert await connector._fetch_group_members("g", "g") == []
        assert await connector._fetch_group_members("g", "") == []

    async def test_user_list_errors(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        connector, _ = await make_connector(db, store)

        jira.on("GET", f"{API}/user/list", json_response({"errorMessages": ["boom"]}, status=500))
        with pytest.raises(Exception, match="Failed to fetch users via /user/list"):
            await connector._fetch_users_via_list()

        jira.on("GET", f"{API}/user/list", httpx.Response(200, content=b"<html>"))
        assert await connector._fetch_users_via_list() == []

        jira.on("GET", f"{API}/user/list", {"values": []})
        assert await connector._fetch_users_via_list() == []

    async def test_reverse_lookup_skips_keyless_and_failing_matches(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        connector, _ = await make_connector(db, store)

        def lookups(request: httpx.Request) -> httpx.Response:
            who = AtlassianApiStub.query(request).get("username")
            if who == "nokey@example.com":
                return json_response([{"emailAddress": "nokey@example.com"}])
            if who == "bad@example.com":
                raise httpx.ConnectError("reset")
            return json_response({"not": "a list"})

        jira.on("GET", f"{API}/user/search", lookups)
        resolved: dict[str, AppUser] = {}
        found = await connector._resolve_private_email_users(
            {"nokey@example.com", "bad@example.com", "other@example.com"}, {"x"}, resolved
        )
        assert found == 0 and resolved == {}

    @pytest.mark.parametrize(
        "response",
        [json_response({}, status=500), json_response({"roles": []}), json_response([{"groups": ["g"]}, "junk", {"key": "empty"}])],
    )
    async def test_application_role_edge_cases_map_to_nothing(self, jira, db, store, search, response) -> None:
        stub_site(jira, search)
        jira.on("GET", f"{API}/applicationrole", response)
        connector, _ = await make_connector(db, store)

        assert await connector._fetch_application_roles_to_groups_mapping() == {}


class TestInlineMedia:
    async def test_media_is_matched_by_id_then_filename_and_failures_return_nothing(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        jira.on("GET", f"{API}/issue/1001", {"fields": {"attachment": [
            {"id": "200", "filename": "diagram-final.png", "mimeType": "image/png"},
            {"id": "201", "filename": "photo.jpg", "mimeType": "image/jpeg"},
            {"id": "", "filename": ""},
        ]}})
        jira.on("GET", f"{API}/issue/1002", {"fields": {"attachment": []}})
        jira.on("GET", f"{API}/issue/1003", json_response({}, status=403))
        jira.on("GET", "/secure/attachment/200/diagram-final.png", httpx.Response(200, content=b"A"))
        jira.on("GET", "/secure/attachment/201/photo.jpg", httpx.Response(200, content=b"B"))
        connector, _ = await make_connector(db, store)

        assert await connector._fetch_media_as_base64("1001", "", "photo.jpg") == "data:image/jpeg;base64,Qg=="
        assert await connector._fetch_media_as_base64("1001", "999", "diagram") == "data:image/png;base64,QQ=="
        assert await connector._fetch_media_as_base64("1002", "200", "x.png") is None
        assert await connector._fetch_media_as_base64("1003", "200", "x.png") is None
        assert len(jira.calls("GET", f"{API}/issue/1001")) == 1, "issue attachments are cached per issue"


class TestPlaceholderChains:
    async def test_stub_chain_is_walked_upwards_through_jql(self, jira, db, store, search) -> None:
        stub_site(jira, search)

        def stub(ext_id: str) -> TicketRecord:
            return TicketRecord(
                id=f"stub-{ext_id}", org_id="org-1", external_record_id=ext_id, record_name="", record_type=RecordType.TICKET,
                origin="CONNECTOR", connector_name="JIRA DATA CENTER", connector_id=CONNECTOR_ID,
                external_record_group_id="10000", version=0, is_placeholder=True, mime_type="text/plain",
            )

        db.records["900"] = stub("900")
        db.records["901"] = stub("901")
        child = issue("900", "ENG-900", ts(5))
        child["fields"]["parent"] = {"id": "901", "key": "ENG-901"}
        by_id = {"900": child, "901": issue("901", "ENG-901", ts(4))}

        def searching(request: httpx.Request) -> httpx.Response:
            jql = json.loads(request.content)["jql"]
            if jql.startswith("id in ("):
                wanted = jql[len("id in ("):].split(")")[0].split(", ")
                return json_response({"issues": [by_id[i] for i in wanted], "total": len(wanted)})
            return search(request)

        jira.on("POST", f"{API}/search", searching)
        connector, _ = await make_connector(db, store)

        await connector.run_sync()

        assert db.records["900"].record_name == "[ENG-900] Summary of ENG-900"
        assert db.records["900"].parent_external_record_id == "901"
        assert db.records["901"].record_name == "[ENG-901] Summary of ENG-901"
        assert all(db.records[k].is_placeholder for k in ("900", "901"))


class TestStreamingErrors:
    async def test_bad_requests_surface_as_clear_http_errors(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        connector, _ = await make_connector(db, store)
        nameless = FileRecord(
            id="f", org_id="org-1", external_record_id="attachment_1", record_name="", record_type=RecordType.FILE,
            origin="CONNECTOR", connector_name="JIRA DATA CENTER", connector_id=CONNECTOR_ID, version=0, mime_type="x", is_file=True,
        )
        with pytest.raises(HTTPException) as err:
            await connector.stream_record(nameless)
        assert err.value.status_code == 400

        jira.on("GET", f"{API}/issue/1001", json_response({}, status=200))
        ticket = TicketRecord(
            id="t", org_id="org-1", external_record_id="1001", record_name="x", record_type=RecordType.TICKET, origin="CONNECTOR",
            connector_name="JIRA DATA CENTER", connector_id=CONNECTOR_ID, version=0, mime_type="text/plain",
        )
        with pytest.raises(HTTPException) as err:
            await connector.stream_record(ticket)
        assert err.value.status_code == 404

        jira.on("GET", f"{API}/issue/1001", json_response({"errorMessages": ["no"]}, status=403))
        with pytest.raises(HTTPException) as err:
            await connector.stream_record(ticket)
        assert err.value.status_code == 403


class TestReindexEdgeCases:
    async def test_attachment_reindex_without_changes_or_with_missing_parent(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        connector, _ = await make_connector(db, store)
        created = connector._parse_jira_timestamp(ts(1, 9))

        def f(ext_id: str, parent: str, updated: Optional[int] = None) -> FileRecord:
            return FileRecord(
                id=f"f-{ext_id}", org_id="org-1", external_record_id=ext_id, record_name="diagram.png", record_type=RecordType.FILE,
                origin="CONNECTOR", connector_name="JIRA DATA CENTER", connector_id=CONNECTOR_ID, version=0, mime_type="image/png",
                is_file=True, parent_external_record_id=parent, source_updated_at=updated,
            )

        jira.on("GET", f"{API}/issue/1001", issue("1001", "ENG-1", attachments=[attachment("200")]))
        jira.on("GET", f"{API}/issue/1404", json_response({}, status=400))
        jira.on("GET", f"{API}/issue/1500", json_response({}, status=500))
        unchanged, bare_id, gone_parent, broken_parent = f("attachment_200", "1001", created), f("200", "1001", created), f("attachment_7", "1404"), f("attachment_8", "1500")

        await connector.reindex_records([unchanged, bare_id, gone_parent, broken_parent])

        assert db.record_batches == []
        assert {r.id for r in db.reindexed} == {"f-attachment_200", "f-200", "f-attachment_7", "f-attachment_8"}



class TestUnfinishedUserRead:
    """A user list that stops part-way must not shrink who can see what.

    Carol is on the second page of ``/user/list``. She is in the devs group, in the
    Developers role by name, she leads ENG and the ENG scheme names her directly.
    """

    FIRST_PAGE = {
        "values": [user("alice-key", "alice", "alice@example.com"), user("bob-key", "bob", "bob@example.com")],
        "nextPage": f"{BASE}{API}/user/list?cursor=abc&maxResults=100",
        "isLast": False,
    }

    @staticmethod
    def _stub_carol_everywhere(jira) -> None:
        jira.on("GET", f"{API}/project", json_response([
            {"id": "10000", "key": "ENG", "name": "Engineering", "lead": {"key": "carol-key", "displayName": "Carol"}},
        ]))
        browse = "BROWSE_PROJECTS"
        jira.on("GET", f"{API}/permissionscheme/7/permission", {"permissions": [
            {"permission": browse, "holder": {"type": "group", "parameter": "devs"}},
            {"permission": browse, "holder": {"type": "user", "parameter": "carol-key"}},
            {"permission": browse, "holder": {"type": "projectLead"}},
        ]})

    def _second_page(self, jira, answer) -> None:
        def user_list(request: httpx.Request) -> httpx.Response:
            if AtlassianApiStub.query(request).get("cursor") == "abc":
                return answer()
            return json_response(self.FIRST_PAGE)

        jira.on("GET", f"{API}/user/list", user_list)

    @staticmethod
    def _access(db: JiraRecordsDb) -> dict[str, Any]:
        return {
            "devs": sorted(m.email for m in db.groups_saved["devs"]),
            "developers": sorted(m.email for m in db.app_roles["ENG_10002"]),
            "lead": [m.email for m in db.app_roles["ENG_projectLead"]],
            "project": acl_summary(db.record_group_permissions["10000"]),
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
        self, jira, db, store, search, answer
    ) -> None:
        stub_site(jira, search)
        self._stub_carol_everywhere(jira)
        search.add("ENG", 0, [issue("1001", "ENG-1")])
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        before = self._access(db)
        assert "carol@example.com" in before["devs"]
        assert "carol@example.com" in before["developers"]
        assert before["lead"] == ["carol@example.com"]
        assert any(email == "carol@example.com" for *_, email in before["project"])

        self._second_page(jira, answer)
        logs = record_logs(connector)
        await connector.run_sync()

        assert self._access(db) == before
        assert any("could not be read in full" in m for m in logged(logs, "warning"))
        assert "1001" in db.records, "issues are still synced"

    @pytest.mark.parametrize("status", [503, 408])
    async def test_a_failed_reverse_lookup_leaves_the_group_unchanged(self, jira, db, store, search, status) -> None:
        stub_site(jira, search)

        def members(request: httpx.Request) -> httpx.Response:
            if AtlassianApiStub.query(request)["groupname"] == "jira-software-users":
                return json_response({"values": [{"key": k} for k in LICENSED], "isLast": True})
            return json_response({"values": [{"key": "alice-key"}, {"key": "dave-key"}], "isLast": True})

        jira.on("GET", f"{API}/group/member", members)
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        assert sorted(m.email for m in db.groups_saved["devs"]) == ["alice@example.com", "dave@example.com"], (
            "dave's email is hidden, so only the lookup by his PipesHub email finds him"
        )

        def lookups(request: httpx.Request) -> httpx.Response:
            if AtlassianApiStub.query(request).get("username") == "dave@example.com":
                return json_response({"errorMessages": ["busy"]}, status=status)
            return json_response([])

        jira.on("GET", f"{API}/user/search", lookups)
        await connector.run_sync()

        assert sorted(m.email for m in db.groups_saved["devs"]) == ["alice@example.com", "dave@example.com"]

    async def test_a_complete_read_that_drops_a_user_removes_them(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        self._stub_carol_everywhere(jira)
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        assert "carol@example.com" in self._access(db)["devs"]

        # Carol leaves Jira: the user list no longer has her, though older answers still name her.
        self._second_page(jira, lambda: json_response({"values": [user("dave-key", "dave", None)], "isLast": True}))
        await connector.run_sync()

        after = self._access(db)
        assert after["devs"] == ["alice@example.com"]
        assert after["developers"] == ["alice@example.com"]
        assert after["lead"] == []
        assert not any(email == "carol@example.com" for *_, email in after["project"])

    async def test_a_user_list_refused_from_the_first_page_fails_closed(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        assert sorted(m.email for m in db.groups_saved["devs"]) == ["alice@example.com", "carol@example.com"]

        # The account cannot list users at all, so no one is kept on stale access.
        jira.on("GET", f"{API}/user/list", json_response({"errorMessages": ["denied"]}, status=403))
        await connector.run_sync()

        assert db.groups_saved["devs"] == []

    @pytest.mark.parametrize(
        ("failing_start", "unfinished"),
        [pytest.param("50", True, id="a later page"), pytest.param("0", False, id="the first page")],
    )
    async def test_older_jira_user_search_refused_part_way_is_unfinished_but_refused_outright_is_not(
        self, jira, db, store, search, failing_start, unfinished
    ) -> None:
        stub_site(jira, search)
        jira.on("GET", f"{API}/user/list", json_response({}, status=404))
        page1 = [user(f"u{i}-key", f"u{i}", f"u{i}@corp.example") for i in range(50)]

        def directory(request: httpx.Request) -> httpx.Response:
            q = AtlassianApiStub.query(request)
            if q.get("username") != ".":
                return json_response([])
            if q.get("startAt") == failing_start:
                return json_response({"errorMessages": ["denied"]}, status=401)
            return json_response(page1)

        jira.on("GET", f"{API}/user/search", directory)
        connector, _ = await make_connector(db, store)

        await connector._fetch_users()

        assert connector._user_read_unfinished is unfinished

    async def test_a_first_sync_with_a_short_user_read_saves_what_was_read(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        self._stub_carol_everywhere(jira)
        self._second_page(jira, lambda: json_response({"errorMessages": ["expired"]}, status=401))
        connector, _ = await make_connector(db, store)

        await connector.run_sync()

        # Nothing was stored before, so holding back would leave everyone without access.
        access = self._access(db)
        assert access["devs"] == ["alice@example.com"]
        assert access["developers"] == ["alice@example.com"]
        assert access["lead"] == []
        assert ("EntityType.GROUP", "PermissionType.READ", "devs", None) in access["project"], (
            "the grants that were read are saved"
        )

    async def test_a_full_sync_whose_prep_deleted_the_grants_saves_what_was_read(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        self._stub_carol_everywhere(jira)
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        assert "carol@example.com" in self._access(db)["devs"]

        # On main, a full sync's prep deletes the sync points and every stored grant before the connector runs.
        store.sync_points.clear()
        db.groups_saved.clear()
        db.user_groups.clear()
        db.app_roles.clear()
        db.record_group_permissions.clear()
        self._second_page(jira, lambda: json_response({"errorMessages": ["expired"]}, status=401))
        await connector.run_sync()

        access = self._access(db)
        assert access["devs"] == ["alice@example.com"]
        assert access["developers"] == ["alice@example.com"]
        assert ("EntityType.GROUP", "PermissionType.READ", "devs", None) in access["project"]

    async def test_a_failed_lookup_after_the_user_list_is_refused_outright_still_fails_closed(
        self, jira, db, store, search
    ) -> None:
        stub_site(jira, search)
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        assert sorted(m.email for m in db.groups_saved["devs"]) == ["alice@example.com", "carol@example.com"]

        jira.on("GET", f"{API}/user/list", json_response({"errorMessages": ["denied"]}, status=403))
        jira.on("GET", f"{API}/user/search", json_response({"errorMessages": ["busy"]}, status=503))
        await connector.run_sync()

        assert db.groups_saved["devs"] == [], "a refused user list is not kept open by a lookup that failed"

    async def test_a_first_sync_cut_short_after_saving_groups_keeps_them_on_a_later_short_read(
        self, jira, db, store, search
    ) -> None:
        stub_site(jira, search)
        self._stub_carol_everywhere(jira)
        jira.on("GET", f"{API}/project", json_response({"errorMessages": ["boom"]}, status=500))
        connector, _ = await make_connector(db, store)
        with pytest.raises(Exception, match="Failed to fetch projects"):
            await connector.run_sync()
        assert sorted(m.email for m in db.groups_saved["devs"]) == ["alice@example.com", "carol@example.com"]
        assert store.values_for("issues_global") is None, "the sync stopped before its checkpoint"

        self._stub_carol_everywhere(jira)
        self._second_page(jira, lambda: json_response({"errorMessages": ["expired"]}, status=401))
        await connector.run_sync()

        assert sorted(m.email for m in db.groups_saved["devs"]) == ["alice@example.com", "carol@example.com"], (
            "groups the first sync saved are kept, though it never wrote a checkpoint"
        )
        assert ("EntityType.GROUP", "PermissionType.READ", "devs", None) in acl_summary(
            db.record_group_permissions["10000"]
        ), "a project it never saved is saved with the grants that were read"

    @pytest.mark.parametrize("payload", ["not json", 5, {"other": 1}, {"values": "x"}, {"users": None}])
    def test_a_user_list_answer_that_is_not_a_page_is_not_read_as_the_last_page(self, payload) -> None:
        assert _parse_jira_dc_user_list_page(payload) is None

    async def test_a_group_list_that_fails_on_the_first_sync_is_saved_from_a_later_short_read(
        self, jira, db, store, search
    ) -> None:
        stub_site(jira, search)
        jira.on("GET", f"{API}/groups/picker", json_response({"errorMessages": ["boom"]}, status=500))
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        assert db.groups_saved == {}, "the group list could not be read, so no group is saved"

        jira.on("GET", f"{API}/groups/picker", {"groups": [{"name": "devs"}, {"name": "jira-software-users"}], "total": 2})
        self._second_page(jira, lambda: json_response({"errorMessages": ["expired"]}, status=401))
        await connector.run_sync()

        assert sorted(m.email for m in db.groups_saved["devs"]) == ["alice@example.com"], (
            "nothing was stored, so the group is saved from the users that were read"
        )

    async def test_a_project_whose_access_was_never_saved_is_saved_from_a_short_read(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        self._stub_carol_everywhere(jira)
        jira.on("GET", f"{API}/project", json_response([
            {"id": "10000", "key": "ENG", "name": "Engineering", "lead": {"key": "carol-key", "displayName": "Carol"}},
            {"id": "20000", "key": "OPS", "name": "Operations"},
        ]))
        jira.on("GET", f"{API}/project/OPS/role", {})
        jira.on("GET", f"{API}/project/OPS/permissionscheme", json_response({"errorMessages": ["oops"]}, status=500))
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        eng_before = acl_summary(db.record_group_permissions["10000"])
        assert "20000" not in db.record_group_permissions, "OPS's scheme could not be read, so nothing is saved"

        jira.on("GET", f"{API}/project/OPS/permissionscheme", {"id": 8})
        jira.on("GET", f"{API}/permissionscheme/8/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "parameter": "devs"}},
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "user", "parameter": "carol-key"}},
        ]})
        self._second_page(jira, lambda: json_response({"errorMessages": ["expired"]}, status=401))
        await connector.run_sync()

        assert acl_summary(db.record_group_permissions["10000"]) == eng_before, "ENG's saved access is kept"
        assert acl_summary(db.record_group_permissions["20000"]) == [
            ("EntityType.GROUP", "PermissionType.READ", "devs", None),
        ], "OPS had nothing stored, so the grants that were read are saved"

    async def test_an_older_jira_user_search_answer_that_is_not_a_page_is_unfinished(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        jira.on("GET", f"{API}/user/list", json_response({}, status=404))
        page1 = [user(f"u{i}-key", f"u{i}", f"u{i}@corp.example") for i in range(50)]

        def directory(request: httpx.Request) -> httpx.Response:
            q = AtlassianApiStub.query(request)
            if q.get("username") != ".":
                return json_response([])
            return json_response(page1 if q.get("startAt") == "0" else {"other": 1})

        jira.on("GET", f"{API}/user/search", directory)
        connector, _ = await make_connector(db, store)

        await connector._fetch_users()

        assert connector._user_read_unfinished is True

    async def test_a_renamed_project_keeps_its_saved_access_on_a_short_read(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        self._stub_carol_everywhere(jira)
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        before = acl_summary(db.record_group_permissions["10000"])
        assert ("EntityType.USER", "PermissionType.READ", "carol-key", "carol@example.com") in before

        # The same project (id 10000) now has the key NEW.
        jira.on("GET", f"{API}/project", json_response([{"id": "10000", "key": "NEW", "name": "Engineering"}]))
        jira.on("GET", f"{API}/project/NEW/permissionscheme", {"id": 7})
        jira.on("GET", f"{API}/project/NEW/role", {})
        self._second_page(jira, lambda: json_response({"errorMessages": ["expired"]}, status=401))
        await connector.run_sync()

        assert acl_summary(db.record_group_permissions["10000"]) == before, (
            "the project is known by its id, so its saved access is kept"
        )

    @pytest.mark.parametrize(
        ("holder", "grant"),
        [
            pytest.param({"type": "projectRole", "parameter": "10002"}, "ENG_10002", id="role"),
            pytest.param({"type": "projectLead"}, "ENG_projectLead", id="lead"),
        ],
    )
    async def test_a_renamed_project_granted_through_a_role_or_its_lead_keeps_its_access_on_a_short_read(
        self, jira, db, store, search, holder, grant
    ) -> None:
        stub_site(jira, search)
        jira.on("GET", f"{API}/permissionscheme/7/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": holder},
        ]})
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        assert [p.external_id for p in db.record_group_permissions["10000"]] == [grant]

        # The same project (id 10000) now has the key NEW; its roles under NEW are not synced on a short read.
        jira.on("GET", f"{API}/project", json_response([
            {"id": "10000", "key": "NEW", "name": "Engineering", "lead": {"key": "alice-key", "displayName": "Alice"}},
        ]))
        jira.on("GET", f"{API}/project/NEW/permissionscheme", {"id": 7})
        jira.on("GET", f"{API}/project/NEW/role", {})
        self._second_page(jira, lambda: json_response({"errorMessages": ["expired"]}, status=401))
        await connector.run_sync()

        assert [p.external_id for p in db.record_group_permissions["10000"]] == [grant], (
            "the access list saved under the old key, whose roles have members, is kept"
        )

    async def test_a_renamed_project_is_saved_under_its_new_key_on_a_complete_read(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        jira.on("GET", f"{API}/permissionscheme/7/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "projectRole", "parameter": "10002"}},
        ]})
        connector, _ = await make_connector(db, store)
        await connector.run_sync()

        jira.on("GET", f"{API}/project", json_response([{"id": "10000", "key": "NEW", "name": "Engineering"}]))
        jira.on("GET", f"{API}/project/NEW/permissionscheme", {"id": 7})
        jira.on("GET", f"{API}/project/NEW/role", {"Developers": f"{BASE}{API}/project/NEW/role/10002"})
        jira.on("GET", f"{API}/project/NEW/role/10002", {"name": "Developers", "actors": [
            {"type": "atlassian-group-role-actor", "name": "devs"},
        ]})
        await connector.run_sync()

        assert [p.external_id for p in db.record_group_permissions["10000"]] == ["NEW_10002"]

    async def test_a_renamed_project_granted_through_groups_a_role_and_its_lead_keeps_its_access_on_a_short_read(
        self, jira, db, store, search
    ) -> None:
        stub_site(jira, search)
        self._stub_carol_everywhere(jira)
        jira.on("GET", f"{API}/permissionscheme/7/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "parameter": "devs"}},
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "projectRole", "parameter": "10002"}},
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "projectLead"}},
        ]})
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        before = acl_summary(db.record_group_permissions["10000"])
        assert sorted(p[2] for p in before) == ["ENG_10002", "ENG_projectLead", "devs"]
        assert [m.email for m in db.app_roles["ENG_projectLead"]] == ["carol@example.com"]

        # The same project (id 10000) now has the key NEW; Carol, its lead, is on the page that fails.
        jira.on("GET", f"{API}/project", json_response([
            {"id": "10000", "key": "NEW", "name": "Engineering", "lead": {"key": "carol-key", "displayName": "Carol"}},
        ]))
        jira.on("GET", f"{API}/project/NEW/permissionscheme", {"id": 7})
        jira.on("GET", f"{API}/project/NEW/role", {"Developers": f"{BASE}{API}/project/NEW/role/10002"})
        self._second_page(jira, lambda: json_response({"errorMessages": ["expired"]}, status=401))
        await connector.run_sync()

        assert acl_summary(db.record_group_permissions["10000"]) == before, (
            "the Developers and project-lead grants under the old key stay"
        )
        assert [m.email for m in db.app_roles["ENG_projectLead"]] == ["carol@example.com"]
        assert "NEW_projectLead" not in db.app_roles, "no empty lead is saved for a project whose access is stored"

    async def test_a_full_sync_after_its_prep_kept_the_grants_keeps_them_on_a_short_read(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        self._stub_carol_everywhere(jira)
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        before = self._access(db)

        # A full sync's prep deletes the sync points but leaves the stored grants in place (#4119).
        store.sync_points.clear()
        self._second_page(jira, lambda: json_response({"errorMessages": ["expired"]}, status=401))
        await connector.run_sync()

        assert self._access(db) == before, "stored members, roles, lead and project access are kept"

    async def test_a_stored_access_read_that_fails_stops_the_sync_before_replacing_anything(
        self, jira, db, store, search
    ) -> None:
        stub_site(jira, search)
        self._stub_carol_everywhere(jira)
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        before = self._access(db)

        db.fail_stored_permission_reads = True
        self._second_page(jira, lambda: json_response({"errorMessages": ["expired"]}, status=401))
        with pytest.raises(StoredAccessReadError):
            await connector.run_sync()

        assert self._access(db) == before, "a failed read is not taken for 'nothing stored'"

    async def test_a_full_sync_with_a_short_read_keeps_what_it_held_after_the_unlink(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        assert "carol@example.com" in self._access(db)["devs"]
        assert "ENG_10002" in [p[2] for p in self._access(db)["project"]]

        # A full sync (#4119): sync points go, stored edges stay, and after the sync returns
        # whatever it did not write is unlinked, unless it reports an incomplete read.
        store.sync_points.clear()
        self._second_page(jira, lambda: json_response({"errorMessages": ["expired"]}, status=401))
        await run_full_sync(connector, db)

        after = self._access(db)
        assert "carol@example.com" in after["devs"], "the held group keeps its stored members"
        assert "carol@example.com" in after["developers"]
        assert "ENG_10002" in [p[2] for p in after["project"]], "the held project keeps its grants"

    async def test_a_complete_full_sync_still_unlinks_what_it_did_not_see(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        connector, _ = await make_connector(db, store)
        await connector.run_sync()

        graph = await run_full_sync(connector, db)

        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()
        assert connector.full_sync_coverage().complete is True
        assert connector.kept_unread_access is False

    async def test_a_full_sync_with_an_unreadable_scheme_keeps_the_project_access_after_the_unlink(
        self, jira, db, store, search
    ) -> None:
        stub_site(jira, search)  # ENG has no issues, so nothing but the kept project marks it seen
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        before = acl_summary(db.record_group_permissions["10000"])

        store.sync_points.clear()
        jira.on("GET", f"{API}/project/ENG/permissionscheme", json_response({"errorMessages": ["oops"]}, status=500))
        await run_full_sync(connector, db)

        assert acl_summary(db.record_group_permissions["10000"]) == before, "the stored grants survive the unlink"

    async def test_a_full_sync_with_a_short_read_still_unlinks_what_is_gone(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        connector, _ = await make_connector(db, store)
        await connector.run_sync()

        store.sync_points.clear()
        self._second_page(jira, lambda: json_response({"errorMessages": ["expired"]}, status=401))
        graph = await run_full_sync(connector, db)

        # What this sync held is noted as seen, so the unlink still runs for what Jira no longer has.
        assert connector.full_sync_coverage().complete is True
        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()

    async def test_a_renamed_project_keeps_its_old_key_roles_through_a_full_sync_unlink(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        jira.on("GET", f"{API}/permissionscheme/7/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "projectRole", "parameter": "10002"}},
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "projectLead"}},
        ]})
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        developers = sorted(m.email for m in db.app_roles["ENG_10002"])
        lead = [m.email for m in db.app_roles["ENG_projectLead"]]
        assert developers and lead

        # The same project (id 10000) now has the key NEW; a full sync (#4119) with a short read.
        jira.on("GET", f"{API}/project", json_response([
            {"id": "10000", "key": "NEW", "name": "Engineering", "lead": {"key": "alice-key", "displayName": "Alice"}},
        ]))
        jira.on("GET", f"{API}/project/NEW/permissionscheme", {"id": 7})
        jira.on("GET", f"{API}/project/NEW/role", {})
        store.sync_points.clear()
        self._second_page(jira, lambda: json_response({"errorMessages": ["expired"]}, status=401))
        await run_full_sync(connector, db)

        assert sorted(p.external_id for p in db.record_group_permissions["10000"]) == ["ENG_10002", "ENG_projectLead"]
        assert sorted(m.email for m in db.app_roles["ENG_10002"]) == developers, "the old-key role keeps its members"
        assert [m.email for m in db.app_roles["ENG_projectLead"]] == lead


class TestFullSyncCoverage:
    """What a full sync (#4119) keeps after a read that failed, and whether it still unlinks.

    A failure that may pass marks the run incomplete, so nothing is unlinked. A lasting
    refusal (403) or the picker limit keeps the stored access and notes it as seen, so the
    unlink still runs for what is really gone. stub_site's ENG scheme grants devs and the
    Developers role (ENG_10002), and Carol is in both.
    """

    @staticmethod
    async def _synced(jira, db, store, search) -> JiraDataCenterConnector:
        stub_site(jira, search)
        search.add("ENG", 0, [issue("1001", "ENG-1")])
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        assert "carol@example.com" in {m.email for m in db.groups_saved["devs"]}
        assert "carol@example.com" in {m.email for m in db.app_roles["ENG_10002"]}
        store.sync_points.clear()  # a full sync's prep
        return connector

    async def test_a_refused_role_list_keeps_the_roles_and_still_unlinks(self, jira, db, store, search) -> None:
        connector = await self._synced(jira, db, store, search)
        before = sorted(m.email for m in db.app_roles["ENG_10002"])

        jira.on("GET", f"{API}/project/ENG/role", json_response({"errorMessages": ["denied"]}, status=403))
        graph = await run_full_sync(connector, db)

        assert connector.full_sync_coverage().complete is True, "a refusal does not make every full sync incomplete"
        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()
        assert sorted(m.email for m in db.app_roles["ENG_10002"]) == before, "the kept role keeps its members"
        assert "ENG_10002" in [p.external_id for p in db.record_group_permissions["10000"]]

    async def test_one_unreadable_role_is_kept_and_the_run_is_incomplete(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        jira.on("GET", f"{API}/project/ENG/role", {
            "Developers": f"{BASE}{API}/project/ENG/role/10002",
            "Testers": f"{BASE}{API}/project/ENG/role/10004",
        })
        jira.on("GET", f"{API}/project/ENG/role/10004", {"name": "Testers", "actors": [
            {"type": "atlassian-user-role-actor", "name": "alice"},
        ]})
        search.add("ENG", 0, [issue("1001", "ENG-1")])
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        assert [m.email for m in db.app_roles["ENG_10004"]] == ["alice@example.com"]

        store.sync_points.clear()
        jira.on("GET", f"{API}/project/ENG/role/10004", json_response({"errorMessages": ["boom"]}, status=500))
        graph = await run_full_sync(connector, db)

        assert connector.full_sync_coverage().complete is False
        graph.unlink_nodes_missed_by_full_sync.assert_not_awaited()
        assert [m.email for m in db.app_roles["ENG_10004"]] == ["alice@example.com"], "the unread role keeps its members"

    async def test_refused_group_members_keep_the_group_and_still_unlink(self, jira, db, store, search) -> None:
        connector = await self._synced(jira, db, store, search)
        before = sorted(m.email for m in db.groups_saved["devs"])

        jira.on("GET", f"{API}/group/member", json_response({"errorMessages": ["denied"]}, status=403))
        graph = await run_full_sync(connector, db)

        assert connector.full_sync_coverage().complete is True
        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()
        assert sorted(m.email for m in db.groups_saved["devs"]) == before, "the kept group keeps its members"

    async def test_a_refused_group_list_keeps_the_groups_projects_name_and_still_unlinks(
        self, jira, db, store, search
    ) -> None:
        connector = await self._synced(jira, db, store, search)
        devs = sorted(m.email for m in db.groups_saved["devs"])
        developers = sorted(m.email for m in db.app_roles["ENG_10002"])

        jira.on("GET", f"{API}/groups/picker", json_response({"errorMessages": ["denied"]}, status=403))
        graph = await run_full_sync(connector, db)

        assert connector.full_sync_coverage().complete is True
        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()
        assert sorted(m.email for m in db.groups_saved["devs"]) == devs, "a group the project grants is kept"
        assert sorted(m.email for m in db.app_roles["ENG_10002"]) == developers, "so is a role it grants"

    @pytest.mark.parametrize(
        "failing", [None, "group listing", "role list", "role list refused", "role list not a mapping", "role with no URL"]
    )
    async def test_a_refused_group_list_keeps_stored_groups_and_roles_no_grant_names(
        self, jira, db, store, search, failing
    ) -> None:
        stub_site(jira, search)
        jira.on("GET", f"{API}/groups/picker", {"groups": [{"name": "devs"}, {"name": "jira-software-users"}, {"name": "qa"}], "total": 3})

        def members(request: httpx.Request) -> httpx.Response:
            name = AtlassianApiStub.query(request)["groupname"]
            keys = {"devs": ["alice-key", "carol-key"], "jira-software-users": list(LICENSED), "qa": ["alice-key"]}[name]
            return json_response({"values": [{"key": k} for k in keys], "isLast": True})

        jira.on("GET", f"{API}/group/member", members)
        jira.on("GET", f"{API}/project/ENG/role", {
            "Developers": f"{BASE}{API}/project/ENG/role/10002",
            "Testers": f"{BASE}{API}/project/ENG/role/10004",
        })
        jira.on("GET", f"{API}/project/ENG/role/10004", {"name": "Testers", "actors": [
            {"type": "atlassian-user-role-actor", "name": "alice"},
        ]})
        search.add("ENG", 0, [issue("1001", "ENG-1")])
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        granted = [p.external_id for p in db.record_group_permissions["10000"]]
        assert "qa" not in granted and "ENG_10004" not in granted, "no grant names qa or Testers"
        developers = sorted(m.email for m in db.app_roles["ENG_10002"])

        store.sync_points.clear()
        db.fail_group_listing = failing == "group listing"
        if failing == "role list":
            jira.on("GET", f"{API}/project/ENG/role", json_response({"errorMessages": ["busy"]}, status=503))
        elif failing == "role list refused":
            jira.on("GET", f"{API}/project/ENG/role", json_response({"errorMessages": ["denied"]}, status=403))
        elif failing == "role list not a mapping":
            jira.on("GET", f"{API}/project/ENG/role", json_response([]))
        elif failing == "role with no URL":
            jira.on("GET", f"{API}/project/ENG/role", {"Developers": f"{BASE}{API}/project/ENG/role/10002", "Testers": None})
        jira.on("GET", f"{API}/groups/picker", json_response({"errorMessages": ["denied"]}, status=403))
        graph = await run_full_sync(connector, db)

        if failing in ("group listing", "role list", "role list not a mapping", "role with no URL"):
            # What could not be listed cannot be kept by name, so nothing is unlinked.
            assert connector.full_sync_coverage().complete is False
            graph.unlink_nodes_missed_by_full_sync.assert_not_awaited()
        else:
            # A refused role list is lasting; a role no grant names gives no one access.
            assert connector.full_sync_coverage().complete is True
            graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()
        assert [m.email for m in db.groups_saved["qa"]] == ["alice@example.com"], "the stored group keeps its members"
        if failing != "role list refused":
            assert [m.email for m in db.app_roles["ENG_10004"]] == ["alice@example.com"], "so does the stored role"
        assert sorted(m.email for m in db.app_roles["ENG_10002"]) == developers
        assert "ENG_10002" in [p.external_id for p in db.record_group_permissions["10000"]]

    async def test_a_refused_group_list_keeps_a_stored_group_this_sync_grants_for_the_first_time(
        self, jira, db, store, search
    ) -> None:
        stub_site(jira, search)
        jira.on("GET", f"{API}/groups/picker", {"groups": [{"name": "devs"}, {"name": "jira-software-users"}, {"name": "qa"}], "total": 3})

        def members(request: httpx.Request) -> httpx.Response:
            name = AtlassianApiStub.query(request)["groupname"]
            keys = {"devs": ["alice-key", "carol-key"], "jira-software-users": list(LICENSED), "qa": ["alice-key"]}[name]
            return json_response({"values": [{"key": k} for k in keys], "isLast": True})

        jira.on("GET", f"{API}/group/member", members)
        search.add("ENG", 0, [issue("1001", "ENG-1")])
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        assert "qa" not in [p.external_id for p in db.record_group_permissions["10000"]]

        # The scheme now grants qa, and the group list is refused.
        store.sync_points.clear()
        jira.on("GET", f"{API}/permissionscheme/7/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "parameter": "devs"}},
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "parameter": "qa"}},
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "projectRole", "parameter": "10002"}},
        ]})
        jira.on("GET", f"{API}/groups/picker", json_response({"errorMessages": ["denied"]}, status=403))
        graph = await run_full_sync(connector, db)

        assert connector.full_sync_coverage().complete is True
        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()
        assert "qa" in [p.external_id for p in db.record_group_permissions["10000"]], "the new grant stays"
        assert [m.email for m in db.groups_saved["qa"]] == ["alice@example.com"], "and so do the group's members"

    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param({"groups": None, "total": 0}, id="null list"),
            pytest.param({"total": 0}, id="no list"),
            pytest.param({"groups": [{"name": "jira-software-users"}, {"html": "no name"}], "total": 2}, id="row without a name"),
            pytest.param({"groups": [{"name": "jira-software-users"}, "devs"], "total": 2}, id="row not an object"),
        ],
    )
    async def test_a_malformed_group_list_is_an_incomplete_read(self, jira, db, store, search, payload) -> None:
        connector = await self._synced(jira, db, store, search)
        devs = sorted(m.email for m in db.groups_saved["devs"])

        jira.on("GET", f"{API}/groups/picker", payload)
        graph = await run_full_sync(connector, db)

        assert connector.full_sync_coverage().complete is False, "a missing group is not a group Jira removed"
        graph.unlink_nodes_missed_by_full_sync.assert_not_awaited()
        assert sorted(m.email for m in db.groups_saved["devs"]) == devs

    @pytest.mark.parametrize("refused", ["role list", "group list and role list"])
    async def test_a_role_the_scheme_newly_grants_keeps_its_grant_and_members_when_roles_are_not_synced(
        self, jira, db, store, search, refused
    ) -> None:
        stub_site(jira, search)
        jira.on("GET", f"{API}/project/ENG/role", {
            "Developers": f"{BASE}{API}/project/ENG/role/10002",
            "Testers": f"{BASE}{API}/project/ENG/role/10004",
        })
        jira.on("GET", f"{API}/project/ENG/role/10004", {"name": "Testers", "actors": [
            {"type": "atlassian-user-role-actor", "name": "alice"},
        ]})
        search.add("ENG", 0, [issue("1001", "ENG-1")])
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        assert "ENG_10004" not in [p.external_id for p in db.record_group_permissions["10000"]]
        assert [m.email for m in db.app_roles["ENG_10004"]] == ["alice@example.com"]

        # The scheme now grants Testers, and the role list is refused, so roles are not synced.
        store.sync_points.clear()
        jira.on("GET", f"{API}/permissionscheme/7/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "parameter": "devs"}},
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "projectRole", "parameter": "10002"}},
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "projectRole", "parameter": "10004"}},
        ]})
        jira.on("GET", f"{API}/project/ENG/role", json_response({"errorMessages": ["denied"]}, status=403))
        if refused == "group list and role list":
            jira.on("GET", f"{API}/groups/picker", json_response({"errorMessages": ["denied"]}, status=403))
        graph = await run_full_sync(connector, db)

        assert connector.full_sync_coverage().complete is True
        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()
        assert "ENG_10004" in [p.external_id for p in db.record_group_permissions["10000"]], "the new grant stays"
        assert [m.email for m in db.app_roles["ENG_10004"]] == ["alice@example.com"], "and so do the role's members"

    async def test_a_role_list_that_is_not_a_mapping_is_an_incomplete_read(self, jira, db, store, search) -> None:
        connector = await self._synced(jira, db, store, search)
        developers = sorted(m.email for m in db.app_roles["ENG_10002"])
        assert developers

        jira.on("GET", f"{API}/project/ENG/role", json_response([]))
        graph = await run_full_sync(connector, db)

        assert connector.full_sync_coverage().complete is False, "an empty list is not a project with no roles"
        graph.unlink_nodes_missed_by_full_sync.assert_not_awaited()
        assert sorted(m.email for m in db.app_roles["ENG_10002"]) == developers

    async def test_groups_past_the_picker_limit_are_kept_and_the_unlink_still_runs(
        self, jira, db, store, search
    ) -> None:
        connector = await self._synced(jira, db, store, search)
        devs = sorted(m.email for m in db.groups_saved["devs"])

        # devs is past the limit: the picker returns one group of two, on every sync.
        jira.on("GET", f"{API}/groups/picker", {"groups": [{"name": "jira-software-users"}], "total": 2})
        graph = await run_full_sync(connector, db)

        assert connector.full_sync_coverage().complete is True, "the limit does not make every full sync incomplete"
        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()
        assert sorted(m.email for m in db.groups_saved["devs"]) == devs, "the group past the limit keeps its members"
        assert "devs" in [p.external_id for p in db.record_group_permissions["10000"]]

    async def test_a_cut_off_group_list_keeps_a_group_this_sync_grants_and_not_one_no_grant_names(
        self, jira, db, store, search
    ) -> None:
        stub_site(jira, search)
        names = ["devs", "jira-software-users", "qa", "old"]
        jira.on("GET", f"{API}/groups/picker", {"groups": [{"name": n} for n in names], "total": 4})

        def members(request: httpx.Request) -> httpx.Response:
            name = AtlassianApiStub.query(request)["groupname"]
            keys = {"devs": ["alice-key", "carol-key"], "jira-software-users": list(LICENSED)}.get(name, ["alice-key"])
            return json_response({"values": [{"key": k} for k in keys], "isLast": True})

        jira.on("GET", f"{API}/group/member", members)
        search.add("ENG", 0, [issue("1001", "ENG-1")])
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        granted = [p.external_id for p in db.record_group_permissions["10000"]]
        assert "qa" not in granted and "old" not in granted

        # Only one group of four is returned, on every sync, and the scheme now grants qa.
        # old is past the limit too, and no grant names it.
        store.sync_points.clear()
        jira.on("GET", f"{API}/groups/picker", {"groups": [{"name": "jira-software-users"}], "total": 4})
        jira.on("GET", f"{API}/permissionscheme/7/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "parameter": "devs"}},
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "parameter": "qa"}},
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "projectRole", "parameter": "10002"}},
        ]})
        graph = await run_full_sync(connector, db)

        assert connector.full_sync_coverage().complete is True
        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()
        granted = [p.external_id for p in db.record_group_permissions["10000"]]
        assert "qa" in granted and "devs" in granted, "the groups the scheme grants keep their grants"
        assert [m.email for m in db.groups_saved["qa"]] == ["alice@example.com"], "and their members"
        assert db.groups_saved["old"] == [], "a group past the limit that no grant names is cleaned up"

    async def test_a_refused_issue_search_keeps_the_projects_records_and_still_unlinks(
        self, jira, db, store, search
    ) -> None:
        connector = await self._synced(jira, db, store, search)
        stored = sorted(r.id for r in db.records.values() if r.external_record_group_id == "10000")
        assert stored

        search.add("ENG", 0, json_response({"errorMessages": ["denied"]}, status=403))
        graph = await run_full_sync(connector, db)

        assert connector.full_sync_coverage().complete is True
        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()
        assert sorted(db.kept_records) == stored, "the project's stored records are noted as seen"

    async def test_a_refused_issue_search_keeps_the_project_its_records_belong_to(
        self, jira, db, store, search
    ) -> None:
        stub_site(jira, search)
        jira.on("GET", f"{API}/permissionscheme/7/permission", {"permissions": []})  # no grants of its own
        search.add("ENG", 0, [issue("1001", "ENG-1")])
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        assert db.record_group_permissions["10000"] == []

        store.sync_points.clear()
        jira.on("GET", f"{API}/project/ENG/permissionscheme", json_response({"errorMessages": ["oops"]}, status=500))
        search.add("ENG", 0, json_response({"errorMessages": ["denied"]}, status=403))
        graph = await run_full_sync(connector, db)

        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()
        assert db.kept_records, "the project's records are kept"
        assert "10000" not in db.unlinked_record_groups, "so is the project, so the records keep their link into it"

    @pytest.mark.parametrize(("status", "complete"), [(500, False), (400, True), (404, True)])
    async def test_an_issue_search_that_fails_is_classed_by_its_status(
        self, jira, db, store, search, status, complete
    ) -> None:
        connector = await self._synced(jira, db, store, search)

        search.add("ENG", 0, json_response({"errorMessages": ["no"]}, status=status))
        await run_full_sync(connector, db)

        assert connector.full_sync_coverage().complete is complete
        assert db.kept_records == [], "only a refusal keeps the records"


class TestUnreadApplicationRoles:
    """ENG's scheme grants the jira-software application role, which Jira maps to jira-software-users."""

    @pytest.mark.parametrize(
        "answer",
        [
            pytest.param(json_response({"errorMessages": ["busy"]}, status=503), id="5xx"),
            pytest.param(json_response({"errorMessages": ["timeout"]}, status=408), id="408"),
            pytest.param(httpx.ConnectError("reset"), id="network"),
            pytest.param(httpx.Response(200, content=b"<html>proxy error</html>"), id="unparseable"),
            pytest.param(json_response({"roles": []}), id="wrong-shape"),
            pytest.param(json_response(["jira-software"]), id="malformed-entry"),
            pytest.param(json_response([{"groups": ["jira-software-users"]}]), id="role-without-key"),
        ],
    )
    async def test_an_unread_application_role_list_keeps_the_project_access(self, jira, db, store, search, answer) -> None:
        stub_site(jira, search)
        search.add("ENG", 0, [issue("1001", "ENG-1")])
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        before = acl_summary(db.record_group_permissions["10000"])
        assert any(external_id == "jira-software-users" for _, _, external_id, _ in before)

        def roles(request: httpx.Request) -> httpx.Response:
            if isinstance(answer, Exception):
                raise answer
            return answer

        jira.on("GET", f"{API}/applicationrole", roles)
        await connector.run_sync()

        assert acl_summary(db.record_group_permissions["10000"]) == before
        assert "1001" in db.records, "the project's issues are still synced"

    async def test_an_unread_application_role_list_still_updates_projects_that_do_not_use_one(
        self, jira, db, store, search
    ) -> None:
        stub_site(jira, search)
        jira.on("GET", f"{API}/permissionscheme/7/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "parameter": "devs"}},
        ]})
        connector, _ = await make_connector(db, store)
        await connector.run_sync()

        jira.on("GET", f"{API}/applicationrole", json_response({"errorMessages": ["busy"]}, status=503))
        jira.on("GET", f"{API}/permissionscheme/7/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "parameter": "jira-software-users"}},
        ]})
        await connector.run_sync()

        assert [p.external_id for p in db.record_group_permissions["10000"]] == ["jira-software-users"]

    async def test_a_first_sync_with_unread_application_roles_saves_the_grants_that_were_read(
        self, jira, db, store, search
    ) -> None:
        stub_site(jira, search)
        jira.on("GET", f"{API}/applicationrole", json_response({"errorMessages": ["busy"]}, status=503))
        connector, _ = await make_connector(db, store)

        await connector.run_sync()

        # Nothing was stored before, so holding the project back would leave it with no access.
        groups = {p.external_id for p in db.record_group_permissions["10000"] if p.entity_type == EntityType.GROUP}
        assert groups == {"devs"}

    async def test_a_first_sync_cut_short_after_saving_the_project_keeps_its_access(
        self, jira, db, store, search, monkeypatch
    ) -> None:
        stub_site(jira, search)
        connector, _ = await make_connector(db, store)

        async def stopped(*_: object) -> None:
            raise RuntimeError("sync stopped")

        monkeypatch.setattr(connector, "_update_issues_sync_checkpoint", stopped)
        with pytest.raises(RuntimeError, match="sync stopped"):
            await connector.run_sync()
        before = acl_summary(db.record_group_permissions["10000"])
        assert store.values_for("issues_global") is None, "the sync stopped before its checkpoint"
        monkeypatch.undo()

        jira.on("GET", f"{API}/applicationrole", json_response({"errorMessages": ["busy"]}, status=503))
        await connector.run_sync()

        assert acl_summary(db.record_group_permissions["10000"]) == before

    async def test_a_project_whose_access_was_never_saved_is_saved_with_what_was_read(
        self, jira, db, store, search
    ) -> None:
        stub_site(jira, search)
        jira.on("GET", f"{API}/project", json_response([
            {"id": "10000", "key": "ENG", "name": "Engineering", "lead": {"key": "alice-key", "displayName": "Alice"}},
            {"id": "20000", "key": "OPS", "name": "Operations"},
        ]))
        jira.on("GET", f"{API}/project/OPS/role", {})
        jira.on("GET", f"{API}/project/OPS/permissionscheme", json_response({"errorMessages": ["oops"]}, status=500))
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        eng_before = acl_summary(db.record_group_permissions["10000"])
        assert "20000" not in db.record_group_permissions, "OPS's scheme could not be read, so nothing is saved"

        jira.on("GET", f"{API}/project/OPS/permissionscheme", {"id": 8})
        jira.on("GET", f"{API}/permissionscheme/8/permission", {"permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "parameter": "devs"}},
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "applicationRole", "parameter": "jira-software"}},
        ]})
        jira.on("GET", f"{API}/applicationrole", json_response({"errorMessages": ["busy"]}, status=503))
        await connector.run_sync()

        assert acl_summary(db.record_group_permissions["10000"]) == eng_before, "ENG's saved access is kept"
        assert acl_summary(db.record_group_permissions["20000"]) == [
            ("EntityType.GROUP", "PermissionType.READ", "devs", None),
        ], "OPS had nothing stored, so the grants that were read are saved"

    async def test_a_full_sync_after_its_prep_kept_the_grants_keeps_the_roles_groups(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        before = acl_summary(db.record_group_permissions["10000"])

        # A full sync's prep deletes the sync points but leaves the stored grants in place (#4119).
        store.sync_points.clear()
        jira.on("GET", f"{API}/applicationrole", json_response({"errorMessages": ["busy"]}, status=503))
        await connector.run_sync()

        assert acl_summary(db.record_group_permissions["10000"]) == before, "the role's group stays"

    async def test_a_stored_access_read_that_fails_stops_the_sync_before_the_project_is_saved(
        self, jira, db, store, search
    ) -> None:
        stub_site(jira, search)
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        before = acl_summary(db.record_group_permissions["10000"])

        db.fail_stored_permission_reads = True
        jira.on("GET", f"{API}/applicationrole", json_response({"errorMessages": ["busy"]}, status=503))
        with pytest.raises(StoredAccessReadError):
            await connector.run_sync()

        assert acl_summary(db.record_group_permissions["10000"]) == before, "a failed read is not taken for 'nothing stored'"

    async def test_a_full_sync_with_unread_roles_keeps_the_project_access_after_the_unlink(
        self, jira, db, store, search
    ) -> None:
        stub_site(jira, search)  # ENG has no issues, so nothing but the held project marks it seen
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        before = acl_summary(db.record_group_permissions["10000"])
        assert any(external_id == "jira-software-users" for _, _, external_id, _ in before)

        # A full sync (#4119): sync points go, stored edges stay, and after the sync returns
        # whatever it did not write is unlinked, unless it reports an incomplete read.
        store.sync_points.clear()
        jira.on("GET", f"{API}/applicationrole", json_response({"errorMessages": ["busy"]}, status=503))
        await run_full_sync(connector, db)

        assert acl_summary(db.record_group_permissions["10000"]) == before, "the role's group stays"
        assert connector.full_sync_coverage().complete is True, "the unlink still runs for what is really gone"

    async def test_a_complete_full_sync_still_unlinks_what_it_did_not_see(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        search.add("ENG", 0, [issue("1001", "ENG-1")])
        connector, _ = await make_connector(db, store)
        await connector.run_sync()

        graph = await run_full_sync(connector, db)

        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()
        assert connector.full_sync_coverage().complete is True
        assert connector.kept_unread_access is False

    async def test_a_full_sync_with_an_unreadable_scheme_keeps_the_project_access_after_the_unlink(
        self, jira, db, store, search
    ) -> None:
        stub_site(jira, search)  # ENG has no issues, so nothing but the kept project marks it seen
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        before = acl_summary(db.record_group_permissions["10000"])

        store.sync_points.clear()
        jira.on("GET", f"{API}/project/ENG/permissionscheme", json_response({"errorMessages": ["oops"]}, status=500))
        await run_full_sync(connector, db)

        assert acl_summary(db.record_group_permissions["10000"]) == before, "the stored grants survive the unlink"

    async def test_a_complete_application_role_list_rewrites_the_project_access(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        connector, _ = await make_connector(db, store)
        await connector.run_sync()

        jira.on("GET", f"{API}/applicationrole", json_response([{"key": "jira-software", "groups": ["new-licensees"]}]))
        await connector.run_sync()

        groups = {p.external_id for p in db.record_group_permissions["10000"] if p.entity_type == EntityType.GROUP}
        assert "jira-software-users" not in groups
        assert "new-licensees" in groups


class LookupsBeforeEitherStores(JiraRecordsDb):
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


def opened_with_log(jira: AtlassianApiStub) -> None:
    """ENG-1 as GET issue returns it when it is opened: its comment shows log.txt."""
    jira.on("GET", f"{API}/issue/1001", {
        "id": "1001", "key": "ENG-1",
        "fields": {
            "summary": "Crash on save",
            "attachment": [attachment("203", "log.txt", "text/plain")],
            "comment": {"comments": [{"id": "c1", "author": {"displayName": "Bob"}}], "total": 1},
            "project": {"id": "10000"},
        },
        "renderedFields": {"description": "<p>crash</p>", "comment": {"comments": [
            {"id": "c1", "body": '<p>see <a href="/secure/attachment/203/log.txt">log</a></p>'},
        ]}},
    })


async def children_of_streamed(connector: JiraDataCenterConnector, record: TicketRecord) -> list[str]:
    response = await connector.stream_record(record)
    container = json.loads(b"".join([chunk async for chunk in response.body_iterator]))
    return [c["child_id"] for g in container["block_groups"] for c in g.get("children_records") or []]


class TestAttachmentMetByTwoWritersAtOnce:
    """Each writer that found the attachment unstored created its own record, so the
    graph held two records for one attachment. The next full sync rewrote the one its
    lookup found and unlinked the other, which lost its issue and the access it inherits."""

    async def test_the_sync_and_the_stream_store_one_record(self, jira, store, search) -> None:
        db = LookupsBeforeEitherStores()
        stub_site(jira, search)
        search.add("ENG", 0, [issue("1001", "ENG-1", ts(1), attachments=[attachment("203", "log.txt", "text/plain")])])
        opened_with_log(jira)
        connector, _ = await make_connector(db, store)

        await connector.run_sync()
        linked = await children_of_streamed(connector, db.records["1001"])

        assert sum(r.external_record_id == "attachment_203" for b in db.record_batches for r in b) == 2, (
            "both writers created the attachment")
        assert len(db.ids_written["attachment_203"]) == 1, (
            f"one attachment stored as {len(db.ids_written['attachment_203'])} records")
        assert linked == [db.records["attachment_203"].id], "the comment links the record that is stored"

    async def test_a_stored_attachment_keeps_its_id(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        search.add("ENG", 0, [issue("1001", "ENG-1", ts(1), attachments=[attachment("203", "log.txt", "text/plain")])])
        opened_with_log(jira)
        connector, _ = await make_connector(db, store)
        db.records["attachment_203"] = FileRecord(
            id="f-203", org_id="org-1", external_record_id="attachment_203", record_name="log.txt",
            record_type=RecordType.FILE, origin="CONNECTOR", connector_name="JIRA DATA CENTER",
            connector_id=CONNECTOR_ID, version=0, is_file=True, parent_external_record_id="1001",
            source_updated_at=connector._parse_jira_timestamp(ts(1, 9)),
        )

        await connector.run_sync()
        linked = await children_of_streamed(connector, db.records["1001"])

        assert db.records["attachment_203"].id == "f-203"
        assert linked == ["f-203"]

    async def test_a_new_attachment_gets_the_same_id_from_every_writer(self, jira, store, search) -> None:
        stub_site(jira, search)

        async def new_id() -> str:
            connector, _ = await make_connector(JiraRecordsDb(), store)
            return connector._create_attachment_file_record(
                attachment_id="203", filename="log.txt", mime_type="text/plain", file_size=10, created_at=0,
                parent_issue_id="1001", parent_node_id="t-1", project_id="10000", weburl=None,
            ).id

        assert await new_id() == await new_id() == new_record_id(CONNECTOR_ID, "attachment_203")


SCHEME_PATH = f"{API}/permissionscheme/7/permission"
FIELD_USERS, FIELD_GROUP = "customfield_20000", "customfield_20001"
REPORTER, ASSIGNEE = {"type": "reporter"}, {"type": "assignee"}
# A holder grant names the account beside the address the directory resolved.
CAROL = ("EntityType.USER", "carol-key", "carol@example.com")


def scheme_with(jira: AtlassianApiStub, *holders: dict[str, Any], permission: str = "BROWSE_PROJECTS") -> None:
    """The ENG scheme: the devs group plus these holders on ``permission``."""
    jira.on("GET", SCHEME_PATH, {"permissions": [
        {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "parameter": "devs"}},
        *({"permission": permission, "holder": h} for h in holders),
    ]})


def scheme_unread(jira: AtlassianApiStub, status: int = 500) -> None:
    jira.on("GET", f"{API}/project/ENG/permissionscheme", json_response({"errorMessages": ["busy"]}, status=status))


def story(iid: str, key: str, updated: str = ts(1), **fields: object) -> dict[str, Any]:
    row = issue(iid, key, updated)
    row["fields"].update(fields)
    return row


def grants(db: FakeRecordsDb, external_id: str) -> list[tuple[str, Optional[str], Optional[str]]]:
    return sorted((str(p.entity_type), p.external_id, p.email) for p in db.record_permissions.get(external_id, []))


def stored_ticket() -> TicketRecord:
    return TicketRecord(
        id="t-1", org_id="org-1", external_record_id="1001", record_name="[ENG-1] old", record_type=RecordType.TICKET,
        origin="CONNECTOR", connector_name="JIRA DATA CENTER", connector_id=CONNECTOR_ID, external_record_group_id="10000",
        version=2, mime_type="text/plain", source_updated_at=1,
    )


class TestBrowseHolders:
    """Browse Projects held by the reporter, the assignee or a user or group field is granted on the issue."""

    async def sync(self, jira, db, store, search, issues, *holders, connector=None) -> JiraDataCenterConnector:
        stub_site(jira, search)
        scheme_with(jira, *holders)
        search.add("ENG", 0, issues)
        if connector is None:
            connector, _ = await make_connector(db, store)
        await connector.run_sync()
        return connector

    async def test_the_reporter_and_assignee_read_their_issue_and_a_project_without_such_holders_grants_nothing(
        self, jira, db, store, search
    ) -> None:
        mine = story("1001", "ENG-1", assignee={"key": "bob-key", "name": "bob", "displayName": "Bob"})
        await self.sync(jira, db, store, search, [mine], REPORTER, ASSIGNEE)
        assert grants(db, "1001") == [("EntityType.USER", "bob-key", "bob@example.com"), CAROL]
        assert db.records["1001"].access_rule.value == "OPEN" and db.records["1001"].rewrite_permissions is True

        other_db, other_store = JiraRecordsDb(), FakeCheckpointStore()
        await self.sync(jira, other_db, other_store, search, [mine])
        assert grants(other_db, "1001") == [] and other_db.records["1001"].access_rule.value == "STRICT"

    async def test_a_permission_other_than_browse_is_ignored(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        scheme_with(jira, REPORTER, permission="EDIT_ISSUES")
        search.add("ENG", 0, [story("1001", "ENG-1")])
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        assert grants(db, "1001") == []

    async def test_user_and_group_fields_grant_the_people_they_name_and_skip_those_who_cannot_be_granted(
        self, jira, db, store, search
    ) -> None:
        holders = ({"type": "userCustomField", "parameter": FIELD_USERS}, {"type": "groupCustomField", "parameter": FIELD_GROUP})
        users = [
            {"key": "bob-key", "name": "bob", "active": True},
            {"key": "old-key", "name": "old", "active": False, "emailAddress": "old@example.com"},
            {"key": "ghost-key", "name": "ghost"},  # not in the directory and no email
        ]
        await self.sync(jira, db, store, search, [story("1001", "ENG-1", **{FIELD_USERS: users, FIELD_GROUP: {"name": "ops"}})], *holders)
        assert grants(db, "1001") == [("EntityType.GROUP", "ops", None), ("EntityType.USER", "bob-key", "bob@example.com")]
        assert {FIELD_USERS, FIELD_GROUP} <= set(search.fields_asked[-1]), "the issue read asks for the holder fields"

    async def test_a_deactivated_reporter_gets_no_grant(self, jira, db, store, search) -> None:
        gone = {"key": "carol-key", "name": "carol", "displayName": "Carol", "active": False, "emailAddress": "carol@example.com"}
        await self.sync(jira, db, store, search, [story("1001", "ENG-1", reporter=gone)], REPORTER)
        assert grants(db, "1001") == []

    async def test_a_sub_task_hangs_off_its_project_with_its_holders_grant_and_follows_its_parent_without_one(
        self, jira, db, store, search
    ) -> None:
        """Jira lets the reporter of a sub-task read it without its parent; a grant on a record filed under the
        parent would reach the parent's readers too, so it is filed under the project instead."""
        parent, child = story("1001", "ENG-1"), issue("1002", "ENG-2", ts(2), parent="1001")
        await self.sync(jira, db, store, search, [parent, child], REPORTER)
        assert grants(db, "1001") == [CAROL] and grants(db, "1002") == [CAROL]
        assert db.records["1002"].parent_external_record_id is None and db.records["1002"].access_rule.value == "OPEN"

        other_db, other_store = JiraRecordsDb(), FakeCheckpointStore()
        await self.sync(jira, other_db, other_store, search, [parent, child])
        assert grants(other_db, "1002") == [] and other_db.records["1002"].access_rule.value == "STRICT"
        assert other_db.records["1002"].parent_external_record_id == "1001"

    async def test_a_story_leaves_its_epic_while_a_holder_names_its_reporter_and_returns_when_it_goes(
        self, jira, db, store, search
    ) -> None:
        epic_story = story("1003", "ENG-3", **{EPIC_FIELD: "ENG-1"})
        connector = await self.sync(jira, db, store, search, [epic_story], REPORTER)
        assert db.records["1003"].parent_external_record_id is None and grants(db, "1003") == [CAROL]

        scheme_with(jira)
        await connector.run_sync()  # nothing moved on the issue
        assert db.records["1003"].parent_external_record_id == "1001"
        assert grants(db, "1003") == [] and store.values_for("project_ENG")["browse_holders"] == ""

    async def test_a_change_of_holders_re_reads_stored_issues_once(self, jira, db, store, search) -> None:
        connector = await self.sync(jira, db, store, search, [story("1001", "ENG-1")], REPORTER)
        digest = store.values_for("project_ENG")["browse_holders"]
        assert digest not in ("", "?")

        async def batches_after(*holders: dict[str, Any]) -> int:
            scheme_with(jira, *holders)
            before = len(db.record_batches)
            await connector.run_sync()
            return len(db.record_batches) - before

        assert await batches_after(REPORTER) == 0, "same holders, nothing changed on the issue"
        assert await batches_after(REPORTER, ASSIGNEE) == 1
        assert store.values_for("project_ENG")["browse_holders"] != digest
        assert await batches_after() == 1 and grants(db, "1001") == []
        assert store.values_for("project_ENG")["browse_holders"] == ""

    async def test_a_project_stored_before_the_holders_were_read_is_re_read_once(self, jira, db, store, search) -> None:
        connector = await self.sync(jira, db, store, search, [story("1001", "ENG-1")])
        store.values_for("project_ENG").pop("browse_holders", None)  # as saved by a version that did not read them
        scheme_with(jira, REPORTER)
        await connector.run_sync()
        assert grants(db, "1001") == [CAROL]

    async def test_an_unreadable_scheme_marks_the_project_before_the_walk_and_a_changed_issue_waits_for_it(
        self, jira, db, store, search
    ) -> None:
        connector = await self.sync(jira, db, store, search, [story("1001", "ENG-1")], REPORTER)
        digest = store.values_for("project_ENG")["browse_holders"]

        scheme_unread(jira)
        search.add("ENG", 0, json_response({"errorMessages": ["down"]}, status=500))
        await connector.run_sync()  # the walk fails: the marker was saved before it
        assert store.values_for("project_ENG")["browse_holders"] == "?"

        search.add("ENG", 0, [story("1001", "ENG-1", ts(2))])
        await connector.run_sync()  # the issue changed while the scheme was unread: its reporter may be another
        assert grants(db, "1001") == [] and db.records["1001"].access_rule == AccessRule.STRICT
        assert store.values_for("project_ENG")["browse_holders"] == "?"

        jira.on("GET", f"{API}/project/ENG/permissionscheme", {"id": 7})
        before = len(db.record_batches)
        await connector.run_sync()  # read again: re-read once, whatever the digest was
        assert len(db.record_batches) == before + 1 and store.values_for("project_ENG")["browse_holders"] == digest
        assert grants(db, "1001") == [CAROL]

    async def test_a_first_sync_with_an_unread_scheme_grants_nothing_and_does_not_loop(
        self, jira, db, store, search
    ) -> None:
        stub_site(jira, search)
        scheme_unread(jira)
        search.add("ENG", 0, [story("1001", "ENG-1")])
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        assert grants(db, "1001") == [] and store.values_for("project_ENG")["browse_holders"] == "?"
        before = len(db.record_batches)
        await connector.run_sync()
        assert len(db.record_batches) == before

    @pytest.mark.parametrize("level_field", ["absent", "null"])
    async def test_while_the_scheme_is_unread_a_changed_open_issue_is_read_by_its_project_alone(
        self, jira, db, store, search, level_field
    ) -> None:
        """Its reporter, assignee or fields may no longer name the people its stored grants name; an unchanged
        issue keeps them (``test_a_full_sync_with_an_unread_scheme_does_not_replace_the_stored_grants``)."""
        level = {} if level_field == "absent" else {"security": None}
        connector = await self.sync(jira, db, store, search, [story("1001", "ENG-1", **level)], REPORTER)
        scheme_unread(jira)

        search.add("ENG", 0, [story("1001", "ENG-1", ts(2), **level)])
        await connector.run_sync()
        assert grants(db, "1001") == [] and db.records["1001"].access_rule == AccessRule.STRICT

    async def test_a_level_cleared_while_the_scheme_is_unread_drops_the_old_levels_grants(
        self, jira, db, store, search
    ) -> None:
        connector = await self.sync(jira, db, store, search, [story("1001", "ENG-1", security=None)], REPORTER)
        db.records["1001"].access_rule = AccessRule.RESTRICTED  # stored with a level: its grants are the level's
        db.record_permissions["1001"] = [Permission(entity_type=EntityType.USER, email="dave@example.com", type=PermissionType.READ)]
        scheme_unread(jira)

        search.add("ENG", 0, [story("1001", "ENG-1", ts(2), security=None)])
        await connector.run_sync()
        assert grants(db, "1001") == []

    async def test_a_full_sync_with_an_unread_scheme_does_not_replace_the_stored_grants(
        self, jira, db, store, search
    ) -> None:
        connector = await self.sync(jira, db, store, search, [story("1001", "ENG-1")], REPORTER)
        store.values_for("project_ENG").update(last_sync_time=None, last_issue_updated=None)  # a full sync wipes the timestamps
        scheme_unread(jira)
        db.record_batches.clear()
        await connector.run_sync()
        assert grants(db, "1001") == [CAROL]
        assert not any(r.external_record_id == "1001" for batch in db.record_batches for r in batch), (
            "written through the content update, which leaves grants alone, not on_new_records"
        )

    async def test_a_story_stays_where_it_was_filed_while_the_scheme_is_unread(self, jira, db, store, search) -> None:
        under_reporter = story("1003", "ENG-3", **{EPIC_FIELD: "ENG-1"})
        connector = await self.sync(jira, db, store, search, [under_reporter], REPORTER)
        scheme_unread(jira)
        search.add("ENG", 0, [story("1003", "ENG-3", ts(2), **{EPIC_FIELD: "ENG-1"})])
        await connector.run_sync()
        assert db.records["1003"].parent_external_record_id is None and grants(db, "1003") == []  # changed: see above

        other_db, other_store = JiraRecordsDb(), FakeCheckpointStore()
        connector = await self.sync(jira, other_db, other_store, search, [under_reporter])  # no such holder: under its epic
        assert other_db.records["1003"].parent_external_record_id == "1001"
        scheme_unread(jira)
        search.add("ENG", 0, [story("1003", "ENG-3", ts(2), **{EPIC_FIELD: "ENG-1"})])
        await connector.run_sync()
        assert other_db.records["1003"].parent_external_record_id == "1001"

    async def test_a_sub_task_stays_where_it_was_filed_while_the_scheme_is_unread(self, jira, db, store, search) -> None:
        parent = story("1001", "ENG-1", security=None)
        child = issue("1002", "ENG-2", ts(2), parent="1001")
        child["fields"]["security"] = None
        connector = await self.sync(jira, db, store, search, [parent, child], REPORTER)
        assert db.records["1002"].parent_external_record_id is None and grants(db, "1002") == [CAROL]

        scheme_unread(jira)
        changed = {**child, "fields": {**child["fields"], "updated": ts(3)}}
        search.add("ENG", 0, [changed])
        await connector.run_sync()
        assert db.records["1002"].parent_external_record_id is None and grants(db, "1002") == []  # changed: see above

    @pytest.mark.parametrize("level_field", ["absent", "null"])
    async def test_a_reindex_with_an_unreadable_scheme_leaves_the_changed_issue_to_its_project(
        self, jira, db, store, search, level_field
    ) -> None:
        stub_site(jira, search)
        scheme_unread(jira)
        connector, _ = await make_connector(db, store)
        ticket = stored_ticket()
        db.records["1001"] = ticket
        db.record_permissions["1001"] = [Permission(entity_type=EntityType.USER, email="carol@example.com", type=PermissionType.READ)]
        level = {} if level_field == "absent" else {"security": None}
        jira.on("GET", f"{API}/issue/1001", story("1001", "ENG-1", ts(6), **level))
        await connector.reindex_records([ticket])
        assert db.records["1001"].version == 3
        assert db.records["1001"].access_rule == AccessRule.STRICT and db.records["1001"].rewrite_permissions is True
        assert grants(db, "1001") == [], "a reindex reads only a changed issue, whose holders may name others now"

    @pytest.mark.parametrize("named_by", ["reporter", "user field"])
    async def test_an_account_that_gains_product_access_reads_the_issues_its_holder_names_without_them_changing(
        self, jira, db, store, search, named_by,
    ) -> None:
        """Carol's email is hidden, so a holder that names her is granted only through the linked accounts: when
        she gains product access, the stored issues that may name her are read again, though none changed."""
        holder = REPORTER if named_by == "reporter" else {"type": "userCustomField", "parameter": FIELD_USERS}
        mine = story("1001", "ENG-1", reporter={"key": "carol-key", "name": "carol"},
                     **({FIELD_USERS: [{"key": "carol-key", "name": "carol", "active": True}]} if named_by == "user field" else {}))
        stub_site(jira, search)

        def product_group(*licensed: str) -> None:
            def members(request: httpx.Request) -> httpx.Response:
                name = AtlassianApiStub.query(request)["groupname"]
                keys = licensed if name == "jira-software-users" else ("alice-key",)
                return json_response({"values": [{"key": k} for k in keys], "isLast": True})
            jira.on("GET", f"{API}/group/member", members)

        scheme_with(jira, holder)
        search.add("ENG", 0, [mine])
        product_group("alice-key", "bob-key", "dave-key")
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        assert CAROL not in grants(db, "1001")

        db.cached_app_users = list(db.app_users)
        product_group(*LICENSED)
        await connector.run_sync()  # the search answers the same unchanged issue

        field = "reporter" if named_by == "reporter" else f"cf[{FIELD_USERS.removeprefix('customfield_')}]"
        assert any(f'{field} in ("carol")' in jql for jql in search.jql)
        assert CAROL in grants(db, "1001")

    async def test_an_issue_that_fails_to_build_in_that_read_is_read_again_by_the_next_sync(
        self, jira, db, store, search,
    ) -> None:
        mine = story("1001", "ENG-1", reporter={"key": "carol-key", "name": "carol"})
        stub_site(jira, search)

        def product_group(*licensed: str) -> None:
            def members(request: httpx.Request) -> httpx.Response:
                name = AtlassianApiStub.query(request)["groupname"]
                keys = licensed if name == "jira-software-users" else ("alice-key",)
                return json_response({"values": [{"key": k} for k in keys], "isLast": True})
            jira.on("GET", f"{API}/group/member", members)

        scheme_with(jira, REPORTER)
        search.add("ENG", 0, [mine])
        product_group("alice-key", "bob-key", "dave-key")
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        assert CAROL not in grants(db, "1001")

        db.cached_app_users = list(db.app_users)
        product_group(*LICENSED)
        extract, calls = connector._extract_issue_data, []

        def fails_in_the_re_read(*args: object, **kwargs: object) -> dict[str, object]:
            calls.append(1)
            if len(calls) == 2:  # the first call is the incremental pass, which skips the unchanged issue
                raise RuntimeError("could not build the issue")
            return extract(*args, **kwargs)

        connector._extract_issue_data = fails_in_the_re_read
        await connector.run_sync()
        assert len(calls) >= 2 and CAROL not in grants(db, "1001")

        connector._extract_issue_data = extract
        await connector.run_sync()
        assert CAROL in grants(db, "1001")

    async def test_a_reindex_reads_the_holders_and_applies_them(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        scheme_with(jira, REPORTER)
        connector, _ = await make_connector(db, store)
        ticket = stored_ticket()
        db.records["1001"] = ticket
        db.cached_app_users = [AppUser(
            app_name="JIRA DATA CENTER", connector_id=CONNECTOR_ID, source_user_id="carol-key", org_id="org-1",
            email="carol@example.com", full_name="Carol", is_active=True,
        )]
        jira.on("GET", f"{API}/issue/1001", story("1001", "ENG-1", ts(6)))
        await connector.reindex_records([ticket])
        assert grants(db, "1001") == [CAROL]

    async def test_an_unreadable_scheme_does_not_stop_a_reindex_and_marks_the_project(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        for status in (403, 500):
            scheme_unread(jira, status)
            connector, _ = await make_connector(db, store)
            await connector._update_project_sync_checkpoint("ENG", browse_holders="abc")
            ticket = stored_ticket()
            db.records["1001"] = ticket
            db.record_permissions["1001"] = []
            jira.on("GET", f"{API}/issue/1001", story("1001", "ENG-1", ts(6)))
            await connector.reindex_records([ticket])
            assert db.records["1001"].version == 3, f"reindexed with the scheme answering {status}"
            assert db.records["1001"].access_rule == AccessRule.STRICT and db.records["1001"].rewrite_permissions is True
            assert store.values_for("project_ENG")["browse_holders"] == "?"

    @pytest.mark.parametrize(("answer", "known"), [
        ({}, False), ({"permissions": None}, False), ({"permissions": [None]}, False), (json_response([]), False),
        ({"permissions": []}, True),
    ], ids=["no permissions", "null permissions", "a null grant", "a top-level list", "an empty list"])
    async def test_a_grant_list_that_is_not_a_list_of_grants_leaves_the_holders_unknown(
        self, jira, db, store, search, answer, known,
    ) -> None:
        """Only a list of grants (PermissionGrantsBean) is a reading of the scheme, for the holders and for the
        project's own access; an empty list says the grants are gone."""
        connector = await self.sync(jira, db, store, search, [story("1001", "ENG-1")], REPORTER)
        project_acl = acl_summary(db.record_group_permissions["10000"])
        jira.on("GET", SCHEME_PATH, answer)
        await connector.run_sync()
        assert store.values_for("project_ENG")["browse_holders"] == ("" if known else "?")
        assert grants(db, "1001") == ([] if known else [CAROL])
        assert acl_summary(db.record_group_permissions["10000"]) == ([] if known else project_acl)
        assert (await connector._read_browse_issue_holders("ENG")) == ([] if known else None)

    async def test_a_full_resync_with_the_scheme_unread_keeps_the_stored_grants_until_it_is_read(
        self, jira, db, store, search,
    ) -> None:
        """A cleared checkpoint is no proof the holders granted nothing: the stored issues they granted keep it."""
        connector = await self.sync(jira, db, store, search, [story("1001", "ENG-1")], REPORTER)
        store.sync_points = {k: v for k, v in store.sync_points.items() if not k.endswith("project_ENG")}
        scheme_unread(jira)
        await connector.run_sync()
        assert grants(db, "1001") == [CAROL] and store.values_for("project_ENG")["browse_holders"] == "?"
        assert connector.kept_unread_access is True

        jira.on("GET", f"{API}/project/ENG/permissionscheme", {"id": 7})
        await connector.run_sync()
        assert grants(db, "1001") == [CAROL] and store.values_for("project_ENG")["browse_holders"] not in ("", "?")
        assert connector.kept_unread_access is False

    async def test_a_changed_scheme_is_marked_before_its_issues_are_read_again(self, jira, db, store, search) -> None:
        """A walk cut short leaves the marker, so a scheme changed back before the next sync is still read again."""
        mine = story("1001", "ENG-1", assignee={"key": "bob-key", "name": "bob", "displayName": "Bob"})
        connector = await self.sync(jira, db, store, search, [mine], REPORTER)
        scheme_with(jira, ASSIGNEE)
        search.add("ENG", 0, [json_response({"issues": [mine], "total": 1}),
                              json_response({"errorMessages": ["down"]}, status=500)])
        await connector.run_sync()
        assert store.values_for("project_ENG")["browse_holders"] == "?"

        scheme_with(jira, REPORTER)
        search.add("ENG", 0, [mine])
        before = len(db.record_batches)
        await connector.run_sync()
        assert len(db.record_batches) > before and grants(db, "1001") == [CAROL]
        assert store.values_for("project_ENG")["browse_holders"] not in ("", "?")

    async def test_a_project_missing_while_an_account_was_admitted_reads_its_issues_for_it_when_back(
        self, jira, db, store, search,
    ) -> None:
        """Carol, the reporter of ENG-1, is linked while ENG is missing from the project list, and the accounts are
        handed on. ENG covered an older generation than the emptied queue, so the queue no longer names whom it
        missed: when ENG is back, every stored issue is read, and Carol gets her grant."""
        mine = story("1001", "ENG-1", reporter={"key": "carol-key", "name": "carol"})
        stub_site(jira, search)

        def product_group(*licensed: str) -> None:
            def members(request: httpx.Request) -> httpx.Response:
                name = AtlassianApiStub.query(request)["groupname"]
                keys = licensed if name == "jira-software-users" else ("alice-key",)
                return json_response({"values": [{"key": k} for k in keys], "isLast": True})
            jira.on("GET", f"{API}/group/member", members)

        scheme_with(jira, REPORTER)
        search.add("ENG", 0, [mine])
        product_group("alice-key", "bob-key", "dave-key")
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        assert CAROL not in grants(db, "1001")

        projects = next(r for m, path, r in jira._routes if (m, path) == ("GET", f"{API}/project"))
        jira.on("GET", f"{API}/project", json_response([]))
        db.cached_app_users = list(db.app_users)
        product_group(*LICENSED)
        await connector.run_sync()
        assert json.loads(store.values_for("people_reread")["accounts"]) == [], "the projects listed took them"

        jira.on("GET", f"{API}/project", projects)
        await connector.run_sync()
        assert CAROL in grants(db, "1001")

    async def test_the_naming_pass_for_an_admitted_account_has_the_project_stubs_swept(self, jira, db, store, search) -> None:
        """ENG has no levels; Carol, ENG-1's reporter, is linked, so only the naming pass reads ENG again. Its stubs may
        name her too, so ENG is in the projects whose stubs the sweep revisits."""
        mine = story("1001", "ENG-1", reporter={"key": "carol-key", "name": "carol"})
        stub_site(jira, search)

        def product_group(*licensed: str) -> None:
            def members(request: httpx.Request) -> httpx.Response:
                name = AtlassianApiStub.query(request)["groupname"]
                keys = licensed if name == "jira-software-users" else ("alice-key",)
                return json_response({"values": [{"key": k} for k in keys], "isLast": True})
            jira.on("GET", f"{API}/group/member", members)

        scheme_with(jira, REPORTER)
        search.add("ENG", 0, [mine])
        product_group("alice-key", "bob-key", "dave-key")
        connector, _ = await make_connector(db, store)
        await connector.run_sync()

        db.cached_app_users = list(db.app_users)
        product_group(*LICENSED)
        sweep = connector._sweep_placeholder_records
        connector._sweep_placeholder_records = AsyncMock(side_effect=sweep)
        await connector.run_sync()
        assert CAROL in grants(db, "1001")
        assert "10000" in connector._sweep_placeholder_records.await_args.kwargs["full_sync_project_ids"]

    async def test_a_refused_naming_query_keeps_the_project_marked_until_the_whole_read_succeeds(
        self, jira, db, store, search,
    ) -> None:
        mine = story("1001", "ENG-1", reporter={"key": "carol-key", "name": "carol"})
        stub_site(jira, search)

        def product_group(*licensed: str) -> None:
            def members(request: httpx.Request) -> httpx.Response:
                name = AtlassianApiStub.query(request)["groupname"]
                keys = licensed if name == "jira-software-users" else ("alice-key",)
                return json_response({"values": [{"key": k} for k in keys], "isLast": True})
            jira.on("GET", f"{API}/group/member", members)

        def refuses_names(request: httpx.Request) -> httpx.Response:
            if "reporter in" in json.loads(request.content)["jql"]:
                return json_response({"errorMessages": ["bad JQL"]}, status=400)
            return search(request)

        scheme_with(jira, REPORTER)
        search.add("ENG", 0, [mine])
        product_group("alice-key", "bob-key", "dave-key")
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        assert CAROL not in grants(db, "1001")

        db.cached_app_users = list(db.app_users)
        product_group(*LICENSED)
        jira.on("POST", f"{API}/search", refuses_names)
        extract, calls = connector._extract_issue_data, []

        def fails_in_the_whole_read(*args: object, **kwargs: object) -> dict[str, object]:
            calls.append(1)
            if len(calls) == 2:  # the first call is the incremental pass
                raise RuntimeError("could not build the issue")
            return extract(*args, **kwargs)

        connector._extract_issue_data = fails_in_the_whole_read
        await connector.run_sync()
        assert len(calls) >= 2 and CAROL not in grants(db, "1001")
        assert store.values_for("project_ENG")["browse_holders"] == "?"

        connector._extract_issue_data = extract
        await connector.run_sync()
        assert CAROL in grants(db, "1001") and store.values_for("project_ENG")["browse_holders"] not in ("", "?")

    async def test_a_reindex_that_reads_other_holders_than_the_last_sync_applied_marks_the_project(
        self, jira, db, store, search,
    ) -> None:
        """The sync that reads them re-reads the project, even if the scheme is changed back meanwhile."""
        stub_site(jira, search)
        scheme_with(jira, ASSIGNEE)
        connector, _ = await make_connector(db, store)
        applied = IssueSecurityContext(knowledge=SchemeKnowledge.PRESENT, browse_holders=[REPORTER]).browse_fingerprint()
        await connector._update_project_sync_checkpoint("ENG", browse_holders=applied)
        ticket = stored_ticket()
        db.records["1001"] = ticket
        jira.on("GET", f"{API}/issue/1001", story("1001", "ENG-1", ts(6)))
        await connector.reindex_records([ticket])
        assert store.values_for("project_ENG")["browse_holders"] == "?"

    async def test_a_given_up_issue_is_still_read_again_when_its_project_s_access_changes(
        self, jira, db, store, search,
    ) -> None:
        """Skipped while it does not change, it would keep the grant of a holder the scheme no longer has."""
        connector = await self.sync(jira, db, store, search, [story("1001", "ENG-1")], REPORTER)
        assert grants(db, "1001") == [CAROL]
        await connector._update_project_sync_checkpoint("ENG", given_up_issues={"1001": ts(1)})
        scheme_with(jira)
        await connector.run_sync()
        assert grants(db, "1001") == []

    async def test_a_reindex_that_cannot_mark_the_project_writes_no_grant_from_the_holders_it_read(
        self, jira, db, store, search,
    ) -> None:
        """Unmarked, a grant from holders the last sync did not apply would outlive a scheme changed back."""
        stub_site(jira, search)
        scheme_with(jira, REPORTER)
        connector, _ = await make_connector(db, store)
        applied = IssueSecurityContext(knowledge=SchemeKnowledge.PRESENT, browse_holders=[ASSIGNEE]).browse_fingerprint()
        await connector._update_project_sync_checkpoint("ENG", browse_holders=applied)
        connector._update_project_sync_checkpoint = AsyncMock(side_effect=RuntimeError("store down"))
        ticket = stored_ticket()
        db.records["1001"] = ticket
        db.cached_app_users = [AppUser(
            app_name="JIRA DATA CENTER", connector_id=CONNECTOR_ID, source_user_id="carol-key", org_id="org-1",
            email="carol@example.com", full_name="Carol", is_active=True,
        )]
        jira.on("GET", f"{API}/issue/1001", story("1001", "ENG-1", ts(6)))
        await connector.reindex_records([ticket])
        assert db.records["1001"].version == 3 and db.records["1001"].access_rule == AccessRule.STRICT
        assert grants(db, "1001") == [], "the reporter holder was read but could not be marked"

    async def test_a_first_walk_cut_short_marks_the_holders_so_the_next_sync_reads_the_project_again(
        self, jira, db, store, search,
    ) -> None:
        """A first page written with the reporter's grant, then a failure: the next sync must not take the scheme
        without that holder as unchanged from a digest never saved."""
        stub_site(jira, search)
        scheme_with(jira, REPORTER)
        search.add("ENG", 0, [story("1001", "ENG-1")], total=2)
        search.add("ENG", 1, json_response({"errorMessages": ["down"]}, status=500))
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        assert grants(db, "1001") == [CAROL] and store.values_for("project_ENG")["browse_holders"] == "?"

        scheme_with(jira)
        search.add("ENG", 0, [story("1001", "ENG-1")])
        search.add("ENG", 1, [])
        await connector.run_sync()
        assert grants(db, "1001") == []

    async def test_a_page_without_an_issues_list_fails_the_read_instead_of_ending_it(self, jira, db, store, search) -> None:
        """SearchResultsBean declares ``issues`` without requiring it: only a zero ``total`` ends the search."""
        connector = await self.sync(jira, db, store, search, [story("1001", "ENG-1")], REPORTER)
        scheme_with(jira)
        search.add("ENG", 0, json_response({"total": 1}))
        await connector.run_sync()
        assert store.values_for("project_ENG")["browse_holders"] == "?" and grants(db, "1001") == [CAROL]

        search.add("ENG", 0, json_response({"total": 0}))
        await connector.run_sync()  # an empty search: the project is read, nothing is left to re-read
        assert store.values_for("project_ENG")["browse_holders"] == ""

    async def test_a_reindex_written_without_its_holders_is_read_again_by_the_next_sync(self, jira, db, store, search) -> None:
        """The stored timestamp stays, so the next sync, which can read the holders, rebuilds the issue."""
        stub_site(jira, search)
        scheme_with(jira, REPORTER)
        connector, _ = await make_connector(db, store)
        applied = IssueSecurityContext(knowledge=SchemeKnowledge.PRESENT, browse_holders=[ASSIGNEE]).browse_fingerprint()
        await connector._update_project_sync_checkpoint("ENG", browse_holders=applied)
        save = connector._update_project_sync_checkpoint
        connector._update_project_sync_checkpoint = AsyncMock(side_effect=RuntimeError("store down"))
        ticket = stored_ticket()
        db.records["1001"] = ticket
        db.cached_app_users = [AppUser(
            app_name="JIRA DATA CENTER", connector_id=CONNECTOR_ID, source_user_id="carol-key", org_id="org-1",
            email="carol@example.com", full_name="Carol", is_active=True,
        )]
        jira.on("GET", f"{API}/issue/1001", story("1001", "ENG-1", ts(6)))
        await connector.reindex_records([ticket])
        assert grants(db, "1001") == [] and db.records["1001"].source_updated_at == ticket.source_updated_at

        # The scheme is back to what the last sync applied, so no project re-read runs: only the incremental pass,
        # which takes the issue as changed because its stored timestamp is the old one, grants the assignee.
        connector._update_project_sync_checkpoint = save
        await connector._update_project_sync_checkpoint("ENG", browse_holders=applied, last_sync_time=1, last_issue_updated=1)
        scheme_with(jira, ASSIGNEE)
        bob = {"key": "bob-key", "name": "bob", "displayName": "Bob"}
        search.add("ENG", 0, [story("1001", "ENG-1", ts(6), assignee=bob)])
        db.cached_app_users = [
            AppUser(app_name="JIRA DATA CENTER", connector_id=CONNECTOR_ID, source_user_id=f"{name}-key", org_id="org-1",
                    email=f"{name}@example.com" if name != "dave" else "", full_name=name, is_active=True)
            for name in ("alice", "bob", "carol", "dave")
        ]  # none newly listed: no read of the issues naming them
        # dave's email is hidden: an earlier sync already held him by account, so he is no new admission either.
        await connector.issues_sync_point.update_sync_point(
            "admitted_without_email", {"accounts": '["dave-key"]', "key_only": "[]"})
        searched = len(search.jql)
        await connector.run_sync()
        assert ("EntityType.USER", "bob-key", "bob@example.com") in grants(db, "1001")
        project_searches = [jql for jql in search.jql[searched:] if 'project = "ENG"' in jql]
        assert project_searches and all("updated >=" in jql for jql in project_searches), (
            "the incremental pass alone (its date predicate), no project re-read")


class TestFailedUserRead:
    """A failed read of PipesHub's users is not "no users": the step fails, and nothing is linked or written."""

    async def test_a_failed_read_fails_the_sync_instead_of_ending_it_as_if_there_were_no_users(
        self, jira, db, store, search,
    ) -> None:
        stub_site(jira, search)
        first_page_eng(search)
        connector, notes = await make_connector(db, store)
        db.fail_active_users = True

        with pytest.raises(RuntimeError, match="database unavailable"):
            await connector.run_sync()

        assert db.app_users == [] and db.records == {} and store.sync_points == {}
        assert notes.titles(), "the failed sync is reported"

    async def test_a_failed_read_links_no_one_rather_than_leave_hidden_email_accounts_unlinked(
        self, jira, db, store, search,
    ) -> None:
        """dave's Jira email is hidden: he is linked by looking up PipesHub's emails, which a failed read must not empty."""
        stub_site(jira, search)
        connector, _ = await make_connector(db, store)
        db.fail_active_users = True

        with pytest.raises(RuntimeError, match="database unavailable"):
            await connector._link_users_and_groups()

        assert db.app_users == []
        db.fail_active_users = False
        await connector._link_users_and_groups()
        assert "dave@example.com" in {u.email for u in db.app_users}



async def _no_licence(connector_id: str | None) -> bool:
    return True  # what the processor's licence gate answers for a company-wide connector with no key


def _access_reads(api: AtlassianApiStub, *parts: str) -> list[str]:
    return sorted({r.url.path for r in api.requests if any(part in r.url.path for part in parts)})


class TestWithoutALicenceKey:
    """The licence gate holds: the connector still syncs the content, and reads no access from the source."""

    async def test_a_gated_sync_stores_the_issues_and_reads_no_access_from_jira(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        first_page_eng(search)
        db.skips_permission_writes = _no_licence
        connector, _ = await make_connector(db, store)

        await connector.run_sync()

        assert len(tickets(db)) == 3
        assert db.record_group_permissions == {"10000": []}, "the project carries no grant of its own"
        assert db.groups_saved == {} and db.app_roles == {}
        assert _access_reads(jira, "permissionscheme", "/role", "groups/picker", "issuesecurity") == []


async def make_personal_connector(db: JiraRecordsDb, store: FakeCheckpointStore) -> JiraDataCenterPersonalConnector:
    config = {"auth": {"authType": "API_TOKEN", "baseUrl": f"{BASE}/", "apiToken": FAKE_PAT}, "filters": {}}
    connector = JiraDataCenterPersonalConnector(
        logging.getLogger("test.jira_dc_personal"), db, store, FakeConfigService(CONNECTOR_ID, config),
        CONNECTOR_ID, "personal", "creator-user-1",
    )
    connector.notify = Notifications()
    assert await connector.init() is True
    return connector


def ops_issue(iid: str, key: str) -> dict[str, Any]:
    row = issue(iid, key)
    row["fields"]["project"] = {"id": "10001", "key": "OPS"}
    return row


def unlinked_records(graph: AsyncMock, db: JiraRecordsDb, stored: dict[str, str]) -> set[str]:
    """The stored records (external id -> id) a full sync's unlink takes the edges of."""
    if not graph.unlink_nodes_missed_by_full_sync.await_count:
        return set()
    seen = graph.unlink_nodes_missed_by_full_sync.await_args.args[1][CollectionNames.RECORDS.value]
    return {external_id for external_id, record_id in stored.items()
            if external_id not in seen and record_id not in db.kept_records}


class TestPersonalFullSyncCoverage:
    """A full sync of the personal connector after a project's issue search failed.

    ENG holds ENG-1 (with attachment 200) and ENG-2; OPS holds OPS-1 and OPS-2. On the full sync
    OPS-2 is gone from Jira, so it is the one node whose edges must go. Jira does not confirm the
    account (no /myself route), so the issue removal leaves the stored records to the unlink.
    """

    @pytest.fixture(autouse=True)
    def _no_owed_retry(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The runner's owed-retry set is module-global and keyed by the connector id the team tests share.
        monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())

    @staticmethod
    async def _synced(jira, db, store, search) -> tuple[JiraDataCenterPersonalConnector, dict[str, str]]:
        stub_site(jira, search)
        jira.on("GET", f"{API}/project", json_response([
            {"id": "10000", "key": "ENG", "name": "Engineering"},
            {"id": "10001", "key": "OPS", "name": "Operations"},
        ]))
        search.add("ENG", 0, [issue("1001", "ENG-1", attachments=[attachment("200")]), issue("1002", "ENG-2")])
        search.add("OPS", 0, [ops_issue("2001", "OPS-1"), ops_issue("2002", "OPS-2")])
        connector = await make_personal_connector(db, store)
        await connector.run_sync()
        stored = {external_id: record.id for external_id, record in db.records.items()}
        assert set(stored) == {"1001", "attachment_200", "1002", "2001", "2002"}
        store.sync_points.clear()  # a full sync's prep
        search.add("OPS", 0, [ops_issue("2001", "OPS-1")])
        return connector, stored

    @pytest.mark.parametrize("status", [429, 500, 503])
    async def test_an_issue_search_that_may_pass_next_time_unlinks_nothing(
        self, jira, db, store, search, status
    ) -> None:
        connector, stored = await self._synced(jira, db, store, search)

        search.add("ENG", 0, json_response({"errorMessages": ["try later"]}, status=status))
        graph = await run_full_sync(connector, db)

        wrongly_unlinked = unlinked_records(graph, db, stored) & {"1001", "attachment_200", "1002"}
        assert wrongly_unlinked == set(), "ENG's issues and attachment are still in Jira"
        assert connector.full_sync_coverage().complete is False
        graph.unlink_nodes_missed_by_full_sync.assert_not_awaited()

    async def test_a_refused_issue_search_keeps_the_projects_records_and_still_unlinks(
        self, jira, db, store, search
    ) -> None:
        connector, stored = await self._synced(jira, db, store, search)

        search.add("ENG", 0, json_response({"errorMessages": ["denied"]}, status=403))
        graph = await run_full_sync(connector, db)

        unlinked = unlinked_records(graph, db, stored)
        assert unlinked & {"1001", "attachment_200", "1002"} == set(), "ENG's stored records are noted as seen"
        assert unlinked & {"2002"} == {"2002"}, "OPS-2, gone from Jira, is still unlinked"
        assert connector.full_sync_coverage().complete is True

    async def test_a_full_sync_that_read_everything_unlinks_only_what_is_gone(self, jira, db, store, search) -> None:
        connector, stored = await self._synced(jira, db, store, search)

        graph = await run_full_sync(connector, db)

        assert unlinked_records(graph, db, stored) == {"2002"}

    async def test_an_incomplete_earlier_sync_does_not_hold_back_a_later_full_sync(
        self, jira, db, store, search
    ) -> None:
        connector, stored = await self._synced(jira, db, store, search)
        search.add("ENG", 0, json_response({"errorMessages": ["try later"]}, status=503))
        await connector.run_sync()
        store.sync_points.clear()

        search.add("ENG", 0, [issue("1001", "ENG-1", attachments=[attachment("200")]), issue("1002", "ENG-2")])
        graph = await run_full_sync(connector, db)

        assert connector.full_sync_coverage().complete is True
        assert unlinked_records(graph, db, stored) == {"2002"}

    async def test_a_transport_error_on_an_issue_search_unlinks_nothing(self, jira, db, store, search) -> None:
        connector, stored = await self._synced(jira, db, store, search)

        def eng_unreachable(request: httpx.Request) -> httpx.Response:
            if 'project = "ENG"' in json.loads(request.content)["jql"]:
                raise httpx.ConnectError("reset")
            return search(request)

        jira.on("POST", f"{API}/search", eng_unreachable)
        graph = await run_full_sync(connector, db)

        assert unlinked_records(graph, db, stored) & {"1001", "attachment_200", "1002"} == set()
        assert connector.full_sync_coverage().complete is False
        graph.unlink_nodes_missed_by_full_sync.assert_not_awaited()

    async def test_a_search_that_says_the_project_is_not_there_keeps_nothing(self, jira, db, store, search) -> None:
        connector, stored = await self._synced(jira, db, store, search)

        search.add("ENG", 0, json_response({"errorMessages": ["The value 'ENG' does not exist"]}, status=400))
        graph = await run_full_sync(connector, db)

        assert connector.full_sync_coverage().complete is True
        assert not {stored[key] for key in ("1001", "attachment_200", "1002")} & set(db.kept_records)
        assert unlinked_records(graph, db, stored) == {"1001", "attachment_200", "1002", "2002"}


class TestAFullSyncKeepsWhatItCouldNotWrite:
    """A full sync unlinks every stored record it neither wrote nor noted as kept. An issue still in
    Jira that it could not write in full must keep its edges, and so must its files. OPS-8, removed
    in Jira from a project read in full, still loses them."""

    @staticmethod
    async def _synced(
        jira, db, store, search, eng_1: dict[str, Any] | None = None, eng_4: dict[str, Any] | None = None,
    ) -> tuple[JiraDataCenterConnector, dict[str, str]]:
        stub_site(jira, search)
        jira.on("GET", f"{API}/project", json_response([
            {"id": "10000", "key": "ENG", "name": "Engineering", "lead": {"key": "alice-key", "displayName": "Alice"}},
            {"id": "10001", "key": "OPS", "name": "Operations", "lead": {"key": "alice-key", "displayName": "Alice"}},
        ]))
        jira.on("GET", f"{API}/project/OPS/permissionscheme", {"id": 7})
        jira.on("GET", f"{API}/project/OPS/role", {})
        jira.on("GET", f"{API}/project/OPS/issuesecuritylevelscheme", json_response(
            {"errorMessages": ["The project has no issue security scheme."], "errors": {}}, status=404))
        search.add("ENG", 0, [eng_1 or issue("1001", "ENG-1", attachments=[attachment("200")]),
                              eng_4 or issue("1004", "ENG-4"), issue("1005", "ENG-5")])
        search.add("OPS", 0, [ops_issue("1007", "OPS-7"), ops_issue("1008", "OPS-8")])
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        stored = {ext: r.id for ext, r in db.records.items()}
        assert set(stored) >= {"1001", "1004", "1005", "1007", "1008", "attachment_200"}
        store.sync_points.clear()  # a full sync's prep
        db.kept_records.clear()
        search.add("ENG", 0, [issue("1001", "ENG-1", attachments=[attachment("200")]), issue("1004", "ENG-4")])
        search.add("OPS", 0, [ops_issue("1007", "OPS-7")])
        return connector, stored

    @staticmethod
    def _missed(db: JiraRecordsDb, graph: AsyncMock, stored: dict[str, str]) -> set[str]:
        """The stored records the unlink takes the edges of: still stored, neither written nor noted as kept."""
        if not graph.unlink_nodes_missed_by_full_sync.await_count:
            return set()
        seen = graph.unlink_nodes_missed_by_full_sync.await_args.args[1][CollectionNames.RECORDS.value]
        return {ext for ext, record_id in stored.items()
                if ext in db.records and ext not in seen and record_id not in db.kept_records}

    async def test_an_issue_that_fails_to_build_keeps_itself_and_its_file(self, jira, db, store, search) -> None:
        connector, stored = await self._synced(jira, db, store, search)
        db.fail_lookup_for = {"1001"}

        graph = await run_full_sync(connector, db)

        missed = self._missed(db, graph, stored)
        assert missed - {"1005", "1008"} == set(), "ENG-1 is still in Jira: it and its file keep their edges"
        assert "1008" in missed or "1008" not in db.records, "OPS-8 is gone from a project read in full"
        assert "1005" in missed, "ENG-5 is gone: only what the sync could not write is kept"
        assert connector.full_sync_coverage().complete is True
        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()

    async def test_an_issue_that_fails_to_build_keeps_only_its_own_project(self, jira, db, store, search) -> None:
        connector, _ = await self._synced(jira, db, store, search)
        db.fail_lookup_for = {"1001"}
        keeps: list[tuple[str, set[str] | None]] = []
        keep = connector._keep_stored_records

        async def spy(project_id: str, issue_ids: set[str] | None = None, **kwargs: Any) -> None:  # noqa: ANN401
            keeps.append((project_id, issue_ids))
            await keep(project_id, issue_ids, **kwargs)
        connector._keep_stored_records = spy

        await run_full_sync(connector, db)

        assert keeps == [("10000", {"1001"})]

    async def test_a_file_whose_read_fails_keeps_its_edges(self, jira, db, store, search) -> None:
        connector, stored = await self._synced(jira, db, store, search)
        db.fail_lookup_for = {"attachment_200"}

        graph = await run_full_sync(connector, db)

        missed = self._missed(db, graph, stored)
        assert missed - {"1005", "1008"} == set(), "diagram.png is still on ENG-1"
        assert "1008" in missed or "1008" not in db.records, "OPS-8 is gone from a project read in full"
        assert "1005" in missed, "ENG-5 is gone: only what the sync could not write is kept"
        assert connector.full_sync_coverage().complete is True
        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()

    async def test_one_bad_file_keeps_every_file_of_its_issue(self, jira, db, store, search) -> None:
        both = [attachment("200"), attachment("201", "notes.txt", "text/plain")]
        connector, stored = await self._synced(jira, db, store, search, eng_1=issue("1001", "ENG-1", attachments=both))
        search.add("ENG", 0, [issue("1001", "ENG-1", attachments=both), issue("1004", "ENG-4")])
        db.fail_lookup_for = {"attachment_201"}

        graph = await run_full_sync(connector, db)

        missed = self._missed(db, graph, stored)
        assert missed == {"1005", "1008"}, "the issue's files were not written, so both stay as stored"
        assert {stored["attachment_200"], stored["attachment_201"]} <= set(db.kept_records)
        assert "1001" in graph.unlink_nodes_missed_by_full_sync.await_args.args[1][CollectionNames.RECORDS.value]

    async def test_a_file_removed_from_another_issue_is_still_unlinked(self, jira, db, store, search) -> None:
        connector, stored = await self._synced(
            jira, db, store, search, eng_4=issue("1004", "ENG-4", attachments=[attachment("300")]))
        db.fail_lookup_for = {"1001"}

        graph = await run_full_sync(connector, db)

        missed = self._missed(db, graph, stored)
        assert "attachment_300" in missed or "attachment_300" not in db.records, "ENG-4 was read, without the file"
        assert set(db.kept_records) == {stored["1001"], stored["attachment_200"]}

    async def test_an_issue_given_up_on_in_a_full_sync_keeps_its_file(self, jira, db, store, search) -> None:
        connector, stored = await self._synced(jira, db, store, search)
        await connector._update_project_sync_checkpoint("ENG", failed_issue_attempts={"1001": MAX_FAILED_ISSUE_ATTEMPTS - 1})
        db.fail_lookup_for = {"1001"}
        db.full_sync = True

        await connector._sync_project_issues(db.record_groups["10000"], [], None)

        assert json.loads(store.values_for("project_ENG")["given_up_issues"]) == {"1001": ts(1)}
        assert {stored["1001"], stored["attachment_200"]} <= set(db.kept_records)

    async def test_a_soft_deleted_file_of_an_issue_that_fails_to_build_is_kept(self, jira, db, store, search) -> None:
        connector, stored = await self._synced(jira, db, store, search)
        db.records["attachment_200"].is_deleted = True  # in the trash: a restored file must come back with its edges
        db.fail_lookup_for = {"1001"}

        await run_full_sync(connector, db)

        assert stored["attachment_200"] in db.kept_records

    async def test_an_issue_that_fails_to_build_is_kept_closed(self, jira, db, store, search) -> None:
        connector, stored = await self._synced(jira, db, store, search)
        # Grants Jira may no longer give: its access was not read again.
        db.record_permissions["1001"] = [Permission(entity_type=EntityType.USER, email="dave@example.com", type=PermissionType.READ)]
        db.fail_lookup_for = {"1001"}

        graph = await run_full_sync(connector, db)

        eng_1 = db.records["1001"]
        assert eng_1.access_rule == AccessRule.RESTRICTED and eng_1.rewrite_permissions is True
        assert db.record_permissions["1001"] == [], "no one reads it, nor its file, until a sync builds it"
        assert eng_1.id == stored["1001"], "the same record: its links stay"
        assert self._missed(db, graph, stored) == {"1005", "1008"}, "it and its file keep their edges"
        assert json.loads(store.values_for("project_ENG")["failed_issue_attempts"]) == {"1001": 1}, "a first failure"

    async def test_an_issue_closed_after_a_failed_build_keeps_its_links(self, jira, db, store, search) -> None:
        connector, _ = await self._synced(jira, db, store, search)
        db.records["1001"].related_external_records = []  # as the scan loads it: the links are not read
        db.fail_lookup_for = {"1001"}
        closes: list[Any] = []
        write = db.on_new_records

        async def spy(records: list[tuple[Any, list[Any]]]) -> None:
            closes.extend(r for r, _ in records if r.external_record_id == "1001" and r.access_rule == AccessRule.RESTRICTED)
            await write(records)
        db.on_new_records = spy

        await run_full_sync(connector, db)

        assert closes and all(r.related_external_records is None for r in closes), (
            "not read, so the processor keeps its stored link edges")

    async def test_an_issue_that_fails_to_build_and_cannot_be_closed_is_not_kept(self, jira, db, store, search) -> None:
        connector, stored = await self._synced(jira, db, store, search)
        db.fail_lookup_for = {"1001"}
        write = db.on_new_records

        async def closing_fails(records: list[tuple[Any, list[Any]]]) -> None:
            if any(r.external_record_id == "1001" and r.access_rule == AccessRule.RESTRICTED for r, _ in records):
                raise RuntimeError("graph unavailable")
            await write(records)
        db.on_new_records = closing_fails

        graph = await run_full_sync(connector, db)

        assert self._missed(db, graph, stored) == {"1001", "attachment_200", "1005", "1008"}, (
            "its access cannot be shown to match Jira, so the unlink takes its edges, as before the keep")
        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()

    async def test_an_issue_whose_close_is_quarantined_is_not_kept(self, jira, db, store, search) -> None:
        connector, stored = await self._synced(jira, db, store, search)
        unclosed = db.records["1001"].model_copy()
        assert unclosed.source_updated_at, "a close would change it"
        db.fail_lookup_for = {"1001"}
        write = db.on_new_records

        async def schema_rejects_the_close(records: list[tuple[Any, list[Any]]]) -> None:
            if any(r.external_record_id == "1001" and r.access_rule == AccessRule.RESTRICTED for r, _ in records):
                # The processor quarantines a write the schema refuses: nothing is stored and nothing is raised.
                db.records["1001"] = unclosed
                db.fail_lookup_for = set()
                db.quarantined.add("1001")
                return
            await write(records)
        db.on_new_records = schema_rejects_the_close

        graph = await run_full_sync(connector, db)

        assert stored["1001"] not in db.kept_records
        assert self._missed(db, graph, stored) == {"1001", "attachment_200", "1005", "1008"}, (
            "still stored with its old grants, so the unlink takes its edges")

    async def test_a_closed_looking_issue_with_grants_whose_close_is_quarantined_is_not_kept(
        self, jira, db, store, search,
    ) -> None:
        connector, stored = await self._synced(jira, db, store, search)
        unclosed = db.records["1001"].model_copy(update={"access_rule": AccessRule.RESTRICTED, "source_updated_at": 0})
        db.records["1001"] = unclosed
        db.record_permissions["1001"] = [Permission(entity_type=EntityType.USER, email="dave@example.com", type=PermissionType.READ)]
        db.fail_lookup_for = {"1001"}
        write = db.on_new_records

        async def schema_rejects_the_close(records: list[tuple[Any, list[Any]]]) -> None:
            if any(r.external_record_id == "1001" and r.rewrite_permissions for r, _ in records):
                db.records["1001"] = unclosed
                db.fail_lookup_for = set()
                db.quarantined.add("1001")
                return
            await write(records)
        db.on_new_records = schema_rejects_the_close

        graph = await run_full_sync(connector, db)

        assert db.record_permissions["1001"], "the quarantined close left its grants"
        assert stored["1001"] not in db.kept_records, "reads back closed, but still has grants"
        assert self._missed(db, graph, stored) == {"1001", "attachment_200", "1005", "1008"}

    async def test_an_issue_built_this_sync_keeps_its_access(self, jira, db, store, search) -> None:
        connector, stored = await self._synced(jira, db, store, search)
        db.record_permissions["1004"] = [Permission(entity_type=EntityType.USER, email="dave@example.com", type=PermissionType.READ)]
        before = (db.records["1001"].access_rule, list(db.record_permissions["1001"]))
        # ENG-1 is built, but its file cannot be read: it is kept as it is. ENG-4 fails to build.
        db.fail_lookup_for = {"attachment_200", "1004"}

        graph = await run_full_sync(connector, db)

        assert before[0] != AccessRule.RESTRICTED
        assert (db.records["1001"].access_rule, db.record_permissions["1001"]) == before
        assert db.records["1004"].access_rule == AccessRule.RESTRICTED and db.record_permissions["1004"] == []
        assert self._missed(db, graph, stored) == {"1005", "1008"}

    async def test_an_issue_closed_after_a_failed_build_opens_again_next_sync(self, jira, db, store, search) -> None:
        connector, stored = await self._synced(jira, db, store, search)
        before = (db.records["1001"].access_rule, list(db.record_permissions["1001"]))
        assert before[0] != AccessRule.RESTRICTED, "a close would change it"
        db.fail_lookup_for = {"1001"}
        await run_full_sync(connector, db)
        assert db.records["1001"].access_rule == AccessRule.RESTRICTED, "closed"
        db.fail_lookup_for = set()

        await connector.run_sync()  # incremental: ENG-1 is unchanged in Jira

        assert (db.records["1001"].access_rule, db.record_permissions["1001"]) == before, "built with its access"
        assert db.records["1001"].id == stored["1001"]
        assert json.loads(store.values_for("project_ENG").get("failed_issue_attempts") or "{}") == {}

    async def test_an_incremental_sync_scans_nothing(self, jira, db, store, search) -> None:
        connector, _ = await self._synced(jira, db, store, search)
        await connector.run_sync()
        db.kept_records.clear()
        search.add("ENG", 0, [issue("1001", "ENG-1", ts(2), attachments=[attachment("200")])])
        db.fail_lookup_for = {"1001"}
        scanned: list[str] = []
        scan = db.get_records_in_record_group

        async def spy(connector_id: str, external_group_id: str, *args: Any, **kwargs: Any) -> list[Any]:  # noqa: ANN401
            scanned.append(external_group_id)
            return await scan(connector_id, external_group_id, *args, **kwargs)
        db.get_records_in_record_group = spy

        await connector.run_sync()

        assert "10000" not in scanned
        assert db.kept_records == []
        assert json.loads(store.values_for("project_ENG")["failed_issue_attempts"]) == {"1001": 1}

    async def test_the_personal_connector_keeps_an_issue_that_fails_to_build(self, jira, db, store, search) -> None:
        _, stored = await self._synced(jira, db, store, search)
        config = {"auth": {"authType": "API_TOKEN", "baseUrl": f"{BASE}/", "apiToken": FAKE_PAT}, "filters": {}}
        personal = JiraDataCenterPersonalConnector(
            logging.getLogger("test.jira_dc_personal"), db, store, FakeConfigService(CONNECTOR_ID, config),
            CONNECTOR_ID, "personal", "creator-user-1",
        )
        assert await personal.init() is True
        db.fail_lookup_for = {"1001"}
        db.full_sync = True

        await personal._sync_project_issues(db.record_groups["10000"], [], None)

        assert set(db.kept_records) == {stored["1001"], stored["attachment_200"]}


SPRINT_SCHEMA = "com.pyxis.greenhopper.jira:gh-sprint"
FLOAT_SCHEMA = "com.atlassian.jira.plugin.system.customfieldtypes:float"


def dc_field_list(sprint_id: str, points_id: str) -> httpx.Response:
    """GET /rest/api/2/field as Data Center answers it, with this instance's custom field ids."""
    return json_response([
        {"id": "summary", "name": "Summary", "custom": False, "navigable": True, "schema": {"type": "string", "system": "summary"}},
        {"id": EPIC_FIELD, "name": "Epic Link", "custom": True, "schema": {"type": "any", "custom": DC_EPIC_LINK_SCHEMA_CUSTOM}},
        {"id": "customfield_10005", "name": "Rank", "custom": True,
         "schema": {"type": "any", "custom": "com.pyxis.greenhopper.jira:gh-lexo-rank"}},
        {"id": "customfield_10300", "name": "Budget", "custom": True, "schema": {"type": "number", "custom": FLOAT_SCHEMA}},
        {"id": sprint_id, "name": "Sprint", "custom": True,
         "schema": {"type": "array", "items": "string", "custom": SPRINT_SCHEMA, "customId": int(sprint_id.split("_")[1])}},
        {"id": points_id, "name": "Story Points", "custom": True,
         "schema": {"type": "number", "custom": FLOAT_SCHEMA, "customId": int(points_id.split("_")[1])}},
    ])


def dc_sprint(sid: int, state: str, name: str, complete: str = "<null>") -> str:
    """Data Center's v2 API writes each sprint as the Java object's string form."""
    return (
        f"com.atlassian.greenhopper.service.sprint.Sprint@{sid:08x}[id={sid},rapidViewId=4,state={state},name={name},"
        f"startDate=2026-09-01T09:00:00.000+02:00,endDate=2026-09-14T17:00:00.000+02:00,completeDate={complete},"
        f"activatedDate=2026-09-01T09:05:00.000+02:00,sequence={sid},goal=,autoStartStop=false]"
    )


def dc_wont_do_issue(iid: str, key: str, updated: str, sprint_id: str, points_id: str) -> dict[str, Any]:
    ticket = issue(iid, key, updated)
    ticket["fields"].update({
        "status": {"name": "Closed", "id": "6", "statusCategory": {"id": 3, "key": "done", "colorName": "green", "name": "Done"}},
        "resolution": {"id": "10002", "name": "Won't Do", "description": "This will not be worked on."},
        "resolutiondate": ts(3),
        "labels": ["backend", "q4-goal"],
        "components": [{"id": "10100", "name": "API"}, {"id": "10101", "name": "Search"}],
        "fixVersions": [{"id": "10200", "name": "8.2.0", "released": False}, {"id": "10201", "name": "8.3.0", "released": False}],
        sprint_id: [
            dc_sprint(21, "CLOSED", "ENG Sprint 21, hardening", "2026-09-15T10:00:00.000+02:00"),
            dc_sprint(22, "ACTIVE", "ENG Sprint 22"),
        ],
        points_id: 3.5,
    })
    return ticket


def dc_plain_issue(iid: str, key: str, updated: str, sprint_id: str, points_id: str) -> dict[str, Any]:
    ticket = issue(iid, key, updated)
    ticket["fields"].update({
        "status": {"name": "Open", "id": "1", "statusCategory": {"id": 2, "key": "new", "colorName": "blue-gray", "name": "To Do"}},
        "resolution": None, "labels": [], "components": [], "fixVersions": [], sprint_id: None, points_id: None,
    })
    return ticket


class TestWorkStatusFields:
    """State category, releases, components, labels, sprints and story points are kept from the search answer."""

    @pytest.mark.parametrize(("sprint_id", "points_id"), [
        ("customfield_10101", "customfield_10106"),
        ("customfield_12310", "customfield_12312"),
    ])
    async def test_a_sync_stores_them_from_this_instances_own_fields(
        self, jira, db, store, search, sprint_id, points_id
    ) -> None:
        stub_site(jira, search)
        jira.on("GET", f"{API}/field", dc_field_list(sprint_id, points_id))
        search.add("ENG", 0, [
            dc_wont_do_issue("1001", "ENG-1", ts(3), sprint_id, points_id),
            dc_plain_issue("1002", "ENG-2", ts(4), sprint_id, points_id),
        ])
        connector, _ = await make_connector(db, store)

        await connector.run_sync()

        closed, plain = tickets(db)["1001"], tickets(db)["1002"]
        assert closed.state_category == "cancelled"
        assert closed.fix_versions == ["8.2.0", "8.3.0"]
        assert closed.components == ["API", "Search"]
        assert closed.labels == ["backend", "q4-goal"]
        assert closed.iterations == ["ENG Sprint 22", "ENG Sprint 21, hardening"], "the active sprint first"
        assert closed.story_points == 3.5
        assert plain.state_category == "not_started"
        assert (plain.fix_versions, plain.components, plain.labels, plain.iterations) == ([], [], [], [])
        assert plain.story_points is None

        asked = json.loads(jira.calls("POST", f"{API}/search")[0].content)["fields"]
        assert {"labels", "components", "fixVersions", "resolution", sprint_id, points_id, EPIC_FIELD} <= set(asked)
        assert "*all" not in asked and "customfield_10300" not in asked, "a float field named otherwise is not points"
        assert len(jira.calls("GET", f"{API}/field")) == 2, "at init (hierarchy and work fields), then the run's start"

    async def test_a_sprint_or_estimate_change_is_saved_on_the_next_sync(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        jira.on("GET", f"{API}/field", dc_field_list("customfield_10101", "customfield_10106"))
        search.add("ENG", 0, [dc_plain_issue("1001", "ENG-1", ts(3), "customfield_10101", "customfield_10106")])
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        assert tickets(db)["1001"].iterations == []

        search.pages.clear()
        search.add("ENG", 0, [dc_wont_do_issue("1001", "ENG-1", ts(5), "customfield_10101", "customfield_10106")])
        await connector.run_sync()

        saved = tickets(db)["1001"]
        assert saved.version == 1
        assert saved.iterations == ["ENG Sprint 22", "ENG Sprint 21, hardening"]
        assert saved.story_points == 3.5
        assert saved.state_category == "cancelled"
        assert len(jira.calls("GET", f"{API}/field")) == 3, "at init, then once at each run's start"

    async def test_an_unreadable_field_list_keeps_the_stored_sprints_and_points(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        jira.on("GET", f"{API}/field", dc_field_list("customfield_10101", "customfield_10106"))
        search.add("ENG", 0, [dc_wont_do_issue("1001", "ENG-1", ts(3), "customfield_10101", "customfield_10106")])
        first, _ = await make_connector(db, store)
        await first.run_sync()

        jira.on("GET", f"{API}/field", json_response({"errorMessages": ["Internal server error"]}, status=500))
        edited = dc_plain_issue("1001", "ENG-1", ts(5), "customfield_10101", "customfield_10106")
        edited["fields"]["labels"] = ["triaged"]
        search.pages.clear()
        search.add("ENG", 0, [edited])
        second, _ = await make_connector(db, store)
        await second.run_sync()

        assert second._work_field_ids is None
        assert len(jira.calls("GET", f"{API}/field")) == 4, "init and run start, for each connector"
        saved = tickets(db)["1001"]
        assert saved.version == 1
        assert saved.iterations == ["ENG Sprint 22", "ENG Sprint 21, hardening"], "unknown is not empty"
        assert saved.story_points == 3.5
        assert saved.labels == ["triaged"], "fields the search returned are still saved"

    async def test_a_stored_ticket_the_typed_read_cannot_build_is_not_overwritten(self, jira, db, store, search) -> None:
        """Neo4j and ArangoDB answer None for a stored ticket they cannot build: the update would clear its sprints."""
        stub_site(jira, search)
        jira.on("GET", f"{API}/field", dc_field_list("customfield_10101", "customfield_10106"))
        search.add("ENG", 0, [dc_wont_do_issue("1001", "ENG-1", ts(3), "customfield_10101", "customfield_10106")])
        first, _ = await make_connector(db, store)
        await first.run_sync()

        jira.on("GET", f"{API}/field", json_response({"errorMessages": ["Internal server error"]}, status=500))
        edited = dc_plain_issue("1001", "ENG-1", ts(5), "customfield_10101", "customfield_10106")
        edited["fields"]["labels"] = ["triaged"]
        search.pages.clear()
        search.add("ENG", 0, [edited])
        db.typed_unbuildable.add("1001")
        second, _ = await make_connector(db, store)
        await second.run_sync()

        saved = tickets(db)["1001"]
        assert saved.iterations == ["ENG Sprint 22", "ENG Sprint 21, hardening"]
        assert saved.story_points == 3.5
        assert saved.labels != ["triaged"], "the write waits until the stored ticket can be read"

    async def test_a_field_created_between_runs_is_read_by_the_next_run(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        full = json.loads(dc_field_list("customfield_10101", "customfield_10106").content)
        without_points = [f for f in full if f["id"] != "customfield_10106"]
        jira.on("GET", f"{API}/field", json_response(without_points))
        search.add("ENG", 0, [dc_plain_issue("1001", "ENG-1", ts(3), "customfield_10101", "customfield_10106")])
        connector, _ = await make_connector(db, store)
        await connector.run_sync()
        assert "customfield_10106" not in json.loads(jira.calls("POST", f"{API}/search")[0].content)["fields"]

        jira.on("GET", f"{API}/field", json_response(full))
        search.pages.clear()
        search.add("ENG", 0, [dc_wont_do_issue("1001", "ENG-1", ts(5), "customfield_10101", "customfield_10106")])
        await connector.run_sync()

        asked = json.loads(jira.calls("POST", f"{API}/search")[-1].content)["fields"]
        assert "customfield_10106" in asked, "the same connector instance reads the new field"
        assert tickets(db)["1001"].story_points == 3.5

    async def test_a_failed_read_keeps_the_last_good_field_list(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        jira.on("GET", f"{API}/field", dc_field_list("customfield_10101", "customfield_10106"))
        search.add("ENG", 0, [dc_plain_issue("1001", "ENG-1", ts(3), "customfield_10101", "customfield_10106")])
        connector, _ = await make_connector(db, store)
        await connector.run_sync()

        jira.on("GET", f"{API}/field", json_response({"errorMessages": ["Internal server error"]}, status=500))
        search.pages.clear()
        search.add("ENG", 0, [dc_wont_do_issue("1001", "ENG-1", ts(5), "customfield_10101", "customfield_10106")])
        await connector.run_sync()

        asked = json.loads(jira.calls("POST", f"{API}/search")[-1].content)["fields"]
        assert {"customfield_10101", "customfield_10106", EPIC_FIELD} <= set(asked)
        assert tickets(db)["1001"].iterations == ["ENG Sprint 22", "ENG Sprint 21, hardening"]
        assert tickets(db)["1001"].story_points == 3.5


# What Jira answers an account without Jira product access, by shape (names, keys and emails invented): /myself
# answers 200 with no application role, the only role is one the account does not hold, and projects stay listed.
DC_DISCOVERY_ROLE = {
    "key": "jira-product-discovery", "name": "Jira Product Discovery", "groups": ["discovery-users"],
    "defaultGroups": ["discovery-users"], "selectedByDefault": False, "defined": True, "numberOfSeats": 3,
    "remainingSeats": 0, "userCount": 3, "userCountDescription": "users", "hasUnlimitedSeats": False, "platform": False,
}


def dc_myself(*roles: str) -> dict[str, Any]:
    return {"self": f"{BASE}{API}/user?username=carol", "key": "carol-key", "name": "carol",
            "emailAddress": "carol@example.com", "displayName": "Carol", "active": True, "timeZone": "UTC",
            "groups": {"size": 2, "items": []},
            "applicationRoles": {"size": len(roles), "items": [{"key": r, "name": r} for r in roles]},
            "expand": "groups,applicationRoles"}


def dc_product_group(jira: AtlassianApiStub, *answers: tuple[str, ...], group: str = "jira-software-users") -> None:
    """The product group's members, one answer per read (the last repeats); other groups as on the stub site."""
    queue = list(answers)

    def members(request: httpx.Request) -> httpx.Response:
        if AtlassianApiStub.query(request)["groupname"] == group:
            keys = queue.pop(0) if len(queue) > 1 else queue[0]
            return json_response({"values": [{"key": k} for k in keys], "isLast": True})
        return json_response({"values": [{"key": k} for k in ("alice-key", "carol-key")], "isLast": True})

    jira.on("GET", f"{API}/group/member", members)


def dc_lose_product_access(jira: AtlassianApiStub, *, myself: dict[str, Any]) -> None:
    jira.on("GET", f"{API}/applicationrole", json_response([DC_DISCOVERY_ROLE]))
    dc_product_group(jira, ("d1-key", "d2-key", "d3-key"), group="discovery-users")
    jira.on("GET", f"{API}/myself", myself)


class TestTheConnectorsAccountLosesProductAccess:
    """As on Cloud: a product access read that takes the connector's own account out, or many linked accounts, is
    confirmed by /myself and a second read; once confirmed, access goes at once, and for the connector's own account
    the sync stops before it reads or removes any content."""

    async def _licensed(self, jira, db, store, search) -> tuple[JiraDataCenterConnector, Notifications]:
        stub_site(jira, search)
        jira.on("GET", f"{API}/myself", dc_myself("jira-software"))
        connector, notes = await make_connector(db, store)
        await connector.run_sync()
        assert "carol-key" in {u.source_user_id for u in db.app_users}
        notes.sent.clear()
        return connector, notes

    async def test_a_confirmed_loss_withdraws_access_then_stops_before_reading_content(self, jira, db, store, search) -> None:
        connector, notes = await self._licensed(jira, db, store, search)
        dc_lose_product_access(jira, myself=dc_myself())
        since, searched = len(jira.requests), len(search.jql)

        with pytest.raises(ReconnectRequiredError) as stopped:
            await connector.run_sync()

        assert {u.source_user_id for u in db.withdrawn_users} == set(LICENSED)
        assert set(db.withdrawals_dropping_grants) == {True}
        assert getattr(db, "authenticator_unlinked", False)
        assert f"{API}/project" not in [r.url.path for r in jira.requests[since:]], "no project is listed"
        assert len(search.jql) == searched, "no issue is read"
        (notice,) = notes.sent
        assert "Jira product access" in notice["message"] and "expired" not in notice["message"]
        assert classify_sync_error(stopped.value)["code"] == "permission"

    async def test_myself_showing_a_role_the_groups_do_not_is_read_as_unread(self, jira, db, store, search) -> None:
        connector, _ = await self._licensed(jira, db, store, search)
        dc_lose_product_access(jira, myself=dc_myself("jira-software"))
        since = len(jira.requests)

        await connector.run_sync()

        assert db.withdrawn_users == []
        assert f"{API}/project" in [r.url.path for r in jira.requests[since:]], "the sync carries on"

    async def test_a_confirmed_mass_drop_withdraws_at_once_and_warns_once(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        many = [user(f"u{i}-key", f"u{i}", f"u{i}@example.com") for i in range(12)]
        jira.on("GET", f"{API}/user/list", json_response({"values": [user("carol-key", "carol", "carol@example.com"), *many],
                                                         "isLast": True}))
        db.platform_users = [type("U", (), {"email": e})() for e in ["carol@example.com", *(u["emailAddress"] for u in many)]]
        jira.on("GET", f"{API}/myself", dc_myself("jira-software"))
        dc_product_group(jira, ("carol-key", *(u["key"] for u in many)))
        connector, notes = await make_connector(db, store)
        await connector.run_sync()
        assert len(db.app_users) >= 13
        notes.sent.clear()
        dc_product_group(jira, ("carol-key",))

        await connector.run_sync()

        assert sorted(u.source_user_id for u in db.withdrawn_users) == sorted(u["key"] for u in many)
        (notice,) = [n for n in notes.sent if "removed users without Jira access" in n["title"]]
        assert "12 of 13 linked Jira users no longer have Jira product access" in notice["message"]

    async def test_the_link_pass_of_a_connector_just_started_confirms_and_stops_on_its_own_account(
        self, jira, db, store, search,
    ) -> None:
        await self._licensed(jira, db, store, search)
        connector, notes = await make_connector(db, store)
        dc_lose_product_access(jira, myself=dc_myself())
        db.authenticator_unlinked = False
        since = len(jira.requests)

        with pytest.raises(ReconnectRequiredError):
            await connector._link_users_and_groups()

        assert any(r.url.path == f"{API}/myself" and AtlassianApiStub.query(r).get("expand") == "applicationRoles"
                   for r in jira.requests[since:]), "the loss is confirmed before anyone loses access"
        assert {u.source_user_id for u in db.withdrawn_users} == set(LICENSED)
        assert db.authenticator_unlinked
        (notice,) = notes.sent
        assert "Jira product access" in notice["message"] and "reconnect" in notice["message"]

    async def test_a_confirmed_mass_drop_in_the_link_pass_warns_once(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        many = [user(f"u{i}-key", f"u{i}", f"u{i}@example.com") for i in range(12)]
        jira.on("GET", f"{API}/user/list", json_response({"values": [user("carol-key", "carol", "carol@example.com"), *many],
                                                         "isLast": True}))
        db.platform_users = [type("U", (), {"email": e})() for e in ["carol@example.com", *(u["emailAddress"] for u in many)]]
        jira.on("GET", f"{API}/myself", dc_myself("jira-software"))
        dc_product_group(jira, ("carol-key", *(u["key"] for u in many)))
        connector, notes = await make_connector(db, store)
        await connector.run_sync()
        notes.sent.clear()
        dc_product_group(jira, ("carol-key",))

        await connector._link_users_and_groups()

        assert sorted(u.source_user_id for u in db.withdrawn_users) == sorted(u["key"] for u in many)
        (notice,) = [n for n in notes.sent if "removed users without Jira access" in n["title"]]
        assert "12 of 13 linked Jira users no longer have Jira product access" in notice["message"]

    async def test_an_unconfirmed_read_that_left_the_connectors_account_out_makes_no_new_link_for_it(
        self, jira, db, store, search,
    ) -> None:
        stub_site(jira, search)
        jira.on("GET", f"{API}/myself", dc_myself("jira-software"))
        dc_product_group(jira, ("alice-key",))
        connector, _ = await make_connector(db, store)
        registered: list[str | None] = []
        original = connector.register_authenticated_source_user

        async def spy(email: str | None, source_user_id: str | None, **kwargs: object) -> None:
            registered.append(source_user_id)
            await original(email, source_user_id, **kwargs)

        connector.register_authenticated_source_user = spy

        # /myself shows a Jira role the product group does not: the read is unread.
        await connector.run_sync()

        assert "carol-key" not in {u.source_user_id for u in db.app_users}
        assert registered == []

    async def test_a_confirming_role_read_that_fails_leaves_project_grants_to_the_first_read(
        self, jira, db, store, search,
    ) -> None:
        connector, _ = await self._licensed(jira, db, store, search)
        before = acl_summary(db.record_group_permissions["10000"])
        dc_product_group(jira, tuple(k for k in LICENSED if k != "carol-key"))
        jira.on("GET", f"{API}/myself", dc_myself())
        role = [{"key": "jira-software", "groups": ["jira-software-users"]}]
        answers = [json_response(role), json_response({"errorMessages": ["forbidden"]}, status=403)]
        jira.on("GET", f"{API}/applicationrole", lambda r: answers.pop(0) if len(answers) > 1 else answers[0])

        await connector.run_sync()

        assert db.withdrawn_users == [], "unconfirmed: nobody withdrawn"
        assert acl_summary(db.record_group_permissions["10000"]) == before

    async def test_a_link_pass_whose_authenticator_unlink_fails_still_tells_the_owner(self, jira, db, store, search) -> None:
        connector, notes = await self._licensed(jira, db, store, search)
        dc_lose_product_access(jira, myself=dc_myself())
        connector.data_entities_processor.unlink_authenticator = AsyncMock(side_effect=RuntimeError("store down"))

        with pytest.raises(ReconnectRequiredError):
            await connector._link_users_and_groups()

        (notice,) = notes.sent
        assert "Jira product access" in notice["message"]

    async def test_a_withdrawal_the_permission_write_gate_skips_is_not_reported(self, jira, db, store, search) -> None:
        stub_site(jira, search)
        many = [user(f"u{i}-key", f"u{i}", f"u{i}@example.com") for i in range(12)]
        jira.on("GET", f"{API}/user/list", json_response({"values": [user("carol-key", "carol", "carol@example.com"), *many],
                                                         "isLast": True}))
        db.platform_users = [type("U", (), {"email": e})() for e in ["carol@example.com", *(u["emailAddress"] for u in many)]]
        jira.on("GET", f"{API}/myself", dc_myself("jira-software"))
        dc_product_group(jira, ("carol-key", *(u["key"] for u in many)))
        connector, notes = await make_connector(db, store)
        await connector.run_sync()
        notes.sent.clear()
        dc_product_group(jira, ("carol-key",))
        db.skip_permission_writes = True

        await connector.run_sync()

        assert [n for n in notes.sent if "removed users without Jira access" in n["title"]] == []
        assert connector._withdrawn_count == 0
