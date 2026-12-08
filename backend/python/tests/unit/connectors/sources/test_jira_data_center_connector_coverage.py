"""
Broad unit tests for jira_data_center.connector: rendered HTML block parsing,
issue extraction, filter option error paths, and smaller public/async paths that
were previously uncovered without standing up Jira DC.
"""

import inspect
import logging
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
import pytest
from fastapi.exceptions import HTTPException

from app.config.constants.arangodb import AccessRule, Connectors, MimeTypes, OriginTypes
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.connector.connector_service import ConnectorInitError
from app.connectors.core.registry.filters import IndexingFilterKey, ListOperator, SyncFilterKey
from app.models.blocks import ChildRecord, ChildType, GroupSubType
from app.ee.permission_sync.jira_issue_security import IssueSecurityContext, SchemeKnowledge
from app.connectors.sources.atlassian.jira_data_center.connector import (
    JiraDataCenterConnector,
)
from app.ee.permission_sync.jira_data_center import (
    GroupMemberships,
    GroupPickerPage,
    _normalize_jira_dc_group_row,
)
from app.models.entities import (
    AppUser,
    FileRecord,
    ProgressStatus,
    Record,
    RecordGroup,
    RecordGroupType,
    RecordType,
    TicketRecord,
)
from app.models.permission import EntityType, Permission, PermissionType
from app.services.graph_db.common.record_visibility import RecordVisibility
from app.utils.api_call import ApiCallError


def _make_logger() -> logging.Logger:
    log = logging.getLogger("test.jira.dc.cov")
    log.setLevel(logging.CRITICAL)
    return log


def _make_connector() -> JiraDataCenterConnector:
    logger = _make_logger()
    dep = MagicMock()
    dep.org_id = "org-dc-cov"
    dep.initialize = AsyncMock()
    dep.on_new_app_users = AsyncMock()
    dep.on_new_user_groups = AsyncMock()
    dep.on_new_records = AsyncMock()
    dep.on_new_record_groups = AsyncMock()
    dep.skips_permission_writes = AsyncMock(return_value=False)
    dep.on_record_deleted = AsyncMock()
    dep.on_new_app_roles = AsyncMock()
    dep.reindex_existing_records = AsyncMock()
    dep.get_all_active_users = AsyncMock(return_value=[])
    dep.get_all_app_users = AsyncMock(return_value=[])
    # Read when the field list is unknown, to keep the sprints and points stored: a stored ticket reads back
    # (an untyped stand-in, so nothing is kept). None would mean a stored ticket that cannot be built.
    dep.get_typed_record_by_external_id = AsyncMock(return_value=MagicMock())

    dsp = MagicMock()
    cs = MagicMock()
    cs.get_config = AsyncMock()
    conn = JiraDataCenterConnector(logger, dep, dsp, cs, "conn-dc-cov", "team", "u1")
    # These tests do not serve issue security: a project without a scheme.
    conn._load_issue_security = AsyncMock(return_value=IssueSecurityContext(knowledge=SchemeKnowledge.NONE))
    return conn


def _list_unavailable_resp() -> MagicMock:
    """``/user/list`` 404 so bulk falls back to ``/user/search`` in tests."""
    resp = MagicMock()
    resp.status = HttpStatusCode.NOT_FOUND.value
    resp.json = MagicMock(return_value={})
    resp.text = MagicMock(return_value="")
    return resp


def _ticket_record() -> TicketRecord:
    return TicketRecord(
        id=str(uuid4()),
        org_id="org-dc-cov",
        record_name="[PROJ-1] T",
        record_type=RecordType.TICKET,
        external_record_id="10042",
        version=1,
        origin=OriginTypes.CONNECTOR,
        connector_name=Connectors.JIRA_DATA_CENTER,
        connector_id="conn-dc-cov",
        mime_type=MimeTypes.BLOCKS.value,
        source_created_at=1700000000000,
        source_updated_at=1700000000000,
        weburl="https://jira.example/browse/PROJ-1",
        external_record_group_id="proj",
        record_group_type=RecordGroupType.PROJECT,
    )


def _file_record() -> FileRecord:
    return FileRecord(
        id=str(uuid4()),
        org_id="org-dc-cov",
        record_name="shot.png",
        record_type=RecordType.FILE,
        external_record_id="attachment_99",
        version=1,
        origin=OriginTypes.CONNECTOR,
        connector_name=Connectors.JIRA_DATA_CENTER,
        connector_id="conn-dc-cov",
        mime_type="image/png",
        parent_external_record_id="10042",
        parent_record_type=RecordType.TICKET,
        external_record_group_id="proj",
        record_group_type=RecordGroupType.PROJECT,
        is_file=True,
        source_updated_at=1700000000000,
    )


def _bind_async_transaction(conn: JiraDataCenterConnector, tx_store: MagicMock) -> None:
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=tx_store)
    cm.__aexit__ = AsyncMock(return_value=None)
    conn.data_store_provider.transaction = MagicMock(return_value=cm)


def _sample_project_row(**overrides) -> dict:
    row = {
        "id": "pid-1",
        "key": "PROJ",
        "name": "Project",
        "description": None,
        "url": "https://jira.example/browse/PROJ",
    }
    row.update(overrides)
    return row


def _record_group_proj() -> RecordGroup:
    return RecordGroup(
        org_id="org-dc-cov",
        name="Project",
        short_name="PROJ",
        external_group_id="pid-1",
        connector_name=Connectors.JIRA_DATA_CENTER,
        connector_id="conn-dc-cov",
        group_type=RecordGroupType.PROJECT,
    )


# -----------------------------------------------------------------------------
# init / filters / connectivity
# -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_init_rejects_empty_auth_type_whitespace_only():
    conn = _make_connector()
    conn.config_service.get_config = AsyncMock(
        return_value={"auth": {"authType": "   ", "baseUrl": "https://jira.example", "apiToken": "x"}}
    )
    with pytest.raises(ConnectorInitError, match="unsupported authType"):
        await conn.init()


@pytest.mark.parametrize(
    "configure_mock, expect_ok",
    [
        pytest.param(lambda r: setattr(r, "status", HttpStatusCode.FORBIDDEN.value), False),
        pytest.param(lambda r: setattr(r, "status", HttpStatusCode.OK.value), True),
    ],
)
@pytest.mark.asyncio
async def test_connection_and_access_status_branches(configure_mock, expect_ok: bool):
    conn = _make_connector()
    conn.data_source = MagicMock()

    resp = MagicMock()
    configure_mock(resp)
    ds = MagicMock()
    ds.get_current_user_v2 = AsyncMock(return_value=resp)

    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        assert await conn.test_connection_and_access() is expect_ok


@pytest.mark.asyncio
async def test_connection_and_access_handles_exception_without_crash():
    conn = _make_connector()
    conn.data_source = MagicMock()
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, side_effect=OSError("net")):
        assert await conn.test_connection_and_access() is False


@pytest.mark.asyncio
async def test_get_project_options_bad_http():
    conn = _make_connector()
    bad = MagicMock()
    bad.status = 500

    ds = MagicMock()
    ds.list_projects_get_v2 = AsyncMock(return_value=bad)

    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        with pytest.raises(ApiCallError, match="Failed to fetch projects: HTTP 500") as raised:
            await conn._get_project_options(1, 10, None)
    assert raised.value.status_code == 500


@pytest.mark.asyncio
async def test_get_project_options_json_parse_none():
    conn = _make_connector()
    resp = MagicMock()
    resp.status = HttpStatusCode.OK.value

    ds = MagicMock()
    ds.list_projects_get_v2 = AsyncMock(return_value=resp)

    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        with patch.object(conn, "_safe_json_parse", return_value=None):
            with pytest.raises(RuntimeError, match="Failed to parse project list response"):
                await conn._get_project_options(1, 10, None)


@pytest.mark.asyncio
async def test_get_project_options_unexpected_json_shape():
    conn = _make_connector()
    resp = MagicMock()
    resp.status = HttpStatusCode.OK.value

    ds = MagicMock()
    ds.list_projects_get_v2 = AsyncMock(return_value=resp)

    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        with patch.object(conn, "_safe_json_parse", return_value={"not": "a list"}):
            with pytest.raises(RuntimeError, match="Unexpected project list shape"):
                await conn._get_project_options(1, 10, None)


@pytest.mark.asyncio
async def test_get_project_options_pagination_has_more():
    conn = _make_connector()
    resp = MagicMock()
    resp.status = HttpStatusCode.OK.value

    ds = MagicMock()
    ds.list_projects_get_v2 = AsyncMock(return_value=resp)
    plist = [{"key": k, "name": k} for k in "ABCDEFG"]

    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        with patch.object(conn, "_safe_json_parse", return_value=plist):
            first = await conn._get_project_options(page=1, limit=4, search=None)
            assert first.success and len(first.options) == 4 and first.has_more is True

            second = await conn._get_project_options(page=2, limit=4, search=None)
            assert len(second.options) == 3 and second.has_more is False


@pytest.mark.asyncio
async def test_incremental_sync_delegates_to_run_sync():
    conn = _make_connector()
    with patch.object(JiraDataCenterConnector, "run_sync", new_callable=AsyncMock) as rs:
        await conn.run_incremental_sync()
        rs.assert_awaited_once()


@pytest.mark.asyncio
async def test_webhook_notification_is_safe_noop():
    conn = _make_connector()
    await conn.handle_webhook_notification({"ignored": True})


@pytest.mark.asyncio
async def test_get_signed_url_empty():
    assert await _make_connector().get_signed_url(_ticket_record()) == ""


# -----------------------------------------------------------------------------
# Timestamps / JSON
# -----------------------------------------------------------------------------


def test_parse_jira_timestamp_variants_coverage():
    conn = _make_connector()
    ms = conn._parse_jira_timestamp("2024-06-01T12:34:56.789+0000")
    assert ms > 0
    conn._parse_jira_timestamp("2024-06-02T09:08:07+0200")

    stripped = conn._parse_jira_timestamp("2024-03-03T08:07:06+03:30")
    assert stripped > 0

    z = conn._parse_jira_timestamp("2025-01-01T01:02:03.004Z")
    assert z > 0

    assert conn._parse_jira_timestamp("") == 0
    assert conn._parse_jira_timestamp("not-any-date-format-xyz-unparseable-string") == 0


def test_safe_json_parse_error_branch():
    conn = _make_connector()
    resp = MagicMock()
    resp.json.side_effect = ValueError("boom")
    assert conn._safe_json_parse(resp, "unit") is None


# -----------------------------------------------------------------------------
# Issue parsing helpers
# -----------------------------------------------------------------------------


class TestParseIssueLinks:
    def test_empty_issue(self):
        conn = _make_connector()
        assert conn._parse_issue_links({}) == []
        assert conn._parse_issue_links(None) == []  # type: ignore[arg-type]

    def test_skips_non_outward_links(self):
        conn = _make_connector()
        issue = {
            "fields": {
                "issuelinks": [
                    {"type": {"name": "Relates"}, "inwardIssue": {"id": "2"}},
                    {"type": {}, "outwardIssue": {"id": "ignored"}},
                    "not-a-dict",
                ]
            }
        }
        assert conn._parse_issue_links(issue) == []

    def test_outward_link_record(self):
        conn = _make_connector()
        issue = {
            "fields": {
                "issuelinks": [
                    {"type": {"outward": "blocks", "name": "Blocks"}, "outwardIssue": {"id": "2001"}},
                ]
            }
        }
        rows = conn._parse_issue_links(issue)
        assert len(rows) == 1 and rows[0].external_record_id == "2001"

    def test_parse_exception_logged_and_continues(self):
        conn = _make_connector()
        issue = {
            "fields": {
                "issuelinks": [
                    {"type": {"outward": "blocks"}, "outwardIssue": {"id": "1"}},
                ]
            }
        }
        with patch(
            "app.connectors.sources.atlassian.jira_data_center.connector.map_relationship_type",
            side_effect=RuntimeError("boom"),
        ):
            assert conn._parse_issue_links(issue) == []


class TestExtractIssueData:
    def test_full_issue_shape(self):
        conn = _make_connector()
        u = AppUser(
            app_name=Connectors.JIRA_DATA_CENTER,
            connector_id="conn-dc-cov",
            source_user_id="acc-77",
            org_id="org-dc-cov",
            email="u@example.com",
            full_name="U One",
            is_active=True,
        )
        mapper = MagicMock()
        mapper.map_type.return_value = "Task"
        mapper.map_status.return_value = "Open"
        mapper.map_priority.return_value = "High"
        conn.value_mapper = mapper

        issue = {
            "id": "10",
            "key": "K-1",
            "fields": {
                "summary": "Title",
                "description": {"type": "paragraph", "content": [{"type": "text", "text": "d"}]},
                "issuetype": {"name": "Epic", "subtask": False},
                "parent": {"id": "p1", "key": "P-99"},
                "status": {"name": "Doing"},
                "priority": {"name": "Highest"},
                "creator": {"accountId": "acc-77", "displayName": "U One"},
                "reporter": {"accountId": "acc-77", "displayName": "U Rep"},
                "assignee": {"accountId": "acc-77", "displayName": "U Asm"},
                "created": "2024-01-15T10:30:45.123+0000",
                "updated": "2024-01-16T10:30:45+0000",
            },
        }

        row = conn._extract_issue_data(issue, {"acc-77": u})
        assert row["issue_key"] == "K-1"
        assert row["is_epic"] is True
        assert row["parent_external_id"] == "p1"
        assert "Issue Type:" in row["description"]
        assert row["creator_email"] == "u@example.com"
        mapper.map_type.assert_called_once_with("Epic")


@pytest.mark.asyncio
async def test_stream_record_ticket_happy():
    conn = _make_connector()
    conn.data_source = MagicMock()

    with patch.object(conn, "init", new_callable=AsyncMock):
        with patch.object(
            conn, "_process_issue_blockgroups_for_streaming", new_callable=AsyncMock, return_value=b'{"blocks": []}'
        ) as sb:
            rec = _ticket_record()
            resp = await conn.stream_record(rec)
            sb.assert_awaited_once()
            assert resp.media_type == MimeTypes.BLOCKS.value


@pytest.mark.asyncio
async def test_stream_record_file_ok():
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.site_url = "https://jira.example"

    ds = _mock_ds_secure_attachment_ok(b"png-bytes")

    with patch.object(conn, "init", new_callable=AsyncMock):
        with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            sr = await conn.stream_record(_file_record())
            assert sr is not None


@pytest.mark.asyncio
async def test_stream_record_unsupported_raises():
    conn = _make_connector()
    bad_rec = MagicMock()
    bad_rec.external_record_id = "x"
    bad_rec.record_type = RecordType.MESSAGE
    bad_rec.is_placeholder = False
    with patch.object(conn, "init", new_callable=AsyncMock):
        with pytest.raises(HTTPException) as exc_info:
            await conn.stream_record(bad_rec)
        assert exc_info.value.status_code == 400
        assert "Unsupported record type" in exc_info.value.detail


@pytest.mark.asyncio
async def test_reindex_early_exit_and_raises_without_ds():
    conn = _make_connector()
    await conn.reindex_records([])
    conn.data_source = None
    with pytest.raises(Exception, match="DataSource not initialized"):
        await conn.reindex_records([_ticket_record()])


@pytest.mark.asyncio
async def test_check_and_fetch_updated_record_unsupported_returns_none():
    conn = _make_connector()
    rec = MagicMock()
    rec.id = "rid"
    rec.record_type = RecordType.MESSAGE

    row = await conn._check_and_fetch_updated_record(rec)
    assert row is None


# -----------------------------------------------------------------------------
# Group row normalizer + filter routing + init / datasource + sync / permissions
# -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, expected",
    [
        ({}, None),
        # On DC, the name is the group's only identifier: an id in a row is not a second key.
        ({"name": "g"}, {"name": "g", "groupId": "g"}),
        ({"groupId": "1"}, None),
        ({"name": "gn", "groupId": "gid"}, {"name": "gn", "groupId": "gn"}),
        ({"name": "gn", "id": "i2"}, {"name": "gn", "groupId": "gn"}),
    ],
)
def test_normalize_jira_dc_group_row(raw, expected):
    assert _normalize_jira_dc_group_row(raw) == expected


@pytest.mark.asyncio
async def test_get_filter_options_unsupported_key_raises():
    conn = _make_connector()
    with pytest.raises(ValueError, match="Unsupported filter key"):
        await conn.get_filter_options("unknown_filter", page=1, limit=10)


@pytest.mark.asyncio
async def test_get_project_options_search_filters_projects():
    conn = _make_connector()
    resp = MagicMock()
    resp.status = HttpStatusCode.OK.value
    ds = MagicMock()
    ds.list_projects_get_v2 = AsyncMock(return_value=resp)
    plist = [
        {"key": "ALPHA", "name": "Alpha One"},
        {"key": "BETA", "name": "Other"},
        {"key": "ALP2", "name": "Alpine"},
    ]
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        with patch.object(conn, "_safe_json_parse", return_value=plist):
            out = await conn._get_project_options(page=1, limit=10, search="alp")
            assert out.success
            keys = {o.id for o in out.options}
            assert keys == {"ALPHA", "ALP2"}
            assert out.has_more is False


@pytest.mark.asyncio
async def test_init_success_sets_clients():
    conn = _make_connector()
    conn.config_service.get_config = AsyncMock(
        return_value={
            "auth": {
                "authType": "API_TOKEN",
                "baseUrl": "https://jira.dc.example",
                "apiToken": "tok",
            }
        }
    )
    mock_jc = MagicMock()
    with patch(
        "app.connectors.sources.atlassian.jira_data_center.connector.JiraClient.build_from_services",
        new_callable=AsyncMock,
        return_value=mock_jc,
    ):
        ok = await conn.init()
    assert ok is True
    assert conn.external_client is mock_jc
    assert conn.site_url == "https://jira.dc.example"
    assert conn.data_source is not None


@pytest.mark.asyncio
async def test_init_unsupported_auth_raises():
    conn = _make_connector()
    conn.config_service.get_config = AsyncMock(
        return_value={"auth": {"authType": "OAUTH", "baseUrl": "https://x"}}
    )
    with pytest.raises(ConnectorInitError, match="unsupported authType"):
        await conn.init()


@pytest.mark.asyncio
async def test_init_missing_base_url_raises():
    conn = _make_connector()
    conn.config_service.get_config = AsyncMock(
        return_value={"auth": {"authType": "API_TOKEN", "baseUrl": "  ", "apiToken": "t"}}
    )
    with pytest.raises(ConnectorInitError, match="baseUrl is required"):
        await conn.init()


@pytest.mark.asyncio
async def test_init_build_raises():
    conn = _make_connector()
    conn.config_service.get_config = AsyncMock(
        return_value={"auth": {"authType": "API_TOKEN", "baseUrl": "https://x", "apiToken": "t"}}
    )
    with patch(
        "app.connectors.sources.atlassian.jira_data_center.connector.JiraClient.build_from_services",
        new_callable=AsyncMock,
        side_effect=RuntimeError("boom"),
    ):
        with pytest.raises(ConnectorInitError, match="boom"):
            await conn.init()


@pytest.mark.asyncio
async def test_get_fresh_datasource_requires_init():
    conn = _make_connector()
    conn.external_client = None
    with pytest.raises(HTTPException) as exc_info:
        await conn._get_fresh_datasource()
    assert exc_info.value.status_code == 409


@pytest.mark.asyncio
async def test_run_sync_early_exit_no_active_users():
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.data_entities_processor.get_all_active_users = AsyncMock(return_value=[])
    with patch(
        "app.connectors.sources.atlassian.jira_data_center.connector.load_connector_filters",
        new_callable=AsyncMock,
        return_value=(None, None),
    ):
        await conn.run_sync()


@pytest.mark.asyncio
async def test_run_sync_happy_path_heavy_mock():
    conn = _make_connector()
    conn.data_source = MagicMock()
    u = AppUser(
        app_name=Connectors.JIRA_DATA_CENTER,
        connector_id=conn.connector_id,
        source_user_id="a1",
        org_id="org-dc-cov",
        email="e@example.com",
        full_name="E",
        is_active=True,
    )
    conn.data_entities_processor.get_all_active_users = AsyncMock(return_value=[MagicMock()])
    with patch(
        "app.connectors.sources.atlassian.jira_data_center.connector.load_connector_filters",
        new_callable=AsyncMock,
        return_value=(None, None),
    ):
        with patch.object(conn, "_fetch_users", new_callable=AsyncMock, return_value=[u]), \
                patch.object(conn, "_eligible_users", new_callable=AsyncMock, side_effect=lambda users: users):
            with patch.object(conn, "_sync_user_groups", new_callable=AsyncMock, return_value=GroupMemberships({})):
                with patch.object(
                    conn, "_fetch_projects", new_callable=AsyncMock, return_value=([], []),
                ):
                    with patch.object(conn, "_sync_project_roles", new_callable=AsyncMock):
                        with patch.object(conn, "_sync_project_lead_roles", new_callable=AsyncMock):
                            with patch.object(
                                conn.issues_sync_point,
                                "read_sync_point",
                                new_callable=AsyncMock,
                                return_value=None,
                            ):
                                with patch.object(
                                    conn.issues_sync_point,
                                    "update_sync_point",
                                    new_callable=AsyncMock,
                                ):
                                    with patch.object(
                                        conn, "_sync_all_project_issues", new_callable=AsyncMock,
                                    ) as spi:
                                        spi.return_value = {
                                            "total_synced": 0, "new_count": 0, "updated_count": 0,
                                        }
                                        await conn.run_sync()
    conn.data_entities_processor.on_new_app_users.assert_awaited()
    conn.data_entities_processor.on_new_record_groups.assert_awaited_with([])


@pytest.mark.asyncio
async def test_get_issues_sync_checkpoint_exception_returns_none():
    conn = _make_connector()
    conn.issues_sync_point.read_sync_point = AsyncMock(side_effect=OSError("etcd"))
    assert await conn._get_issues_sync_checkpoint() is None


@pytest.mark.asyncio
async def test_get_issues_sync_checkpoint_returns_time():
    conn = _make_connector()
    conn.issues_sync_point.read_sync_point = AsyncMock(return_value={"last_sync_time": 99})
    assert await conn._get_issues_sync_checkpoint() == 99


@pytest.mark.asyncio
async def test_update_issues_sync_checkpoint_no_op_when_idle():
    conn = _make_connector()
    conn.issues_sync_point.update_sync_point = AsyncMock()
    await conn._update_issues_sync_checkpoint(
        {"total_synced": 0, "new_count": 0, "updated_count": 0}, project_count=0,
    )
    conn.issues_sync_point.update_sync_point.assert_not_called()


@pytest.mark.asyncio
async def test_update_issues_sync_checkpoint_writes_on_activity():
    conn = _make_connector()
    conn.issues_sync_point.update_sync_point = AsyncMock()
    await conn._update_issues_sync_checkpoint(
        {"total_synced": 1, "new_count": 1, "updated_count": 0}, project_count=0,
    )
    conn.issues_sync_point.update_sync_point.assert_awaited_once()


@pytest.mark.asyncio
async def test_update_project_sync_checkpoint_preserves_existing():
    conn = _make_connector()
    conn.issues_sync_point.read_sync_point = AsyncMock(
        return_value={"last_sync_time": 1, "last_issue_updated": 2},
    )
    conn.issues_sync_point.update_sync_point = AsyncMock()
    await conn._update_project_sync_checkpoint("K", last_sync_time=10)
    call_kw = conn.issues_sync_point.update_sync_point.call_args[0][1]
    assert call_kw["last_sync_time"] == 10
    assert call_kw["last_issue_updated"] == 2


@pytest.mark.asyncio
async def test_fetch_users_paginates_and_maps_legacy_key():
    conn = _make_connector()
    conn.data_source = MagicMock()

    r1 = MagicMock()
    r1.status = HttpStatusCode.OK.value
    r1.json = MagicMock(return_value=[{"accountId": "a", "emailAddress": "x@y", "active": True}])
    r2 = MagicMock()
    r2.status = HttpStatusCode.OK.value
    r2.json = MagicMock(return_value=[])

    ds = MagicMock()
    ds.get_user_list_v2 = AsyncMock(return_value=_list_unavailable_resp())
    ds.get_user_search_v2 = AsyncMock(side_effect=[r1, r2])

    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        users = await conn._fetch_users()
    assert len(users) == 1 and users[0].source_user_id == "a"


@pytest.mark.asyncio
async def test_fetch_users_builds_name_to_source_id():
    conn = _make_connector()
    conn.data_source = MagicMock()

    r1 = MagicMock()
    r1.status = HttpStatusCode.OK.value
    r1.json = MagicMock(
        return_value=[
            {
                "name": "darshan",
                "key": "JIRAUSER10000",
                "emailAddress": "d@example.com",
                "active": True,
            }
        ]
    )
    r2 = MagicMock()
    r2.status = HttpStatusCode.OK.value
    r2.json = MagicMock(return_value=[])

    ds = MagicMock()
    ds.get_user_list_v2 = AsyncMock(return_value=_list_unavailable_resp())
    ds.get_user_search_v2 = AsyncMock(side_effect=[r1, r2])

    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        users = await conn._fetch_users()

    assert len(users) == 1
    assert users[0].source_user_id == "JIRAUSER10000"
    assert conn._dc_name_to_source_id["darshan"] == "JIRAUSER10000"


@pytest.mark.asyncio
async def test_sync_project_roles_resolves_top_level_username():
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn._dc_name_to_source_id = {"darshan": "JIRAUSER10000"}
    u = AppUser(
        app_name=Connectors.JIRA_DATA_CENTER,
        connector_id=conn.connector_id,
        source_user_id="JIRAUSER10000",
        org_id="org-dc-cov",
        email="d@example.com",
        full_name="Darshan",
        is_active=True,
    )
    list_resp = MagicMock()
    list_resp.status = HttpStatusCode.OK.value
    list_resp.json = MagicMock(
        return_value={"Administrators": "https://jira/rest/api/2/project/P/role/10002"}
    )
    role_resp = MagicMock()
    role_resp.status = HttpStatusCode.OK.value
    role_resp.json = MagicMock(
        return_value={
            "name": "Administrators",
            "actors": [
                {
                    "type": "atlassian-user-role-actor",
                    "name": "darshan",
                    "displayName": "Darshan",
                },
            ],
        }
    )

    ds = MagicMock()
    ds.get_project_roles_v2 = AsyncMock(return_value=list_resp)
    ds.get_project_role_v2 = AsyncMock(return_value=role_resp)

    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        await conn._sync_project_roles(["P"], [u], {})

    conn.data_entities_processor.on_new_app_roles.assert_awaited()
    args = conn.data_entities_processor.on_new_app_roles.call_args[0][0]
    assert len(args) == 1
    assert args[0][1] == [u]


@pytest.mark.asyncio
async def test_fetch_users_non_ok_raises():
    conn = _make_connector()
    conn.data_source = MagicMock()
    bad = MagicMock()
    bad.status = 500
    bad.text = MagicMock(return_value="err")
    ds = MagicMock()
    ds.get_user_list_v2 = AsyncMock(return_value=_list_unavailable_resp())
    ds.get_user_search_v2 = AsyncMock(return_value=bad)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        with pytest.raises(Exception, match="Failed to fetch users"):
            await conn._fetch_users()


@pytest.mark.asyncio
async def test_fetch_users_parses_values_wrapper():
    conn = _make_connector()
    conn.data_source = MagicMock()
    r = MagicMock()
    r.status = HttpStatusCode.OK.value
    r.json = MagicMock(return_value={"values": [{"key": "k1", "emailAddress": "a@b", "active": True}]})
    ds = MagicMock()
    ds.get_user_list_v2 = AsyncMock(return_value=_list_unavailable_resp())
    ds.get_user_search_v2 = AsyncMock(side_effect=[r, MagicMock(status=HttpStatusCode.OK.value, json=MagicMock(return_value=[]))])
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        users = await conn._fetch_users()
    assert len(users) == 1 and users[0].source_user_id == "k1"


@pytest.mark.asyncio
async def test_fetch_application_roles_ok():
    conn = _make_connector()
    conn.data_source = MagicMock()

    ok = MagicMock()
    ok.status = HttpStatusCode.OK.value
    ok.json = MagicMock(
        return_value=[
            {
                "key": "jira-software",
                "groups": [
                    "jira-administrators",
                    "jira-software-users",
                    "jira-system-administrators",
                ],
                "name": "Jira Software",
                "defaultGroups": ["jira-software-users"],
            },
        ]
    )
    ds = MagicMock()
    ds.get_all_application_roles_v2 = AsyncMock(return_value=ok)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        m = await conn._fetch_application_roles_to_groups_mapping()
    assert "jira-software" in m
    assert len(m["jira-software"]) == 3
    assert m["jira-software"][0]["name"] == "jira-administrators"


@pytest.mark.asyncio
async def test_fetch_application_roles_non_ok_returns_empty():
    conn = _make_connector()
    conn.data_source = MagicMock()
    bad = MagicMock()
    bad.status = 403
    bad.text = MagicMock(return_value="nope")
    ds = MagicMock()
    ds.get_all_application_roles_v2 = AsyncMock(return_value=bad)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        assert await conn._fetch_application_roles_to_groups_mapping() == {}
    assert conn._app_roles_forbidden is True


def _perm_resp():
    permissions = [
        {"permission": "OTHER", "holder": {"type": "group", "value": "x"}},
        {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "value": "gid1"}},
        {
            "permission": "BROWSE_PROJECTS",
            "holder": {"type": "applicationRole", "parameter": "jira-software"},
        },
        {
            "permission": "BROWSE_PROJECTS",
            "holder": {
                "type": "user",
                "parameter": "acc",
                "user": {"emailAddress": "u@example.com"},
            },
        },
        {"permission": "BROWSE_PROJECTS", "holder": {"type": "anyone"}},
        {
            "permission": "BROWSE_PROJECTS",
            "holder": {
                "type": "projectRole",
                "parameter": "10400",
                "projectRole": {"name": "Developers", "id": "10400"},
            },
        },
        {"permission": "BROWSE_PROJECTS", "holder": {"type": "projectLead"}},
        {
            "permission": "BROWSE_PROJECTS",
            "holder": {
                "type": "projectRole",
                "parameter": "1",
                "projectRole": {"name": "atlassian-addons-project-access"},
            },
        },
        {"permission": "BROWSE_PROJECTS", "holder": {"type": "unknownThing", "parameter": "z"}},
    ]
    sch = MagicMock()
    sch.status = HttpStatusCode.OK.value
    sch.json = MagicMock(return_value={"id": 10})
    grants = MagicMock()
    grants.status = HttpStatusCode.OK.value
    grants.json = MagicMock(return_value={"permissions": permissions})
    return sch, grants


@pytest.mark.asyncio
async def test_fetch_project_permission_scheme_dc_branches():
    conn = _make_connector()
    conn.data_source = MagicMock()
    sch, grants = _perm_resp()
    ds = MagicMock()
    ds.get_assigned_permission_scheme_v2 = AsyncMock(return_value=sch)
    ds.get_permission_scheme_grants_v2 = AsyncMock(return_value=grants)
    app_map = {
        "jira-software": [{"groupId": "expanded-g", "name": "E"}],
    }
    user_by_key = {"acc": AppUser(
        app_name=Connectors.JIRA_DATA_CENTER, connector_id="conn-dc-cov", source_user_id="acc",
        org_id="org-dc-cov", email="u@example.com", full_name="U", is_active=True,
    )}
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        perms = await conn._fetch_project_permission_scheme("PROJ", app_map, user_by_key)
    ds.get_permission_scheme_grants_v2.assert_awaited_once()
    types = {(p.entity_type, p.email, p.external_id) for p in perms}
    assert (EntityType.GROUP, None, "gid1") in types
    assert (EntityType.GROUP, None, "expanded-g") in types
    assert (EntityType.USER, "u@example.com", None) in types
    assert (EntityType.ORG, None, "anyone_authenticated") in types
    assert (EntityType.ROLE, None, "PROJ_10400") in types
    assert (EntityType.ROLE, None, "PROJ_projectLead") in types


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("parameter", "unfinished", "licensed", "granted"),
    [
        pytest.param("acc", False, None, False, id="not in a complete user list"),
        # The grants read does not expand holders, so the email on one is never read: on a list cut short the
        # project's stored access is kept instead.
        pytest.param("acc", True, None, False, id="user list cut short"),
        pytest.param("acc", True, {"other"}, False, id="user list cut short, no product access"),
        pytest.param("acc", True, {"acc"}, False, id="user list cut short, product access"),
        pytest.param("ann", False, None, False, id="a username is never read as a key"),
    ],
)
async def test_a_user_holder_outside_the_synced_users_is_never_granted_by_the_email_on_the_holder(
    parameter: str, unfinished: bool, licensed: set[str] | None, granted: bool,
) -> None:
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn._user_read_unfinished, conn._licensed_keys = unfinished, licensed
    conn._dc_name_to_source_id = {"ann": "ann-key"}
    users = {"ann-key": MagicMock(email="ann@example.com")}
    sch, grants = MagicMock(status=HttpStatusCode.OK.value), MagicMock(status=HttpStatusCode.OK.value)
    sch.json = MagicMock(return_value={"id": 10})
    grants.json = MagicMock(return_value={"permissions": [{"permission": "BROWSE_PROJECTS", "holder": {
        "type": "user", "parameter": parameter, "user": {"emailAddress": f"{parameter}@example.com", "active": True},
    }}]})
    ds = MagicMock()
    ds.get_assigned_permission_scheme_v2 = AsyncMock(return_value=sch)
    ds.get_permission_scheme_grants_v2 = AsyncMock(return_value=grants)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        perms = await conn._fetch_project_permission_scheme("PROJ", {}, users)
    assert bool(perms) is granted


@pytest.mark.asyncio
async def test_fetch_project_permission_scheme_group_uses_parameter():
    """DC permission schemes put the group name in ``holder.parameter``, not ``value``."""
    conn = _make_connector()
    conn.data_source = MagicMock()
    sch = MagicMock()
    sch.status = HttpStatusCode.OK.value
    sch.json = MagicMock(return_value={"id": 10000})
    grants = MagicMock()
    grants.status = HttpStatusCode.OK.value
    grants.json = MagicMock(
        return_value={
            "permissions": [
                {
                    "permission": "BROWSE_PROJECTS",
                    "holder": {
                        "type": "group",
                        "parameter": "jira-software-users",
                    },
                },
            ],
        }
    )
    ds = MagicMock()
    ds.get_assigned_permission_scheme_v2 = AsyncMock(return_value=sch)
    ds.get_permission_scheme_grants_v2 = AsyncMock(return_value=grants)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        perms = await conn._fetch_project_permission_scheme("TEST", {})
    ds.get_permission_scheme_grants_v2.assert_awaited_once_with(schemeId=10000)
    assert len(perms) == 1
    assert perms[0].entity_type == EntityType.GROUP
    assert perms[0].external_id == "jira-software-users"


@pytest.mark.asyncio
async def test_fetch_project_permission_scheme_user_resolved_via_user_by_key():
    """No holder expansion — a ``user`` grant resolves its email via ``user_by_key``."""
    conn = _make_connector()
    conn.data_source = MagicMock()
    sch = MagicMock()
    sch.status = HttpStatusCode.OK.value
    sch.json = MagicMock(return_value={"id": 10000})
    grants = MagicMock()
    grants.status = HttpStatusCode.OK.value
    grants.json = MagicMock(
        return_value={
            "permissions": [
                {
                    "permission": "BROWSE_PROJECTS",
                    "holder": {"type": "user", "parameter": "JIRAUSER10000"},
                },
            ],
        }
    )
    ds = MagicMock()
    ds.get_assigned_permission_scheme_v2 = AsyncMock(return_value=sch)
    ds.get_permission_scheme_grants_v2 = AsyncMock(return_value=grants)
    user_by_key = {
        "JIRAUSER10000": AppUser(
            app_name=Connectors.JIRA_DATA_CENTER,
            connector_id="conn-dc-cov",
            source_user_id="JIRAUSER10000",
            org_id="org-dc-cov",
            email="darshan@example.com",
            full_name="Darshan",
            is_active=True,
        )
    }
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        perms = await conn._fetch_project_permission_scheme("TEST", {}, user_by_key)
    ds.get_permission_scheme_grants_v2.assert_awaited_once_with(schemeId=10000)
    assert len(perms) == 1
    assert perms[0].entity_type == EntityType.USER
    assert perms[0].email == "darshan@example.com"


@pytest.mark.asyncio
async def test_fetch_project_permission_scheme_inline_email_alone_grants_nothing() -> None:
    """A user holder outside the synced directory (an account withdrawn this sync, say) gets no project grant,
    even when the holder carries its email inline."""
    conn = _make_connector()
    conn.data_source = MagicMock()
    sch = MagicMock()
    sch.status = HttpStatusCode.OK.value
    sch.json = MagicMock(return_value={"id": 10000})
    grants = MagicMock()
    grants.status = HttpStatusCode.OK.value
    grants.json = MagicMock(return_value={"permissions": [{
        "permission": "BROWSE_PROJECTS",
        "holder": {"type": "user", "parameter": "bob-key", "user": {"key": "bob-key", "emailAddress": "bob@x.com"}},
    }]})
    ds = MagicMock()
    ds.get_assigned_permission_scheme_v2 = AsyncMock(return_value=sch)
    ds.get_permission_scheme_grants_v2 = AsyncMock(return_value=grants)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        perms = await conn._fetch_project_permission_scheme("TEST", {}, {})
    assert perms == []


@pytest.mark.asyncio
async def test_fetch_project_permission_scheme_http_fail_returns_none():
    conn = _make_connector()
    bad = MagicMock()
    bad.status = 404
    bad.text = MagicMock(return_value="")
    ds = MagicMock()
    ds.get_assigned_permission_scheme_v2 = AsyncMock(return_value=bad)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        assert await conn._fetch_project_permission_scheme("P", {}) is None


@pytest.mark.asyncio
async def test_list_all_projects_dc_success():
    conn = _make_connector()
    conn.data_source = MagicMock()
    resp = MagicMock()
    resp.status = HttpStatusCode.OK.value
    raw = [{"key": "K", "id": "1", "name": "N"}]
    ds = MagicMock()
    ds.list_projects_get_v2 = AsyncMock(return_value=resp)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        with patch.object(conn, "_safe_json_parse", return_value=raw):
            out = await conn._list_all_projects_dc()
    assert out == raw


@pytest.mark.asyncio
async def test_list_all_projects_dc_not_initialized():
    conn = _make_connector()
    conn.data_source = None
    with pytest.raises(ValueError, match="not initialized"):
        await conn._list_all_projects_dc()


@pytest.mark.asyncio
async def test_cleanup_closes_client_and_clears_cache():
    conn = _make_connector()
    inner = MagicMock()
    inner.close = AsyncMock()
    jc = MagicMock()
    jc.get_client = MagicMock(return_value=inner)
    conn.external_client = jc
    conn.data_source = MagicMock()
    conn._issue_attachments_cache["k"] = []
    await conn.cleanup()
    assert conn.external_client is None
    assert conn.data_source is None
    assert conn._issue_attachments_cache == {}
    inner.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_stream_record_attachment_fetch_fails_raises():
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.site_url = "https://jira.example"
    ds = _mock_ds_attachment_download_fail(500, "fail")
    with patch.object(conn, "init", new_callable=AsyncMock):
        with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            with pytest.raises(HTTPException) as exc_info:
                await conn.stream_record(_file_record())
        assert exc_info.value.status_code == 502


@pytest.mark.asyncio
async def test_reindex_records_updates_and_reindexes_non_updated_typed():
    conn = _make_connector()
    conn.data_source = MagicMock()
    t_unchanged = _ticket_record()
    t_unchanged.id = "id-unchanged"
    t_updated_src = _ticket_record()
    t_updated_src.id = "id-new"
    updated_tuple = (t_updated_src, [])

    with patch.object(
        conn, "_check_and_fetch_updated_record", new_callable=AsyncMock,
    ) as chk:
        chk.side_effect = [None, updated_tuple]
        await conn.reindex_records([t_unchanged, t_updated_src])

    conn.data_entities_processor.on_new_records.assert_awaited_once()
    on_new_arg = conn.data_entities_processor.on_new_records.call_args[0][0]
    assert len(on_new_arg) == 1 and on_new_arg[0][0] is t_updated_src

    conn.data_entities_processor.reindex_existing_records.assert_awaited_once()
    reindex_arg = conn.data_entities_processor.reindex_existing_records.call_args[0][0]
    assert reindex_arg == [t_unchanged]


class TestExtractIssueDataBranches:
    def test_description_only_issue_type_no_desc_text(self):
        conn = _make_connector()
        mapper = MagicMock()
        mapper.map_type.return_value = "Bug"
        mapper.map_status.return_value = "Open"
        mapper.map_priority.return_value = "Low"
        conn.value_mapper = mapper
        issue = {
            "id": "1",
            "key": "K-2",
            "fields": {
                "summary": "S",
                "issuetype": {"name": "Bug", "subtask": False},
            },
        }
        row = conn._extract_issue_data(issue, {})
        assert row["description"] == "Issue Type: Bug"
        assert row["is_epic"] is False
        assert row["is_subtask"] is False

    def test_linked_issue_outward_enum_fallback(self):
        conn = _make_connector()
        issue = {
            "fields": {
                "issuelinks": [
                    {
                        "type": {"name": "CustomLink"},
                        "outwardIssue": {"id": "999"},
                    },
                ],
            },
        }
        rows = conn._parse_issue_links(issue)
        assert len(rows) == 1


# -----------------------------------------------------------------------------
# Deeper connector branches: groups, projects, issues batch, reindex, media
# -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sync_user_groups_batches_groups_and_maps_members():
    conn = _make_connector()
    conn.data_source = MagicMock()
    u = AppUser(
        app_name=Connectors.JIRA_DATA_CENTER,
        connector_id=conn.connector_id,
        source_user_id="acc",
        org_id="org-dc-cov",
        email="member@example.com",
        full_name="Member",
        is_active=True,
    )
    with patch.object(
        conn,
        "_fetch_groups",
        new_callable=AsyncMock,
        return_value=GroupPickerPage([{"groupId": "G1", "name": "G1"}]),
    ):
        with patch.object(
            conn,
            "_fetch_group_members",
            new_callable=AsyncMock,
            return_value=["acc", "missing-key"],
        ):
            mmap = (await conn._sync_user_groups([u])).members
    conn.data_entities_processor.on_new_user_groups.assert_awaited()
    assert mmap == {"G1": [u]}  # by name, the only key a Data Center group has


@pytest.mark.asyncio
async def test_sync_user_groups_no_groups_returns_empty():
    conn = _make_connector()
    conn.data_source = MagicMock()
    with patch.object(conn, "_fetch_groups", new_callable=AsyncMock, return_value=GroupPickerPage([])):
        assert await conn._sync_user_groups([]) == GroupMemberships({})
    conn.data_entities_processor.on_new_user_groups.assert_not_called()


@pytest.mark.asyncio
async def test_fetch_group_members_missing_group_id():
    conn = _make_connector()
    conn.data_source = MagicMock()
    # The datasource cannot be built from this bare mock, so the read fails.
    assert await conn._fetch_group_members("", "name") is None


@pytest.mark.asyncio
async def test_fetch_group_members_non_ok_returns_none():
    conn = _make_connector()
    conn.data_source = MagicMock()
    bad = MagicMock()
    bad.status = 403
    bad.text = MagicMock(return_value="nope")
    ds = MagicMock()
    ds.get_users_from_group_v2 = AsyncMock(return_value=bad)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        assert await conn._fetch_group_members("gid", "G") is None


@pytest.mark.asyncio
async def test_sync_project_roles_user_and_group_actors():
    conn = _make_connector()
    conn.data_source = MagicMock()
    u = AppUser(
        app_name=Connectors.JIRA_DATA_CENTER,
        connector_id=conn.connector_id,
        source_user_id="u1",
        org_id="org-dc-cov",
        email="actor@example.com",
        full_name="Actor",
        is_active=True,
    )
    list_resp = MagicMock()
    list_resp.status = HttpStatusCode.OK.value
    list_resp.json = MagicMock(return_value={"Dev": "https://jira/rest/api/2/project/P/role/10400"})

    role_resp = MagicMock()
    role_resp.status = HttpStatusCode.OK.value
    role_resp.json = MagicMock(
        return_value={
            "name": "Dev",
            "actors": [
                {
                    "type": "atlassian-user-role-actor",
                    "actorUser": {"accountId": "u1", "emailAddress": "actor@example.com"},
                },
                {"type": "atlassian-group-role-actor", "name": "GX"},
            ],
        }
    )

    ds = MagicMock()
    ds.get_project_roles_v2 = AsyncMock(return_value=list_resp)
    ds.get_project_role_v2 = AsyncMock(return_value=role_resp)
    gmember = [u]

    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        await conn._sync_project_roles(
            ["P"],
            [u],
            {"GX": gmember},
        )
    conn.data_entities_processor.on_new_app_roles.assert_awaited()
    args = conn.data_entities_processor.on_new_app_roles.call_args[0][0]
    assert len(args) == 1
    assert args[0][1] == [u, u]


@pytest.mark.asyncio
async def test_sync_project_lead_roles_with_and_without_lead_user():
    conn = _make_connector()
    conn.data_source = MagicMock()
    u = AppUser(
        app_name=Connectors.JIRA_DATA_CENTER,
        connector_id=conn.connector_id,
        source_user_id="lead-acc",
        org_id="org-dc-cov",
        email="lead@example.com",
        full_name="Lead",
        is_active=True,
    )
    raw = [
        {"key": "K1", "lead": {"accountId": "lead-acc", "displayName": "Lead"}},
        {"key": "K2", "lead": {"displayName": "NoAcc"}},
        {"key": "K3"},
    ]
    await conn._sync_project_lead_roles(raw, [u])
    conn.data_entities_processor.on_new_app_roles.assert_awaited()
    batch = conn.data_entities_processor.on_new_app_roles.call_args[0][0]
    assert len(batch) == 3
    assert batch[0][1] == [u]
    assert batch[1][1] == []
    assert batch[2][1] == []


def _renamed_and_new_alice(conn) -> tuple[AppUser, AppUser]:
    """Alice was renamed to alice.old and kept "alice" as her key; a newer account took the username "alice"."""
    conn._dc_name_to_source_id = {"alice": "JIRAUSER10100", "alice.old": "alice"}
    return tuple(
        AppUser(app_name=Connectors.JIRA_DATA_CENTER, connector_id=conn.connector_id, source_user_id=key,
                org_id="org-dc-cov", email=email, full_name=key, is_active=True)
        for key, email in (("alice", "old-alice@example.com"), ("JIRAUSER10100", "new-alice@example.com"))
    )


@pytest.mark.asyncio
async def test_a_project_lead_named_by_username_is_the_account_holding_that_username() -> None:
    conn = _make_connector()
    conn.data_source = MagicMock()
    renamed, newer = _renamed_and_new_alice(conn)
    await conn._sync_project_lead_roles([{"key": "K1", "lead": {"name": "alice"}}], [renamed, newer])
    batch = conn.data_entities_processor.on_new_app_roles.call_args[0][0]
    assert batch[0][1] == [newer]


@pytest.mark.asyncio
async def test_a_group_member_named_by_username_is_the_account_holding_that_username() -> None:
    conn = _make_connector()
    conn.data_source = MagicMock()
    _renamed_and_new_alice(conn)
    page = MagicMock()
    page.status = HttpStatusCode.OK.value
    page.json = MagicMock(return_value={"values": [{"name": "alice"}, {"name": "unlisted"}], "isLast": True})
    ds = MagicMock()
    ds.get_users_from_group_v2 = AsyncMock(return_value=page)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        assert await conn._fetch_group_members("g1", "G") == ["JIRAUSER10100"]


@pytest.mark.asyncio
async def test_a_project_user_grant_parameter_is_a_key_never_a_username() -> None:
    """The renamed account (key "alice") is not synced; the newer account holding the username "alice" is."""
    conn = _make_connector()
    conn.data_source = MagicMock()
    _, newer = _renamed_and_new_alice(conn)
    sch = MagicMock()
    sch.status = HttpStatusCode.OK.value
    sch.json = MagicMock(return_value={"id": 10000})
    grants = MagicMock()
    grants.status = HttpStatusCode.OK.value
    grants.json = MagicMock(return_value={"permissions": [
        {"permission": "BROWSE_PROJECTS", "holder": {"type": "user", "parameter": "alice"}},
    ]})
    ds = MagicMock()
    ds.get_assigned_permission_scheme_v2 = AsyncMock(return_value=sch)
    ds.get_permission_scheme_grants_v2 = AsyncMock(return_value=grants)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        perms = await conn._fetch_project_permission_scheme("TEST", {}, {"JIRAUSER10100": newer})
    assert perms == []


@pytest.mark.asyncio
async def test_fetch_projects_include_exclude_and_empty_keys():
    conn = _make_connector()
    conn.data_source = MagicMock()
    all_rows = [_sample_project_row(key="A", id="1"), _sample_project_row(key="B", id="2")]
    with patch.object(conn, "_list_all_projects_dc", new_callable=AsyncMock, return_value=all_rows):
        with patch.object(conn, "_fetch_application_roles_to_groups_mapping", new_callable=AsyncMock, return_value={}):
            with patch.object(conn, "_fetch_project_permission_scheme", new_callable=AsyncMock, return_value=[]):
                _, inc = await conn._fetch_projects(["B"], ListOperator.IN)
                _, exc = await conn._fetch_projects(["B"], ListOperator.NOT_IN)
                empty_gr, empty_raw = await conn._fetch_projects([], ListOperator.IN)
    assert [r["key"] for r in inc] == ["B"]
    assert [r["key"] for r in exc] == ["A"]
    assert [r["key"] for r in empty_raw] == ["A", "B"]
    assert len(empty_gr) == 2


@pytest.mark.asyncio
async def test_fetch_projects_raises_without_data_source():
    conn = _make_connector()
    conn.data_source = None
    with pytest.raises(ValueError, match="not initialized"):
        await conn._fetch_projects()


@pytest.mark.asyncio
async def test_list_all_projects_dc_bad_http_and_parse_shape():
    conn = _make_connector()
    conn.data_source = MagicMock()
    bad = MagicMock()
    bad.status = 500
    bad.text = MagicMock(return_value="x")
    ds = MagicMock()
    ds.list_projects_get_v2 = AsyncMock(return_value=bad)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        with pytest.raises(Exception, match="Failed to fetch projects"):
            await conn._list_all_projects_dc()

    ok = MagicMock()
    ok.status = HttpStatusCode.OK.value
    ds2 = MagicMock()
    ds2.list_projects_get_v2 = AsyncMock(return_value=ok)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds2):
        with patch.object(conn, "_safe_json_parse", return_value=None):
            with pytest.raises(Exception, match="Failed to parse project list"):
                await conn._list_all_projects_dc()

    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds2):
        with patch.object(conn, "_safe_json_parse", return_value={"a": 1}):
            with pytest.raises(Exception, match="Unexpected project list shape"):
                await conn._list_all_projects_dc()


@pytest.mark.asyncio
async def test_sync_all_project_issues_continues_on_project_error():
    conn = _make_connector()
    conn.data_source = MagicMock()
    g1 = _record_group_proj()
    g2 = RecordGroup(
        org_id="org-dc-cov",
        name="P2",
        short_name="P2",
        external_group_id="p2",
        connector_name=Connectors.JIRA_DATA_CENTER,
        connector_id="conn-dc-cov",
        group_type=RecordGroupType.PROJECT,
    )

    async def boom(project, users, ts):
        if project.short_name == "PROJ":
            raise RuntimeError("boom")
        return {"total_synced": 2, "new_count": 1, "updated_count": 1}

    with patch.object(conn, "_sync_project_issues", new_callable=AsyncMock, side_effect=boom):
        stats = await conn._sync_all_project_issues([(g1, []), (g2, [])], [], None)
    assert stats["total_synced"] == 2


@pytest.mark.asyncio
async def test_sync_project_issues_updates_checkpoint_on_empty_batch_with_ts():
    conn = _make_connector()
    conn.data_source = MagicMock()
    proj = _record_group_proj()

    async def mock_batched(*_a, **_kw):
        yield [], False, 999_000

    with patch.object(conn, "_get_project_sync_checkpoint", new_callable=AsyncMock, return_value={"last_sync_time": 1}):
        with patch.object(conn, "_fetch_issues_batched", side_effect=mock_batched):
            with patch.object(conn, "_update_project_sync_checkpoint", new_callable=AsyncMock) as up:
                await conn._sync_project_issues(proj, [], None)
    up.assert_awaited()


@pytest.mark.asyncio
async def test_process_new_records_sorts_epic_before_child_and_stats():
    conn = _make_connector()
    child = _ticket_record()
    child.parent_external_record_id = "parent-ext"
    child.version = 0
    root = _ticket_record()
    root.parent_external_record_id = None
    root.version = 1
    stats = {"new_count": 0, "updated_count": 0}
    with patch(
        "app.connectors.sources.atlassian.jira_data_center.connector.BATCH_PROCESSING_SIZE",
        10,
    ):
        await conn._process_new_records([(child, []), (root, [])], "PROJ", stats)
    batch = conn.data_entities_processor.on_new_records.call_args[0][0]
    assert batch[0][0] is root and batch[1][0] is child
    assert stats["new_count"] == 1 and stats["updated_count"] == 1


@pytest.mark.asyncio
async def test_fetch_issues_batched_empty_page():
    conn = _make_connector()
    conn.data_source = MagicMock()
    resp = MagicMock()
    resp.status = HttpStatusCode.OK.value
    resp.json = MagicMock(return_value={"issues": [], "total": 0})
    ds = MagicMock()
    ds.search_issues_post_v2 = AsyncMock(return_value=resp)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        out = []
        async for row in conn._fetch_issues_batched("PROJ", "pid", [], None, None, False):
            out.append(row)
    assert out == [([], False, None)]


@pytest.mark.asyncio
async def test_build_issue_records_skips_unchanged_when_not_full_sync():
    conn = _make_connector()
    conn.data_source = MagicMock()
    ex = _ticket_record()
    ex.source_updated_at = 1700000000000
    ex.version = 2
    conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=ex)
    issue = {
        "id": ex.external_record_id,
        "key": "K-9",
        "fields": {
            "summary": "S",
            "updated": "2024-11-15T01:23:45.000+0000",
            "created": "2024-11-15T01:23:45.000+0000",
            "issuetype": {"name": "Task"},
        },
    }
    conn._parse_jira_timestamp = MagicMock(return_value=1700000000000)  # type: ignore[method-assign]
    mapper = MagicMock()
    mapper.map_type.return_value = "Task"
    mapper.map_status.return_value = "Open"
    mapper.map_priority.return_value = "Low"
    conn.value_mapper = mapper
    rows = await conn._build_issue_records([issue], "pid", [], is_new_project=False)
    assert rows == []


@pytest.mark.asyncio
async def test_build_issue_records_full_sync_keeps_unchanged():
    conn = _make_connector()
    conn.data_source = MagicMock()
    ex = _ticket_record()
    ex.source_updated_at = 1700000000000
    ex.version = 2
    conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=ex)
    issue = {
        "id": ex.external_record_id,
        "key": "K-9",
        "fields": {
            "summary": "S",
            "updated": "2024-11-15T01:23:45.000+0000",
            "created": "2024-11-15T01:23:45.000+0000",
            "issuetype": {"name": "Task"},
        },
    }
    conn._parse_jira_timestamp = MagicMock(return_value=1700000000000)  # type: ignore[method-assign]
    mapper = MagicMock()
    mapper.map_type.return_value = "Task"
    mapper.map_status.return_value = "Open"
    mapper.map_priority.return_value = "Low"
    conn.value_mapper = mapper
    with patch.object(conn, "_fetch_issue_attachments", new_callable=AsyncMock, return_value=[]):
        rows = await conn._build_issue_records([issue], "pid", [], is_new_project=True)
    assert len(rows) == 1
    assert isinstance(rows[0][0], TicketRecord)


@pytest.mark.asyncio
async def test_fetch_issue_attachments_builds_file_records():
    conn = _make_connector()
    conn.site_url = "https://jira.example"
    conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
    conn.data_entities_processor.get_records_by_parent = AsyncMock(return_value=[])
    fields = {
        "attachment": [
            {"id": "77", "filename": "a.png", "mimeType": "image/png", "size": 10, "created": "2024-01-01T00:00:00.000+0000"},
        ]
    }
    out = await conn._fetch_issue_attachments(
        "10",
        "K-1",
        fields,
        [],
        "pid",
        RecordGroupType.PROJECT,
        parent_node_id="node-1",
    )
    assert len(out) == 1
    assert out[0][0].external_record_id == "attachment_77"


@pytest.mark.asyncio
async def test_fetch_issue_attachments_swallows_inner_failure():
    conn = _make_connector()
    conn.data_entities_processor.get_record_by_external_id = AsyncMock(side_effect=RuntimeError("db"))
    conn.data_entities_processor.get_records_by_parent = AsyncMock(return_value=[])
    fields = {"attachment": [{"id": "1", "filename": "f"}]}
    out = await conn._fetch_issue_attachments("10", "K-1", fields, [], "pid", RecordGroupType.PROJECT)
    assert out == []


@pytest.mark.asyncio
async def test_fetch_issue_attachments_failure_notes_the_issue_not_written() -> None:
    conn = _make_connector()
    conn.data_entities_processor.get_record_by_external_id = AsyncMock(side_effect=RuntimeError("db"))
    fields = {"attachment": [{"id": "1", "filename": "f"}]}
    assert await conn._fetch_issue_attachments("10", "K-1", fields, [], "pid", RecordGroupType.PROJECT) == []
    assert conn._issues_not_written == {"10"}


@pytest.mark.asyncio
async def test_keep_stored_records_for_issues_keeps_them_and_their_files_only() -> None:
    conn = _make_connector()

    def stored(rid: str, ext: str, kind: RecordType, parent: str | None = None) -> MagicMock:
        return MagicMock(id=rid, external_record_id=ext, record_type=kind, parent_external_record_id=parent)

    rows = [stored(f"r{n:04d}", f"x{n}", RecordType.TICKET) for n in range(1500)]
    rows[5] = stored("r0005", "1", RecordType.TICKET)
    rows[6] = stored("r0006", "attachment_1", RecordType.FILE, "1")
    rows[7] = stored("r0007", "2", RecordType.TICKET, "1")
    rows[8] = stored("r0008", "attachment_3", RecordType.FILE, "3")
    rows[1499] = stored("r1499", "attachment_9", RecordType.FILE, "1")
    after_keys: list[str | None] = []

    visibilities: list[RecordVisibility] = []

    async def scan(
        connector_id: str, group_id: str, limit: int, after_key: str | None = None,
        *, visibility: RecordVisibility = RecordVisibility.LIVE,
    ) -> list[MagicMock]:
        after_keys.append(after_key)
        visibilities.append(visibility)
        return [r for r in rows if after_key is None or r.id > after_key][:limit]

    processor = conn.data_entities_processor
    processor.note_kept_record_group = AsyncMock()
    processor.note_kept_records = MagicMock()
    processor.get_records_in_record_group = scan

    await conn._keep_stored_records("proj", {"1"})

    assert after_keys == [None, "r0999"]
    assert visibilities == [RecordVisibility.ALL] * 2, "soft-deleted ones too: a restored issue comes back with its edges"
    kept = [rid for call in processor.note_kept_records.call_args_list for rid in call.args[1]]
    assert kept == ["r0005", "r0006", "r1499"], "a sub-task is written when still in Jira; other issues' files are not kept"
    processor.note_kept_record_group.assert_awaited_once_with("conn-dc-cov", "proj")


def test_organize_issue_comments_to_threads_sorts():
    conn = _make_connector()
    threads = conn._organize_issue_comments_to_threads(
        [
            {"id": "2", "parent": {"id": "1"}, "created": "2024-01-02T00:00:00.000+0000"},
            {"id": "1", "parent": {}, "created": "2024-01-01T00:00:00.000+0000"},
        ]
    )
    assert len(threads) == 1
    assert [c["id"] for c in threads[0]] == ["1", "2"]


@pytest.mark.asyncio
async def test_parse_issue_to_blocks_minimal_description():
    conn = _make_connector()
    conn.site_url = "https://jira.example"
    container = await conn._parse_issue_to_blocks(
        {"id": "99", "key": "K-1", "fields": {"summary": "Title"}},
        issue_key="K-1",
        weburl="https://jira.example/browse/K-1",
    )
    assert container.block_groups[0].data.startswith("<h1>[K-1] Title</h1>")
    assert container.block_groups[0].name == "[K-1] Title"


@pytest.mark.asyncio
async def test_parse_issue_to_blocks_rendered_html_description():
    conn = _make_connector()
    conn.site_url = "https://jira.example"
    body = "<p>Connector syncs issues from Jira Data Center.</p>"
    container = await conn._parse_issue_to_blocks(
        {
            "id": "99",
            "key": "PA-1203",
            "fields": {"summary": "Jira Data Center Connector"},
        },
        issue_key="PA-1203",
        weburl="https://jira.example/browse/PA-1203",
        rendered_fields={"description": body},
    )
    assert container.block_groups[0].data.startswith(
        "<h1>[PA-1203] Jira Data Center Connector</h1>"
    )
    assert body in container.block_groups[0].data
    assert container.block_groups[0].name == "[PA-1203] Jira Data Center Connector"


@pytest.mark.asyncio
async def test_parse_issue_to_blocks_rendered_html_image_in_description():
    conn = _make_connector()
    conn.site_url = "https://jira.example"
    rendered_html = (
        '<p><span class="image-wrap">'
        '<img src="http://localhost/secure/attachment/13352/shot.png" />'
        "</span></p>"
    )

    async def fake_process(html, issue_id, attachments):
        return (
            '<p><img alt="Image_1" src="data:image/png;base64,EMBED" /></p>',
            {"13352"},
        )

    with patch.object(conn, "_process_html_images_with_auth", side_effect=fake_process):
        container = await conn._parse_issue_to_blocks(
            {
                "id": "99",
                "key": "PST-15",
                "fields": {
                    "summary": "jira email visibilty guide",
                    "attachment": [
                        {
                            "id": "13352",
                            "filename": "image-20260516-133226.png",
                            "mimeType": "image/png",
                        }
                    ],
                },
            },
            issue_key="PST-15",
            weburl="https://jira.example/browse/PST-15",
            rendered_fields={"description": rendered_html},
        )
    data = container.block_groups[0].data
    assert "data:image/png;base64,EMBED" in data
    assert not container.block_groups[0].children_records


@pytest.mark.asyncio
async def test_get_issue_attachments_cached_hit_and_miss():
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn._issue_attachments_cache["1"] = [{"id": "9"}]
    assert await conn._get_issue_attachments_cached("1") == [{"id": "9"}]

    ok = MagicMock()
    ok.status = HttpStatusCode.OK.value
    ok.json = MagicMock(return_value={"fields": {"attachment": [{"id": "10", "filename": "f"}]}})
    ds = MagicMock()
    ds.get_issue_v2 = AsyncMock(return_value=ok)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        att = await conn._get_issue_attachments_cached("2")
    assert att[0]["id"] == "10"
    assert conn._issue_attachments_cache["2"] == att


@pytest.mark.asyncio
async def test_fetch_media_as_base64_happy_path_and_bad_content_status():
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.site_url = "https://jira.example"
    conn._issue_attachments_cache["iss"] = [{"id": "5", "filename": "x.png", "mimeType": "image/png"}]

    ok_content = _attachment_ok_resp(b"\xff")
    bad_content = _err_resp(500, "err")
    ds = MagicMock()
    ds.get_secure_attachment_v2 = AsyncMock(side_effect=[ok_content, bad_content])
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        uri = await conn._fetch_media_as_base64("iss", "5", "alt")
        assert uri and uri.startswith("data:image/png;base64,")
        assert await conn._fetch_media_as_base64("iss", "999", "does-not-match-anything") is None


@pytest.mark.asyncio
async def test_fetch_media_as_base64_matches_partial_filename():
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.site_url = "https://jira.example"
    conn._issue_attachments_cache["iss"] = [{"id": "1", "filename": "long-name.pdf", "mimeType": "application/pdf"}]
    ds = _mock_ds_secure_attachment_ok(b"abc")
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        uri = await conn._fetch_media_as_base64("iss", "nope", "name.pdf")
    assert uri.startswith("data:application/pdf;base64,")


def test_create_attachment_file_record_sets_auto_index_off_for_attachments_filter():
    conn = _make_connector()
    m = MagicMock()
    m.is_enabled = MagicMock(return_value=False)
    conn.indexing_filters = m
    fr = conn._create_attachment_file_record(
        attachment_id="1",
        filename="f.txt",
        mime_type="text/plain",
        file_size=3,
        created_at=1000,
        parent_issue_id="p",
        parent_node_id=None,
        project_id="proj",
        weburl=None,
    )
    assert fr.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value


def test_create_attachment_file_record_resolves_mime_from_extension():
    conn = _make_connector()
    fr = conn._create_attachment_file_record(
        attachment_id="2",
        filename="sheet.xlsx",
        mime_type="application/octet-stream",
        file_size=10,
        created_at=1000,
        parent_issue_id="p",
        parent_node_id=None,
        project_id="proj",
        weburl=None,
    )
    assert fr.extension == "xlsx"
    assert fr.mime_type == (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )


def test_create_attachment_file_record_falls_back_for_unmapped_extension():
    conn = _make_connector()
    fr = conn._create_attachment_file_record(
        attachment_id="3",
        filename="blob.unknownext",
        mime_type="application/custom",
        file_size=10,
        created_at=1000,
        parent_issue_id="p",
        parent_node_id=None,
        project_id="proj",
        weburl=None,
    )
    assert fr.mime_type == "application/custom"


@pytest.mark.asyncio
async def test_fetch_project_permission_scheme_extra_holder_branches():
    conn = _make_connector()
    conn.data_source = MagicMock()
    sch = MagicMock()
    sch.status = HttpStatusCode.OK.value
    sch.json = MagicMock(return_value={"id": 1})
    grants = MagicMock()
    grants.status = HttpStatusCode.OK.value
    grants.json = MagicMock(
        return_value={
            "permissions": [
                {
                    "permission": "BROWSE_PROJECTS",
                    "holder": {
                        "type": "user",
                        "parameter": "acc",
                        "user": {},
                    },
                },
                {"permission": "BROWSE_PROJECTS", "holder": {"type": "sd.customer.portal.only"}},
                {"permission": "BROWSE_PROJECTS", "holder": {"type": "groupCustomField", "parameter": "x"}},
                {
                    "permission": "BROWSE_PROJECTS",
                    "holder": {"type": "applicationRole", "parameter": "no-map-key"},
                },
            ],
        }
    )
    ds = MagicMock()
    ds.get_assigned_permission_scheme_v2 = AsyncMock(return_value=sch)
    ds.get_permission_scheme_grants_v2 = AsyncMock(return_value=grants)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        perms = await conn._fetch_project_permission_scheme("P", {})
    # "no-map-key" is unresolvable and _app_roles_forbidden is False, so it's skipped (no ORG over-grant)
    assert not any(p.external_id == "no-map-key" for p in perms)
    assert not any(p.entity_type == EntityType.USER for p in perms)


@pytest.mark.asyncio
async def test_reindex_records_skips_base_record_class_for_reindex():
    conn = _make_connector()
    conn.data_source = MagicMock()
    base = Record(
        org_id="org-dc-cov",
        record_name="base",
        record_type=RecordType.TICKET,
        external_record_id="1",
        version=0,
        origin=OriginTypes.CONNECTOR,
        connector_name=Connectors.JIRA_DATA_CENTER,
        connector_id="conn-dc-cov",
    )
    t = _ticket_record()
    with patch.object(conn, "_check_and_fetch_updated_record", new_callable=AsyncMock, return_value=None):
        await conn.reindex_records([t, base])
    conn.data_entities_processor.reindex_existing_records.assert_awaited_once()
    assert conn.data_entities_processor.reindex_existing_records.call_args[0][0] == [t]


@pytest.mark.asyncio
async def test_reindex_records_check_error_skips_that_record():
    conn = _make_connector()
    conn.data_source = MagicMock()
    t1 = _ticket_record()
    t2 = _ticket_record()
    with patch.object(
        conn,
        "_check_and_fetch_updated_record",
        new_callable=AsyncMock,
        side_effect=[RuntimeError("x"), None],
    ):
        await conn.reindex_records([t1, t2])
    conn.data_entities_processor.reindex_existing_records.assert_awaited_once()
    assert conn.data_entities_processor.reindex_existing_records.call_args[0][0] == [t2]


@pytest.mark.asyncio
async def test_reindex_records_not_implemented_on_reindex_is_swallowed():
    conn = _make_connector()
    conn.data_source = MagicMock()
    t = _ticket_record()
    conn.data_entities_processor.reindex_existing_records = AsyncMock(side_effect=NotImplementedError("kafka"))
    with patch.object(conn, "_check_and_fetch_updated_record", new_callable=AsyncMock, return_value=None):
        await conn.reindex_records([t])
    conn.data_entities_processor.reindex_existing_records.assert_awaited_once()


@pytest.mark.asyncio
async def test_check_and_fetch_updated_record_outer_exception_returns_none():
    conn = _make_connector()
    conn.data_source = MagicMock()
    with patch.object(conn, "_check_and_fetch_updated_issue", new_callable=AsyncMock, side_effect=OSError("x")):
        assert await conn._check_and_fetch_updated_record(_ticket_record()) is None


@pytest.mark.asyncio
async def test_check_and_fetch_updated_issue_gone_and_http_error():
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.indexing_filters = MagicMock()
    rec = _ticket_record()
    rec.external_record_id = "42"
    gone = MagicMock()
    gone.status = HttpStatusCode.GONE.value
    bad = MagicMock()
    bad.status = 500
    ds = MagicMock()
    ds.get_issue_v2 = AsyncMock(side_effect=[gone, bad])
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        assert await conn._check_and_fetch_updated_issue(rec) is None
        assert await conn._check_and_fetch_updated_issue(rec) is None


@pytest.mark.asyncio
async def test_check_and_fetch_updated_issue_unchanged_timestamp():
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.indexing_filters = MagicMock()
    rec = _ticket_record()
    rec.external_record_id = "42"
    rec.source_updated_at = 1700000000000
    rec.version = 1
    ok = MagicMock()
    ok.status = HttpStatusCode.OK.value
    ok.json = MagicMock(
        return_value={"fields": {"updated": "2024-11-15T01:23:45.000+0000", "project": {"id": "p"}}}
    )
    ds = MagicMock()
    ds.get_issue_v2 = AsyncMock(return_value=ok)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        with patch.object(conn, "_parse_jira_timestamp", return_value=1700000000000):
            assert await conn._check_and_fetch_updated_issue(rec) is None


@pytest.mark.asyncio
async def test_check_and_fetch_updated_issue_returns_when_timestamp_changes():
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.indexing_filters = MagicMock()
    rec = _ticket_record()
    rec.external_record_id = "42"
    rec.source_updated_at = 100
    rec.version = 1
    fresh = MagicMock()
    fresh.status = HttpStatusCode.OK.value
    fresh.json = MagicMock(
        return_value={
            "id": "42",
            "key": "K-1",
            "fields": {
                "summary": "S",
                "updated": "2025-01-01T00:00:00.000+0000",
                "created": "2025-01-01T00:00:00.000+0000",
                "issuetype": {"name": "Task"},
                "creator": {"accountId": "c1", "emailAddress": "c@e", "displayName": "C"},
            },
        }
    )
    mapper = MagicMock()
    mapper.map_type.return_value = "Task"
    mapper.map_status.return_value = "Open"
    mapper.map_priority.return_value = "Low"
    conn.value_mapper = mapper
    ds = MagicMock()
    ds.get_issue_v2 = AsyncMock(return_value=fresh)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        with patch.object(conn, "_parse_jira_timestamp", return_value=200):
            row = await conn._check_and_fetch_updated_issue(rec)
    assert row is not None and row[0].external_record_id == "42" and row[0].version == 2


@pytest.mark.asyncio
async def test_changed_issue_keeps_its_links_and_mentions() -> None:
    """The processor rewrites every link edge from related_external_records, so a
    reindexed issue must carry its outward links and what its description names."""
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.indexing_filters = MagicMock()
    rec = _ticket_record()
    rec.external_record_id = "42"
    rec.source_updated_at = 100
    rec.version = 1
    fresh = MagicMock()
    fresh.status = HttpStatusCode.OK.value
    fresh.json = MagicMock(return_value={
        "id": "42", "key": "K-1",
        "fields": {
            "summary": "S", "description": "Blocked by OPS-12",
            "updated": "2025-01-01T00:00:00.000+0000", "created": "2025-01-01T00:00:00.000+0000",
            "issuetype": {"name": "Task"},
            "creator": {"accountId": "c1", "emailAddress": "c@e", "displayName": "C"},
            "issuelinks": [{"type": {"outward": "blocks", "name": "Blocks"}, "outwardIssue": {"id": "200", "key": "B-1"}}],
        },
    })
    mapper = MagicMock()
    mapper.map_type.return_value = "Task"
    mapper.map_status.return_value = "Open"
    mapper.map_priority.return_value = "Low"
    conn.value_mapper = mapper
    ds = MagicMock()
    ds.get_issue_v2 = AsyncMock(return_value=fresh)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        with patch.object(conn, "_parse_jira_timestamp", return_value=200):
            row = await conn._check_and_fetch_updated_issue(rec)

    related = row[0].related_external_records
    assert [r.external_record_id for r in related if not r.issue_key and not r.weburl] == ["200"]
    assert [r.issue_key for r in related if r.issue_key] == ["OPS-12"]


@pytest.mark.asyncio
async def test_check_and_fetch_updated_issue_null_assignee_does_not_crash():
    """Jira DC sends ``assignee: null`` for unassigned issues — must not raise."""
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.indexing_filters = MagicMock()
    rec = _ticket_record()
    rec.external_record_id = "10324"
    rec.source_updated_at = 100
    rec.version = 1
    fresh = MagicMock()
    fresh.status = HttpStatusCode.OK.value
    fresh.json = MagicMock(
        return_value={
            "id": "10324",
            "key": "TEST-1",
            "fields": {
                "summary": "S",
                "updated": "2025-01-02T00:00:00.000+0000",
                "created": "2025-01-01T00:00:00.000+0000",
                "issuetype": {"name": "Story"},
                "creator": {"key": "u1", "emailAddress": "c@e", "displayName": "C"},
                "reporter": {"key": "u1", "emailAddress": "r@e", "displayName": "R"},
                "assignee": None,
                "project": {"id": "10004", "key": "TEST"},
            },
        }
    )
    mapper = MagicMock()
    mapper.map_type.return_value = "Story"
    mapper.map_status.return_value = "Open"
    mapper.map_priority.return_value = "Medium"
    conn.value_mapper = mapper
    ds = MagicMock()
    ds.get_issue_v2 = AsyncMock(return_value=fresh)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        # checked "updated", then created, updated and resolutiondate
        with patch.object(conn, "_parse_jira_timestamp", side_effect=[200, 100, 100, 0]):
            row = await conn._check_and_fetch_updated_issue(rec)
    assert row is not None
    assert row[0].assignee is None
    assert row[0].assignee_email is None


@pytest.mark.asyncio
async def test_check_and_fetch_updated_attachment_missing_parent_and_unchanged():
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.indexing_filters = MagicMock()
    f = _file_record()
    f.parent_external_record_id = None
    assert await conn._check_and_fetch_updated_attachment(f) is None

    f2 = _file_record()
    f2.source_updated_at = 50
    issue_resp = MagicMock()
    issue_resp.status = HttpStatusCode.OK.value
    issue_resp.json = MagicMock(
        return_value={
            "key": "K-1",
            "fields": {"attachment": [{"id": "99", "created": "2024-06-01T00:00:00.000+0000", "filename": "z"}]},
        }
    )
    tx = MagicMock()
    tx.get_record_by_external_id = AsyncMock(return_value=None)
    _bind_async_transaction(conn, tx)
    ds = MagicMock()
    ds.get_issue_v2 = AsyncMock(return_value=issue_resp)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        with patch.object(conn, "_parse_jira_timestamp", return_value=50):
            assert await conn._check_and_fetch_updated_attachment(f2) is None


# -----------------------------------------------------------------------------
# Coverage push: sync filters, groups/members list payloads, streaming
# -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fetch_users_parse_failure_stops_fetch():
    conn = _make_connector()
    conn.data_source = MagicMock()
    ok = MagicMock()
    ok.status = HttpStatusCode.OK.value
    ok.json = MagicMock(return_value=None)
    ds = MagicMock()
    ds.get_user_list_v2 = AsyncMock(return_value=_list_unavailable_resp())
    ds.get_user_search_v2 = AsyncMock(return_value=ok)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        users = await conn._fetch_users()
    assert users == []


@pytest.mark.asyncio
async def test_fetch_users_skips_inactive_and_missing_email():
    conn = _make_connector()
    conn.data_source = MagicMock()
    batch = [
        {"accountId": "a1", "emailAddress": "ok@example.com", "active": True},
        {"accountId": "a2", "emailAddress": "no@example.com", "active": False},
        {"accountId": "a3", "active": True},
        {"emailAddress": "orphan@example.com", "active": True},
    ]
    ok = MagicMock()
    ok.status = HttpStatusCode.OK.value
    ok.json = MagicMock(return_value=batch)
    empty = MagicMock()
    empty.status = HttpStatusCode.OK.value
    empty.json = MagicMock(return_value=[])
    ds = MagicMock()
    ds.get_user_list_v2 = AsyncMock(return_value=_list_unavailable_resp())
    ds.get_user_search_v2 = AsyncMock(side_effect=[ok, empty])
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        users = await conn._fetch_users()
    assert len(users) == 1 and users[0].email == "ok@example.com"


@pytest.mark.asyncio
async def test_fetch_application_roles_json_raises_returns_empty():
    conn = _make_connector()
    conn.data_source = MagicMock()
    ok = MagicMock()
    ok.status = HttpStatusCode.OK.value
    ok.json = MagicMock(side_effect=ValueError("bad json"))
    ds = MagicMock()
    ds.get_all_application_roles_v2 = AsyncMock(return_value=ok)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        assert await conn._fetch_application_roles_to_groups_mapping() == {}


@pytest.mark.asyncio
async def test_fetch_project_permission_scheme_grants_not_ok():
    conn = _make_connector()
    conn.data_source = MagicMock()
    sch = MagicMock()
    sch.status = HttpStatusCode.OK.value
    sch.json = MagicMock(return_value={"id": 9})
    bad_grants = MagicMock()
    bad_grants.status = 500
    bad_grants.text = MagicMock(return_value="nope")
    ds = MagicMock()
    ds.get_assigned_permission_scheme_v2 = AsyncMock(return_value=sch)
    ds.get_permission_scheme_grants_v2 = AsyncMock(return_value=bad_grants)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        assert await conn._fetch_project_permission_scheme("P", {}) is None


@pytest.mark.asyncio
async def test_fetch_project_permission_scheme_never_expands_holders():
    """Unified path: scheme fetched without expand, grants from standalone endpoint."""
    conn = _make_connector()
    conn.data_source = MagicMock()
    sch = MagicMock()
    sch.status = HttpStatusCode.OK.value
    sch.json = MagicMock(return_value={"id": 9})
    grants = MagicMock()
    grants.status = HttpStatusCode.OK.value
    grants.json = MagicMock(
        return_value={
            "permissions": [
                {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "parameter": "jira-software-users"}},
            ],
        },
    )
    ds = MagicMock()
    ds.get_assigned_permission_scheme_v2 = AsyncMock(return_value=sch)
    ds.get_permission_scheme_grants_v2 = AsyncMock(return_value=grants)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        perms = await conn._fetch_project_permission_scheme("P", {})

    assert len(perms) == 1
    assert perms[0].external_id == "jira-software-users"
    # neither call expands holders inline (the ?expand=all path 500s on some builds)
    assert "expand" not in ds.get_assigned_permission_scheme_v2.await_args.kwargs
    assert "expand" not in ds.get_permission_scheme_grants_v2.await_args.kwargs


@pytest.mark.asyncio
async def test_fetch_project_permission_scheme_scheme_missing_id_returns_none():
    """OK scheme response with no id -> no grants call, empty result."""
    conn = _make_connector()
    conn.data_source = MagicMock()
    sch = MagicMock()
    sch.status = HttpStatusCode.OK.value
    sch.json = MagicMock(return_value={})
    ds = MagicMock()
    ds.get_assigned_permission_scheme_v2 = AsyncMock(return_value=sch)
    ds.get_permission_scheme_grants_v2 = AsyncMock()
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        assert await conn._fetch_project_permission_scheme("P", {}) is None
    ds.get_permission_scheme_grants_v2.assert_not_awaited()


@pytest.mark.asyncio
async def test_fetch_project_permission_scheme_reads_the_default_scheme_with_id_zero() -> None:
    """Jira's built-in "Default Permission Scheme" has id 0; it was taken for a missing id."""
    conn = _make_connector()
    conn.data_source = MagicMock()
    sch = MagicMock()
    sch.status = HttpStatusCode.OK.value
    sch.json = MagicMock(return_value={"id": 0, "name": "Default Permission Scheme"})
    grants = MagicMock()
    grants.status = HttpStatusCode.OK.value
    grants.json = MagicMock(return_value={
        "permissions": [
            {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "parameter": "jira-software-users"}},
        ],
    })
    ds = MagicMock()
    ds.get_assigned_permission_scheme_v2 = AsyncMock(return_value=sch)
    ds.get_permission_scheme_grants_v2 = AsyncMock(return_value=grants)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        perms = await conn._fetch_project_permission_scheme("P", {})

    assert ds.get_permission_scheme_grants_v2.await_args.kwargs["schemeId"] == 0
    assert [p.external_id for p in perms] == ["jira-software-users"]


@pytest.mark.asyncio
async def test_fetch_project_permission_scheme_dedupes_duplicate_holders():
    conn = _make_connector()
    conn.data_source = MagicMock()
    sch = MagicMock()
    sch.status = HttpStatusCode.OK.value
    sch.json = MagicMock(return_value={"id": 1})
    grants = MagicMock()
    grants.status = HttpStatusCode.OK.value
    grants.json = MagicMock(
        return_value={
            "permissions": [
                {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "value": "g1"}},
                {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "value": "g1"}},
            ],
        },
    )
    ds = MagicMock()
    ds.get_assigned_permission_scheme_v2 = AsyncMock(return_value=sch)
    ds.get_permission_scheme_grants_v2 = AsyncMock(return_value=grants)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        perms = await conn._fetch_project_permission_scheme("P", {})
    assert len(perms) == 1


@pytest.mark.asyncio
async def test_fetch_project_permission_scheme_grants_json_raises():
    conn = _make_connector()
    conn.data_source = MagicMock()
    sch = MagicMock()
    sch.status = HttpStatusCode.OK.value
    sch.json = MagicMock(return_value={"id": 1})
    grants = MagicMock()
    grants.status = HttpStatusCode.OK.value
    grants.json = MagicMock(side_effect=RuntimeError("x"))
    ds = MagicMock()
    ds.get_assigned_permission_scheme_v2 = AsyncMock(return_value=sch)
    ds.get_permission_scheme_grants_v2 = AsyncMock(return_value=grants)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        assert await conn._fetch_project_permission_scheme("P", {}) is None


@pytest.mark.asyncio
async def test_fetch_project_duplicate_app_role_group_skipped_when_seen():
    conn = _make_connector()
    conn.data_source = MagicMock()
    sch = MagicMock()
    sch.status = HttpStatusCode.OK.value
    sch.json = MagicMock(return_value={"id": 1})
    grants = MagicMock()
    grants.status = HttpStatusCode.OK.value
    grants.json = MagicMock(
        return_value={
            "permissions": [
                {"permission": "BROWSE_PROJECTS", "holder": {"type": "group", "value": "same-g"}},
                {
                    "permission": "BROWSE_PROJECTS",
                    "holder": {"type": "applicationRole", "parameter": "jira"},
                },
            ],
        }
    )
    ds = MagicMock()
    ds.get_assigned_permission_scheme_v2 = AsyncMock(return_value=sch)
    ds.get_permission_scheme_grants_v2 = AsyncMock(return_value=grants)
    app_map = {"jira": [{"groupId": "same-g", "name": "Dup"}]}
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        perms = await conn._fetch_project_permission_scheme("P", app_map)
    assert sum(1 for p in perms if p.external_id == "same-g") == 1


@pytest.mark.asyncio
async def test_sync_user_groups_skips_invalid_group_row():
    conn = _make_connector()
    conn.data_source = MagicMock()
    with patch.object(
        conn,
        "_fetch_groups",
        new_callable=AsyncMock,
        return_value=GroupPickerPage([{"name": "only-name"}, {"groupId": "g1", "name": "G1"}]),
    ):
        with patch.object(conn, "_fetch_group_members", new_callable=AsyncMock, return_value=[]):
            await conn._sync_user_groups([])
    conn.data_entities_processor.on_new_user_groups.assert_awaited()


@pytest.mark.asyncio
async def test_sync_user_groups_single_group_failure_continues():
    conn = _make_connector()
    conn.data_source = MagicMock()

    async def flaky(_gid, _name):
        if _gid == "bad":
            raise RuntimeError("members")
        return []

    with patch.object(
        conn,
        "_fetch_groups",
        new_callable=AsyncMock,
        return_value=GroupPickerPage([
            {"groupId": "bad", "name": "B"},
            {"groupId": "ok", "name": "O"},
        ]),
    ):
        with patch.object(conn, "_fetch_group_members", new_callable=AsyncMock, side_effect=flaky):
            await conn._sync_user_groups([])
    assert conn.data_entities_processor.on_new_user_groups.await_count >= 1


@pytest.mark.asyncio
async def test_fetch_group_members_list_payload_pages():
    conn = _make_connector()
    conn.data_source = MagicMock()
    r1 = MagicMock()
    r1.status = HttpStatusCode.OK.value
    r1.json = MagicMock(return_value=[{"key": "k1", "emailAddress": "a@a"}])
    r2 = MagicMock()
    r2.status = HttpStatusCode.OK.value
    r2.json = MagicMock(return_value=[{"key": "k2", "emailAddress": "b@b"}])
    r3 = MagicMock()
    r3.status = HttpStatusCode.OK.value
    r3.json = MagicMock(return_value=[])
    ds = MagicMock()
    ds.get_users_from_group_v2 = AsyncMock(side_effect=[r1, r2, r3])
    with patch("app.connectors.sources.atlassian.jira_data_center.connector.GROUP_MEMBER_PAGE_SIZE", 1):
        with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            keys = await conn._fetch_group_members("g1", "G")
    assert keys == ["k1", "k2"]


@pytest.mark.asyncio
async def test_fetch_group_members_exception_returns_none():
    conn = _make_connector()
    conn.data_source = MagicMock()
    boom = MagicMock()
    boom.status = HttpStatusCode.OK.value
    boom.json = MagicMock(side_effect=RuntimeError("x"))
    ds = MagicMock()
    ds.get_users_from_group_v2 = AsyncMock(return_value=boom)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        assert await conn._fetch_group_members("g", "G") is None


@pytest.mark.asyncio
async def test_sync_project_roles_project_list_fails_and_empty_dict():
    conn = _make_connector()
    conn.data_source = MagicMock()
    u = AppUser(
        app_name=Connectors.JIRA_DATA_CENTER,
        connector_id="conn-dc-cov",
        source_user_id="u1",
        org_id="org-dc-cov",
        email="u@e",
        full_name="U",
        is_active=True,
    )

    bad = MagicMock()
    bad.status = 403
    ds = MagicMock()
    ds.get_project_roles_v2 = AsyncMock(return_value=bad)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        await conn._sync_project_roles(["P"], [u], {})

    ok_empty = MagicMock()
    ok_empty.status = HttpStatusCode.OK.value
    ok_empty.json = MagicMock(return_value={})
    ds2 = MagicMock()
    ds2.get_project_roles_v2 = AsyncMock(return_value=ok_empty)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds2):
        await conn._sync_project_roles(["P2"], [u], {})
    conn.data_entities_processor.on_new_app_roles.assert_not_called()


@pytest.mark.asyncio
async def test_sync_project_roles_role_detail_non_ok():
    conn = _make_connector()
    conn.data_source = MagicMock()
    u = AppUser(
        app_name=Connectors.JIRA_DATA_CENTER,
        connector_id="conn-dc-cov",
        source_user_id="u1",
        org_id="org-dc-cov",
        email="u@e",
        full_name="U",
        is_active=True,
    )
    list_resp = MagicMock()
    list_resp.status = HttpStatusCode.OK.value
    list_resp.json = MagicMock(return_value={"R": "https://jira/rest/api/2/project/P/role/9"})

    role_bad = MagicMock()
    role_bad.status = 404
    ds = MagicMock()
    ds.get_project_roles_v2 = AsyncMock(return_value=list_resp)
    ds.get_project_role_v2 = AsyncMock(return_value=role_bad)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        await conn._sync_project_roles(["P"], [u], {})
    conn.data_entities_processor.on_new_app_roles.assert_not_called()


@pytest.mark.asyncio
async def test_sync_project_lead_roles_warns_when_lead_has_no_account_id():
    conn = _make_connector()
    conn.data_source = MagicMock()
    await conn._sync_project_lead_roles([{"key": "K", "lead": {"displayName": "Who"}}], [])
    conn.data_entities_processor.on_new_app_roles.assert_awaited()


@pytest.mark.asyncio
async def test_fetch_projects_non_string_description_ignored():
    conn = _make_connector()
    conn.data_source = MagicMock()
    row = _sample_project_row(
        key="KF",
        description={"type": "paragraph", "content": [{"type": "text", "text": "adf"}]},
    )
    with patch.object(conn, "_list_all_projects_dc", new_callable=AsyncMock, return_value=[row]):
        with patch.object(conn, "_fetch_application_roles_to_groups_mapping", new_callable=AsyncMock, return_value={}):
            with patch.object(
                conn,
                "_fetch_project_permission_scheme",
                new_callable=AsyncMock,
                return_value=[Permission(entity_type=EntityType.GROUP, external_id="g", type=PermissionType.READ)],
            ) as fp:
                groups, raw = await conn._fetch_projects()
    assert groups[0][0].description is None
    assert isinstance(raw[0]["description"], dict)
    fp.assert_awaited()
    assert groups and groups[0][1]


@pytest.mark.asyncio
async def test_run_sync_with_project_keys_filter_logs(monkeypatch):
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.data_entities_processor.get_all_active_users = AsyncMock(return_value=[MagicMock()])

    pfilter = MagicMock()
    pfilter.get_value = MagicMock(return_value=["ABC"])
    pfilter.get_operator = MagicMock(return_value=ListOperator.IN)
    sync_f = MagicMock()
    sync_f.get = MagicMock(side_effect=lambda k: pfilter if k == SyncFilterKey.PROJECT_KEYS else None)

    async def fake_load(*_a, **_kw):
        return sync_f, None

    u = AppUser(
        app_name=Connectors.JIRA_DATA_CENTER,
        connector_id=conn.connector_id,
        source_user_id="s",
        org_id="org-dc-cov",
        email="e@e",
        full_name="E",
        is_active=True,
    )

    monkeypatch.setattr(
        "app.connectors.sources.atlassian.jira_data_center.connector.load_connector_filters",
        fake_load,
    )
    with patch.object(conn, "_fetch_users", new_callable=AsyncMock, return_value=[u]):
        with patch.object(conn, "_sync_user_groups", new_callable=AsyncMock, return_value=GroupMemberships({})):
            with patch.object(
                conn,
                "_fetch_projects",
                new_callable=AsyncMock,
                return_value=([], []),
            ):
                with patch.object(conn, "_sync_project_roles", new_callable=AsyncMock):
                    with patch.object(conn, "_sync_project_lead_roles", new_callable=AsyncMock):
                        with patch.object(conn.issues_sync_point, "read_sync_point", new_callable=AsyncMock, return_value=None):
                            with patch.object(conn.issues_sync_point, "update_sync_point", new_callable=AsyncMock):
                                with patch.object(
                                    conn,
                                    "_sync_all_project_issues",
                                    new_callable=AsyncMock,
                                    return_value={"total_synced": 0, "new_count": 0, "updated_count": 0},
                                ):
                                    await conn.run_sync()


@pytest.mark.asyncio
async def test_fetch_issues_batched_with_modified_sync_filters():
    conn = _make_connector()
    conn.data_source = MagicMock()
    mf = MagicMock()
    mf.get_value = MagicMock(return_value=(1000, 2000))
    cf = MagicMock()
    cf.get_value = MagicMock(return_value=(500, None))
    conn.sync_filters = MagicMock()
    conn.sync_filters.get = MagicMock(
        side_effect=lambda k: mf if k == SyncFilterKey.MODIFIED else (cf if k == SyncFilterKey.CREATED else None)
    )

    resp = MagicMock()
    resp.status = HttpStatusCode.OK.value
    resp.json = MagicMock(return_value={"issues": [], "total": 0})
    ds = MagicMock()
    ds.search_issues_post_v2 = AsyncMock(return_value=resp)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        out = []
        async for row in conn._fetch_issues_batched("P", "pid", [], last_sync_time=1500, resume_from_timestamp=None, is_new_project=False):
            out.append(row)
    assert len(out) == 1
    ds.search_issues_post_v2.assert_awaited()
    call_kw = ds.search_issues_post_v2.await_args
    assert "jql" in call_kw.kwargs
    body = str(call_kw.kwargs.get("jql") or "")
    assert "updated" in body and "created" in body


@pytest.mark.asyncio
async def test_fetch_issues_batched_search_error_raises():
    conn = _make_connector()
    conn.data_source = MagicMock()
    bad = MagicMock()
    bad.status = 500
    bad.text = MagicMock(return_value="err")
    ds = MagicMock()
    ds.search_issues_post_v2 = AsyncMock(return_value=bad)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        with pytest.raises(Exception, match="Failed to fetch issues"):
            async for _ in conn._fetch_issues_batched("P", "pid", [], None, None, False):
                pass


@pytest.mark.asyncio
async def test_fetch_issues_batched_retries_on_transport_error():
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
    issue = {
        "id": "1",
        "key": "K-1",
        "fields": {
            "summary": "S",
            "updated": "2024-01-01T00:00:00.000+0000",
            "created": "2024-01-01T00:00:00.000+0000",
            "issuetype": {"name": "Task"},
        },
    }
    page1 = MagicMock()
    page1.status = HttpStatusCode.OK.value
    page1.json = MagicMock(return_value={"issues": [issue], "total": 1})
    ds = MagicMock()
    ds.search_issues_post_v2 = AsyncMock(
        side_effect=[
            httpx.RemoteProtocolError("Server disconnected without sending a response."),
            page1,
        ]
    )
    mapper = MagicMock()
    mapper.map_type.return_value = "T"
    mapper.map_status.return_value = "O"
    mapper.map_priority.return_value = "L"
    conn.value_mapper = mapper
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        with patch.object(conn, "_fetch_issue_attachments", new_callable=AsyncMock, return_value=[]):
            with patch("asyncio.sleep", new_callable=AsyncMock):
                batches = []
                async for batch in conn._fetch_issues_batched("P", "pid", [], None, None, False):
                    batches.append(batch)
    assert len(batches) == 1 and batches[0][0]
    assert ds.search_issues_post_v2.await_count == 2


@pytest.mark.asyncio
async def test_fetch_issues_batched_one_page_calls_build_records():
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
    issue = {
        "id": "1",
        "key": "K-1",
        "fields": {
            "summary": "S",
            "updated": "2024-01-01T00:00:00.000+0000",
            "created": "2024-01-01T00:00:00.000+0000",
            "issuetype": {"name": "Task"},
        },
    }
    resp = MagicMock()
    resp.status = HttpStatusCode.OK.value
    resp.json = MagicMock(return_value={"issues": [issue], "total": 1})
    ds = MagicMock()
    ds.search_issues_post_v2 = AsyncMock(return_value=resp)
    mapper = MagicMock()
    mapper.map_type.return_value = "T"
    mapper.map_status.return_value = "O"
    mapper.map_priority.return_value = "L"
    conn.value_mapper = mapper
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        with patch.object(conn, "_fetch_issue_attachments", new_callable=AsyncMock, return_value=[]):
            batches = []
            async for batch in conn._fetch_issues_batched("P", "pid", [], None, None, False):
                batches.append(batch)
    assert len(batches) == 1 and batches[0][0]


def test_parse_issue_links_empty_fields_and_bad_issuelinks():
    conn = _make_connector()
    assert conn._parse_issue_links({"fields": {}}) == []
    assert conn._parse_issue_links({"fields": {"issuelinks": {}}}) == []


def test_extract_issue_data_without_status_priority_objects():
    conn = _make_connector()
    mapper = MagicMock()
    mapper.map_type.return_value = "T"
    mapper.map_status.return_value = "S"
    mapper.map_priority.return_value = "P"
    conn.value_mapper = mapper
    row = conn._extract_issue_data(
        {
            "id": "1",
            "key": "K-1",
            "fields": {"summary": "S", "issuetype": {"name": "Bug"}},
        },
        {},
    )
    assert row["status"] == "S" and row["priority"] == "P"


@pytest.mark.asyncio
async def test_build_issue_records_increments_version_when_updated():
    conn = _make_connector()
    conn.data_source = MagicMock()
    ex = _ticket_record()
    ex.source_updated_at = 1
    ex.version = 3
    conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=ex)
    issue = {
        "id": ex.external_record_id,
        "key": "K-1",
        "fields": {
            "summary": "S",
            "updated": "2025-01-02T00:00:00.000+0000",
            "created": "2024-01-01T00:00:00.000+0000",
            "issuetype": {"name": "Task"},
        },
    }
    mapper = MagicMock()
    mapper.map_type.return_value = "Task"
    mapper.map_status.return_value = "Open"
    mapper.map_priority.return_value = "Low"
    conn.value_mapper = mapper
    with patch.object(conn, "_parse_jira_timestamp", side_effect=[999, 999, 999]):
        with patch.object(conn, "_fetch_issue_attachments", new_callable=AsyncMock, return_value=[]):
            rows = await conn._build_issue_records([issue], "pid", [], is_new_project=False)
    assert rows[0][0].version == 4


@pytest.mark.asyncio
async def test_parse_issue_to_blocks_requires_weburl():
    conn = _make_connector()
    with pytest.raises(ValueError, match="weburl is required"):
        await conn._parse_issue_to_blocks({"id": "1", "fields": {}}, issue_key="K-1", weburl=None)


@pytest.mark.asyncio
async def test_parse_issue_to_blocks_plain_string_comment_body():
    conn = _make_connector()
    conn.site_url = "https://jira.example"
    issue_data = {
        "id": "10",
        "key": "K-1",
        "fields": {"summary": "T"},
        "comments": {
            "comments": [
                {"id": "c1", "author": {"displayName": "A"}, "body": "Plain text", "created": "2024-01-01T00:00:00.000+0000"},
            ],
        },
    }
    box = await conn._parse_issue_to_blocks(issue_data, issue_key="K-1", weburl="https://jira.example/browse/K-1")
    assert len(box.block_groups) >= 2


@pytest.mark.asyncio
async def test_parse_issue_to_blocks_leaves_out_restricted_comments() -> None:
    conn = _make_connector()
    issue_data = {
        "id": "10", "key": "K-1", "fields": {"summary": "T"},
        "comments": [
            {"id": "c1", "author": {"displayName": "A"}, "renderedBody": "<p>open</p>", "created": "2024-01-01T00:00:00.000+0000"},
            {"id": "c2", "author": {"displayName": "B"}, "renderedBody": "<p>role secret</p>", "created": "2024-01-02T00:00:00.000+0000",
             "visibility": {"type": "role", "value": "Administrators"}},
            {"id": "c3", "author": {"displayName": "C"}, "renderedBody": "<p>group secret</p>", "created": "2024-01-03T00:00:00.000+0000",
             "visibility": {"type": "group", "value": "jira-administrators"}},
        ],
    }
    box = await conn._parse_issue_to_blocks(issue_data, issue_key="K-1", weburl="https://jira.example/browse/K-1")
    assert {bg.source_group_id for bg in box.block_groups} & {"c1", "c2", "c3"} == {"c1"}
    assert "secret" not in box.model_dump_json()


@pytest.mark.asyncio
async def test_process_issue_attachments_for_children_creates_file_and_maps():
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
    conn.data_entities_processor.on_new_records = AsyncMock()
    att = [{"id": "55", "filename": "f.bin", "mimeType": "application/octet-stream", "size": 4, "created": "2024-01-01T00:00:00.000+0000"}]
    cmap = await conn._process_issue_attachments_for_children(att, "iss", "node", "prj", "https://w")
    assert "55" in cmap
    conn.data_entities_processor.on_new_records.assert_awaited()


@pytest.mark.asyncio
async def test_process_issue_attachments_for_children_per_file_exception():
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.data_entities_processor.get_record_by_external_id = AsyncMock(side_effect=[RuntimeError("db"), None])
    conn.data_entities_processor.on_new_records = AsyncMock()
    att = [{"id": "1", "filename": "a"}, {"id": "2", "filename": "b", "mimeType": "text/plain", "created": "2024-01-01T00:00:00.000+0000"}]
    cmap = await conn._process_issue_attachments_for_children(att, "i", "n", "p", None)
    assert "2" in cmap


@pytest.mark.asyncio
async def test_process_issue_blockgroups_for_streaming_end_to_end():
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.site_url = "https://jira.example"
    rec = _ticket_record()
    rec.external_record_group_id = "prj"
    fields = {
        "summary": "Hi",
        "description": {"type": "paragraph", "content": [{"type": "text", "text": "d"}]},
        "attachment": [],
        "comment": {"comments": []},
    }
    resp = MagicMock()
    resp.status = HttpStatusCode.OK.value
    resp.json = MagicMock(return_value={"id": rec.external_record_id, "key": "KF", "fields": fields})
    ds = MagicMock()
    ds.get_issue_v2 = AsyncMock(return_value=resp)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        raw = await conn._process_issue_blockgroups_for_streaming(rec)
    assert raw.startswith(b"{") and b"block_groups" in raw


@pytest.mark.asyncio
async def test_process_issue_blockgroups_resolves_project_from_api_when_record_group_empty():
    """Streaming must not pass empty external_record_group_id to new attachments."""
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.site_url = "https://jira.example"
    rec = _ticket_record()
    rec.external_record_group_id = ""
    fields = {
        "summary": "Hi",
        "description": {"type": "paragraph", "content": [{"type": "text", "text": "d"}]},
        "attachment": [
            {
                "id": "77",
                "filename": "sample-tables.pdf",
                "mimeType": "application/pdf",
                "size": 100,
                "created": "2024-01-01T00:00:00.000+0000",
            }
        ],
        "comment": {"comments": []},
        "project": {"id": "10001", "key": "PA"},
    }
    resp = MagicMock()
    resp.status = HttpStatusCode.OK.value
    resp.json = MagicMock(return_value={"id": rec.external_record_id, "key": "PA-1", "fields": fields})
    ds = MagicMock()
    ds.get_issue_v2 = AsyncMock(return_value=resp)
    conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)

    captured: list = []

    async def _capture_new_records(records):
        captured.extend(records)

    conn.data_entities_processor.on_new_records = AsyncMock(side_effect=_capture_new_records)

    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        raw = await conn._process_issue_blockgroups_for_streaming(rec)
    assert raw.startswith(b"{")
    assert captured
    file_record, _ = captured[0]
    assert file_record.external_record_group_id == "10001"


@pytest.mark.asyncio
async def test_stream_record_file_yields_bytes():
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.site_url = "https://jira.example"
    fr = _file_record()
    ds = _mock_ds_secure_attachment_ok(b"xyz")
    with patch.object(conn, "init", new_callable=AsyncMock):
        with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            out = await conn.stream_record(fr)
    chunks = []
    async for part in out.body_iterator:
        chunks.append(part)
    assert b"".join(chunks) == b"xyz"


@pytest.mark.asyncio
async def test_cleanup_close_client_handles_errors():
    conn = _make_connector()
    inner = MagicMock()
    inner.close = AsyncMock(side_effect=RuntimeError("closed"))
    jc = MagicMock()
    jc.get_client = MagicMock(return_value=inner)
    conn.external_client = jc
    conn.data_source = MagicMock()
    await conn.cleanup()
    assert conn.external_client is None


@pytest.mark.asyncio
async def test_reindex_all_updated_skips_reindex_existing():
    conn = _make_connector()
    conn.data_source = MagicMock()
    tup = (_ticket_record(), [])
    with patch.object(conn, "_check_and_fetch_updated_record", new_callable=AsyncMock, return_value=tup):
        await conn.reindex_records([_ticket_record()])
    conn.data_entities_processor.on_new_records.assert_awaited()
    conn.data_entities_processor.reindex_existing_records.assert_not_called()


@pytest.mark.asyncio
async def test_check_and_fetch_updated_issue_loads_indexing_filters():
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.indexing_filters = None
    rec = _ticket_record()
    rec.source_updated_at = 1
    fresh = MagicMock()
    fresh.status = HttpStatusCode.OK.value
    fresh.json = MagicMock(
        return_value={
            "id": rec.external_record_id,
            "key": "K",
            "fields": {
                "summary": "S",
                "updated": "2025-01-01T00:00:00.000+0000",
                "created": "2025-01-01T00:00:00.000+0000",
                "issuetype": {"name": "Task"},
            },
        }
    )
    mapper = MagicMock()
    mapper.map_type.return_value = "Task"
    mapper.map_status.return_value = "Open"
    mapper.map_priority.return_value = "Low"
    conn.value_mapper = mapper
    ds = MagicMock()
    ds.get_issue_v2 = AsyncMock(return_value=fresh)

    async def fake_load(*_a, **_kw):
        return None, MagicMock()

    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        with patch(
            "app.connectors.sources.atlassian.jira_data_center.connector.load_connector_filters",
            new_callable=AsyncMock,
            side_effect=fake_load,
        ):
            with patch.object(conn, "_parse_jira_timestamp", return_value=2):
                row = await conn._check_and_fetch_updated_issue(rec)
    assert row is not None


@pytest.mark.asyncio
async def test_check_and_fetch_updated_attachment_returns_updated_record():
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.indexing_filters = MagicMock()
    conn.site_url = "https://jira.example"
    f = _file_record()
    f.parent_external_record_id = "100"
    f.source_updated_at = 10
    parent = MagicMock()
    parent.id = "pid-internal"
    conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=parent)
    issue_resp = MagicMock()
    issue_resp.status = HttpStatusCode.OK.value
    issue_resp.json = MagicMock(
        return_value={
            "key": "KF",
            "fields": {
                "attachment": [
                    {"id": "99", "filename": "z.png", "size": 1, "mimeType": "image/png", "created": "2025-06-01T00:00:00.000+0000"},
                ],
            },
        }
    )
    ds = MagicMock()
    ds.get_issue_v2 = AsyncMock(return_value=issue_resp)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        with patch.object(conn, "_parse_jira_timestamp", return_value=9999):
            row = await conn._check_and_fetch_updated_attachment(f)
    assert row is not None and row[0].external_record_id == f.external_record_id


@pytest.mark.asyncio
async def test_check_and_fetch_updated_attachment_outer_exception():
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.indexing_filters = MagicMock()
    f = _file_record()
    f.parent_external_record_id = "100"
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, side_effect=OSError("x")):
        assert await conn._check_and_fetch_updated_attachment(f) is None


@pytest.mark.asyncio
async def test_create_connector_classmethod():
    log = _make_logger()
    dsp = MagicMock()
    cs = MagicMock()
    processor = MagicMock()
    processor.org_id = "org-1"
    c = await JiraDataCenterConnector.create_connector(
        log, dsp, cs, "cid", "team", "user-1",
        data_entities_processor=processor,
    )
    assert isinstance(c, JiraDataCenterConnector)


def test_parse_jira_timestamp_strptime_fallback_and_warn():
    conn = _make_connector()
    weird = "2024-01-15T10:30:45.123+0000"
    ts = conn._parse_jira_timestamp(weird)
    assert ts > 0
    with patch.object(conn.logger, "warning") as w:
        assert conn._parse_jira_timestamp("not-a-date-at-all-xyz") == 0
        w.assert_called()


@pytest.mark.asyncio
async def test_get_filter_options_project_keys_delegates():
    conn = _make_connector()
    expected = MagicMock(success=True)
    with patch.object(conn, "_get_project_options", new_callable=AsyncMock, return_value=expected) as gp:
        out = await conn.get_filter_options("project_keys", page=2, limit=5, search="x")
    gp.assert_awaited_once_with(2, 5, "x")
    assert out is expected


@pytest.mark.asyncio
async def test_fetch_users_paginates_two_pages():
    conn = _make_connector()
    conn.data_source = MagicMock()
    page1 = [{"accountId": f"a{i}", "emailAddress": f"a{i}@a", "active": True} for i in range(50)]
    page2 = [{"accountId": "b", "emailAddress": "b@b", "active": True}]
    r1 = MagicMock()
    r1.status = HttpStatusCode.OK.value
    r1.json = MagicMock(return_value=page1)
    r2 = MagicMock()
    r2.status = HttpStatusCode.OK.value
    r2.json = MagicMock(return_value=page2)
    ds = MagicMock()
    ds.get_user_list_v2 = AsyncMock(return_value=_list_unavailable_resp())
    ds.get_user_search_v2 = AsyncMock(side_effect=[r1, r2])
    with patch("app.connectors.sources.atlassian.jira_data_center.connector.USER_PAGE_SIZE", 50):
        with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            users = await conn._fetch_users()
    assert len(users) == 51


@pytest.mark.asyncio
async def test_fetch_users_keeps_every_account_that_shares_an_email() -> None:
    """Only one of two accounts sharing an email may have product access, so neither may replace the other."""
    conn = _make_connector()
    conn.data_source = MagicMock()
    batch = [
        {"key": "licensed", "emailAddress": "same@example.com", "active": True},
        {"key": "unlicensed", "emailAddress": "Same@example.com", "active": True},
    ]
    ok = MagicMock()
    ok.status = HttpStatusCode.OK.value
    ok.json = MagicMock(return_value=batch)
    empty = MagicMock()
    empty.status = HttpStatusCode.OK.value
    empty.json = MagicMock(return_value=[])
    ds = MagicMock()
    ds.get_user_list_v2 = AsyncMock(return_value=_list_unavailable_resp())
    ds.get_user_search_v2 = AsyncMock(side_effect=[ok, empty])
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        users = await conn._fetch_users()
    assert {(u.source_user_id, u.email) for u in users} == {
        ("licensed", "same@example.com"), ("unlicensed", "same@example.com"),
    }


@pytest.mark.asyncio
async def test_fetch_users_db_cache_resolves_hidden_email_user():
    """Phase 3B: cached AppUser from prior sync resolves user without visible email."""
    conn = _make_connector()
    conn.data_source = MagicMock()
    cached_user = MagicMock()
    cached_user.source_user_id = "k1"
    cached_user.email = "cached@example.com"
    conn.data_entities_processor.get_all_app_users = AsyncMock(return_value=[cached_user])

    batch = [
        {"key": "k1", "active": True},
        {"key": "k2", "emailAddress": "visible@example.com", "active": True},
    ]
    ok = MagicMock()
    ok.status = HttpStatusCode.OK.value
    ok.json = MagicMock(return_value=batch)
    empty = MagicMock()
    empty.status = HttpStatusCode.OK.value
    empty.json = MagicMock(return_value=[])
    ds = MagicMock()
    ds.get_user_list_v2 = AsyncMock(return_value=_list_unavailable_resp())
    ds.get_user_search_v2 = AsyncMock(side_effect=[ok, empty])
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        users = await conn._fetch_users()
    emails = {u.email for u in users}
    assert "cached@example.com" in emails
    assert "visible@example.com" in emails
    assert len(users) == 2


@pytest.mark.asyncio
async def test_fetch_users_reverse_lookup_resolves_hidden_email():
    """Phase 5: reverse lookup resolves a user with hidden email via PipesHub directory."""
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.data_entities_processor.get_all_app_users = AsyncMock(return_value=[])
    pipeshub_user = MagicMock()
    pipeshub_user.email = "hidden@example.com"
    conn.data_entities_processor.get_all_active_users = AsyncMock(return_value=[pipeshub_user])

    bulk_batch = [
        {"key": "k1", "emailAddress": "visible@example.com", "active": True},
        {"key": "k2", "active": True},
    ]
    ok_bulk = MagicMock()
    ok_bulk.status = HttpStatusCode.OK.value
    ok_bulk.json = MagicMock(return_value=bulk_batch)

    reverse_resp = MagicMock()
    reverse_resp.status = HttpStatusCode.OK.value
    reverse_resp.json = MagicMock(
        return_value=[
            {"key": "k2", "name": "hiddenuser", "displayName": "Hidden User", "active": True}
        ]
    )

    ds = MagicMock()
    # Bulk returns 2 items < USER_PAGE_SIZE so it breaks after 1st call; then reverse lookup
    ds.get_user_list_v2 = AsyncMock(return_value=_list_unavailable_resp())
    ds.get_user_search_v2 = AsyncMock(side_effect=[ok_bulk, reverse_resp])
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        users = await conn._fetch_users()
    emails = {u.email for u in users}
    assert "hidden@example.com" in emails
    assert "visible@example.com" in emails
    assert len(users) == 2
    assert conn._dc_name_to_source_id["hiddenuser"] == "k2"


@pytest.mark.asyncio
async def test_fetch_users_reverse_lookup_skipped_when_no_gaps():
    """Phase 5 not triggered when all users have visible email."""
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.data_entities_processor.get_all_app_users = AsyncMock(return_value=[])
    pipeshub_user = MagicMock()
    pipeshub_user.email = "visible@example.com"
    conn.data_entities_processor.get_all_active_users = AsyncMock(return_value=[pipeshub_user])

    batch = [{"key": "k1", "emailAddress": "visible@example.com", "active": True}]
    ok = MagicMock()
    ok.status = HttpStatusCode.OK.value
    ok.json = MagicMock(return_value=batch)
    ds = MagicMock()
    # Bulk returns 1 item < USER_PAGE_SIZE, breaks after 1 call; no reverse lookup needed
    ds.get_user_list_v2 = AsyncMock(return_value=_list_unavailable_resp())
    ds.get_user_search_v2 = AsyncMock(side_effect=[ok])
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        users = await conn._fetch_users()
    assert len(users) == 1
    assert ds.get_user_search_v2.await_count == 1


@pytest.mark.asyncio
async def test_resolve_private_email_users_api_failure_graceful():
    """_resolve_private_email_users handles API failure without crashing."""
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.data_entities_processor.get_all_app_users = AsyncMock(return_value=[])
    pipeshub_user = MagicMock()
    pipeshub_user.email = "user@example.com"
    conn.data_entities_processor.get_all_active_users = AsyncMock(return_value=[pipeshub_user])

    batch = [{"key": "k1", "active": True}]
    ok = MagicMock()
    ok.status = HttpStatusCode.OK.value
    ok.json = MagicMock(return_value=batch)

    fail_resp = MagicMock()
    fail_resp.status = 500
    fail_resp.text = MagicMock(return_value="error")

    ds = MagicMock()
    # Bulk returns 1 item < USER_PAGE_SIZE, breaks after 1 call; then reverse lookup fails
    ds.get_user_list_v2 = AsyncMock(return_value=_list_unavailable_resp())
    ds.get_user_search_v2 = AsyncMock(side_effect=[ok, fail_resp])
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        users = await conn._fetch_users()
    assert len(users) == 0


@pytest.mark.asyncio
async def test_sync_user_groups_top_level_exception_returns_none():
    conn = _make_connector()
    conn.data_source = MagicMock()
    with patch.object(conn, "_fetch_groups", new_callable=AsyncMock, side_effect=RuntimeError("boom")):
        assert await conn._sync_user_groups([]) is None


@pytest.mark.asyncio
async def test_run_sync_raises_on_inner_failure(monkeypatch):
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.data_entities_processor.get_all_active_users = AsyncMock(return_value=[MagicMock()])

    async def fake_load(*_a, **_kw):
        return None, None

    monkeypatch.setattr(
        "app.connectors.sources.atlassian.jira_data_center.connector.load_connector_filters",
        fake_load,
    )
    with patch.object(conn, "_fetch_users", new_callable=AsyncMock, side_effect=OSError("sync fail")):
        with pytest.raises(OSError, match="sync fail"):
            await conn.run_sync()


@pytest.mark.asyncio
async def test_run_sync_empty_project_keys_filter(monkeypatch):
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.data_entities_processor.get_all_active_users = AsyncMock(return_value=[MagicMock()])
    pfilter = MagicMock()
    pfilter.get_value = MagicMock(return_value=[])
    pfilter.get_operator = MagicMock(return_value=ListOperator.IN)
    sync_f = MagicMock()
    sync_f.get = MagicMock(side_effect=lambda k: pfilter if k == SyncFilterKey.PROJECT_KEYS else None)

    async def fake_load(*_a, **_kw):
        return sync_f, None

    monkeypatch.setattr(
        "app.connectors.sources.atlassian.jira_data_center.connector.load_connector_filters",
        fake_load,
    )
    with patch.object(conn, "_fetch_users", new_callable=AsyncMock, return_value=[]):
        with patch.object(conn, "_sync_user_groups", new_callable=AsyncMock, return_value=GroupMemberships({})):
            with patch.object(conn, "_fetch_projects", new_callable=AsyncMock, return_value=([], [])) as fp:
                with patch.object(conn, "_sync_project_roles", new_callable=AsyncMock):
                    with patch.object(conn, "_sync_project_lead_roles", new_callable=AsyncMock):
                        with patch.object(conn.issues_sync_point, "read_sync_point", new_callable=AsyncMock, return_value=None):
                            with patch.object(conn.issues_sync_point, "update_sync_point", new_callable=AsyncMock):
                                with patch.object(
                                    conn,
                                    "_sync_all_project_issues",
                                    new_callable=AsyncMock,
                                    return_value={"total_synced": 0, "new_count": 0, "updated_count": 0},
                                ):
                                    await conn.run_sync()
    fp.assert_awaited_once()
    assert fp.call_args[0][0] is None


@pytest.mark.asyncio
async def test_update_issues_sync_checkpoint_on_project_count_only():
    conn = _make_connector()
    conn.issues_sync_point.update_sync_point = AsyncMock()
    await conn._update_issues_sync_checkpoint(
        {"total_synced": 0, "new_count": 0, "updated_count": 0},
        project_count=3,
    )
    conn.issues_sync_point.update_sync_point.assert_awaited_once()


@pytest.mark.asyncio
async def test_sync_project_issues_new_project_processes_batch():
    conn = _make_connector()
    conn.data_source = MagicMock()
    proj = _record_group_proj()
    ticket = _ticket_record()

    async def batched(*_a, **_kw):
        yield [(ticket, [])], False, 12345

    with patch.object(conn, "_get_project_sync_checkpoint", new_callable=AsyncMock, return_value=None):
        with patch.object(conn, "_fetch_issues_batched", side_effect=batched):
            with patch.object(conn, "_process_new_records", new_callable=AsyncMock) as proc:
                with patch.object(conn, "_update_project_sync_checkpoint", new_callable=AsyncMock) as up:
                    stats = await conn._sync_project_issues(proj, [], None)
    proc.assert_awaited_once()
    up.assert_awaited()
    assert stats["total_synced"] == 1


@pytest.mark.asyncio
async def test_sync_project_issues_resume_existing_project():
    conn = _make_connector()
    conn.data_source = MagicMock()
    proj = _record_group_proj()

    async def empty_gen(*_a, **_kw):
        return
        yield  # pragma: no cover - makes async generator

    with patch.object(
        conn,
        "_get_project_sync_checkpoint",
        new_callable=AsyncMock,
        return_value={"last_sync_time": 100, "last_issue_updated": 200},
    ):
        with patch.object(conn, "_fetch_issues_batched", side_effect=empty_gen):
            stats = await conn._sync_project_issues(proj, [], 50)
    assert stats["total_synced"] == 0


@pytest.mark.asyncio
async def test_fetch_issues_batched_two_pages():
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
    issue = {
        "id": "1",
        "key": "K-1",
        "fields": {"summary": "S", "updated": "2024-06-01T00:00:00.000+0000", "created": "2024-06-01T00:00:00.000+0000", "issuetype": {"name": "Task"}},
    }
    r1 = MagicMock()
    r1.status = HttpStatusCode.OK.value
    r1.json = MagicMock(return_value={"issues": [issue], "total": 2})
    issue2 = dict(issue)
    issue2["id"] = "2"
    issue2["key"] = "K-2"
    r2 = MagicMock()
    r2.status = HttpStatusCode.OK.value
    r2.json = MagicMock(return_value={"issues": [issue2], "total": 2})
    ds = MagicMock()
    ds.search_issues_post_v2 = AsyncMock(side_effect=[r1, r2])
    mapper = MagicMock()
    mapper.map_type.return_value = "T"
    mapper.map_status.return_value = "O"
    mapper.map_priority.return_value = "L"
    conn.value_mapper = mapper
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        with patch.object(conn, "_fetch_issue_attachments", new_callable=AsyncMock, return_value=[]):
            pages = []
            async for batch in conn._fetch_issues_batched("P", "pid", [], None, 1000, False):
                pages.append(batch)
    assert len(pages) >= 1
    assert ds.search_issues_post_v2.await_count >= 2


@pytest.mark.asyncio
async def test_fetch_issues_batched_parse_failure_raises():
    conn = _make_connector()
    conn.data_source = MagicMock()
    resp = MagicMock()
    resp.status = HttpStatusCode.OK.value
    ds = MagicMock()
    ds.search_issues_post_v2 = AsyncMock(return_value=resp)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        with patch.object(conn, "_safe_json_parse", return_value=None):
            with pytest.raises(Exception, match="Failed to parse issues"):
                async for _ in conn._fetch_issues_batched("P", "pid", [], None, None, False):
                    pass


@pytest.mark.asyncio
async def test_build_issue_records_epic_subtask_links_and_indexing_off():
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.site_url = "https://jira.example"
    idx = MagicMock()
    idx.is_enabled = MagicMock(return_value=False)
    conn.indexing_filters = idx
    conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
    epic = {
        "id": "e1",
        "key": "E-1",
        "fields": {
            "summary": "Epic",
            "issuetype": {"name": "Epic", "subtask": False},
            "updated": "2025-01-01T00:00:00.000+0000",
            "created": "2025-01-01T00:00:00.000+0000",
        },
    }
    sub = {
        "id": "s1",
        "key": "S-1",
        "fields": {
            "summary": "Sub",
            "issuetype": {"name": "Sub-task", "subtask": True},
            "parent": {"id": "e1", "key": "E-1"},
            "updated": "2025-01-02T00:00:00.000+0000",
            "created": "2025-01-01T00:00:00.000+0000",
            "issuelinks": [
                {"type": {"outward": "blocks", "name": "Blocks"}, "outwardIssue": {"id": "x9"}},
            ],
        },
    }
    mapper = MagicMock()
    mapper.map_type.return_value = "Task"
    mapper.map_status.return_value = "Open"
    mapper.map_priority.return_value = "Low"
    conn.value_mapper = mapper
    with patch.object(conn, "_fetch_issue_attachments", new_callable=AsyncMock, return_value=[]):
        rows = await conn._build_issue_records([epic, sub], "pid", [], is_new_project=False)
    by_id = {r[0].external_record_id: r[0] for r in rows}
    assert by_id["e1"].parent_external_record_id is None
    assert by_id["s1"].parent_external_record_id == "e1"
    assert by_id["s1"].indexing_status == ProgressStatus.AUTO_INDEX_OFF.value
    assert by_id["s1"].related_external_records


@pytest.mark.asyncio
async def test_discover_hierarchy_link_field_ids_finds_both_despite_epic_first():
    conn = _make_connector()
    fields_list = [
        {
            "id": "customfield_10108",
            "name": "Epic Link",
            "schema": {"custom": "com.pyxis.greenhopper.jira:gh-epic-link"},
        },
        {
            "id": "customfield_10014",
            "name": "Parent Link",
            "schema": {"custom": "com.atlassian.jpo:jpo-custom-field-parent"},
        },
    ]
    resp = MagicMock()
    resp.status = HttpStatusCode.OK.value
    ds = MagicMock()
    ds.get_fields_v2 = AsyncMock(return_value=resp)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        with patch.object(conn, "_safe_json_parse", return_value=fields_list):
            await conn._discover_hierarchy_link_field_ids()
    assert conn._epic_link_field_id == "customfield_10108"
    assert conn._parent_link_field_id == "customfield_10014"


@pytest.mark.asyncio
async def test_discover_hierarchy_link_field_ids_parent_link_absent():
    conn = _make_connector()
    fields_list = [
        {
            "id": "customfield_10108",
            "name": "Epic Link",
            "schema": {"custom": "com.pyxis.greenhopper.jira:gh-epic-link"},
        },
    ]
    resp = MagicMock()
    resp.status = HttpStatusCode.OK.value
    ds = MagicMock()
    ds.get_fields_v2 = AsyncMock(return_value=resp)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        with patch.object(conn, "_safe_json_parse", return_value=fields_list):
            await conn._discover_hierarchy_link_field_ids()
    assert conn._epic_link_field_id == "customfield_10108"
    assert conn._parent_link_field_id == ""


def test_get_issue_search_fields_appends_both_link_fields():
    conn = _make_connector()
    conn._epic_link_field_id = "customfield_10108"
    conn._parent_link_field_id = "customfield_10014"
    fields = conn._get_issue_search_fields()
    assert "customfield_10108" in fields
    assert "customfield_10014" in fields


def test_extract_parent_link_ref_shapes():
    assert JiraDataCenterConnector._extract_parent_link_ref(None) == (None, None)
    assert JiraDataCenterConnector._extract_parent_link_ref("INIT-1") == (None, "INIT-1")
    assert JiraDataCenterConnector._extract_parent_link_ref(
        {
            "hasEpicLinkFieldDependency": False,
            "showField": True,
            "data": {"id": 10001, "key": "ABC-1"},
        }
    ) == ("10001", "ABC-1")
    assert JiraDataCenterConnector._extract_parent_link_ref(
        {"hasEpicLinkFieldDependency": False, "showField": True, "data": None}
    ) == (None, None)
    assert JiraDataCenterConnector._extract_parent_link_ref({"id": "9", "key": "T-9"}) == (
        "9",
        "T-9",
    )


@pytest.mark.asyncio
async def test_resolve_hierarchy_parent_epic_link_uses_cache():
    conn = _make_connector()
    conn._epic_link_field_id = "customfield_10108"
    conn._parent_link_field_id = ""
    fields = {"customfield_10108": "PA-24"}
    resp = MagicMock()
    resp.status = HttpStatusCode.OK.value
    ds = MagicMock()
    ds.get_issue_v2 = AsyncMock(return_value=resp)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        with patch.object(conn, "_safe_json_parse", return_value={"id": "10023"}):
            first = await conn._resolve_hierarchy_parent_id(
                fields, is_subtask=False, parent_from_parent_field=None
            )
            second = await conn._resolve_hierarchy_parent_id(
                fields, is_subtask=False, parent_from_parent_field=None
            )
    assert first == "10023"
    assert second == "10023"
    ds.get_issue_v2.assert_awaited_once()
    assert ds.get_issue_v2.call_args.kwargs["fields"] == ["id"]


@pytest.mark.asyncio
async def test_resolve_hierarchy_parent_from_epic_link_string():
    conn = _make_connector()
    conn._epic_link_field_id = "customfield_10108"
    conn._parent_link_field_id = ""
    fields = {"customfield_10108": "PA-24"}
    resp = MagicMock()
    resp.status = HttpStatusCode.OK.value
    ds = MagicMock()
    ds.get_issue_v2 = AsyncMock(return_value=resp)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        with patch.object(conn, "_safe_json_parse", return_value={"id": "10023"}):
            parent_id = await conn._resolve_hierarchy_parent_id(
                fields,
                is_subtask=False,
                parent_from_parent_field=None,
            )
    assert parent_id == "10023"
    assert conn._issue_key_to_id_cache["PA-24"] == "10023"


@pytest.mark.asyncio
async def test_resolve_hierarchy_parent_link_nested_data_with_id():
    conn = _make_connector()
    conn._epic_link_field_id = ""
    conn._parent_link_field_id = "customfield_10014"
    fields = {
        "customfield_10014": {
            "hasEpicLinkFieldDependency": False,
            "showField": True,
            "data": {"id": 10001, "key": "INIT-1"},
        }
    }
    ds = MagicMock()
    ds.get_issue_v2 = AsyncMock()
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        parent_id = await conn._resolve_hierarchy_parent_id(
            fields, is_subtask=False, parent_from_parent_field=None
        )
    assert parent_id == "10001"
    assert conn._issue_key_to_id_cache["INIT-1"] == "10001"
    ds.get_issue_v2.assert_not_awaited()


@pytest.mark.asyncio
async def test_resolve_hierarchy_parent_link_nested_data_key_only():
    conn = _make_connector()
    conn._epic_link_field_id = ""
    conn._parent_link_field_id = "customfield_10014"
    fields = {
        "customfield_10014": {
            "hasEpicLinkFieldDependency": False,
            "showField": True,
            "data": {"key": "INIT-1"},
        }
    }
    resp = MagicMock()
    resp.status = HttpStatusCode.OK.value
    ds = MagicMock()
    ds.get_issue_v2 = AsyncMock(return_value=resp)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        with patch.object(conn, "_safe_json_parse", return_value={"id": "10001"}):
            parent_id = await conn._resolve_hierarchy_parent_id(
                fields, is_subtask=False, parent_from_parent_field=None
            )
    assert parent_id == "10001"
    ds.get_issue_v2.assert_awaited_once()


@pytest.mark.asyncio
async def test_resolve_hierarchy_parent_link_string_fallback():
    conn = _make_connector()
    conn._epic_link_field_id = ""
    conn._parent_link_field_id = "customfield_10014"
    fields = {"customfield_10014": "INIT-1"}
    resp = MagicMock()
    resp.status = HttpStatusCode.OK.value
    ds = MagicMock()
    ds.get_issue_v2 = AsyncMock(return_value=resp)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        with patch.object(conn, "_safe_json_parse", return_value={"id": "10001"}):
            parent_id = await conn._resolve_hierarchy_parent_id(
                fields, is_subtask=False, parent_from_parent_field=None
            )
    assert parent_id == "10001"


@pytest.mark.asyncio
async def test_resolve_hierarchy_parent_link_data_null():
    conn = _make_connector()
    conn._epic_link_field_id = ""
    conn._parent_link_field_id = "customfield_10014"
    fields = {
        "customfield_10014": {
            "hasEpicLinkFieldDependency": False,
            "showField": True,
            "data": None,
        }
    }
    parent_id = await conn._resolve_hierarchy_parent_id(
        fields, is_subtask=False, parent_from_parent_field=None
    )
    assert parent_id is None


@pytest.mark.asyncio
async def test_resolve_hierarchy_parent_story_prefers_epic_link_over_parent_link():
    conn = _make_connector()
    conn._epic_link_field_id = "customfield_10108"
    conn._parent_link_field_id = "customfield_10014"
    fields = {
        "customfield_10108": "EPIC-1",
        "customfield_10014": {
            "data": {"id": 999, "key": "INIT-1"},
        },
    }
    conn._issue_key_to_id_cache["EPIC-1"] = "10023"
    parent_id = await conn._resolve_hierarchy_parent_id(
        fields, is_subtask=False, parent_from_parent_field=None
    )
    assert parent_id == "10023"


@pytest.mark.asyncio
async def test_build_issue_records_epic_story_subtask_chain():
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.site_url = "https://jira.example"
    conn._epic_link_field_id = "customfield_10108"
    conn._parent_link_field_id = ""
    conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
    epic = {
        "id": "10023",
        "key": "PA-24",
        "fields": {
            "summary": "Epic",
            "issuetype": {"name": "Epic", "subtask": False},
            "updated": "2025-01-01T00:00:00.000+0000",
            "created": "2025-01-01T00:00:00.000+0000",
        },
    }
    story = {
        "id": "10024",
        "key": "PA-25",
        "fields": {
            "summary": "Story",
            "issuetype": {"name": "Story", "subtask": False},
            "customfield_10108": "PA-24",
            "updated": "2025-01-02T00:00:00.000+0000",
            "created": "2025-01-01T00:00:00.000+0000",
        },
    }
    subtask = {
        "id": "10025",
        "key": "PA-26",
        "fields": {
            "summary": "Sub",
            "issuetype": {"name": "Sub-task", "subtask": True},
            "parent": {"id": "10024", "key": "PA-25"},
            "updated": "2025-01-03T00:00:00.000+0000",
            "created": "2025-01-01T00:00:00.000+0000",
        },
    }
    mapper = MagicMock()
    mapper.map_type.return_value = "Task"
    mapper.map_status.return_value = "Open"
    mapper.map_priority.return_value = "Low"
    conn.value_mapper = mapper
    resp = MagicMock()
    resp.status = HttpStatusCode.OK.value
    ds = MagicMock()
    ds.get_issue_v2 = AsyncMock(return_value=resp)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        with patch.object(conn, "_safe_json_parse", return_value={"id": "10023"}):
            with patch.object(conn, "_fetch_issue_attachments", new_callable=AsyncMock, return_value=[]):
                rows = await conn._build_issue_records(
                    [epic, story, subtask], "pid", [], is_new_project=False
                )
    by_id = {r[0].external_record_id: r[0] for r in rows}
    assert by_id["10023"].parent_external_record_id is None
    assert by_id["10024"].parent_external_record_id == "10023"
    assert by_id["10025"].parent_external_record_id == "10024"


@pytest.mark.asyncio
async def test_build_issue_records_epic_with_parent_link():
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.site_url = "https://jira.example"
    conn._epic_link_field_id = ""
    conn._parent_link_field_id = "customfield_10014"
    conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
    epic = {
        "id": "10023",
        "key": "PA-24",
        "fields": {
            "summary": "Epic",
            "issuetype": {"name": "Epic", "subtask": False},
            "customfield_10014": {
                "hasEpicLinkFieldDependency": False,
                "showField": True,
                "data": {"id": 10001, "key": "INIT-1"},
            },
            "updated": "2025-01-01T00:00:00.000+0000",
            "created": "2025-01-01T00:00:00.000+0000",
        },
    }
    mapper = MagicMock()
    mapper.map_type.return_value = "Task"
    mapper.map_status.return_value = "Open"
    mapper.map_priority.return_value = "Low"
    conn.value_mapper = mapper
    with patch.object(conn, "_fetch_issue_attachments", new_callable=AsyncMock, return_value=[]):
        rows = await conn._build_issue_records([epic], "pid", [], is_new_project=False)
    assert rows[0][0].parent_external_record_id == "10001"
    assert rows[0][0].parent_record_type == RecordType.TICKET


@pytest.mark.asyncio
async def test_build_issue_records_initiative_with_parent_link():
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.site_url = "https://jira.example"
    conn._epic_link_field_id = ""
    conn._parent_link_field_id = "customfield_10014"
    conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
    initiative = {
        "id": "10050",
        "key": "INIT-1",
        "fields": {
            "summary": "Initiative",
            "issuetype": {"name": "Initiative", "subtask": False},
            "customfield_10014": {
                "data": {"id": 10000, "key": "THEME-1"},
            },
            "updated": "2025-01-01T00:00:00.000+0000",
            "created": "2025-01-01T00:00:00.000+0000",
        },
    }
    mapper = MagicMock()
    mapper.map_type.return_value = "Task"
    mapper.map_status.return_value = "Open"
    mapper.map_priority.return_value = "Low"
    conn.value_mapper = mapper
    with patch.object(conn, "_fetch_issue_attachments", new_callable=AsyncMock, return_value=[]):
        rows = await conn._build_issue_records(
            [initiative], "pid", [], is_new_project=False
        )
    assert rows[0][0].parent_external_record_id == "10000"


def _placeholder_ticket(
    *,
    external_id: str = "10026",
    group_id: str = "10000",
    revision: str | None = None,
) -> TicketRecord:
    return TicketRecord(
        id=str(uuid4()),
        org_id="org-dc-cov",
        record_name=external_id,
        record_type=RecordType.TICKET,
        external_record_id=external_id,
        external_revision_id=revision,
        version=0,
        origin=OriginTypes.CONNECTOR,
        connector_name=Connectors.JIRA_DATA_CENTER,
        connector_id="conn-dc-cov",
        mime_type=MimeTypes.UNKNOWN.value,
        external_record_group_id=group_id,
        record_group_type=RecordGroupType.PROJECT,
        is_placeholder=True,
    )


@pytest.mark.asyncio
async def test_sweep_placeholder_backfills_with_parent_link():
    from app.connectors.sources.atlassian.jira_data_center.connector import (
        PLACEHOLDER_REVISION_PREFIX,
    )

    conn = _make_connector()
    conn.site_url = "http://localhost:8080"
    conn._epic_link_field_id = "customfield_10108"
    conn._parent_link_field_id = "customfield_10100"
    stub = _placeholder_ticket(external_id="10026", group_id="10000")
    conn.data_entities_processor.get_placeholder_records = AsyncMock(return_value=[stub])
    conn.data_entities_processor.get_all_app_users = AsyncMock(return_value=[])
    conn.data_entities_processor.on_new_records = AsyncMock()
    conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)

    issue = {
        "id": "10026",
        "key": "PA-27",
        "fields": {
            "summary": "Epic with parent initiative",
            "issuetype": {"name": "Epic", "subtask": False},
            "project": {"id": "10000", "key": "PA"},
            "customfield_10100": "PA-24",
            "customfield_10108": None,
            "updated": "2026-08-03T10:01:10.000+0000",
            "created": "2026-08-03T09:59:14.000+0000",
            "status": {"name": "To Do"},
            "priority": {"name": "Medium"},
        },
    }
    resp = MagicMock()
    resp.status = HttpStatusCode.OK.value
    resolve_resp = MagicMock()
    resolve_resp.status = HttpStatusCode.OK.value
    ds = MagicMock()
    ds.get_issue_v2 = AsyncMock(return_value=resolve_resp)
    with patch.object(conn, "_search_issues_with_retry", new_callable=AsyncMock, return_value=resp):
        with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            with patch.object(
                conn,
                "_safe_json_parse",
                side_effect=[
                    {"issues": [issue]},
                    {"id": "10023"},
                ],
            ):
                total = await conn._sweep_placeholder_records(
                    synced_project_ids={"10000"},
                    full_sync_project_ids=set(),
                )

    assert total == 1
    conn.data_entities_processor.on_new_records.assert_awaited()
    backfills = conn.data_entities_processor.on_new_records.await_args.args[0]
    assert len(backfills) == 1
    record, perms = backfills[0]
    assert record.is_placeholder is True
    assert "PA-27" in (record.record_name or "")
    assert record.external_revision_id.startswith(PLACEHOLDER_REVISION_PREFIX)
    assert record.parent_external_record_id == "10023"
    assert perms == []
    assert record.weburl == "http://localhost:8080/browse/PA-27"


@pytest.mark.asyncio
async def test_sweep_skips_already_backfilled_unless_full_sync():
    conn = _make_connector()
    stub = _placeholder_ticket(
        external_id="10026",
        group_id="10000",
        revision="placeholder:123",
    )
    conn.data_entities_processor.get_placeholder_records = AsyncMock(return_value=[stub])
    conn.data_entities_processor.get_all_app_users = AsyncMock(return_value=[])
    conn.data_entities_processor.on_new_records = AsyncMock()

    await conn._sweep_placeholder_records(
        synced_project_ids={"10000"},
        full_sync_project_ids=set(),
    )
    conn.data_entities_processor.on_new_records.assert_not_awaited()

    with patch.object(conn, "_fetch_ancestor_level", new_callable=AsyncMock, return_value=[None]):
        await conn._sweep_placeholder_records(
            synced_project_ids={"10000"},
            full_sync_project_ids={"10000"},
        )
    conn.data_entities_processor.on_new_records.assert_awaited()
    resubmitted = conn.data_entities_processor.on_new_records.await_args.args[0][0][0]
    assert resubmitted.external_record_id == "10026"
    assert resubmitted.is_placeholder is True


@pytest.mark.asyncio
async def test_sweep_skips_stubs_outside_synced_projects():
    conn = _make_connector()
    stub = _placeholder_ticket(external_id="10026", group_id="99999")
    conn.data_entities_processor.get_placeholder_records = AsyncMock(return_value=[stub])
    conn.data_entities_processor.on_new_records = AsyncMock()

    await conn._sweep_placeholder_records(
        synced_project_ids={"10000"},
        full_sync_project_ids=set(),
    )
    conn.data_entities_processor.on_new_records.assert_not_awaited()


@pytest.mark.asyncio
async def test_sweep_stops_bfs_at_real_parent():
    conn = _make_connector()
    stub = _placeholder_ticket(external_id="10027", group_id="10000")
    real_parent = _ticket_record()
    real_parent.external_record_id = "10026"
    real_parent.is_placeholder = False

    conn.data_entities_processor.get_placeholder_records = AsyncMock(return_value=[stub])
    conn.data_entities_processor.get_all_app_users = AsyncMock(return_value=[])
    conn.data_entities_processor.on_new_records = AsyncMock()
    conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=real_parent)

    built = MagicMock()
    built.is_placeholder = True
    built.parent_external_record_id = "10026"
    built.external_record_id = "10027"
    with patch.object(conn, "_fetch_ancestor_level", new_callable=AsyncMock, return_value=[{"id": "10027"}]):
        with patch.object(conn, "_build_ancestor_stub", new_callable=AsyncMock, return_value=built):
            await conn._sweep_placeholder_records(
                synced_project_ids={"10000"},
                full_sync_project_ids=set(),
            )

    assert conn.data_entities_processor.on_new_records.await_count == 1


@pytest.mark.asyncio
async def test_fetch_ancestor_level_batches_jql():
    from app.connectors.sources.atlassian.jira_data_center.connector import (
        PLACEHOLDER_SWEEP_BATCH,
    )

    conn = _make_connector()
    stubs = [
        _placeholder_ticket(external_id=str(i), group_id="10000")
        for i in range(PLACEHOLDER_SWEEP_BATCH + 10)
    ]
    resp = MagicMock()
    resp.status = HttpStatusCode.OK.value
    search = AsyncMock(return_value=resp)
    with patch.object(conn, "_search_issues_with_retry", new=search):
        with patch.object(conn, "_safe_json_parse", return_value={"issues": [], "total": 0}):
            await conn._fetch_ancestor_level(stubs)
    assert search.await_count == 2
    assert search.await_args_list[0].kwargs["start_at"] == 0
    assert search.await_args_list[0].kwargs["jql"].endswith("ORDER BY id ASC")


@pytest.mark.asyncio
async def test_search_ancestors_by_jql_paginates_with_start_at():
    """Within one id-in chunk, page via startAt until total is exhausted."""
    conn = _make_connector()
    issue_ids = [str(i) for i in range(30)]
    ok = MagicMock()
    ok.status = HttpStatusCode.OK.value

    def parse_side_effect(response, _label):
        # Infer page from how many times we've been called.
        call_n = parse_side_effect.n
        parse_side_effect.n += 1
        start = call_n * 10
        page = [{"id": str(i)} for i in range(start, min(start + 10, 30))]
        return {"issues": page, "total": 30}

    parse_side_effect.n = 0

    search = AsyncMock(return_value=ok)
    with patch.object(conn, "_search_issues_with_retry", new=search):
        with patch.object(conn, "_safe_json_parse", side_effect=parse_side_effect):
            with patch(
                "app.connectors.sources.atlassian.jira_data_center.connector.DEFAULT_MAX_RESULTS",
                10,
            ):
                with patch(
                    "app.connectors.sources.atlassian.jira_data_center.connector.PLACEHOLDER_SWEEP_BATCH",
                    50,
                ):
                    out = await conn._search_ancestors_by_jql(issue_ids, ["summary"])

    assert len(out) == 30
    assert search.await_count == 3
    assert [c.kwargs["start_at"] for c in search.await_args_list] == [0, 10, 20]
    assert all(c.kwargs["max_results"] == 10 for c in search.await_args_list)


@pytest.mark.asyncio
async def test_fetch_ancestor_level_falls_back_to_get_when_jql_rejects_unknown_id():
    """DC returns HTTP 400 for the whole id-in clause if any id is unknown."""
    conn = _make_connector()
    stubs = [
        _placeholder_ticket(external_id="10026", group_id="10000"),
        _placeholder_ticket(external_id="999999", group_id="10000"),
    ]
    bad_resp = MagicMock()
    bad_resp.status = HttpStatusCode.BAD_REQUEST.value
    issue = {
        "id": "10026",
        "key": "PA-27",
        "fields": {
            "summary": "Epic",
            "issuetype": {"name": "Epic", "subtask": False},
            "project": {"id": "10000"},
            "updated": "2026-08-03T10:01:10.000+0000",
            "created": "2026-08-03T09:59:14.000+0000",
        },
    }

    async def get_issue(issue_id, fields, expand=None, max_attempts=3):
        resp = MagicMock()
        if str(issue_id) == "10026":
            resp.status = HttpStatusCode.OK.value
        else:
            resp.status = HttpStatusCode.NOT_FOUND.value
        return resp

    get_retry = AsyncMock(side_effect=get_issue)

    with patch.object(conn, "_search_issues_with_retry", new_callable=AsyncMock, return_value=bad_resp):
        with patch.object(conn, "_get_issue_with_retry", new=get_retry):
            with patch.object(conn, "_safe_json_parse", return_value=issue):
                out = await conn._fetch_ancestor_level(stubs)

    assert out[0] is not None and out[0]["id"] == "10026"
    assert out[1] is None
    assert get_retry.await_count == 2


@pytest.mark.asyncio
async def test_build_issue_records_promotes_placeholder():
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.site_url = "https://jira.example"
    stub = _placeholder_ticket(external_id="10026", group_id="pid", revision="placeholder:1")
    stub.source_updated_at = 1700000000000
    conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=stub)
    issue = {
        "id": "10026",
        "key": "PA-27",
        "fields": {
            "summary": "Epic",
            "issuetype": {"name": "Epic", "subtask": False},
            "updated": "2025-01-01T00:00:00.000+0000",
            "created": "2025-01-01T00:00:00.000+0000",
        },
    }
    mapper = MagicMock()
    mapper.map_type.return_value = "Task"
    mapper.map_status.return_value = "Open"
    mapper.map_priority.return_value = "Low"
    conn.value_mapper = mapper
    conn._parse_jira_timestamp = MagicMock(return_value=1700000000000)  # type: ignore[method-assign]
    with patch.object(conn, "_fetch_issue_attachments", new_callable=AsyncMock, return_value=[]):
        rows = await conn._build_issue_records([issue], "pid", [], is_new_project=False)
    assert len(rows) == 1
    assert rows[0][0].version == 0
    assert rows[0][0].is_placeholder is False


@pytest.mark.asyncio
async def test_stream_record_rejects_placeholder():
    conn = _make_connector()
    conn.data_source = MagicMock()
    stub = _placeholder_ticket()
    with pytest.raises(HTTPException) as exc_info:
        await conn.stream_record(stub)
    assert exc_info.value.status_code == 422
    assert "Cannot stream placeholder" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_build_issue_records_attachment_fetch_error_still_returns_issue():
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
    issue = {
        "id": "10",
        "key": "K-10",
        "fields": {
            "summary": "S",
            "updated": "2025-01-01T00:00:00.000+0000",
            "created": "2025-01-01T00:00:00.000+0000",
            "issuetype": {"name": "Task"},
        },
    }
    mapper = MagicMock()
    mapper.map_type.return_value = "Task"
    mapper.map_status.return_value = "Open"
    mapper.map_priority.return_value = "Low"
    conn.value_mapper = mapper
    with patch.object(conn, "_fetch_issue_attachments", new_callable=AsyncMock, side_effect=RuntimeError("att")):
        rows = await conn._build_issue_records([issue], "pid", [], is_new_project=False)
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_fetch_issue_attachments_no_attachments_and_version_bump():
    conn = _make_connector()
    ex = _file_record()
    ex.source_updated_at = 1
    ex.version = 2
    conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=ex)
    conn.data_entities_processor.get_records_by_parent = AsyncMock(return_value=[])
    assert await conn._fetch_issue_attachments("i", "K", {}, [], "p", RecordGroupType.PROJECT) == []
    fields = {
        "attachment": [
            {"id": "5", "filename": "f", "mimeType": "text/plain", "size": 1, "created": "2025-06-01T00:00:00.000+0000"},
        ]
    }
    out = await conn._fetch_issue_attachments("i", "K", fields, [], "p", RecordGroupType.PROJECT)
    assert out[0][0].version == 3


@pytest.mark.asyncio
async def test_sync_project_roles_skips_addon_and_resolves_group_by_name():
    conn = _make_connector()
    conn.data_source = MagicMock()
    u = AppUser(
        app_name=Connectors.JIRA_DATA_CENTER,
        connector_id=conn.connector_id,
        source_user_id="u1",
        org_id="org-dc-cov",
        email="u@e",
        full_name="U",
        is_active=True,
    )
    list_resp = MagicMock()
    list_resp.status = HttpStatusCode.OK.value
    list_resp.json = MagicMock(
        return_value={
            "Dev": "https://jira/rest/api/2/project/P/role/1",
            "atlassian-addons-project-access": "https://jira/rest/api/2/project/P/role/2",
        }
    )
    role_resp = MagicMock()
    role_resp.status = HttpStatusCode.OK.value
    role_resp.json = MagicMock(
        return_value={
            "name": "Dev",
            "actors": [
                {"type": "atlassian-group-role-actor", "name": "GX"},
                {"type": "atlassian-user-role-actor", "actorUser": {"accountId": "missing"}},
            ],
        }
    )
    ds = MagicMock()
    ds.get_project_roles_v2 = AsyncMock(return_value=list_resp)
    ds.get_project_role_v2 = AsyncMock(return_value=role_resp)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        await conn._sync_project_roles(["P"], [u], {"GX": [u]})
    conn.data_entities_processor.on_new_app_roles.assert_awaited()
    assert len(conn.data_entities_processor.on_new_app_roles.call_args[0][0]) == 1


@pytest.mark.asyncio
async def test_sync_project_roles_per_role_exception_continues():
    conn = _make_connector()
    conn.data_source = MagicMock()
    u = AppUser(
        app_name=Connectors.JIRA_DATA_CENTER,
        connector_id=conn.connector_id,
        source_user_id="u1",
        org_id="org-dc-cov",
        email="u@e",
        full_name="U",
        is_active=True,
    )
    list_resp = MagicMock()
    list_resp.status = HttpStatusCode.OK.value
    list_resp.json = MagicMock(
        return_value={"R1": "https://jira/rest/api/2/project/P/role/1", "R2": "https://jira/rest/api/2/project/P/role/2"}
    )
    good = MagicMock()
    good.status = HttpStatusCode.OK.value
    good.json = MagicMock(return_value={"name": "R2", "actors": []})
    ds = MagicMock()
    ds.get_project_roles_v2 = AsyncMock(return_value=list_resp)
    ds.get_project_role_v2 = AsyncMock(side_effect=[RuntimeError("role"), good])
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        await conn._sync_project_roles(["P"], [u], {})
    conn.data_entities_processor.on_new_app_roles.assert_awaited()


@pytest.mark.asyncio
async def test_sync_project_lead_roles_no_roles_to_sync_logs():
    conn = _make_connector()
    conn.data_source = MagicMock()
    await conn._sync_project_lead_roles([], [])
    conn.data_entities_processor.on_new_app_roles.assert_not_called()


@pytest.mark.asyncio
async def test_parse_issue_to_blocks_rich_comments_and_attachments():
    conn = _make_connector()
    conn.site_url = "https://jira.example"
    child_pdf = ChildRecord(child_type=ChildType.RECORD, child_id="fid", child_name="doc.pdf")
    child_img = ChildRecord(child_type=ChildType.RECORD, child_id="iid", child_name="shot.png")
    att_map = {"10": child_pdf, "20": child_img}
    att_mimes = {"10": "application/pdf", "20": "image/png"}
    issue_data = {
        "id": "99",
        "key": "KF",
        "fields": {
            "summary": "Title",
            "description": "Screenshot: !shot.png!",
        },
        "comments": {
            "comments": [
                {"id": "c0", "body": None},
                {
                    "id": "c1",
                    "author": {"displayName": "Ann"},
                    "created": "2024-01-01T00:00:00.000+0000",
                    "body": "[^doc.pdf]See attached.",
                    "renderedBody": (
                        '<p><a href="http://localhost/secure/attachment/10/doc.pdf">'
                        "doc.pdf</a> See attached.</p>"
                    ),
                },
            ],
        },
    }

    box = await conn._parse_issue_to_blocks(
            issue_data,
            issue_key="KF",
            weburl="https://jira.example/browse/KF",
            attachment_children_map=att_map,
            attachment_mime_types=att_mimes,
        )
    subtypes = {bg.sub_type for bg in box.block_groups}
    assert GroupSubType.COMMENT_THREAD in subtypes
    comment_bgs = [bg for bg in box.block_groups if bg.sub_type == GroupSubType.COMMENT]
    assert len(comment_bgs) == 1
    assert comment_bgs[0].children_records
    assert comment_bgs[0].children_records[0].child_name == "doc.pdf"
    assert box.block_groups[0].children is not None


@pytest.mark.asyncio
async def test_parse_issue_to_blocks_bracket_attachment_in_comment():
    conn = _make_connector()
    conn.site_url = "https://jira.example"
    child_ack = ChildRecord(child_type=ChildType.RECORD, child_id="aid", child_name="Ack p2.pdf")
    child_cert = ChildRecord(
        child_type=ChildType.RECORD, child_id="cid", child_name="Certificate-1.pdf"
    )
    child_standalone = ChildRecord(
        child_type=ChildType.RECORD, child_id="sid", child_name="BlackBookAiReport.pdf"
    )
    att_map = {
        "10013": child_ack,
        "10010": child_cert,
        "10012": child_standalone,
    }
    att_mimes = {
        "10013": "application/pdf",
        "10010": "application/pdf",
        "10012": "application/pdf",
    }
    issue_data = {
        "id": "10003",
        "key": "TEST-1",
        "fields": {
            "summary": "Password reset bug",
            "description": "Steps to reproduce",
            "attachment": [
                {"id": "10013", "filename": "Ack p2.pdf", "mimeType": "application/pdf"},
                {"id": "10010", "filename": "Certificate-1.pdf", "mimeType": "application/pdf"},
                {"id": "10012", "filename": "BlackBookAiReport.pdf", "mimeType": "application/pdf"},
            ],
        },
        "comments": [
            {
                "id": "10000",
                "author": {"displayName": "Darshan"},
                "created": "2026-06-10T18:20:30.927+0000",
                "body": "[^Ack p2.pdf]Root cause identified and fixed.",
                "renderedBody": (
                    '<p><a href="http://localhost/secure/attachment/10013/Ack.pdf">'
                    "Ack p2.pdf</a> Root cause identified and fixed.</p>"
                ),
            },
            {
                "id": "10001",
                "author": {"displayName": "Darshan"},
                "created": "2026-06-10T18:21:30.118+0000",
                "body": "[^Certificate-1.pdf]Initial investigation completed.",
                "renderedBody": (
                    '<p><a href="http://localhost/secure/attachment/10010/cert.pdf">'
                    "Certificate-1.pdf</a> Initial investigation completed.</p>"
                ),
            },
        ],
    }

    box = await conn._parse_issue_to_blocks(
            issue_data,
            issue_key="TEST-1",
            weburl="https://jira.example/browse/TEST-1",
            attachment_children_map=att_map,
            attachment_mime_types=att_mimes,
        )

    comment_bgs = [bg for bg in box.block_groups if bg.sub_type == GroupSubType.COMMENT]
    assert len(comment_bgs) == 2
    assert comment_bgs[0].children_records
    assert comment_bgs[0].children_records[0].child_name == "Ack p2.pdf"
    assert comment_bgs[1].children_records
    assert comment_bgs[1].children_records[0].child_name == "Certificate-1.pdf"
    assert not box.block_groups[0].children_records


@pytest.mark.asyncio
async def test_parse_issue_to_blocks_mixed_rendered_html_images_and_file_children():
    """Description/comment images base64; inline PDFs on matching block group only."""
    conn = _make_connector()
    conn.site_url = "https://jira.example"
    child_desc_img = ChildRecord(
        child_type=ChildType.RECORD, child_id="did", child_name="desc-screenshot.png"
    )
    child_comment_img = ChildRecord(
        child_type=ChildType.RECORD, child_id="cid", child_name="comment-shot.png"
    )
    child_comment_pdf = ChildRecord(
        child_type=ChildType.RECORD, child_id="cpid", child_name="report.pdf"
    )
    child_standalone_pdf = ChildRecord(
        child_type=ChildType.RECORD, child_id="spid", child_name="spec.pdf"
    )
    att_map = {
        "1": child_desc_img,
        "2": child_comment_img,
        "3": child_comment_pdf,
        "4": child_standalone_pdf,
    }
    att_mimes = {
        "1": "image/png",
        "2": "image/png",
        "3": "application/pdf",
        "4": "application/pdf",
    }
    rendered_description = (
        '<p>Overview</p><p><img src="http://localhost/secure/attachment/1/desc.png" /></p>'
    )
    rendered_comment = (
        '<p><img src="http://localhost/secure/attachment/2/comment.png" /> '
        '<a href="http://localhost/secure/attachment/3/report.pdf">report.pdf</a></p>'
    )
    issue_data = {
        "id": "100",
        "key": "MIX-1",
        "fields": {
            "summary": "Mixed attachments",
            "attachment": [
                {"id": "1", "filename": "desc-screenshot.png", "mimeType": "image/png"},
                {"id": "2", "filename": "comment-shot.png", "mimeType": "image/png"},
                {"id": "3", "filename": "report.pdf", "mimeType": "application/pdf"},
                {"id": "4", "filename": "spec.pdf", "mimeType": "application/pdf"},
            ],
        },
        "comments": {
            "comments": [
                {
                    "id": "c1",
                    "author": {"displayName": "Dev"},
                    "created": "2024-01-01T00:00:00.000+0000",
                    "body": "See image and report.pdf",
                    "renderedBody": rendered_comment,
                },
            ],
        },
    }

    async def fake_process(html, issue_id, attachments):
        if "attachment/1/" in html:
            return (
                '<p>Overview</p><p><img alt="Image_1" src="data:image/png;base64,IMG_1" /></p>',
                {"1"},
            )
        if "attachment/2/" in html:
            return (
                '<p><img alt="Image_1" src="data:image/png;base64,IMG_2" /> '
                '<a href="http://localhost/secure/attachment/3/report.pdf">report.pdf</a></p>',
                {"2"},
            )
        return html, set()

    with patch.object(conn, "_process_html_images_with_auth", side_effect=fake_process):
        box = await conn._parse_issue_to_blocks(
            issue_data,
            issue_key="MIX-1",
            weburl="https://jira.example/browse/MIX-1",
            attachment_children_map=att_map,
            attachment_mime_types=att_mimes,
            rendered_fields={"description": rendered_description},
        )

    desc_bg = box.block_groups[0]
    assert "data:image/png;base64,IMG_1" in desc_bg.data
    assert not desc_bg.children_records

    comment_bgs = [bg for bg in box.block_groups if bg.sub_type == GroupSubType.COMMENT]
    assert len(comment_bgs) == 1
    comment_bg = comment_bgs[0]
    assert "data:image/png;base64,IMG_2" in comment_bg.data
    assert "report.pdf" in comment_bg.data
    assert comment_bg.children_records
    assert len(comment_bg.children_records) == 1
    assert comment_bg.children_records[0].child_name == "report.pdf"


@pytest.mark.asyncio
async def test_parse_issue_to_blocks_standalone_pdf_not_in_description_children():
    conn = _make_connector()
    conn.site_url = "https://jira.example"
    child_pdf = ChildRecord(child_type=ChildType.RECORD, child_id="fid", child_name="readme.pdf")
    att_map = {"30": child_pdf}
    att_mimes = {"30": "application/pdf"}
    issue_data = {
        "id": "1",
        "key": "K",
        "fields": {
            "summary": "T",
        },
        "comments": [],
    }
    box = await conn._parse_issue_to_blocks(
            issue_data,
            issue_key="K",
            weburl="https://jira.example/browse/K",
            attachment_children_map=att_map,
            attachment_mime_types=att_mimes,
        )
    assert not box.block_groups[0].children_records


@pytest.mark.asyncio
async def test_parse_issue_to_blocks_description_child_for_inline_pdf():
    conn = _make_connector()
    conn.site_url = "https://jira.example"
    child_pdf = ChildRecord(child_type=ChildType.RECORD, child_id="fid", child_name="spec.pdf")
    att_map = {"4": child_pdf}
    att_mimes = {"4": "application/pdf"}
    rendered_description = (
        '<p><a href="http://localhost/secure/attachment/4/spec.pdf">spec.pdf</a></p>'
    )
    issue_data = {
        "id": "1",
        "key": "K",
        "fields": {"summary": "T"},
        "comments": [],
    }
    box = await conn._parse_issue_to_blocks(
        issue_data,
        issue_key="K",
        weburl="https://jira.example/browse/K",
        attachment_children_map=att_map,
        attachment_mime_types=att_mimes,
        rendered_fields={"description": rendered_description},
    )
    assert box.block_groups[0].children_records
    assert box.block_groups[0].children_records[0].child_name == "spec.pdf"


@pytest.mark.asyncio
async def test_parse_issue_to_blocks_empty_thread_skipped():
    conn = _make_connector()
    conn.site_url = "https://jira.example"
    with patch.object(conn, "_organize_issue_comments_to_threads", return_value=[[]]):
        box = await conn._parse_issue_to_blocks(
            {"id": "1", "key": "K", "fields": {"summary": "T"}, "comments": [{"id": "c1", "body": {"type": "text"}}]},
            issue_key="K",
            weburl="https://jira.example/browse/K",
        )
    assert len(box.block_groups) == 1


@pytest.mark.asyncio
async def test_process_issue_blockgroups_fetch_issue_fails():
    conn = _make_connector()
    conn.data_source = MagicMock()
    bad = MagicMock()
    bad.status = 500
    bad.text = MagicMock(return_value="err")
    ds = MagicMock()
    ds.get_issue_v2 = AsyncMock(return_value=bad)
    with patch.object(conn, "init", new_callable=AsyncMock):
        with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            with pytest.raises(HTTPException) as exc_info:
                await conn._process_issue_blockgroups_for_streaming(_ticket_record())
        assert exc_info.value.status_code == 502


@pytest.mark.asyncio
async def test_stream_record_ticket_calls_init_when_no_datasource():
    conn = _make_connector()
    conn.data_source = None
    with patch.object(conn, "init", new_callable=AsyncMock) as ini:
        with patch.object(
            conn,
            "_process_issue_blockgroups_for_streaming",
            new_callable=AsyncMock,
            return_value=b"{}",
        ):
            out = await conn.stream_record(_ticket_record())
    ini.assert_awaited_once()
    assert out.media_type == MimeTypes.BLOCKS.value


@pytest.mark.asyncio
async def test_reindex_records_outer_exception_reraises():
    conn = _make_connector()
    conn.data_source = MagicMock()
    tup = (_ticket_record(), [])
    conn.data_entities_processor.on_new_records = AsyncMock(side_effect=RuntimeError("kafka down"))
    with patch.object(conn, "_check_and_fetch_updated_record", new_callable=AsyncMock, return_value=tup):
        with pytest.raises(RuntimeError, match="kafka down"):
            await conn.reindex_records([_ticket_record()])


@pytest.mark.asyncio
async def test_check_and_fetch_updated_attachment_deleted_and_parent_gone():
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.indexing_filters = None
    f = _file_record()
    f.parent_external_record_id = "100"
    tx = MagicMock()
    tx.get_record_by_external_id = AsyncMock(return_value=MagicMock(id="p"))
    _bind_async_transaction(conn, tx)
    gone = MagicMock()
    gone.status = HttpStatusCode.GONE.value
    ds = MagicMock()
    ds.get_issue_v2 = AsyncMock(return_value=gone)

    async def fake_load(*_a, **_kw):
        return None, MagicMock()

    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        with patch(
            "app.connectors.sources.atlassian.jira_data_center.connector.load_connector_filters",
            new_callable=AsyncMock,
            side_effect=fake_load,
        ):
            assert await conn._check_and_fetch_updated_attachment(f) is None

    ok = MagicMock()
    ok.status = HttpStatusCode.OK.value
    ok.json = MagicMock(return_value={"key": "K", "fields": {"attachment": []}})
    ds.get_issue_v2 = AsyncMock(return_value=ok)
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        assert await conn._check_and_fetch_updated_attachment(f) is None


@pytest.mark.asyncio
async def test_check_and_fetch_updated_issue_inner_exception():
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.indexing_filters = MagicMock()
    rec = _ticket_record()
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, side_effect=ValueError("x")):
        assert await conn._check_and_fetch_updated_issue(rec) is None


@pytest.mark.asyncio
async def test_cleanup_outer_exception_logged():
    conn = _make_connector()
    with patch.object(conn.logger, "info", side_effect=[None, RuntimeError("cleanup")]):
        await conn.cleanup()


@pytest.mark.asyncio
async def test_fetch_project_permission_scheme_outer_exception():
    conn = _make_connector()
    conn.data_source = MagicMock()
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, side_effect=OSError("net")):
        assert await conn._fetch_project_permission_scheme("P", {}) is None


# ===========================================================================
# Helpers shared by the patch-fix tests below
# ===========================================================================


def _ok_resp(data=None) -> MagicMock:
    r = MagicMock()
    r.status = HttpStatusCode.OK.value
    r.json = MagicMock(return_value=data if data is not None else {})
    r.text = MagicMock(return_value="")
    r.bytes = MagicMock(return_value=b"bytes")
    return r


def _err_resp(status: int, body: str = "error") -> MagicMock:
    r = MagicMock()
    r.status = status
    r.json = MagicMock(return_value={})
    r.text = MagicMock(return_value=body)
    return r


def _attachment_ok_resp(data: bytes = b"bytes") -> MagicMock:
    r = MagicMock()
    r.status = HttpStatusCode.OK.value
    r.bytes = MagicMock(return_value=data)
    r.text = MagicMock(return_value="")
    r.json = MagicMock(return_value={})
    return r


def _mock_ds_secure_attachment_ok(data: bytes = b"bytes") -> MagicMock:
    ds = MagicMock()
    ds.get_secure_attachment_v2 = AsyncMock(return_value=_attachment_ok_resp(data))
    return ds


def _mock_ds_attachment_download_fail(final_status: int = 404, final_body: str = "Not Found") -> MagicMock:
    ds = MagicMock()
    ds.get_secure_attachment_v2 = AsyncMock(return_value=_err_resp(final_status, final_body))
    return ds


# ===========================================================================
# _fetch_groups — DC uses /groups/picker (no /group/bulk on Server/DC)
# ===========================================================================


class TestFetchGroupsPicker:

    @pytest.mark.asyncio
    async def test_happy_path_returns_groups(self):
        conn = _make_connector()
        conn.data_source = MagicMock()
        ds = MagicMock()
        ds.groups_picker_get_v2 = AsyncMock(return_value=_ok_resp({
            "header": "Showing 3 of 3 matching groups",
            "total": 3,
            "groups": [
                {"name": "jira-administrators", "html": "jira-administrators"},
                {"name": "jira-software-users", "html": "jira-software-users"},
                {"name": "jira-system-administrators", "html": "jira-system-administrators"},
            ],
        }))
        with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            page = await conn._fetch_groups()
        assert page.cut_off is False
        groups = page.groups
        assert len(groups) == 3
        assert groups[0]["name"] == "jira-administrators"
        assert groups[0]["groupId"] == "jira-administrators"
        ds.groups_picker_get_v2.assert_awaited_once_with(query="", maxResults=1000)

    @pytest.mark.asyncio
    async def test_non_ok_returns_none(self):
        conn = _make_connector()
        conn.data_source = MagicMock()
        ds = MagicMock()
        ds.groups_picker_get_v2 = AsyncMock(return_value=_err_resp(403, "Forbidden"))
        with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            assert await conn._fetch_groups() is None

    @pytest.mark.asyncio
    async def test_transport_exception_returns_none(self):
        conn = _make_connector()
        conn.data_source = MagicMock()
        ds = MagicMock()
        ds.groups_picker_get_v2 = AsyncMock(side_effect=httpx.RemoteProtocolError("disconnected"))
        with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            assert await conn._fetch_groups() is None

    @pytest.mark.asyncio
    async def test_raises_when_data_source_not_initialized(self):
        conn = _make_connector()
        conn.data_source = None
        with pytest.raises(ValueError, match="not initialized"):
            await conn._fetch_groups()

    @pytest.mark.asyncio
    async def test_normalizes_group_without_group_id_uses_name(self):
        conn = _make_connector()
        conn.data_source = MagicMock()
        ds = MagicMock()
        ds.groups_picker_get_v2 = AsyncMock(return_value=_ok_resp({"groups": [{"name": "no-id-group"}]}))
        with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            groups = (await conn._fetch_groups()).groups
        match = next(g for g in groups if g["name"] == "no-id-group")
        assert match["groupId"] == "no-id-group"


# ===========================================================================
# Patch fix 3: _fallback_permissions_for_forbidden_scheme
# ===========================================================================


class TestFallbackPermissionsForForbiddenSchemeDC:

    @pytest.mark.asyncio
    async def test_returns_user_permission_when_email_set(self):
        conn = _make_connector()
        conn.creator_email = "owner@example.com"
        result = await conn._fallback_permissions_for_forbidden_scheme("PROJ", 403, "permission scheme")
        assert len(result) == 1
        assert result[0].entity_type == EntityType.USER
        assert result[0].email == "owner@example.com"
        assert result[0].type == PermissionType.READ

    @pytest.mark.asyncio
    async def test_returns_none_when_no_email(self):
        conn = _make_connector()
        conn.creator_email = None
        assert await conn._fallback_permissions_for_forbidden_scheme("PROJ", 401, "permission scheme") is None

    @pytest.mark.asyncio
    async def test_works_for_both_401_and_403(self):
        conn = _make_connector()
        conn.creator_email = "e@x.com"
        # A 401 falls back only once Jira confirms the sign-in still works.
        conn.data_source = MagicMock(get_current_user_v2=AsyncMock(return_value=_ok_resp({})))
        for status in (401, 403):
            result = await conn._fallback_permissions_for_forbidden_scheme("P", status, "grants")
            assert len(result) == 1
            assert result[0].entity_type == EntityType.USER


# ===========================================================================
# Patch fix 4: _fetch_project_permission_scheme — 401/403 branches
# ===========================================================================


class TestFetchProjectPermissionScheme401403DC:

    @pytest.mark.asyncio
    async def test_scheme_401_returns_fallback_with_email(self):
        conn = _make_connector()
        conn.data_source = MagicMock(get_current_user_v2=AsyncMock(return_value=_ok_resp({})))
        conn.creator_email = "admin@example.com"
        ds = MagicMock()
        ds.get_assigned_permission_scheme_v2 = AsyncMock(return_value=_err_resp(401, "Unauthorized"))
        with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            perms = await conn._fetch_project_permission_scheme("PROJ", {})
        assert len(perms) == 1
        assert perms[0].entity_type == EntityType.USER
        assert perms[0].email == "admin@example.com"

    @pytest.mark.asyncio
    async def test_scheme_403_returns_fallback_with_email(self):
        conn = _make_connector()
        conn.data_source = MagicMock()
        conn.creator_email = "admin@example.com"
        ds = MagicMock()
        ds.get_assigned_permission_scheme_v2 = AsyncMock(return_value=_err_resp(403, '{"errorMessages":["You cannot edit..."]}'))
        with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            perms = await conn._fetch_project_permission_scheme("PROJ", {})
        assert len(perms) == 1
        assert perms[0].email == "admin@example.com"

    @pytest.mark.asyncio
    async def test_scheme_401_no_email_returns_none(self):
        conn = _make_connector()
        conn.data_source = MagicMock()
        conn.creator_email = None
        ds = MagicMock()
        ds.get_assigned_permission_scheme_v2 = AsyncMock(return_value=_err_resp(401, "Unauthorized"))
        with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            assert await conn._fetch_project_permission_scheme("PROJ", {}) is None

    @pytest.mark.asyncio
    async def test_scheme_500_does_not_call_fallback(self):
        conn = _make_connector()
        conn.data_source = MagicMock()
        conn.creator_email = "admin@example.com"
        ds = MagicMock()
        ds.get_assigned_permission_scheme_v2 = AsyncMock(return_value=_err_resp(500, "Server error"))
        with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            with patch.object(conn, "_fallback_permissions_for_forbidden_scheme") as fm:
                assert await conn._fetch_project_permission_scheme("PROJ", {}) is None
        fm.assert_not_called()

    @pytest.mark.asyncio
    async def test_grants_403_returns_fallback(self):
        conn = _make_connector()
        conn.data_source = MagicMock()
        conn.creator_email = "admin@example.com"
        ds = MagicMock()
        ds.get_assigned_permission_scheme_v2 = AsyncMock(return_value=_ok_resp({"id": 7}))
        ds.get_permission_scheme_grants_v2 = AsyncMock(return_value=_err_resp(403, "Forbidden"))
        with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            perms = await conn._fetch_project_permission_scheme("PROJ", {})
        assert len(perms) == 1
        assert perms[0].email == "admin@example.com"

    @pytest.mark.asyncio
    async def test_grants_401_returns_fallback(self):
        conn = _make_connector()
        conn.data_source = MagicMock(get_current_user_v2=AsyncMock(return_value=_ok_resp({})))
        conn.creator_email = "admin@example.com"
        ds = MagicMock()
        ds.get_assigned_permission_scheme_v2 = AsyncMock(return_value=_ok_resp({"id": 3}))
        ds.get_permission_scheme_grants_v2 = AsyncMock(return_value=_err_resp(401, "Unauthorized"))
        with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            perms = await conn._fetch_project_permission_scheme("PROJ", {})
        assert len(perms) == 1
        assert perms[0].email == "admin@example.com"

    @pytest.mark.asyncio
    async def test_grants_500_does_not_call_fallback(self):
        conn = _make_connector()
        conn.data_source = MagicMock()
        conn.creator_email = "admin@example.com"
        ds = MagicMock()
        ds.get_assigned_permission_scheme_v2 = AsyncMock(return_value=_ok_resp({"id": 5}))
        ds.get_permission_scheme_grants_v2 = AsyncMock(return_value=_err_resp(500, "Server error"))
        with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            with patch.object(conn, "_fallback_permissions_for_forbidden_scheme") as fm:
                assert await conn._fetch_project_permission_scheme("PROJ", {}) is None
        fm.assert_not_called()


# ===========================================================================
# Patch fix 5: _search_issues_with_retry
# ===========================================================================


class TestSearchIssuesWithRetryDC:

    @pytest.mark.asyncio
    async def test_happy_path_first_attempt(self):
        conn = _make_connector()
        conn.data_source = MagicMock()
        ok = _ok_resp({"issues": [], "total": 0})
        ds = MagicMock()
        ds.search_issues_post_v2 = AsyncMock(return_value=ok)
        with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            resp = await conn._search_issues_with_retry(
                project_key="IVAS",
                jql='project = "IVAS"',
                start_at=0,
                max_results=50,
                fields=["summary"],
            )
        assert resp.status == HttpStatusCode.OK.value
        ds.search_issues_post_v2.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_retries_on_remote_protocol_error_then_succeeds(self):
        conn = _make_connector()
        conn.data_source = MagicMock()
        ok = _ok_resp({"issues": [], "total": 0})
        ds = MagicMock()
        ds.search_issues_post_v2 = AsyncMock(
            side_effect=[httpx.RemoteProtocolError("Server disconnected without sending a response."), ok]
        )
        with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            with patch("asyncio.sleep", new_callable=AsyncMock):
                resp = await conn._search_issues_with_retry(
                    project_key="IVAS",
                    jql='project = "IVAS"',
                    start_at=100,
                    max_results=50,
                    fields=["summary"],
                )
        assert resp.status == HttpStatusCode.OK.value
        assert ds.search_issues_post_v2.await_count == 2

    @pytest.mark.asyncio
    async def test_retries_on_read_error(self):
        conn = _make_connector()
        conn.data_source = MagicMock()
        ok = _ok_resp({"issues": [], "total": 0})
        ds = MagicMock()
        ds.search_issues_post_v2 = AsyncMock(side_effect=[httpx.ReadError("EOF"), ok])
        with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            with patch("asyncio.sleep", new_callable=AsyncMock):
                resp = await conn._search_issues_with_retry(
                    project_key="IVAS",
                    jql='project = "IVAS"',
                    start_at=0,
                    max_results=50,
                    fields=["summary"],
                )
        assert resp.status == HttpStatusCode.OK.value

    @pytest.mark.asyncio
    async def test_exhausts_retries_and_raises(self):
        conn = _make_connector()
        conn.data_source = MagicMock()
        ds = MagicMock()
        ds.search_issues_post_v2 = AsyncMock(side_effect=httpx.RemoteProtocolError("disconnected"))
        with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            with patch("asyncio.sleep", new_callable=AsyncMock):
                with pytest.raises(Exception, match="after 3 attempts"):
                    await conn._search_issues_with_retry(
                        project_key="IVAS",
                        jql='project = "IVAS"',
                        start_at=50,
                        max_results=50,
                        fields=["summary"],
                        max_attempts=3,
                    )
        assert ds.search_issues_post_v2.await_count == 3

    @pytest.mark.asyncio
    async def test_non_transport_error_not_retried(self):
        conn = _make_connector()
        conn.data_source = MagicMock()
        ds = MagicMock()
        ds.search_issues_post_v2 = AsyncMock(side_effect=ValueError("unexpected"))
        with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            with pytest.raises(ValueError, match="unexpected"):
                await conn._search_issues_with_retry(
                    project_key="IVAS",
                    jql='project = "IVAS"',
                    start_at=0,
                    max_results=50,
                    fields=["summary"],
                )
        ds.search_issues_post_v2.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_backoff_sleep_called_between_retries(self):
        conn = _make_connector()
        conn.data_source = MagicMock()
        ok = _ok_resp({"issues": [], "total": 0})
        ds = MagicMock()
        ds.search_issues_post_v2 = AsyncMock(side_effect=[httpx.ConnectError("refused"), ok])
        sleep_calls: list[float] = []

        async def capture(delay: float) -> None:
            sleep_calls.append(delay)

        with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            with patch("asyncio.sleep", side_effect=capture):
                await conn._search_issues_with_retry(
                    project_key="IVAS",
                    jql='project = "IVAS"',
                    start_at=0,
                    max_results=50,
                    fields=["summary"],
                )
        assert len(sleep_calls) == 1
        assert sleep_calls[0] == pytest.approx(0.5)


# ===========================================================================
# Patch fix 6: _get_issue_with_retry
# ===========================================================================


class TestGetIssueWithRetryDC:

    @pytest.mark.asyncio
    async def test_happy_path_first_attempt(self):
        conn = _make_connector()
        conn.data_source = MagicMock()
        ok = _ok_resp({"key": "P-1", "fields": {}})
        ds = MagicMock()
        ds.get_issue_v2 = AsyncMock(return_value=ok)
        with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            resp = await conn._get_issue_with_retry("10001", fields=["summary"])
        assert resp.status == HttpStatusCode.OK.value
        ds.get_issue_v2.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_retries_on_remote_protocol_error_then_succeeds(self):
        conn = _make_connector()
        conn.data_source = MagicMock()
        ok = _ok_resp({"key": "P-1", "fields": {}})
        ds = MagicMock()
        ds.get_issue_v2 = AsyncMock(side_effect=[httpx.RemoteProtocolError("Server disconnected without sending a response."), ok])
        with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            with patch("asyncio.sleep", new_callable=AsyncMock):
                resp = await conn._get_issue_with_retry("10001", fields=["summary"])
        assert resp.status == HttpStatusCode.OK.value
        assert ds.get_issue_v2.await_count == 2

    @pytest.mark.asyncio
    async def test_retries_on_read_error(self):
        conn = _make_connector()
        conn.data_source = MagicMock()
        ok = _ok_resp({"key": "P-1", "fields": {}})
        ds = MagicMock()
        ds.get_issue_v2 = AsyncMock(side_effect=[httpx.ReadError("EOF"), ok])
        with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            with patch("asyncio.sleep", new_callable=AsyncMock):
                resp = await conn._get_issue_with_retry("10001", fields=["summary"])
        assert resp.status == HttpStatusCode.OK.value

    @pytest.mark.asyncio
    async def test_exhausts_retries_and_raises(self):
        conn = _make_connector()
        conn.data_source = MagicMock()
        ds = MagicMock()
        ds.get_issue_v2 = AsyncMock(side_effect=httpx.RemoteProtocolError("disconnected"))
        with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            with patch("asyncio.sleep", new_callable=AsyncMock):
                with pytest.raises(httpx.RemoteProtocolError):
                    await conn._get_issue_with_retry("10001", fields=["summary"], max_attempts=3)
        assert ds.get_issue_v2.await_count == 3

    @pytest.mark.asyncio
    async def test_non_transport_error_not_retried(self):
        conn = _make_connector()
        conn.data_source = MagicMock()
        ds = MagicMock()
        ds.get_issue_v2 = AsyncMock(side_effect=ValueError("unexpected"))
        with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            with pytest.raises(ValueError, match="unexpected"):
                await conn._get_issue_with_retry("10001", fields=["summary"])
        ds.get_issue_v2.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_backoff_sleep_called_between_retries(self):
        conn = _make_connector()
        conn.data_source = MagicMock()
        ok = _ok_resp({"key": "P-1", "fields": {}})
        ds = MagicMock()
        ds.get_issue_v2 = AsyncMock(side_effect=[httpx.ConnectError("refused"), ok])
        sleep_calls: list[float] = []

        async def capture(delay: float) -> None:
            sleep_calls.append(delay)

        with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            with patch("asyncio.sleep", side_effect=capture):
                await conn._get_issue_with_retry("10001", fields=["summary"])
        assert len(sleep_calls) == 1
        assert sleep_calls[0] == pytest.approx(0.5)

    @pytest.mark.asyncio
    async def test_process_issue_blockgroups_uses_retry_internally(self):
        conn = _make_connector()
        conn.data_source = MagicMock()
        conn.site_url = "https://jira.example"
        issue_data = {"key": "PROJ-1", "fields": {"summary": "T", "description": None, "attachment": [], "comment": {}}}
        ok = _ok_resp(issue_data)
        ds = MagicMock()
        ds.get_issue_v2 = AsyncMock(side_effect=[httpx.RemoteProtocolError("gone"), ok])
        tx = MagicMock()
        inner = MagicMock()
        inner.get_record_by_external_id = AsyncMock(return_value=None)
        tx.__aenter__ = AsyncMock(return_value=inner)
        tx.__aexit__ = AsyncMock(return_value=None)
        conn.data_store_provider.transaction = MagicMock(return_value=tx)
        with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            with patch("asyncio.sleep", new_callable=AsyncMock):
                result = await conn._process_issue_blockgroups_for_streaming(_ticket_record())
        assert isinstance(result, bytes)
        assert ds.get_issue_v2.await_count == 2


# ===========================================================================
# Patch fix 6: stream_record FILE — 404 propagates as HTTPException(404)
# ===========================================================================


class TestStreamRecordFile404DC:

    @pytest.mark.asyncio
    async def test_404_raises_http_exception(self):
        conn = _make_connector()
        conn.data_source = MagicMock()
        conn.site_url = "https://jira.example"
        ds = _mock_ds_attachment_download_fail(404, "Not Found")
        with patch.object(conn, "init", new_callable=AsyncMock):
            with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
                with pytest.raises(HTTPException) as exc_info:
                    await conn.stream_record(_file_record())
        assert exc_info.value.status_code == 404

    @pytest.mark.asyncio
    async def test_500_raises_http_exception_with_upstream_status(self):
        conn = _make_connector()
        conn.data_source = MagicMock()
        conn.site_url = "https://jira.example"
        ds = _mock_ds_attachment_download_fail(500, "err")
        with patch.object(conn, "init", new_callable=AsyncMock):
            with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
                with pytest.raises(HTTPException) as exc_info:
                    await conn.stream_record(_file_record())
        assert exc_info.value.status_code == 502

    @pytest.mark.asyncio
    async def test_http_exception_not_swallowed_by_outer_handler(self):
        conn = _make_connector()
        conn.data_source = MagicMock()
        conn.site_url = "https://jira.example"
        ds = _mock_ds_attachment_download_fail(404, "gone")
        with patch.object(conn, "init", new_callable=AsyncMock):
            with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
                try:
                    await conn.stream_record(_file_record())
                    pytest.fail("Expected HTTPException")
                except HTTPException as exc:
                    assert exc.status_code == 404
                except Exception:
                    pytest.fail("HTTPException was swallowed by the outer handler")


def test_extract_issue_data_keeps_jira_own_status_name() -> None:
    """Jira's "Backlog" is normalised to NEW; Jira's own name is kept beside it
    so the model can be shown both."""
    from app.models.entities import Status
    conn = _make_connector()
    row = conn._extract_issue_data(
        {
            "id": "1",
            "key": "K-1",
            "fields": {"summary": "S", "issuetype": {"name": "Bug"}, "status": {"name": "Backlog"}},
        },
        {},
    )
    assert row["status"] == Status.NEW
    assert row["source_status"] == "Backlog"


def test_extract_issue_data_keeps_resolution_and_due_dates() -> None:
    """Asked when an issue was done, the model had only its status. The
    resolution date and due date are read with the issue and stored."""
    conn = _make_connector()
    row = conn._extract_issue_data(
        {
            "id": "1",
            "key": "K-1",
            "fields": {
                "summary": "S", "issuetype": {"name": "Bug"}, "status": {"name": "Done"},
                "resolutiondate": "2026-06-12T10:00:00.000+0000", "duedate": "2026-06-10",
            },
        },
        {},
    )
    assert row["resolved_at"] == 1781258400000
    assert row["due_date"] == 1781049600000

    open_row = conn._extract_issue_data(
        {"id": "2", "key": "K-2", "fields": {"summary": "S", "issuetype": {"name": "Bug"}}}, {},
    )
    assert open_row["resolved_at"] is None
    assert open_row["due_date"] is None


def _stored_file(record_id: str, external_id: str) -> MagicMock:
    record = MagicMock()
    record.id, record.external_record_id = record_id, external_id
    return record


def _build_connector(attachment_field: object) -> tuple[JiraDataCenterConnector, dict]:
    """A connector and one issue (read as new, a full sync) whose ``attachment`` field is ``attachment_field``
    (``"absent"`` leaves the field out), for a build of its records."""
    conn = _make_connector()
    conn.data_source = MagicMock()
    ex = _ticket_record()
    ex.source_updated_at = 1700000000000
    ex.version = 2
    conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=ex)
    fields: dict = {"summary": "S", "updated": "2024-11-15T01:23:45.000+0000", "created": "2024-11-15T01:23:45.000+0000",
                    "issuetype": {"name": "Task"}}
    if attachment_field != "absent":
        fields["attachment"] = attachment_field
    conn._parse_jira_timestamp = MagicMock(return_value=1700000000000)  # type: ignore[method-assign]
    mapper = MagicMock()
    mapper.map_type.return_value = "Task"
    mapper.map_status.return_value = "Open"
    mapper.map_priority.return_value = "Low"
    conn.value_mapper = mapper
    conn.data_entities_processor.get_records_by_parent = AsyncMock(
        return_value=[_stored_file("keep", "attachment_1"), _stored_file("gone", "attachment_2"),
                      _stored_file("not-an-attachment", "comment_file_9")])
    return conn, {"id": ex.external_record_id, "key": "K-9", "fields": fields}


@pytest.mark.asyncio
async def test_an_attachment_the_issue_no_longer_lists_is_queued_for_deletion_and_deleted() -> None:
    conn, issue = _build_connector([{"id": "1", "filename": "kept.png", "size": 1, "created": "2024-01-01T00:00:00.000+0000"}])
    conn.site_url = "https://jira.example"
    conn.data_entities_processor.on_records_deleted_cascade = AsyncMock(return_value={"success": True})
    rows = await conn._build_issue_records([issue], "pid", [], is_new_project=True)
    assert sorted(r.external_record_id for r, _ in rows if isinstance(r, FileRecord)) == ["attachment_1"]
    conn.data_entities_processor.get_records_by_parent.assert_awaited_once_with(
        conn.connector_id, issue["id"], "FILE")
    assert conn._stale_attachment_ids == ["gone"]
    await conn._delete_removed_attachments()
    conn.data_entities_processor.on_records_deleted_cascade.assert_awaited_once_with(
        ["gone"], conn.connector_id, cascade_children=False)
    assert conn._stale_attachment_ids == []


@pytest.mark.asyncio
async def test_an_issue_whose_last_attachment_was_removed_loses_every_stored_file() -> None:
    conn, issue = _build_connector([])
    await conn._build_issue_records([issue], "pid", [], is_new_project=True)
    assert conn._stale_attachment_ids == ["keep", "gone"]


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["absent", None, "hidden", {"unexpected": "shape"}])
async def test_an_issue_read_without_a_usable_attachment_field_removes_nothing(field) -> None:
    """The field is absent when a read did not request it or Jira hides it for the issue, and then holds no list."""
    conn, issue = _build_connector(field)
    await conn._build_issue_records([issue], "pid", [], is_new_project=True)
    assert conn._stale_attachment_ids == []
    conn.data_entities_processor.get_records_by_parent.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_store_failure_in_the_removal_check_holds_the_issue_instead_of_dropping_it_silently() -> None:
    conn, issue = _build_connector([{"id": "1", "filename": "kept.png", "size": 1, "created": "2024-01-01T00:00:00.000+0000"}])
    conn.data_entities_processor.get_records_by_parent = AsyncMock(side_effect=RuntimeError("store down"))
    conn.data_entities_processor.on_new_records = AsyncMock()
    rows = await conn._build_issue_records([issue], "pid", [], is_new_project=True)
    assert conn._issue_build_failures == 1 and issue["id"] in conn._held_issues
    # Not written with its new access: with its new ``updated`` stored, the next sync would skip it as unchanged.
    assert rows == [] and conn._stale_attachment_ids == []
    # So the stored issue is closed (no grants, no source time) until a sync builds it: Jira may have narrowed its access.
    [(closed, grants)] = conn.data_entities_processor.on_new_records.call_args[0][0]
    assert closed.external_record_id == issue["id"] and grants == []
    assert closed.access_rule == AccessRule.RESTRICTED and closed.source_updated_at == 0


@pytest.mark.asyncio
async def test_a_failed_deletion_of_removed_attachments_fails_the_run_so_it_is_retried() -> None:
    conn = _make_connector()
    conn._stale_attachment_ids = ["a", "a", "b"]
    conn.data_entities_processor.on_records_deleted_cascade = AsyncMock(return_value={"success": False, "reason": "db"})
    with pytest.raises(RuntimeError, match="could not be deleted"):
        await conn._delete_removed_attachments()
    conn.data_entities_processor.on_records_deleted_cascade.assert_awaited_once_with(
        ["a", "b"], conn.connector_id, cascade_children=False)


@pytest.mark.asyncio
async def test_the_attachments_queued_by_one_project_are_not_deleted_with_the_next_projects_batch() -> None:
    conn = _make_connector()
    conn._stale_attachment_ids = ["left-over"]
    conn.data_entities_processor.on_records_deleted_cascade = AsyncMock(return_value={"success": True})
    # the start of a project's walk clears what an earlier project queued and never wrote
    source = inspect.getsource(JiraDataCenterConnector._sync_project_issues)
    assert "self._stale_attachment_ids = []" in source.split("self._issue_build_failures = 0", 1)[1][:200]


@pytest.mark.asyncio
async def test_removed_attachments_are_deleted_before_the_issues_that_dropped_them_are_written() -> None:
    """An issue written with its new ``updated`` is skipped as unchanged next sync, so a deletion that fails (or a stop)
    after the write would never be retried: when the deletion fails, nothing of the batch is written."""
    conn = _make_connector()
    conn._stale_attachment_ids = ["gone"]
    conn.data_entities_processor.on_records_deleted_cascade = AsyncMock(return_value={"success": False})
    conn.data_entities_processor.on_new_records = AsyncMock()
    with pytest.raises(RuntimeError, match="could not be deleted"):
        await conn._process_new_records([(_ticket_record(), [])], "P", {"new_count": 0, "updated_count": 0})
    conn.data_entities_processor.on_new_records.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("listed", [[{}], [None], [{"filename": "x"}], [{"id": "1"}, None]])
async def test_a_list_with_an_entry_that_names_no_attachment_removes_nothing(listed) -> None:
    conn, issue = _build_connector([])
    await conn._note_removed_attachments(issue["id"], listed)
    assert conn._stale_attachment_ids == []
    conn.data_entities_processor.get_records_by_parent.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_new_issue_is_not_checked_for_removed_attachments() -> None:
    conn, issue = _build_connector([])
    conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
    await conn._build_issue_records([issue], "pid", [], is_new_project=True)
    conn.data_entities_processor.get_records_by_parent.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_reindexed_issue_queues_the_attachments_it_no_longer_lists() -> None:
    """A reindex stores the issue's new ``updated``, so the next sync skips it: the dropped file is found here."""
    conn, issue = _build_connector([{"id": "1", "filename": "kept.png", "size": 1, "created": "2024-01-01T00:00:00.000+0000"}])
    conn.indexing_filters = MagicMock()
    rec = _ticket_record()
    rec.external_record_id = issue["id"]
    rec.source_updated_at = 100
    rec.version = 1
    fresh = MagicMock(status=HttpStatusCode.OK.value, json=MagicMock(return_value=issue))
    ds = MagicMock(get_issue_v2=AsyncMock(return_value=fresh))
    removed: list[str] = []
    with patch.object(conn, "_get_fresh_datasource", new_callable=AsyncMock, return_value=ds):
        await conn._check_and_fetch_updated_issue(rec, removed_attachments=removed)
    assert removed == ["gone"] and conn._stale_attachment_ids == []


@pytest.mark.asyncio
async def test_a_reindex_deletes_removed_attachments_before_writing_and_writes_nothing_when_that_fails() -> None:
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn.data_entities_processor.on_records_deleted_cascade = AsyncMock(return_value={"success": False})

    async def changed(record: object, users: object, security: object, removed: list[str]) -> tuple[TicketRecord, list]:
        removed.append("gone")
        return (_ticket_record(), [])

    with patch.object(conn, "_check_and_fetch_updated_record", side_effect=changed):
        with pytest.raises(RuntimeError, match="could not be deleted"):
            await conn.reindex_records([_ticket_record()])
    conn.data_entities_processor.on_records_deleted_cascade.assert_awaited_once_with(
        ["gone"], conn.connector_id, cascade_children=False)
    conn.data_entities_processor.on_new_records.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_reindex_deletes_only_what_it_queued_and_leaves_another_operations_queue() -> None:
    """Reindexes and a sync share the connector: one must not delete, or clear, what another queued and will delete
    before writing its own issues."""
    conn = _make_connector()
    conn.data_source = MagicMock()
    conn._stale_attachment_ids = ["the-syncs"]
    conn.data_entities_processor.on_records_deleted_cascade = AsyncMock(return_value={"success": True})

    async def changed(record: object, users: object, security: object, removed: list[str]) -> tuple[TicketRecord, list]:
        removed.append("this-reindexes")
        return (_ticket_record(), [])

    with patch.object(conn, "_check_and_fetch_updated_record", side_effect=changed):
        await conn.reindex_records([_ticket_record()])
    conn.data_entities_processor.on_records_deleted_cascade.assert_awaited_once_with(
        ["this-reindexes"], conn.connector_id, cascade_children=False)
    assert conn._stale_attachment_ids == ["the-syncs"]
