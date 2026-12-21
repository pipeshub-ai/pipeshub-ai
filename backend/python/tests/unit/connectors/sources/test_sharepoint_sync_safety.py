"""The SharePoint connector's safety modules: what a run could not read, the tenant-wide claim groups, the
removal of what a complete listing lacks, the memory of known containers, and SharePoint REST reads that
retry rather than pass a failure off as an empty answer."""

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from azure.core.exceptions import ClientAuthenticationError

from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage
from app.connectors.sources.microsoft.sharepoint_online.connector import (
    PERMISSION_MODEL_SYNC_POINT_KEY,
    PERMISSION_MODEL_VERSION,
    PERMISSION_RESCAN_SYNC_POINT_KEY,
)
from app.connectors.sources.microsoft.sharepoint_online.container_tracker import (
    ContainerTracker,
)
from app.connectors.sources.microsoft.sharepoint_online.drive_reconciler import (
    DriveReconciler,
    Unlisted,
)
from app.connectors.sources.microsoft.sharepoint_online.everyone_groups import (
    EVERYONE,
    EVERYONE_EXCEPT_EXTERNAL,
    everyone_group_for_claim,
    everyone_groups,
)
from app.connectors.sources.microsoft.sharepoint_online.graph_permission_check import (
    GRAPH_PERMISSION,
    PERMISSION_RESCAN_HOURS_ENV,
    graph_sites_fullcontrol_missing,
    permission_rescan_due,
    permission_rescan_hours,
)
from app.connectors.sources.microsoft.sharepoint_online.sync_health import (
    SharePointSyncIncomplete,
    SyncHealth,
)
from app.models.entities import AppUser
from app.services.notification.types import NotificationSeverity


class TestSyncHealth:
    def test_a_run_that_skipped_nothing_is_complete(self) -> None:
        health = SyncHealth()

        health.raise_if_incomplete()

        assert health.complete

    def test_a_skipped_part_makes_the_run_fail_and_names_it(self) -> None:
        health = SyncHealth()
        health.skipped("libraries of site HR", "listing failed")

        with pytest.raises(SharePointSyncIncomplete, match="libraries of site HR: listing failed"):
            health.raise_if_incomplete()
        assert not health.complete

    def test_the_summary_names_the_first_parts_and_counts_the_rest(self) -> None:
        health = SyncHealth()
        for n in range(7):
            health.skipped(f"part {n}", "x")

        assert health.summary(limit=2) == "part 0: x; part 1: x; and 5 more"


class TestEveryoneGroups:
    @pytest.mark.parametrize(("login_name", "group"), [
        ("c:0-.f|rolemanager|spo-grid-all-users/0f6e", EVERYONE_EXCEPT_EXTERNAL),
        ("c:0(.s|true", EVERYONE),
        ("i:0#.f|membership|ana@contoso.com", None),
        ("c:0t.c|tenant|0f6e", None),
    ])
    def test_a_claim_names_its_group(self, login_name: str, group: str | None) -> None:
        assert everyone_group_for_claim(login_name) == group

    def test_guests_are_in_everyone_only_and_disabled_accounts_in_neither(self) -> None:
        def user(email: str, *, guest: bool = False, active: bool = True) -> AppUser:
            return AppUser(app_name="SHAREPOINT ONLINE", connector_id="c1", source_user_id=email, email=email,
                           full_name=email, is_active=active, is_guest=guest)

        groups = {g.source_user_group_id: [m.email for m in members] for g, members in everyone_groups(
            "SHAREPOINT ONLINE", "c1",
            [user("ana@contoso.com"), user("gus@partner.example", guest=True), user("old@contoso.com", active=False)],
        )}

        assert groups == {
            EVERYONE: ["ana@contoso.com", "gus@partner.example"],
            EVERYONE_EXCEPT_EXTERNAL: ["ana@contoso.com"],
        }


def _record(record_id: str, external_id: str) -> SimpleNamespace:
    return SimpleNamespace(id=record_id, external_record_id=external_id)


class TestDriveReconciler:
    async def test_only_records_the_source_confirms_gone_are_removed(self) -> None:
        processor = SimpleNamespace(
            get_records_in_record_group=AsyncMock(return_value=[
                _record("r1", "kept"), _record("r2", "gone"), _record("r3", "unlisted-but-there"),
            ]),
            on_record_deleted=AsyncMock(),
            note_kept_records=MagicMock(),
        )
        confirmed_gone = {"gone"}

        async def is_gone(external_id: str) -> Unlisted:
            return Unlisted.GONE if external_id in confirmed_gone else Unlisted.KEPT

        removed = await DriveReconciler(processor, "c1", SimpleNamespace(info=lambda *_: None)).remove_unlisted(
            "drive-1", {"kept"}, is_gone
        )

        assert removed == 1
        processor.on_record_deleted.assert_awaited_once_with(record_id="r2")

    async def test_an_unlisted_record_the_source_still_has_is_noted_kept(self) -> None:
        processor = SimpleNamespace(
            get_records_in_record_group=AsyncMock(return_value=[
                _record("r1", "kept"), _record("r2", "gone"), _record("r3", "unlisted-but-there"),
            ]),
            on_record_deleted=AsyncMock(),
            note_kept_records=MagicMock(),
        )

        async def is_gone(external_id: str) -> Unlisted:
            return Unlisted.GONE if external_id == "gone" else Unlisted.KEPT

        await DriveReconciler(processor, "c1", SimpleNamespace(info=lambda *_: None)).remove_unlisted(
            "drive-1", {"kept"}, is_gone
        )

        processor.note_kept_records.assert_called_once_with("c1", ["r3"])
        processor.on_record_deleted.assert_awaited_once_with(record_id="r2")

    async def test_an_unlisted_record_the_sync_filters_exclude_is_neither_removed_nor_noted_kept(self) -> None:
        processor = SimpleNamespace(
            get_records_in_record_group=AsyncMock(return_value=[_record("r1", "excluded"), _record("r2", "there")]),
            on_record_deleted=AsyncMock(),
            note_kept_records=MagicMock(),
        )

        async def probe(external_id: str) -> Unlisted:
            return Unlisted.OUT_OF_SCOPE if external_id == "excluded" else Unlisted.KEPT

        removed = await DriveReconciler(processor, "c1", SimpleNamespace(info=lambda *_: None)).remove_unlisted(
            "drive-1", set(), probe
        )

        assert removed == 0
        processor.on_record_deleted.assert_not_awaited()
        processor.note_kept_records.assert_called_once_with("c1", ["r2"])

    async def test_a_listed_record_is_neither_probed_nor_noted(self) -> None:
        processor = SimpleNamespace(
            get_records_in_record_group=AsyncMock(return_value=[_record("r1", "listed"), _record("r2", "gone")]),
            on_record_deleted=AsyncMock(),
            note_kept_records=MagicMock(),
        )
        is_gone = AsyncMock(return_value=Unlisted.GONE)

        await DriveReconciler(processor, "c1", SimpleNamespace(info=lambda *_: None)).remove_unlisted(
            "drive-1", {"listed"}, is_gone
        )

        is_gone.assert_awaited_once_with("gone")
        processor.note_kept_records.assert_not_called()

    async def test_stored_records_are_read_a_page_at_a_time(self) -> None:
        first = [_record(f"r{n:03d}", f"e{n}") for n in range(500)]
        processor = SimpleNamespace(
            get_records_in_record_group=AsyncMock(side_effect=[first, [_record("r999", "late")]]),
            on_record_deleted=AsyncMock(),
            note_kept_records=MagicMock(),
        )

        async def is_gone(external_id: str) -> Unlisted:
            return Unlisted.GONE if external_id == "late" else Unlisted.KEPT

        await DriveReconciler(processor, "c1", SimpleNamespace(info=lambda *_: None)).remove_unlisted(
            "drive-1", {f"e{n}" for n in range(500)}, is_gone
        )

        assert processor.get_records_in_record_group.await_args_list[1].kwargs["after_key"] == "r499"
        processor.on_record_deleted.assert_awaited_once_with(record_id="r999")


class TestContainerTracker:
    async def test_remembers_the_ids_it_is_given(self) -> None:
        stored: dict = {}

        async def read(key: str) -> dict:
            return stored.get(key, {})

        async def update(key: str, sync_point_data: dict) -> None:
            stored[key] = sync_point_data

        tracker = ContainerTracker(SimpleNamespace(read_sync_point=read, update_sync_point=update), "k")
        assert await tracker.known() == set()

        await tracker.remember({"b", "a"})

        assert await tracker.known() == {"a", "b"}
        assert stored["k"] == {"ids": ["a", "b"]}


class TestCoverage:
    def test_a_connector_that_skipped_part_of_the_source_reports_an_incomplete_full_sync(self) -> None:
        from app.connectors.sources.microsoft.sharepoint_online.connector import (
            SharePointConnector,
        )

        connector = SharePointConnector.__new__(SharePointConnector)
        connector._health = SyncHealth()
        assert connector.full_sync_coverage() == FullSyncCoverage(complete=True)

        connector._health.skipped("site HR", "boom")

        assert connector.full_sync_coverage() == FullSyncCoverage(complete=False)


def _rest_connector(tokens: list[str]) -> object:
    from app.connectors.sources.microsoft.sharepoint_online.connector import (
        SharePointConnector,
    )

    connector = SharePointConnector.__new__(SharePointConnector)
    connector.rate_limiter = asyncio.Semaphore(1)
    connector._get_sharepoint_access_token = AsyncMock(side_effect=tokens)
    return connector


def _answers(*responses: httpx.Response) -> MagicMock:
    client = MagicMock()
    client.get = AsyncMock(side_effect=list(responses))
    return client


class TestSharePointRestReads:
    URL = "https://contoso.sharepoint.com/sites/hr/_api/web/sitegroups"

    async def test_a_401_is_tried_once_more_with_the_credentials_current_token(self) -> None:
        connector = _rest_connector(["old", "new"])
        client = _answers(httpx.Response(401), httpx.Response(200, json={"d": {}}))

        response = await connector._sharepoint_rest_get(client, self.URL, "contoso.sharepoint.com")

        assert response.status_code == 200
        assert client.get.await_args_list[1].kwargs["headers"]["Authorization"] == "Bearer new"

    async def test_a_second_401_fails_the_read(self) -> None:
        connector = _rest_connector(["old", "new"])
        client = _answers(httpx.Response(401), httpx.Response(401))

        with pytest.raises(RuntimeError, match="answered 401"):
            await connector._sharepoint_rest_get(client, self.URL, "contoso.sharepoint.com")

    async def test_throttling_waits_as_told_then_reads(self, monkeypatch: pytest.MonkeyPatch) -> None:
        slept: list[float] = []

        async def sleep(seconds: float) -> None:
            slept.append(seconds)

        monkeypatch.setattr(asyncio, "sleep", sleep)
        connector = _rest_connector(["t", "t"])
        client = _answers(httpx.Response(429, headers={"Retry-After": "7"}), httpx.Response(200, json={"d": {}}))

        response = await connector._sharepoint_rest_get(client, self.URL, "contoso.sharepoint.com")

        assert response.status_code == 200
        assert slept == [7]

    async def test_a_dropped_connection_is_tried_again(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def sleep(_seconds: float) -> None:
            return None

        monkeypatch.setattr(asyncio, "sleep", sleep)
        connector = _rest_connector(["t", "t"])
        client = MagicMock()
        client.get = AsyncMock(side_effect=[httpx.ConnectError("reset"), httpx.Response(200, json={"d": {}})])

        response = await connector._sharepoint_rest_get(client, self.URL, "contoso.sharepoint.com")

        assert response.status_code == 200


class _GraphError(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(status)
        self.response_status_code = status


def _graph_client(root: object, permissions: object) -> SimpleNamespace:
    def answer(result: object) -> AsyncMock:
        return AsyncMock(side_effect=result) if isinstance(result, Exception) else AsyncMock(return_value=result)

    site = SimpleNamespace(get=answer(root), permissions=SimpleNamespace(get=answer(permissions)))
    return SimpleNamespace(sites=SimpleNamespace(by_site_id=lambda _site_id: site))


class TestGraphPermissionCheck:
    @pytest.mark.parametrize(("root", "permissions", "missing"), [
        ("site", [], False),
        ("site", _GraphError(403), True),
        ("site", _GraphError(429), None),
        ("site", _GraphError(503), None),
        (_GraphError(403), _GraphError(403), None),
    ])
    async def test_missing_only_when_the_site_reads_and_its_permissions_answer_403(
        self, root: object, permissions: object, missing: bool | None
    ) -> None:
        assert await graph_sites_fullcontrol_missing(_graph_client(root, permissions), asyncio.Semaphore(1)) is missing


def _permission_connector(permissions: object) -> object:
    from app.connectors.sources.microsoft.sharepoint_online.connector import (
        SharePointConnector,
    )

    connector = SharePointConnector.__new__(SharePointConnector)
    connector.client = _graph_client("site", permissions)
    connector.rate_limiter = asyncio.Semaphore(1)
    connector.logger = MagicMock()
    connector.created_by = "admin"
    connector.notify = AsyncMock()
    stored: dict = {}

    async def read(key: str) -> dict:
        return stored.get(key, {})

    async def update(key: str, sync_point_data: dict) -> None:
        stored[key] = sync_point_data

    connector.drive_delta_sync_point = SimpleNamespace(read_sync_point=read, update_sync_point=update)
    return connector


class TestMissingGraphPermission:
    async def test_the_connection_test_passes_without_the_graph_permission(self) -> None:
        """A read-only app (no Sites.FullControl.All) is a supported setup: the re-scan keeps access right."""
        connector = _permission_connector(_GraphError(403))
        connector.client.sites.get = AsyncMock()

        async def rest_pages(_url: str) -> AsyncIterator[dict]:
            yield {}

        connector._sharepoint_rest_pages = rest_pages
        connector.sharepoint_domain = "https://contoso.sharepoint.com"

        assert await connector.test_connection_and_access() is True

    async def test_the_admin_is_told_once_while_it_stays_missing(self) -> None:
        connector = _permission_connector(_GraphError(403))

        assert await connector._report_missing_graph_permission() is True
        assert await connector._report_missing_graph_permission() is True

        connector.notify.assert_awaited_once()
        sent = connector.notify.await_args.kwargs
        assert sent["severity"] is NotificationSeverity.INFO
        assert GRAPH_PERMISSION in sent["message"]
        assert "24 hours" in sent["message"]

    async def test_an_unclear_answer_tells_nobody(self) -> None:
        connector = _permission_connector(_GraphError(429))

        assert await connector._report_missing_graph_permission() is None

        connector.notify.assert_not_awaited()


_HOUR_MS = 3_600_000


class TestPermissionRescan:
    """Without Graph Sites.FullControl.All, delta does not report a change to who can open an item with its own
    permissions; every item's permissions are read again once the interval has passed."""

    @pytest.mark.parametrize(("graph_missing", "hours_ago", "due"), [
        (False, None, False),
        (False, 1000, False),
        (True, None, True),
        (True, 23, False),
        (True, 24, True),
        (None, None, True),
        (None, 25, True),
        (None, 1, False),
    ])
    def test_due_only_when_delta_cannot_be_trusted_and_the_interval_passed(
        self, graph_missing: bool | None, hours_ago: int | None, due: bool, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(PERMISSION_RESCAN_HOURS_ENV, raising=False)
        now = 1_800_000_000_000
        last = None if hours_ago is None else now - hours_ago * _HOUR_MS
        assert permission_rescan_due(graph_missing=graph_missing, last_rescan_at_ms=last, now_ms=now) is due

    @pytest.mark.parametrize(("value", "hours"), [
        ("6", 6.0), ("0", 0.0), ("", 24.0), ("abc", 24.0), ("-1", 24.0), ("inf", 24.0), ("nan", 24.0),
    ])
    def test_the_interval_falls_back_to_a_day(self, value: str, hours: float, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(PERMISSION_RESCAN_HOURS_ENV, value)
        assert permission_rescan_hours() == hours

    @staticmethod
    def _connector(rescanned_hours_ago: int | None, stored_at: object = None) -> object:
        connector = _permission_connector(_GraphError(403))
        stored: dict = {PERMISSION_MODEL_SYNC_POINT_KEY: {"version": PERMISSION_MODEL_VERSION}}
        if rescanned_hours_ago is not None:
            now = int(datetime.now(timezone.utc).timestamp() * 1000)
            stored[PERMISSION_RESCAN_SYNC_POINT_KEY] = {"at": now - rescanned_hours_ago * _HOUR_MS}
        if stored_at is not None:
            stored[PERMISSION_RESCAN_SYNC_POINT_KEY] = {"at": stored_at}

        async def read(key: str) -> dict:
            return stored.get(key, {})

        async def update(key: str, sync_point_data: dict) -> None:
            stored[key] = sync_point_data

        connector.drive_delta_sync_point = SimpleNamespace(read_sync_point=read, update_sync_point=update)
        connector.stored = stored
        return connector

    @pytest.mark.parametrize(("graph_missing", "hours_ago", "due"), [
        (True, 25, True), (True, 1, False), (False, 25, False), (None, None, True),
    ])
    async def test_a_run_reads_everything_when_the_rescan_is_due(
        self, graph_missing: bool | None, hours_ago: int | None, due: bool, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(PERMISSION_RESCAN_HOURS_ENV, raising=False)
        assert await self._connector(hours_ago)._full_read_due(graph_missing=graph_missing) is due

    async def test_an_unreadable_rescan_time_reads_everything(self) -> None:
        assert await self._connector(None, stored_at="yesterday")._full_read_due(graph_missing=True) is True

    async def test_an_old_permission_model_reads_everything_even_with_the_permission(self) -> None:
        connector = self._connector(1)
        connector.stored[PERMISSION_MODEL_SYNC_POINT_KEY] = {"version": PERMISSION_MODEL_VERSION - 1}
        assert await connector._full_read_due(graph_missing=False) is True

    async def test_a_complete_full_read_starts_the_next_interval(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(PERMISSION_RESCAN_HOURS_ENV, raising=False)
        connector = self._connector(30)
        assert await connector._full_read_due(graph_missing=True) is True

        await connector._record_full_read()

        assert connector.stored[PERMISSION_MODEL_SYNC_POINT_KEY] == {"version": PERMISSION_MODEL_VERSION}
        assert await connector._full_read_due(graph_missing=True) is False

    @pytest.mark.parametrize(("hours_ago", "reflected"), [(25, True), (1, False)])
    async def test_a_sharing_change_delta_does_not_report_shows_after_the_interval(
        self, hours_ago: int, reflected: bool, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Alice is removed from a uniquely shared file and Bob added. Without the Graph permission, delta from the
        library's token reports nothing; once the interval has passed, the run lists the library in full and the
        file is written with the access the source has now."""
        from app.connectors.core.registry.filters import FilterCollection
        from app.connectors.sources.microsoft.sharepoint_online.connector import (
            DRIVE_CHECKPOINT,
        )
        from app.models.permission import EntityType, Permission, PermissionType
        from tests.unit.connectors.sources.test_sharepoint_connector_workflow import (
            _make_connector,
            _make_mock_drive_item,
            _mock_drive_root,
        )

        monkeypatch.delenv(PERMISSION_RESCAN_HOURS_ENV, raising=False)
        connector, dep, *_ = _make_connector()
        connector.sharepoint_domain = "https://contoso.sharepoint.com"
        connector.msgraph_client = MagicMock()
        _mock_drive_root(connector)
        connector.indexing_filters = FilterCollection()
        graph = _graph_client("site", _GraphError(403))
        connector.client.sites = graph.sites
        connector.rate_limiter = asyncio.Semaphore(1)
        now = int(datetime.now(timezone.utc).timestamp() * 1000)
        token = "https://graph.microsoft.com/v1.0/sites/s/drives/drive-1/root/delta?token=abc"
        stored = {
            PERMISSION_MODEL_SYNC_POINT_KEY: {"version": PERMISSION_MODEL_VERSION},
            PERMISSION_RESCAN_SYNC_POINT_KEY: {"at": now - hours_ago * _HOUR_MS},
        }

        async def read(key: str) -> dict:
            return stored.get(key) or {"deltaLink": token}

        connector.drive_delta_sync_point = SimpleNamespace(read_sync_point=read, update_sync_point=AsyncMock())
        dep.get_all_active_users = AsyncMock(return_value=[])
        source_access = {"item-1": [Permission(email="bob@contoso.com", type=PermissionType.READ, entity_type=EntityType.USER)]}

        async def process(item: object, *_args: object, **_kwargs: object) -> MagicMock:
            update = MagicMock(is_deleted=False, permissions_known=True)
            update.record.indexing_status = None
            update.new_permissions = source_access[item.id]
            return update

        connector._process_drive_item = AsyncMock(side_effect=process)

        async def delta(url: str) -> dict:
            items = [] if url == token else [_make_mock_drive_item("item-1", "plan.docx")]
            return {"drive_items": items, "next_link": None, "delta_link": token}

        connector.msgraph_client.get_delta_response_sharepoint = AsyncMock(side_effect=delta)

        connector._rewrite_all_items = await connector._full_read_due(graph_missing=await graph_sites_fullcontrol_missing(
            connector.client, connector.rate_limiter
        ))
        written = [r async for r in connector._process_drive_delta("site-1", "drive-1") if r is not DRIVE_CHECKPOINT]

        emails = [p.email for _record, permissions, _update in written for p in permissions]
        assert emails == (["bob@contoso.com"] if reflected else [])


class TestTokenFailure:
    async def test_a_credential_that_stops_working_is_reported_once_a_run(self) -> None:
        """Every SharePoint REST read asks for a token; the admin gets one notification, not one per read."""
        connector = _permission_connector([])
        connector.sharepoint_domain = "https://contoso.sharepoint.com"
        connector.credential = SimpleNamespace(get_token=AsyncMock(side_effect=ClientAuthenticationError("expired")))
        connector._token_failure_notified = False

        assert await connector._get_sharepoint_access_token() is None
        assert await connector._get_sharepoint_access_token() is None

        connector.notify.assert_awaited_once()


class TestFilteredOutContainers:
    async def test_an_excluded_container_is_deleted_once_and_again_after_it_is_included_and_excluded_again(
        self,
    ) -> None:
        connector = _permission_connector([])
        connector.connector_id = "c1"
        connector.data_entities_processor = SimpleNamespace(on_record_group_deleted=AsyncMock())
        forgotten: list[str] = []

        async def forget(group_id: str) -> None:
            forgotten.append(group_id)

        tracker = ContainerTracker(connector.drive_delta_sync_point, "k")
        await connector._remove_filtered_out(tracker, {"site-a", "site-b"}, forget)
        await connector._remove_filtered_out(tracker, {"site-a", "site-b"}, forget)
        await connector._remove_filtered_out(tracker, {"site-b"}, forget)
        await connector._remove_filtered_out(tracker, {"site-a", "site-b"}, forget)

        deleted = [c.args[0] for c in connector.data_entities_processor.on_record_group_deleted.await_args_list]
        assert deleted == ["site-a", "site-b", "site-a"]
        assert forgotten == deleted
