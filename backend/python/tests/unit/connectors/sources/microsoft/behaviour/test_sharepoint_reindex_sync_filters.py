"""SharePoint Online's saved file-type and date filters hold in every kind of reindex.

The connector, the Graph SDK and the reindex (``EventService``) are real, over the fake library of the folder filter's
tests (no folder filter is saved here). Each reindex runs as in a process that never synced: the instance holds no
filters. A sync removes a stored file the file-type or date filters leave out, and so does a reindex that reads the
source.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

import pytest
from ms_graph_fakes import page
from sharepoint_behaviour_fakes import (
    CONNECTOR_ID,
    CREATED,
    MODIFIED,
    SITE_URL,
    ready_connector,
    route_sharepoint_http,
)
from test_sharepoint_folder_filter_behaviour import (
    KEEP,
    MARK,
    PAGES,
    Library,
    file,
    read_of,
    serve_site,
    stored,
    sync,
)

from app.config.constants.arangodb import ProgressStatus
from app.connectors.core.base.connector.connector_service import BaseConnector
from app.connectors.core.registry.filters import (
    FilterCollection,
    FilterSettingsUnavailableError,
)
from app.connectors.core.registry.folder_id_scope import FolderIdScope
from tests.unit.connectors.core.folder_id_world import reindex_service, serve_batches

if TYPE_CHECKING:
    from app.connectors.services.event_service import EventService
    from app.connectors.sources.microsoft.sharepoint_online.connector import (
        SharePointConnector,
    )

QUEUED, OFF = ProgressStatus.QUEUED.value, ProgressStatus.AUTO_INDEX_OFF.value
# A record (and what is under it), a record group, the connector by status, and "Manual index" (its AUTO_INDEX_OFF
# records). The stage re-runs and the file-type re-queue ask the same question of the switches.
MODES = ["record", "record_group", "connector", "manual_index"]
EVERY_MODE = [*MODES, "stage_by_field", "stage_by_state", "requeue"]
BATCH_MODE = {"record": "folder", "record_group": "record_group", "connector": "status", "manual_index": "status"}
HOME = "pg1"
FEB_2024 = int(datetime(2024, 2, 1, tzinfo=timezone.utc).timestamp() * 1000)
JUNE_2024 = int(datetime(2024, 6, 1, tzinfo=timezone.utc).timestamp() * 1000)
JAN_2025 = int(datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)


def home_page(modified: str = MODIFIED) -> dict[str, Any]:
    return {"id": HOME, "name": "home.aspx", "title": "Home", "eTag": "pe1", "webUrl": f"{SITE_URL}/SitePages/home.aspx",
            "createdDateTime": CREATED, "lastModifiedDateTime": modified,
            "createdBy": {"user": {"displayName": "Ana"}}}


@pytest.fixture(autouse=True)
def fresh_notice_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(BaseConnector, "_notification_cache", {})


@pytest.fixture
def api(cloud: Any, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
    route_sharepoint_http(monkeypatch, cloud)
    serve_site(cloud)
    cloud.on("GET", PAGES, page([home_page()]))
    cloud.on("GET", f"{PAGES}/{HOME}", home_page())
    return cloud


@pytest.fixture
def library(api: Any) -> Library:  # noqa: ANN401
    """The folder filter's library (Keep/keep.pdf, Excluded/x1.pdf, Excluded/Sub/y1.pdf, top.pdf), with notes.txt."""
    lib = Library(api)
    lib.items["n1"] = file("n1", "notes.txt", "k")
    lib.serve("n1", read_of(lib.items["n1"], "/Keep"))
    return lib


@pytest.fixture
async def connector(api: Any, library: Library, db: Any, checkpoints: Any) -> SharePointConnector:  # noqa: ANN401
    """Everything synced with no filters and queued; then, as in a process that has not synced since, no filters."""
    connector = await ready_connector(api, db, checkpoints)
    await sync(connector)
    assert {"k1", "n1", "t1", HOME} <= stored(db)
    for record in db.records.values():
        record.org_id, record.indexing_status = db.org_id, QUEUED
    connector.sync_filters, connector.indexing_filters = FilterCollection(), FilterCollection()
    return connector


def saved(connector: SharePointConnector, *, sync: dict[str, Any] | None = None,
          indexing: dict[str, Any] | None = None) -> None:
    connector.config_service.config["filters"] = {"sync": {"values": sync or {}}, "indexing": {"values": indexing or {}}}


def switch(value: bool) -> dict[str, Any]:
    return {"operator": "is", "type": "boolean", "value": value}


async def reindex(
    connector: SharePointConnector, db: Any, mode: str, names: list[str],  # noqa: ANN401
    service: EventService | None = None,
) -> EventService:
    service = service or reindex_service()
    records = [db.records[name] for name in names]
    if mode == "manual_index":
        for record in records:
            record.indexing_status = OFF
    serve_batches(service, BATCH_MODE.get(mode, mode), [records])
    if mode == "requeue":
        await service._requeue_records(connector, CONNECTOR_ID, db.org_id, [r.id for r in records])
        return service
    await service._run_reindex(
        connector=connector, connector_name="sharepointonline", connector_id=CONNECTOR_ID, org_id=db.org_id,
        record_id=db.records["k"].id if mode == "record" else None,
        record_group_id="rg1" if mode == "record_group" else None,
        depth=-1 if mode in ("record", "record_group") else 0, user_key=None,
        status_filters=[OFF if mode == "manual_index" else QUEUED],
        stages={"stage_by_field": ["classify"], "stage_by_state": ["entities"]}.get(mode),
    )
    return service


def indexed(db: Any, since: int = 0) -> set[str]:  # noqa: ANN401
    """Sent for indexing as stored, or written again with a status that is indexed."""
    rewritten = {r.external_record_id for batch in db.record_batches[since:] for r in batch
                 if r.indexing_status != OFF}
    return {r.external_record_id for r in db.reindexed} | rewritten


def status_reset(service: EventService, db: Any) -> set[str]:  # noqa: ANN401
    by_id = {r.id: e for e, r in db.records.items()}
    calls = service.graph_provider.update_indexing_status_for_record_ids.await_args_list
    return {by_id[i] for call in calls for i in call.args[0] if i in by_id}


class TestSyncFilters:
    """Already held before this change: the reindex reads each file at the source against the saved filters."""

    @pytest.mark.parametrize("mode", MODES)
    async def test_a_file_type_left_out_is_removed_not_indexed(
        self, connector: SharePointConnector, db: Any, mode: str,  # noqa: ANN401
    ) -> None:
        saved(connector, sync={"file_extensions": {"operator": "not_in", "type": "multiselect", "value": ["txt"]}})
        writes = len(db.record_batches)

        await reindex(connector, db, mode, ["n1", "k1"])

        assert "n1" not in indexed(db, writes) and "n1" not in stored(db)
        assert "k1" in indexed(db, writes)

    @pytest.mark.parametrize("mode", MODES)
    async def test_a_file_modified_outside_the_saved_range_is_removed_not_indexed(
        self, connector: SharePointConnector, db: Any, mode: str,  # noqa: ANN401
    ) -> None:
        saved(connector, sync={"modified": {"operator": "is_after", "type": "datetime",
                                            "value": {"start": JUNE_2024, "end": None}}})
        writes = len(db.record_batches)

        await reindex(connector, db, mode, ["k1", "t1"])

        assert indexed(db, writes) == set() and not {"k1", "t1"} & stored(db)

    @pytest.mark.parametrize("mode", MODES)
    async def test_a_file_created_inside_the_saved_range_is_indexed(
        self, connector: SharePointConnector, db: Any, mode: str,  # noqa: ANN401
    ) -> None:
        saved(connector, sync={"created": {"operator": "is_before", "type": "datetime",
                                           "value": {"start": None, "end": FEB_2024}}})
        writes = len(db.record_batches)

        await reindex(connector, db, mode, ["k1", "t1"])

        assert indexed(db, writes) == {"k1", "t1"}


class TestStageReRuns:
    """The stage re-runs and the re-queue send what the check before them lets through, with no file read of their
    own: that check applies the saved date and file-type filters too."""

    @pytest.mark.parametrize("mode", ["stage_by_field", "stage_by_state", "requeue"])
    async def test_a_file_type_left_out_is_not_sent(
        self, connector: SharePointConnector, db: Any, mode: str,  # noqa: ANN401
    ) -> None:
        saved(connector, sync={"file_extensions": {"operator": "in", "type": "multiselect", "value": ["pdf"]}})
        writes = len(db.record_batches)

        await reindex(connector, db, mode, ["n1", "k1"])

        assert "n1" not in indexed(db, writes)
        assert "k1" in indexed(db, writes)

    @pytest.mark.parametrize("mode", EVERY_MODE)
    @pytest.mark.parametrize(("operator", "kept"), [("is_after", False), ("is_before", True)])
    async def test_a_page_is_checked_against_the_saved_dates(
        self, connector: SharePointConnector, db: Any, mode: str, operator: str, kept: bool,  # noqa: ANN401
    ) -> None:
        """Home was created in January 2024: "created after June 2024" leaves it out, "before" keeps it."""
        start, end = (JUNE_2024, None) if operator == "is_after" else (None, JUNE_2024)
        saved(connector, sync={"created": {"operator": operator, "type": "datetime",
                                           "value": {"start": start, "end": end}}})
        writes = len(db.record_batches)

        await reindex(connector, db, mode, [HOME])

        assert (HOME in indexed(db, writes)) is kept


    @pytest.mark.parametrize("mode", EVERY_MODE)
    @pytest.mark.parametrize(("operator", "kept"), [("is_before", False), ("is_after", True)])
    async def test_a_page_is_judged_by_its_dates_now_not_the_stored_ones(
        self, connector: SharePointConnector, api: Any, db: Any, mode: str, operator: str, kept: bool,  # noqa: ANN401
    ) -> None:
        """Home is stored as modified in May 2024 and was edited in 2026 since. "Modified before 2025" leaves it out,
        "after 2025" keeps it: what the reindex would write is judged, not what is stored."""
        api.on("GET", f"{PAGES}/{HOME}", home_page("2026-01-15T00:00:00Z"))
        start, end = (None, JAN_2025) if operator == "is_before" else (JAN_2025, None)
        saved(connector, sync={"modified": {"operator": operator, "type": "datetime",
                                            "value": {"start": start, "end": end}}})
        writes = len(db.record_batches)

        await reindex(connector, db, mode, [HOME])

        assert (HOME in indexed(db, writes)) is kept


    @pytest.mark.parametrize("mode", MODES)
    async def test_a_page_edited_between_the_check_and_its_refresh_is_judged_again(
        self, connector: SharePointConnector, api: Any, db: Any, mode: str,  # noqa: ANN401
    ) -> None:
        """The check reads Home as modified in May 2024; the refresh reads it edited in 2026, with a new eTag. Under
        "modified before 2025" the refreshed version is removed, not sent."""
        reads = iter([home_page(), {**home_page("2026-01-15T00:00:00Z"), "eTag": "pe2"}])
        api.on("GET", f"{PAGES}/{HOME}", lambda request: api._render(next(reads, None) or home_page(
            "2026-01-15T00:00:00Z"), request))
        saved(connector, sync={"modified": {"operator": "is_before", "type": "datetime",
                                            "value": {"start": None, "end": JAN_2025}}})
        writes = len(db.record_batches)

        await reindex(connector, db, mode, [HOME])

        assert HOME not in indexed(db, writes)


def folders_chosen(connector: SharePointConnector, *, applied: bool) -> None:
    """Keep chosen under In; ``applied``: a sync applied it since, having found every entry."""
    saved(connector, sync={"folder_ids": {"operator": "in", "type": "list", "value": [KEEP]}})
    if applied:
        connector.config_service.values[MARK] = {"applied": FolderIdScope(frozenset({KEEP})).key()}


class TestPagesLeftOutByWhereTheyAre:
    """A page is in its site's Site Pages library and in no folder, as the sync judges it: folders chosen under In, or
    libraries chosen under In without Site Pages, leave it out, and a reindex neither sends it nor keeps it."""

    @pytest.mark.parametrize("mode", EVERY_MODE)
    async def test_folders_chosen_under_in_leave_a_page_out(
        self, connector: SharePointConnector, db: Any, mode: str,  # noqa: ANN401
    ) -> None:
        folders_chosen(connector, applied=True)
        writes = len(db.record_batches)

        await reindex(connector, db, mode, [HOME, "k1"])

        assert HOME not in indexed(db, writes)
        assert "k1" in indexed(db, writes)
        if mode in MODES:
            assert HOME not in stored(db)

    @pytest.mark.parametrize("mode", EVERY_MODE)
    async def test_a_page_is_not_removed_until_a_sync_applied_the_folders(
        self, connector: SharePointConnector, db: Any, mode: str,  # noqa: ANN401
    ) -> None:
        folders_chosen(connector, applied=False)
        writes = len(db.record_batches)

        await reindex(connector, db, mode, [HOME])

        assert HOME not in indexed(db, writes) and HOME in stored(db)

    @pytest.mark.parametrize("mode", EVERY_MODE)
    @pytest.mark.parametrize(("chosen", "kept"), [("Shared Documents", False), ("SitePages", True)])
    async def test_the_library_filter_judges_a_page_as_site_pages(
        self, connector: SharePointConnector, db: Any, mode: str, chosen: str, kept: bool,  # noqa: ANN401
    ) -> None:
        url = connector._normalize_document_library_url(f"{SITE_URL}/{chosen}")
        saved(connector, sync={"drive_ids": {"operator": "in", "type": "multiselect", "value": [url]}})
        writes = len(db.record_batches)

        await reindex(connector, db, mode, [HOME])

        assert (HOME in indexed(db, writes)) is kept
        if mode in MODES:
            assert (HOME in stored(db)) is kept


    @pytest.mark.parametrize("mode", EVERY_MODE)
    async def test_a_page_in_a_folder_named_sitepages_is_kept_by_its_site_pages_library(
        self, connector: SharePointConnector, api: Any, db: Any, mode: str,  # noqa: ANN401
    ) -> None:
        url = f"{SITE_URL}/SitePages/SitePages/home.aspx"
        db.records[HOME].weburl = url
        api.on("GET", f"{PAGES}/{HOME}", {**home_page(), "webUrl": url})
        library = connector._normalize_document_library_url(f"{SITE_URL}/SitePages")
        saved(connector, sync={"drive_ids": {"operator": "in", "type": "multiselect", "value": [library]}})
        writes = len(db.record_batches)

        await reindex(connector, db, mode, [HOME])

        assert HOME in indexed(db, writes)


class TestSavedFiltersUnreadable:
    @pytest.mark.parametrize("mode", EVERY_MODE)
    async def test_a_failed_read_stops_the_reindex_before_any_status_changes(
        self, connector: SharePointConnector, db: Any, mode: str,  # noqa: ANN401
    ) -> None:
        writes = len(db.record_batches)
        connector.config_service.config = None

        service = reindex_service()

        with pytest.raises(FilterSettingsUnavailableError):
            await reindex(connector, db, mode, ["k1", HOME], service)

        assert indexed(db, writes) == set()
        assert not service.graph_provider.update_indexing_status_for_record_ids.await_args_list
