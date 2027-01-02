"""Notion connector: reconciliation with the source, checkpoint safety, capability checks, token refresh,
revisions and the workspace (sync side)."""

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.connectors.core.base.connector.connector_service import ConnectorInitError
from app.connectors.core.base.connector.source_user_listing import (
    Presence,
    SourceUserListing,
)
from app.connectors.core.registry.connector_builder import CommonFields
from app.connectors.core.sync.run_context import (
    SyncRunStats,
    bind_run_stats,
    note_unread_parts,
    unread_parts,
)
from app.connectors.sources.notion.connector import (
    NotionConnector,
    _DatabaseUnavailable,
)
from app.connectors.sources.notion_personal.connector import NotionPersonalConnector
from app.connectors.utils.record_ids import new_record_id
from app.models.blocks import Block, BlockSubType, BlockType, DataFormat
from app.models.entities import Record, RecordType
from app.services.notification.types import NotificationType
from app.sources.client.notion.notion import NotionRESTClientViaOAuth
from app.utils.logger import log_record_fields
from tests.support.log_capture import assert_event_absent, logged_line
from tests.unit.connectors.sources.test_notion_connector import (
    _make_api_response,
    _make_connector,
)

OLD = "2026-01-01T10:00:00.000Z"


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:00.000Z")


def _page(page_id: str, edited: str = OLD, **extra: object) -> dict[str, Any]:
    return {"object": "page", "id": page_id, "last_edited_time": edited, "created_time": edited,
            "parent": {"type": "workspace", "workspace": True}, "url": f"https://notion.so/{page_id}",
            "properties": {"title": {"type": "title", "title": [{"plain_text": f"Page {page_id}"}]}}, **extra}


def _search(results: list[dict[str, Any]], has_more: bool = False, next_cursor: Optional[str] = None,
            **extra: object) -> MagicMock:
    return _make_api_response(success=True, data={"results": results, "has_more": has_more,
                                                  "next_cursor": next_cursor, **extra})


def _stored(ext_id: str, record_type: RecordType = RecordType.WEBPAGE, revision: str = OLD) -> Record:
    rec = MagicMock(spec=Record)
    rec.id = f"rid-{ext_id}"
    rec.external_record_id = ext_id
    rec.record_type = record_type
    rec.is_placeholder = False
    rec.external_revision_id = revision
    rec.parent_external_record_id = None
    return rec


def _connector_with(datasource: MagicMock) -> NotionConnector:
    conn = _make_connector()
    conn._get_fresh_datasource = AsyncMock(return_value=datasource)
    conn.pages_sync_point = MagicMock()
    conn.pages_sync_point.read_sync_point = AsyncMock(return_value=None)
    conn.pages_sync_point.update_sync_point = AsyncMock()
    proc = conn.data_entities_processor
    proc.get_records_by_parent = AsyncMock(return_value=[])
    proc.on_record_deleted = AsyncMock()
    proc.on_records_detached_from_parent = AsyncMock()
    conn._fetch_page_attachments_and_comments = AsyncMock(return_value=([], {}))
    return conn


# ---- metadata -----------------------------------------------------------------------------------

def test_manual_indexing_filter_is_declared_once() -> None:
    name = CommonFields.enable_manual_sync_filter().name
    found: list[Any] = []

    def walk(node: object) -> None:
        if isinstance(node, dict):
            if node.get("name") == name:
                found.append(node)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(NotionConnector._connector_metadata)
    assert len(found) == 1


def test_search_and_users_page_at_the_api_maximum() -> None:
    assert NotionConnector._SYNC_PAGE_SIZE == 100


# ---- capability checks (API token) -----------------------------------------------------------------

def _probe_datasource(email: Optional[str] = "a@example.com", users_status: int = 200,
                      comments_status: int = 200) -> MagicMock:
    ds = MagicMock()
    if users_status == 403:
        ds.list_users = AsyncMock(return_value=_make_api_response(success=False, status=403))
    else:
        ds.list_users = AsyncMock(return_value=_make_api_response(data={"results": [{"id": "u1", "type": "person"}]}))
    person = {"email": email} if email else {}
    ds.retrieve_user = AsyncMock(return_value=_make_api_response(data={"id": "u1", "type": "person", "person": person}))
    ds.search = AsyncMock(return_value=_search([_page("p1")]))
    ds.retrieve_comments = AsyncMock(return_value=_make_api_response(
        success=comments_status == 200, data={"results": []} if comments_status == 200 else None,
        status=None if comments_status == 200 else comments_status))
    return ds


@pytest.mark.asyncio
async def test_api_token_without_email_capability_is_refused() -> None:
    conn = _make_connector()
    with pytest.raises(ConnectorInitError, match="email addresses"):
        await conn._assert_api_token_capabilities(_probe_datasource(email=None))
    with pytest.raises(ConnectorInitError, match="email addresses"):
        await conn._assert_api_token_capabilities(_probe_datasource(users_status=403))


@pytest.mark.asyncio
async def test_api_token_without_read_comments_is_refused() -> None:
    conn = _make_connector()
    with pytest.raises(ConnectorInitError, match="Read comments"):
        await conn._assert_api_token_capabilities(_probe_datasource(comments_status=403))


@pytest.mark.asyncio
async def test_api_token_with_capabilities_passes_and_probe_errors_pass() -> None:
    conn = _make_connector()
    await conn._assert_api_token_capabilities(_probe_datasource())
    broken = MagicMock()
    broken.list_users = AsyncMock(side_effect=RuntimeError("network"))
    await conn._assert_api_token_capabilities(broken)


# ---- users: hidden emails --------------------------------------------------------------------------

def _users_datasource(people: list[dict[str, Any]]) -> MagicMock:
    ds = MagicMock()
    ds.list_users = AsyncMock(return_value=_make_api_response(data={
        "results": [{"id": p["id"], "type": "person"} for p in people], "has_more": False, "next_cursor": None}))
    by_id = {p["id"]: p for p in people}
    ds.retrieve_user = AsyncMock(side_effect=lambda uid: _make_api_response(data=by_id[uid]))
    return ds


@pytest.mark.asyncio
async def test_users_all_without_email_fails_closed_without_removing_anyone() -> None:
    conn = _connector_with(_users_datasource([{"id": "u1", "type": "person", "person": {}},
                                              {"id": "u2", "type": "person", "person": {}}]))
    conn._remove_departed_workspace_users = AsyncMock()
    with pytest.raises(ConnectorInitError, match="email address"):
        await conn._sync_users()
    conn._remove_departed_workspace_users.assert_not_awaited()


@pytest.mark.asyncio
async def test_users_some_without_email_keep_only_their_own_access() -> None:
    conn = _connector_with(_users_datasource([
        {"id": "u1", "type": "person", "name": "A", "person": {"email": "a@example.com"}},
        {"id": "u2", "type": "person", "name": "B", "person": {}}]))
    conn.workspace_id = "ws"
    conn._add_users_to_workspace_permissions = AsyncMock()
    conn._remove_departed_workspace_users = AsyncMock()
    await conn._sync_users()
    conn._remove_departed_workspace_users.assert_awaited_once_with(["a@example.com"], ["u2"])
    assert conn._sync_incomplete is False


@pytest.mark.asyncio
async def test_a_run_whose_listing_did_not_finish_is_not_logged_as_a_success(caplog) -> None:
    caplog.set_level(logging.INFO)
    conn = _connector_with(MagicMock())
    conn.logger = logging.getLogger("test.notion")
    for step in (
        "drop_authenticator_link_if_listed", "_assert_required_capabilities", "_ensure_workspace_from_bot", "_create_workspace_record_group",
        "_sync_users", "_register_authenticated_identity", "_sync_objects_by_type", "_refresh_touched_data_sources",
        "_sweep_placeholder_records", "_retire_leftover_database_records",
    ):
        setattr(conn, step, AsyncMock())
    conn._load_access_mode = AsyncMock(return_value=False)
    conn._list_visible_objects = AsyncMock(return_value=None)

    with patch("app.connectors.sources.notion.connector.load_connector_filters", AsyncMock(return_value=(MagicMock(), MagicMock()))):
        bind_run_stats(SyncRunStats())
        await conn._run_sync_once()
        assert unread_parts() == 2, "the pages and the data sources"
        logged_line(caplog.records, logging.INFO, "✅ Notion sync finished in part: parts not read 2")
        assert_event_absent(caplog.records, "✅ Notion sync completed successfully")
        caplog.clear()

        conn._reconcile_with_source = AsyncMock()
        bind_run_stats(SyncRunStats())
        await conn._run_sync_once()
        assert unread_parts() == 0
        logged_line(caplog.records, logging.INFO, "✅ Notion sync completed successfully")


# ---- search walk: watermark and checkpoint ------------------------------------------------------------

@pytest.mark.asyncio
async def test_watermark_overlap_rereads_ten_minutes_before_the_checkpoint() -> None:
    checkpoint = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    ds = MagicMock()
    ds.search = AsyncMock(return_value=_search([
        _page("recent", _iso(checkpoint - timedelta(minutes=5))),
        _page("old", _iso(checkpoint - timedelta(minutes=15))),
    ]))
    conn = _connector_with(ds)
    conn.pages_sync_point.read_sync_point = AsyncMock(return_value={"last_sync_time": _iso(checkpoint)})
    await conn._sync_objects_by_type("page")
    saved = [r.external_record_id for r, _ in conn.data_entities_processor.on_new_records.await_args.args[0]]
    assert saved == ["recent"]


@pytest.mark.asyncio
async def test_failed_page_is_not_saved_and_holds_the_checkpoint() -> None:
    ds = MagicMock()
    ds.search = AsyncMock(return_value=_search([_page("a", "2026-01-02T10:00:00.000Z"),
                                                _page("b", "2026-01-01T10:00:00.000Z")]))
    conn = _connector_with(ds)

    async def attachments(page_id: str, url: str = "", **_: object) -> tuple[list, dict]:
        if page_id == "b":
            raise RuntimeError("HTTP 429 after retries")
        return [], {}

    conn._fetch_page_attachments_and_comments = attachments
    await conn._sync_objects_by_type("page")
    saved = [r.external_record_id for r, _ in conn.data_entities_processor.on_new_records.await_args.args[0]]
    assert saved == ["a"]
    conn.pages_sync_point.update_sync_point.assert_awaited_once()
    assert conn.pages_sync_point.update_sync_point.await_args.args[1] == {"last_sync_time": "2026-01-01T10:00:00.000Z"}
    assert conn._failed_pages == {"b"} and conn.full_sync_coverage().complete is False


# ---- what a run reports: a walk from a checkpoint is not a failure --------------------------------------

def _run_shows_incomplete(conn: NotionConnector) -> bool:
    """What the sync runner shows for a run that is not a full sync (``sync_runner._sync_run``)."""
    coverage = conn.full_sync_coverage()
    return not coverage.complete if coverage.read_failed is None else coverage.read_failed


@pytest.mark.asyncio
async def test_a_clean_walk_from_a_checkpoint_is_not_shown_as_incomplete(caplog) -> None:
    caplog.set_level(logging.INFO)
    ds = MagicMock()
    ds.search = AsyncMock(return_value=_search([_page("a", "2026-01-02T10:00:00.000Z")]))
    conn = _connector_with(ds)
    conn.logger = logging.getLogger("test.notion")
    conn.pages_sync_point.read_sync_point = AsyncMock(return_value={"last_sync_time": OLD})
    await conn._sync_objects_by_type("page")
    conn._report_incomplete_reasons()
    coverage = conn.full_sync_coverage()
    assert coverage.complete is False, "a full sync from a checkpoint still must not unlink what it did not read"
    assert coverage.read_failed is False and _run_shows_incomplete(conn) is False
    # A new page's block comments are owed, which the run counts without calling them unread.
    assert conn.last_sync_summary == {"blockCommentsPending": 1}
    assert_event_absent(caplog.records, "notion.sync.part_unread")


@pytest.mark.asyncio
async def test_a_page_unread_in_a_walk_from_a_checkpoint_is_shown_with_its_reason(caplog) -> None:
    caplog.set_level(logging.INFO)
    ds = MagicMock()
    ds.search = AsyncMock(return_value=_search([_page("a", "2026-01-02T10:00:00.000Z"),
                                                _page("b", "2026-01-02T09:00:00.000Z")]))
    conn = _connector_with(ds)
    conn.logger = logging.getLogger("test.notion")
    conn.pages_sync_point.read_sync_point = AsyncMock(return_value={"last_sync_time": OLD})

    async def attachments(page_id: str, url: str = "", **_: object) -> tuple[list, dict]:
        if page_id == "b":
            raise RuntimeError("HTTP 429 after retries")
        return [], {}

    conn._fetch_page_attachments_and_comments = attachments
    await conn._sync_objects_by_type("page")
    conn._report_incomplete_reasons()
    coverage = conn.full_sync_coverage()
    assert coverage.complete is False and coverage.read_failed is True and _run_shows_incomplete(conn) is True
    reason = "Some changed pages could not be read in full."
    assert conn.last_sync_summary["skipped"] == reason, "the connector's card shows it"
    fields = log_record_fields(logged_line(caplog.records, logging.WARNING, "notion.sync.part_unread"))
    assert (fields["reason"], fields["count"]) == (reason, 1)


def test_a_reason_met_more_than_once_is_counted_on_the_card() -> None:
    conn = _make_connector()
    conn._mark_incomplete("The comments of some pages could not be checked again.")
    conn._mark_incomplete("The comments of some pages could not be checked again.")
    conn._mark_incomplete("Notion's list of workspace members stopped before the end.")
    conn._report_incomplete_reasons()
    assert conn.last_sync_summary == {"skipped": (
        "The comments of some pages could not be checked again. (2 times) "
        "Notion's list of workspace members stopped before the end."
    )}


@pytest.mark.asyncio
async def test_a_first_walk_that_read_everything_is_complete() -> None:
    ds = MagicMock()
    ds.search = AsyncMock(return_value=_search([_page("a")]))
    conn = _connector_with(ds)
    await conn._sync_objects_by_type("page")
    coverage = conn.full_sync_coverage()
    assert coverage.complete is True and coverage.read_failed is False


def test_a_new_run_forgets_the_last_runs_checkpoint_walk_and_reasons() -> None:
    conn = _make_connector()
    conn._walked_from_checkpoint = True
    conn._mark_incomplete("Notion's list of workspace members stopped before the end.")
    conn._forget_last_run()
    coverage = conn.full_sync_coverage()
    assert coverage.complete is True and coverage.read_failed is False
    assert conn._incomplete_reasons == {}


@pytest.mark.parametrize("response", [
    _search([], has_more=True, next_cursor="c1"),
    _search([_page("a")], has_more=True, next_cursor=None),
    _search([_page("a")], request_status={"type": "incomplete", "incomplete_reason": "query_result_limit_reached"}),
])
@pytest.mark.asyncio
async def test_incomplete_walk_does_not_move_the_checkpoint(response) -> None:
    ds = MagicMock()
    ds.search = AsyncMock(return_value=response)
    conn = _connector_with(ds)
    conn.pages_sync_point.read_sync_point = AsyncMock(return_value={"last_sync_time": OLD})
    await conn._sync_objects_by_type("page")
    conn.pages_sync_point.update_sync_point.assert_not_awaited()
    coverage = conn.full_sync_coverage()
    # A walk from a checkpoint that was cut short is a read failure, not just a partial walk by design.
    assert (coverage.complete, coverage.read_failed) == (False, True)
    assert conn._incomplete_reasons == {"Notion's list of changed pages stopped before the end.": 1}


@pytest.mark.parametrize(("has_more", "next_cursor", "listed"), [
    (False, None, {"a"}),  # the end of the list
    (True, None, None),  # more follows but cannot be reached: cut short
    (True, "c0", None),  # the cursor did not advance
])
@pytest.mark.asyncio
async def test_the_visible_listing_is_whole_only_when_it_reaches_the_end(has_more, next_cursor, listed) -> None:
    ds = MagicMock()
    ds.search = AsyncMock(side_effect=[_search([_page("z")], has_more=True, next_cursor="c0"),
                                       _search([_page("a")], has_more=has_more, next_cursor=next_cursor)])
    found = await _connector_with(ds)._list_visible_objects("page")
    assert (None if found is None else set(found) - {"z"}) == listed


@pytest.mark.asyncio
async def test_cursor_that_does_not_advance_holds_the_checkpoint() -> None:
    ds = MagicMock()
    ds.search = AsyncMock(side_effect=[_search([_page("a")], has_more=True, next_cursor="c1"),
                                       _search([_page("b")], has_more=True, next_cursor="c1")])
    conn = _connector_with(ds)
    await conn._sync_objects_by_type("page")
    conn.pages_sync_point.update_sync_point.assert_not_awaited()


@pytest.mark.asyncio
async def test_unchanged_page_skips_the_block_walk_and_changed_page_prunes_removed_files() -> None:
    ds = MagicMock()
    ds.search = AsyncMock(return_value=_search([_page("same"), _page("changed", "2026-02-01T10:00:00.000Z")]))
    conn = _connector_with(ds)
    conn.data_entities_processor.get_record_by_external_id = AsyncMock(
        side_effect=lambda cid, ext: _stored(ext, revision=OLD))
    kept, gone = _stored("f-keep", RecordType.FILE), _stored("f-gone", RecordType.FILE)
    conn.data_entities_processor.get_records_by_parent = AsyncMock(return_value=[kept, gone])
    current = MagicMock()
    current.external_record_id = "f-keep"
    conn._fetch_page_attachments_and_comments = AsyncMock(return_value=([current], {}))
    await conn._sync_objects_by_type("page")
    conn._fetch_page_attachments_and_comments.assert_awaited_once()
    assert conn._fetch_page_attachments_and_comments.await_args.args[0] == "changed"
    conn.data_entities_processor.on_record_deleted.assert_awaited_once_with("rid-f-gone")


# ---- reconciliation ---------------------------------------------------------------------------------

def _reconcile_connector(listed: dict[str, list[dict[str, Any]]], stored: dict[RecordType, list[Record]]) -> NotionConnector:
    ds = MagicMock()
    ds.search = AsyncMock(side_effect=lambda request_body: _search(listed[request_body["filter"]["value"]]))
    conn = _connector_with(ds)
    conn.data_entities_processor.get_records_by_record_type = AsyncMock(
        side_effect=lambda cid, rtype: stored.get(rtype, []))
    return conn


@pytest.mark.asyncio
async def test_reconcile_deletes_confirmed_gone_with_files_and_detaches_child_pages() -> None:
    gone = _stored("gone")
    conn = _reconcile_connector({"data_source": [], "page": [_page("live")]},
                                {RecordType.WEBPAGE: [_stored("live"), gone]})
    conn._fetch_placeholder_object = AsyncMock(return_value=("gone", None))
    f, child = _stored("f1", RecordType.FILE), _stored("child")
    conn.data_entities_processor.get_records_by_parent = AsyncMock(return_value=[f, child])
    await conn._reconcile_with_source()
    conn.data_entities_processor.on_records_detached_from_parent.assert_awaited_once_with(["rid-child"])
    deleted = [c.args[0] for c in conn.data_entities_processor.on_record_deleted.await_args_list]
    assert deleted == ["rid-f1", "rid-gone"]


@pytest.mark.asyncio
async def test_reconcile_keeps_unconfirmed_and_search_lagged_records() -> None:
    conn = _reconcile_connector({"data_source": [], "page": [_page("live")]},
                                {RecordType.WEBPAGE: [_stored("live"), _stored("lag"), _stored("rate")]})
    conn._fetch_placeholder_object = AsyncMock(
        side_effect=lambda r: ("in_scope", {}) if r.external_record_id == "lag" else ("unknown", None))
    await conn._reconcile_with_source()
    conn.data_entities_processor.on_record_deleted.assert_not_awaited()
    assert conn.full_sync_coverage().complete is False


@pytest.mark.asyncio
async def test_reconcile_confirms_by_id_even_when_search_lists_nothing() -> None:
    # Everything unshared: each stored page is confirmed gone by id and removed.
    conn = _reconcile_connector({"data_source": [], "page": []}, {RecordType.WEBPAGE: [_stored("p")]})
    conn._fetch_placeholder_object = AsyncMock(return_value=("gone", None))
    await conn._reconcile_with_source()
    conn.data_entities_processor.on_record_deleted.assert_awaited_once_with("rid-p")
    # A search that came back empty by mistake: the pages still answer, so nothing goes.
    conn = _reconcile_connector({"data_source": [], "page": []}, {RecordType.WEBPAGE: [_stored("p")]})
    conn._fetch_placeholder_object = AsyncMock(return_value=("in_scope", {}))
    await conn._reconcile_with_source()
    conn.data_entities_processor.on_record_deleted.assert_not_awaited()


@pytest.mark.asyncio
async def test_reconcile_removes_nothing_on_an_unfinished_listing() -> None:
    conn = _reconcile_connector({"data_source": [], "page": []}, {RecordType.WEBPAGE: [_stored("p")]})
    conn._get_fresh_datasource.return_value.search = AsyncMock(
        return_value=_search([], has_more=True, next_cursor="x"))
    conn._fetch_placeholder_object = AsyncMock(return_value=("gone", None))
    await conn._reconcile_with_source()
    conn.data_entities_processor.on_record_deleted.assert_not_awaited()
    assert conn.full_sync_coverage().complete is False


@pytest.mark.asyncio
async def test_reconcile_syncs_listed_pages_that_are_not_stored_whatever_their_age() -> None:
    conn = _reconcile_connector({"data_source": [], "page": [_page("old-shared", "2020-01-01T00:00:00.000Z")]}, {})
    await conn._reconcile_with_source()
    saved = [r.external_record_id for r, _ in conn.data_entities_processor.on_new_records.await_args.args[0]]
    assert saved == ["old-shared"]


@pytest.mark.asyncio
async def test_reindex_deletes_a_page_notion_no_longer_shows() -> None:
    conn = _connector_with(MagicMock())
    conn._ensure_workspace_from_bot = AsyncMock()
    rec = _stored("p1")
    with patch.object(conn, "_check_and_fetch_updated_record", AsyncMock(
            return_value=__import__("app.connectors.sources.notion.connector", fromlist=["RECORD_GONE"]).RECORD_GONE)):
        await conn.reindex_records([rec])
    conn.data_entities_processor.on_record_deleted.assert_awaited_with("rid-p1")


# ---- run_sync: 401 refresh and notifications ------------------------------------------------------------

@pytest.mark.asyncio
async def test_401_on_oauth_refreshes_once_and_reruns() -> None:
    conn = _make_connector()

    async def refused_after_a_gap() -> None:
        if conn._run_sync_once.await_count == 1:
            note_unread_parts()
            raise RuntimeError("Notion API error: HTTP 401: unauthorized")

    bind_run_stats(SyncRunStats())
    conn._run_sync_once = AsyncMock(side_effect=refused_after_a_gap)
    conn._refresh_after_unauthorized = AsyncMock(return_value=True)
    conn.notify = AsyncMock()
    await conn.run_sync()
    assert conn._run_sync_once.await_count == 2
    assert unread_parts() == 0, "the second attempt read everything"
    conn.notify.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_sync_is_notified_and_raised() -> None:
    conn = _make_connector()
    conn._run_sync_once = AsyncMock(side_effect=RuntimeError("Notion API error: HTTP 401: unauthorized"))
    conn._refresh_after_unauthorized = AsyncMock(return_value=False)
    conn.notify = AsyncMock()
    with pytest.raises(RuntimeError):
        await conn.run_sync()
    assert conn.notify.await_args.kwargs["type"] == NotificationType.CONNECTOR_AUTH_ERROR

    conn._run_sync_once = AsyncMock(side_effect=RuntimeError("HTTP 500: boom"))
    with pytest.raises(RuntimeError):
        await conn.run_sync()
    assert conn.notify.await_args.kwargs["type"] == NotificationType.CONNECTOR_SYNC_ERROR


@pytest.mark.asyncio
async def test_refresh_after_unauthorized_uses_the_refresh_service() -> None:
    conn = _make_connector()
    client = MagicMock(spec=NotionRESTClientViaOAuth)
    client.access_token = "old"
    conn.notion_client = MagicMock()
    conn.notion_client.get_client.return_value = client
    conn.config_service.get_config = AsyncMock(return_value={"credentials": {"access_token": "old",
                                                                             "refresh_token": "r1"}})
    service = MagicMock()
    service.refresh_now = AsyncMock(return_value=MagicMock(access_token="new"))
    with patch("app.connectors.sources.notion.connector.startup_service") as startup:
        startup.get_token_refresh_service.return_value = service
        assert await conn._refresh_after_unauthorized() is True
    assert service.refresh_now.await_args.args[2] == "r1"
    conn.notion_client.get_client.return_value = MagicMock()  # an API token: nothing to refresh
    assert await conn._refresh_after_unauthorized() is False


# ---- revisions, parents, workspace ----------------------------------------------------------------------

def test_recent_minute_revision_is_open_and_old_one_is_plain() -> None:
    conn = _make_connector()
    now = _iso(datetime.now(timezone.utc))
    assert conn._revision_for(now) == f"{now}#open"
    assert conn._revision_for(OLD) == OLD


def test_file_records_carry_the_block_revision_and_let_the_processor_version() -> None:
    conn = _make_connector()
    record = conn._transform_to_file_record({
        "id": "b1", "type": "file", "last_edited_time": OLD, "created_time": OLD,
        "file": {"type": "file", "file": {"url": "https://files.example.com/a.pdf"}, "name": "a.pdf"}}, "p1")
    assert record.external_revision_id == OLD and record.version == 0


@pytest.mark.asyncio
async def test_block_parent_rate_limit_is_not_no_parent() -> None:
    ds = MagicMock()
    ds.retrieve_block = AsyncMock(return_value=_make_api_response(success=False, status=429, error="HTTP 429"))
    conn = _connector_with(ds)
    with pytest.raises(_DatabaseUnavailable):
        await conn._resolve_block_parent_recursive("blk")
    ds.retrieve_block = AsyncMock(return_value=_make_api_response(success=False, status=404, error="HTTP 404"))
    assert await conn._resolve_block_parent_recursive("blk") == (None, None)


@pytest.mark.asyncio
async def test_page_with_unreadable_parent_is_retried_not_rerooted() -> None:
    ds = MagicMock()
    ds.search = AsyncMock(return_value=_search([_page("p", parent={"type": "block_id", "block_id": "blk"})]))
    ds.retrieve_block = AsyncMock(return_value=_make_api_response(success=False, status=500, error="HTTP 500"))
    conn = _connector_with(ds)
    await conn._sync_objects_by_type("page")
    conn.data_entities_processor.on_new_records.assert_not_awaited()
    assert conn._failed_pages == {"p"}


@pytest.mark.asyncio
async def test_workspace_without_name_gets_a_default_and_a_swapped_token_moves_on() -> None:
    ds = MagicMock()
    ds.retrieve_bot_user = AsyncMock(return_value=_make_api_response(data={
        "type": "bot", "bot": {"workspace_id": "ws-2", "workspace_name": None}}))
    conn = _connector_with(ds)
    conn.workspace_id, conn.workspace_name = "ws-1", "Old"
    await conn._ensure_workspace_from_bot(refresh=True)
    assert conn.workspace_id == "ws-2" and conn.workspace_name == "Old"
    conn.workspace_name = None
    await conn._ensure_workspace_from_bot(refresh=True)
    assert conn.workspace_name == NotionConnector._DEFAULT_WORKSPACE_NAME


@pytest.mark.asyncio
async def test_personal_connector_runs_the_shared_finishing_passes() -> None:
    proc = MagicMock()
    proc.org_id = "org-1"
    conn = NotionPersonalConnector(MagicMock(), proc, MagicMock(), AsyncMock(), "c1", "personal", "u1")
    conn._get_fresh_datasource = AsyncMock(return_value=MagicMock())
    conn._assert_required_capabilities = AsyncMock()
    conn.creator_email = "me@example.com"
    conn.ensure_creator_user_app_relation = AsyncMock()
    conn._sync_users = AsyncMock()
    conn._sync_objects_by_type = AsyncMock()
    conn._finish_sync = AsyncMock()
    with patch("app.connectors.sources.notion_personal.connector.load_connector_filters",
               AsyncMock(return_value=(MagicMock(), MagicMock()))):
        await conn.run_sync()
    conn._finish_sync.assert_awaited_once()


# ---- a child met by the sync and the stream at once -------------------------------------------


class TestChildMetByTwoWritersAtOnce:
    """The sync and the stream of a parent page (indexing reads the page while the sync goes
    on) can each look for a child page, data source or file before either has stored it. Each
    then created its own record, so the graph held two records for one child. The next full
    sync rewrote the one its lookup found and unlinked the other, which lost its parent and the
    access it inherits."""

    FILE_BLOCK = {
        "id": "blk-1", "type": "file", "created_time": OLD, "last_edited_time": OLD,
        "file": {"type": "file", "name": "spec.pdf", "file": {"url": "https://files.notion.so/spec.pdf"}},
    }
    DATA_SOURCE = {
        "object": "data_source", "id": "ds-1", "title": [{"plain_text": "Tasks"}],
        "created_time": OLD, "last_edited_time": OLD, "parent": {"type": "database_id", "database_id": "db-1"},
    }

    @staticmethod
    def _child_page_block(page_id: str) -> Block:
        return Block(
            id="b1", index=0, type=BlockType.TEXT, sub_type=BlockSubType.CHILD_RECORD,
            format=DataFormat.TXT, data="Child", source_id=page_id, source_type="child_page", name="WEBPAGE",
        )

    @pytest.mark.asyncio
    async def test_the_sync_and_the_stream_store_one_record(self) -> None:
        conn = _connector_with(MagicMock())
        stored: dict[str, Record] = {}

        async def store(records_with_permissions) -> None:
            # Both writes run with neither able to see the other's record yet.
            for record, _ in records_with_permissions:
                stored[record.id] = record

        conn.data_entities_processor.on_new_records = AsyncMock(side_effect=store)

        await conn._resolve_child_reference_blocks(
            [self._child_page_block("child-1")], parent_record=_stored("parent-1"))
        records = await conn._records_for_search_object(_page("child-1"), "page")
        await conn.data_entities_processor.on_new_records(records)

        assert [r.external_record_id for r in stored.values()] == ["child-1"], (
            f"one child page stored as {len(stored)} records: {sorted(stored)}")

    @pytest.mark.asyncio
    async def test_a_new_child_gets_the_same_id_from_every_writer(self) -> None:
        conn = _connector_with(MagicMock())
        conn.resolve_page_title_by_id = AsyncMock(return_value="Row")

        stream = await conn._batch_get_or_create_child_records({
            "child-1": ("Child", RecordType.WEBPAGE, "parent-1"),
            "ds-1": ("Tasks", RecordType.DATASOURCE, None),
            "blk-1": ("spec.pdf", RecordType.FILE, "parent-1"),
        })
        row = await conn.get_record_child_by_external_id("row-1", "ds-1")
        sync = {
            "child-1": (await conn._transform_to_webpage_record(_page("child-1"), "page")).id,
            "ds-1": (await conn._transform_to_webpage_record(
                self.DATA_SOURCE, "data_source", database_parent_id="parent-1")).id,
            "blk-1": conn._transform_to_file_record(self.FILE_BLOCK, "parent-1").id,
            "row-1": (await conn._transform_to_webpage_record(_page("row-1"), "page")).id,
        }

        assert {ext_id: child.child_id for ext_id, child in stream.items()} | {"row-1": row.child_id} == sync
        assert sync == {ext_id: new_record_id(conn.connector_id, ext_id) for ext_id in sync}

    @pytest.mark.asyncio
    async def test_a_stored_child_keeps_its_id(self) -> None:
        conn = _connector_with(MagicMock())
        child = _stored("child-1")
        child.record_name = "Child"
        conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=child)
        block = self._child_page_block("child-1")

        await conn._resolve_child_reference_blocks([block], parent_record=_stored("parent-1"))

        assert [c.child_id for c in block.table_row_metadata.children_records] == ["rid-child-1"]
        conn.data_entities_processor.on_new_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_block_points_at_the_record_the_sync_stored_first(self) -> None:
        # The sync stores the child (under an id from before derived ids) between the stream's
        # lookup and its write; the processor matches on external id and keeps the stored id.
        conn = _connector_with(MagicMock())

        async def match_stored(records_with_permissions) -> None:
            for record, _ in records_with_permissions:
                record.id = "rid-stored-by-sync"

        conn.data_entities_processor.on_new_records = AsyncMock(side_effect=match_stored)
        block = self._child_page_block("child-1")

        await conn._resolve_child_reference_blocks([block], parent_record=_stored("parent-1"))

        assert [c.child_id for c in block.table_row_metadata.children_records] == ["rid-stored-by-sync"]


# ---- the user who authenticated the connector is linked only after a complete user listing ----------

def _listing(*pages: dict[str, Any]) -> MagicMock:
    ds = MagicMock()
    ds.list_users = AsyncMock(side_effect=[_make_api_response(data=p) for p in pages])
    ds.retrieve_user = AsyncMock()
    return ds


def _person(uid: str, email: str = "") -> dict[str, Any]:
    return {"id": uid, "type": "person", "name": uid, "person": {"email": email} if email else {}}


def _wired(ds: MagicMock) -> NotionConnector:
    conn = _connector_with(ds)
    conn._add_users_to_workspace_permissions = AsyncMock()
    conn._remove_departed_workspace_users = AsyncMock()
    return conn


CREATOR = "creator@corp.com"


@pytest.mark.asyncio
async def test_a_listing_read_to_its_end_names_every_person_but_proves_nobody_absent() -> None:
    conn = _wired(_listing(
        {"results": [_person("u1", "Live@Corp.com")], "has_more": True, "next_cursor": "c1"},
        {"results": [_person("u2", "other@corp.com")], "has_more": False, "next_cursor": None},
    ))

    await conn._sync_users()

    assert conn._user_listing.presence(CREATOR) is Presence.UNKNOWN, "Notion leaves guests out"
    assert not conn._user_listing.is_cut
    assert conn._user_listing.presence("LIVE@corp.com") is Presence.PRESENT
    assert conn._user_listing.emails == {"live@corp.com", "other@corp.com"}


@pytest.mark.asyncio
async def test_a_person_with_a_hidden_email_leaves_the_creator_unknown_but_named_people_count() -> None:
    ds = _listing(
        {"results": [_person("u1", "Live@Corp.com"), _person("u2")], "has_more": False, "next_cursor": None},
    )
    # The detail read succeeds and still shows no email: the listing is read in full, the email is not.
    ds.retrieve_user = AsyncMock(return_value=_make_api_response(data=_person("u2")))
    conn = _wired(ds)

    await conn._sync_users()

    ds.retrieve_user.assert_awaited_once_with("u2")
    assert conn._user_listing.presence(CREATOR) is Presence.UNKNOWN
    assert conn._user_listing.presence("live@corp.com") is Presence.PRESENT


@pytest.mark.asyncio
async def test_an_empty_page_with_has_more_leaves_the_creator_unknown() -> None:
    conn = _wired(_listing(
        {"results": [_person("u1", "a@corp.com")], "has_more": True, "next_cursor": "c1"},
        {"results": [], "has_more": True, "next_cursor": "c2"},
    ))

    await conn._sync_users()

    assert conn._user_listing.presence(CREATOR) is Presence.UNKNOWN
    assert conn._bot_ids_complete is False


@pytest.mark.asyncio
async def test_a_page_that_says_more_without_a_cursor_leaves_the_creator_unknown() -> None:
    conn = _wired(_listing({"results": [_person("u1", "a@corp.com")], "has_more": True, "next_cursor": None}))

    await conn._sync_users()

    assert conn._user_listing.presence(CREATOR) is Presence.UNKNOWN
    assert conn._bot_ids_complete is False


@pytest.mark.asyncio
async def test_a_person_whose_details_cannot_be_read_leaves_the_creator_unknown() -> None:
    ds = _listing({"results": [_person("u1", "a@corp.com"), _person("u2")], "has_more": False, "next_cursor": None})
    ds.retrieve_user = AsyncMock(return_value=_make_api_response(success=False, error="403"))
    conn = _wired(ds)

    await conn._sync_users()

    assert conn._user_listing.presence(CREATOR) is Presence.UNKNOWN


@pytest.mark.asyncio
async def test_a_listed_creator_is_present_even_on_a_cut_listing() -> None:
    conn = _wired(_listing({"results": [_person("u1", "Creator@Corp.com")], "has_more": True, "next_cursor": None}))

    await conn._sync_users()

    assert conn._user_listing.presence(CREATOR) is Presence.PRESENT


@pytest.mark.asyncio
async def test_an_empty_listing_leaves_the_creator_unknown() -> None:
    conn = _wired(_listing({"results": [], "has_more": False, "next_cursor": None}))

    await conn._sync_users()

    assert conn._user_listing.presence(CREATOR) is Presence.UNKNOWN


@pytest.mark.asyncio
async def test_a_listing_that_raises_never_proves_absence() -> None:
    conn = _wired(_listing())
    conn._get_fresh_datasource = AsyncMock(side_effect=RuntimeError("down"))

    with pytest.raises(RuntimeError):
        await conn._sync_users()

    assert conn._user_listing.presence(CREATOR) is Presence.UNKNOWN


class _NotionStop(Exception):
    pass


def _sync_order(order: list[str], *, per_user: bool = False, users_error: Exception | None = None) -> NotionConnector:
    def step(name: str, error: Exception | None = None, result: object = None) -> AsyncMock:
        async def _run(*_a: object, **_k: object) -> object:
            order.append(name)
            if error:
                raise error
            return result
        return AsyncMock(side_effect=_run)

    conn = _make_connector()
    conn.drop_authenticator_link_if_listed = step("drop")
    conn._load_access_mode = step("mode", result=per_user)
    conn._run_per_user_sync = step("per_user")
    conn._get_fresh_datasource = step("datasource", result=MagicMock())
    conn._assert_required_capabilities = step("capabilities")
    conn._ensure_workspace_from_bot = step("workspace")
    conn.workspace_id = None
    conn._sync_users = step("users", users_error)
    conn._register_authenticated_identity = step("register", _NotionStop())
    return conn


@pytest.mark.asyncio
async def test_the_removal_pass_runs_first_and_the_full_pass_after_the_users() -> None:
    order: list[str] = []
    conn = _sync_order(order)

    with patch("app.connectors.sources.notion.connector.load_connector_filters",
               AsyncMock(return_value=(MagicMock(), MagicMock()))), pytest.raises(_NotionStop):
        await conn._run_sync_once()

    assert order == ["drop", "mode", "datasource", "capabilities", "workspace", "users", "register"]


@pytest.mark.asyncio
async def test_no_full_pass_when_the_user_sync_raises() -> None:
    order: list[str] = []
    conn = _sync_order(order, users_error=RuntimeError("down"))

    with patch("app.connectors.sources.notion.connector.load_connector_filters",
               AsyncMock(return_value=(MagicMock(), MagicMock()))), pytest.raises(RuntimeError):
        await conn._run_sync_once()

    assert "register" not in order


@pytest.mark.asyncio
async def test_per_user_mode_never_reaches_the_full_pass() -> None:
    order: list[str] = []
    conn = _sync_order(order, per_user=True)

    await conn._run_sync_once()

    assert order == ["drop", "mode", "per_user"]


@pytest.mark.asyncio
async def test_a_flag_left_by_an_earlier_run_is_reset_before_anything_is_read() -> None:
    order: list[str] = []
    conn = _sync_order(order)
    stale = SourceUserListing(includes_inactive=True)
    stale.add_row("someone@corp.com")
    stale.finish()
    conn._user_listing = stale
    conn._load_access_mode = AsyncMock(side_effect=RuntimeError("config"))

    with pytest.raises(RuntimeError):
        await conn._run_sync_once()

    assert conn._user_listing is None
