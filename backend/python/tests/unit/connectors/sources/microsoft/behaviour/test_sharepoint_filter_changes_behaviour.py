"""SharePoint Online when its sync filters change, over the fake SharePoint of ``test_sharepoint_online_sync_behaviour``
(Eng with i1, i2, i-old and pages pg1, pg2, pg-old; Ops with o1).

The records db models the trash: a delete keeps the record, deleted by the connector, and only a full write restores
it, as the processor does.

- What a filter removed comes back when the filter is widened or cleared.
- A page the date filter leaves out is removed, as a file is.
- A restore waits for a run that reads the grants the record inherits.
- A Site In entry that names no site holds the filter: it removes nothing and the admin is told once, again when
  the entries not found change. The sites it leaves out that were synced keep syncing, so their access follows
  SharePoint's; a site a filter removed stays removed.
- A site the listing leaves out that Graph still has keeps syncing, so its access follows SharePoint's.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest
from ms_graph_fakes import graph_error, page
from sharepoint_behaviour_fakes import (
    DRIVE_ID,
    SITE_ID,
    SP_HOST,
    delta_url,
    drive_path,
    drive_payload,
    ready_connector,
    role_assignment,
    root_item,
    route_sharepoint_http,
    serve_library_permissions,
    serve_site_pages_permissions,
    sp_group,
    sp_user,
)
from test_sharepoint_online_sync_behaviour import (
    OPS_DRIVE,
    OPS_ID,
    OPS_REST,
    OPS_ROOT,
    PAGES,
    SITE_REST,
    delta_pages,
    rest_users,
    run_full_sync,
    serve_eng_and_ops,
    site_page,
)

from app.config.constants.arangodb import DeleteSource
from app.connectors.core.base.connector.connector_service import BaseConnector
from app.connectors.core.sync import sync_runner
from app.connectors.sources.microsoft.sharepoint_online.connector import (
    FILTERED_SITES_SYNC_POINT_KEY,
)

OPS_RECORDS = {f"{OPS_DRIVE}:root:{OPS_ROOT}", "o1"}
NO_SUCH_SITE = f"{SP_HOST},{'0' * 32},{'0' * 32}"
NOR_THIS_SITE = f"{SP_HOST},{'9' * 32},{'9' * 32}"
JUNE_2024 = int(datetime(2024, 6, 1, tzinfo=timezone.utc).timestamp() * 1000)


@pytest.fixture(autouse=True)
def no_retry_owed(monkeypatch: pytest.MonkeyPatch) -> None:
    # An incomplete full sync leaves the connector id in this module-level set for the rest of the process.
    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())


@pytest.fixture(autouse=True)
def fresh_notice_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(BaseConnector, "_notification_cache", {})


@pytest.fixture
def api(cloud: Any, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
    route_sharepoint_http(monkeypatch, cloud)
    cloud.on("GET", drive_path(), page([drive_payload()]))
    cloud.on("GET", f"/v1.0/drives/{DRIVE_ID}/root", root_item())
    serve_library_permissions(cloud)
    serve_site_pages_permissions(cloud)
    return cloud


@pytest.fixture
async def connector(api: Any, db: Any, checkpoints: Any) -> Any:  # noqa: ANN401
    return await ready_connector(api, db, checkpoints)


@pytest.fixture
async def synced(connector: Any, api: Any, db: Any) -> Any:  # noqa: ANN401
    serve_eng_and_ops(api)
    db.keep_trash()
    await connector.run_sync()
    assert OPS_RECORDS | {"i1", "i2", "pg1", "pg2"} <= set(db.records)
    return connector


def set_filters(connector: Any, **values: dict[str, Any]) -> None:  # noqa: ANN401
    connector.config_service.config["filters"] = {"sync": {"values": values}}


def ops_library(connector: Any) -> dict[str, Any]:  # noqa: ANN401
    """The library filter's Not in, with the Ops library."""
    url = connector._normalize_document_library_url(drive_payload(OPS_DRIVE, "Ops Docs")["webUrl"])
    return {"operator": "not_in", "value": [url], "type": "multiselect"}


def sites(operator: str, *site_ids: str) -> dict[str, Any]:
    return {"operator": operator, "value": list(site_ids), "type": "multiselect"}


def modified_after(epoch_ms: int) -> dict[str, Any]:
    return {"operator": "is_after", "type": "datetime", "value": {"start": epoch_ms, "end": None}}


def site_notices(connector: Any) -> list[dict[str, Any]]:  # noqa: ANN401
    return [n for n in connector._notification_service.sent if "site filter" in str(n.get("title"))]


def readers(api: Any, rest: str, *users: dict[str, Any]) -> None:  # noqa: ANN401
    api.on("GET", f"{rest}/roleassignments", rest_users(*(role_assignment(u, "Read") for u in users)))


def site_readable_by(db: Any, site_id: str, email: str) -> bool:  # noqa: ANN401
    return any(p.email == email for p in db.record_group_permissions[site_id])


class TestWhatAFilterRemovedComesBack:
    async def test_a_library_excluded_then_included_again_is_restored(
        self, synced: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filters(synced, drive_ids=ops_library(synced))
        await run_full_sync(synced, db, checkpoints)
        assert not OPS_RECORDS & set(db.records)
        assert OPS_RECORDS <= set(db.trash)

        set_filters(synced)
        await run_full_sync(synced, db, checkpoints)

        assert OPS_RECORDS <= set(db.records)
        assert not OPS_RECORDS & set(db.trash)

    async def test_a_restore_replaces_the_grants_and_any_other_write_adds(
        self, synced: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filters(synced, drive_ids=ops_library(synced))
        await run_full_sync(synced, db, checkpoints)
        set_filters(synced)
        writes = len(db.record_batches)

        await run_full_sync(synced, db, checkpoints)

        written = {r.external_record_id: r for batch in db.record_batches[writes:] for r in batch}
        # A grant revoked at the source while it was in the trash must not outlive the restore, on any run.
        assert all(written[external_id].rewrite_permissions for external_id in OPS_RECORDS)
        assert not any(r.rewrite_permissions for external_id, r in written.items() if external_id not in OPS_RECORDS)

    async def test_pages_left_out_by_a_date_filter_are_removed_and_restored_when_it_is_cleared(
        self, synced: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filters(synced, modified=modified_after(JUNE_2024))
        await run_full_sync(synced, db, checkpoints)
        assert not {"pg1", "pg2"} & set(db.records)

        set_filters(synced)
        await run_full_sync(synced, db, checkpoints)

        assert {"pg1", "pg2"} <= set(db.records)

    async def test_a_page_the_date_filter_still_includes_stays(
        self, synced: Any, api: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        recent = {**site_page("pg1", "Home"), "lastModifiedDateTime": "2024-07-01T10:00:00Z"}
        api.on("GET", PAGES, page([recent, site_page("pg2", "News"), site_page("pg-old", "Old")]))
        set_filters(synced, modified=modified_after(JUNE_2024))

        await run_full_sync(synced, db, checkpoints)

        assert "pg1" in db.records
        assert not {"pg2", "pg-old"} & set(db.records)

    async def test_a_restore_wins_over_a_metadata_change(
        self, synced: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filters(synced, drive_ids=ops_library(synced))
        await run_full_sync(synced, db, checkpoints)
        set_filters(synced)

        class NewLabel:
            def new_sync(self) -> None:
                return None

            async def fields_for(self, drive_id: str, item_id: str, held: Any, *, changed: bool) -> Any:  # noqa: ANN401
                return {"label": "Confidential"}

        synced._item_metadata = NewLabel()
        await run_full_sync(synced, db, checkpoints)

        assert OPS_RECORDS <= set(db.records)
        assert not OPS_RECORDS & set(db.trash)

    async def test_a_file_restore_waits_for_a_run_that_reads_the_site_grants_it_inherits(
        self, synced: Any, api: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filters(synced, drive_ids=ops_library(synced))
        await run_full_sync(synced, db, checkpoints)
        set_filters(synced)
        api.on("GET", f"{OPS_REST}/roleassignments", graph_error(403, "accessDenied"))

        await run_full_sync(synced, db, checkpoints)
        # The Ops library inherits the site's grants, which still name whoever lost the site meanwhile.
        assert OPS_RECORDS <= set(db.trash)

        readers(api, OPS_REST, sp_user(11, "ana@contoso.com"))
        await run_full_sync(synced, db, checkpoints)
        assert OPS_RECORDS <= set(db.records)

    async def test_a_page_restore_waits_for_a_run_that_reads_the_site_grants_it_inherits(
        self, synced: Any, api: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filters(synced, modified=modified_after(JUNE_2024))
        await run_full_sync(synced, db, checkpoints)
        set_filters(synced)
        api.on("GET", f"{SITE_REST}/roleassignments", graph_error(403, "accessDenied"))

        await run_full_sync(synced, db, checkpoints)
        assert {"pg1", "pg2"} <= set(db.trash)

        readers(api, SITE_REST, sp_user(11, "ana@contoso.com"))
        await run_full_sync(synced, db, checkpoints)
        assert {"pg1", "pg2"} <= set(db.records)

    async def test_a_record_a_user_deleted_stays_in_the_trash(self, synced: Any, db: Any, checkpoints: Any) -> None:  # noqa: ANN401
        record = db.records.pop("i2")
        db.trash["i2"] = record.model_copy(update={"is_deleted": True, "delete_source": DeleteSource.USER})

        await run_full_sync(synced, db, checkpoints)

        assert "i2" not in db.records and "i2" in db.trash


class TestASiteFilterEntryThatNamesNoSite:
    async def test_it_removes_nothing_and_tells_the_admin_once(self, synced: Any, db: Any, checkpoints: Any) -> None:  # noqa: ANN401
        before = set(db.records)
        set_filters(synced, site_ids=sites("in", NO_SUCH_SITE))

        unlinked = await run_full_sync(synced, db, checkpoints)
        await run_full_sync(synced, db, checkpoints)

        assert set(db.records) == before
        assert unlinked == set()
        [notice] = site_notices(synced)
        assert f"entry 1 ({NO_SUCH_SITE}) is not a site SharePoint has" in notice["message"]

    async def test_with_one_entry_not_found_the_sites_found_are_not_applied_either(
        self, synced: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filters(synced, site_ids=sites("in", SITE_ID, NO_SUCH_SITE))

        await run_full_sync(synced, db, checkpoints)

        assert OPS_RECORDS <= set(db.records)
        [notice] = site_notices(synced)
        assert "entry 2" in notice["message"]

    async def test_a_reader_removed_from_a_held_site_loses_it(
        self, synced: Any, api: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        readers(api, OPS_REST, sp_user(11, "ana@contoso.com"), sp_user(12, "bo@contoso.com"))
        await run_full_sync(synced, db, checkpoints)
        assert site_readable_by(db, OPS_ID, "bo@contoso.com")
        set_filters(synced, site_ids=sites("in", SITE_ID, NO_SUCH_SITE))
        readers(api, OPS_REST, sp_user(11, "ana@contoso.com"))

        await run_full_sync(synced, db, checkpoints)

        assert OPS_RECORDS <= set(db.records)
        assert site_readable_by(db, OPS_ID, "ana@contoso.com") and not site_readable_by(db, OPS_ID, "bo@contoso.com")

    async def test_a_member_removed_from_a_group_of_a_held_site_loses_it(
        self, synced: Any, api: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filters(synced, site_ids=sites("in", SITE_ID, NO_SUCH_SITE))
        api.on("GET", f"{OPS_REST}/sitegroups", rest_users(sp_group(6, "Ops Members")))
        api.on("GET", f"{OPS_REST}/sitegroups/GetById(6)/users", rest_users(sp_user(12, "bo@contoso.com")))

        await run_full_sync(synced, db, checkpoints)

        [ops_members] = [members for group_id, members in db.user_groups.items() if group_id.startswith(f"{OPS_ID}-")]
        assert ops_members == ["bo@contoso.com"]

    async def test_a_site_a_filter_removed_stays_in_the_trash_while_held(
        self, synced: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        db.keep_trashed_groups = True
        set_filters(synced, site_ids=sites("in", SITE_ID))
        await run_full_sync(synced, db, checkpoints)
        assert db.record_groups[OPS_ID].is_deleted_at_source
        assert OPS_RECORDS <= set(db.trash)

        set_filters(synced, site_ids=sites("in", SITE_ID, NO_SUCH_SITE))
        await run_full_sync(synced, db, checkpoints)

        assert OPS_RECORDS <= set(db.trash)
        assert not OPS_RECORDS & set(db.records)

    async def test_a_site_kept_only_for_its_trash_is_restored_when_included_again(
        self, synced: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        db.keep_trashed_groups = True
        set_filters(synced, site_ids=sites("in", SITE_ID))
        await run_full_sync(synced, db, checkpoints)

        set_filters(synced, site_ids=sites("in", SITE_ID, OPS_ID, NO_SUCH_SITE))
        await run_full_sync(synced, db, checkpoints)

        assert OPS_RECORDS <= set(db.records)
        assert not db.record_groups[OPS_ID].is_deleted_at_source

    async def test_a_full_sync_that_does_not_list_a_removed_site_still_remembers_its_removal(
        self, synced: Any, api: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filters(synced, site_ids=sites("in", SITE_ID))
        await run_full_sync(synced, db, checkpoints)
        api.on("GET", "/v1.0/sites", page([]))
        api.on("GET", f"/v1.0/sites/{OPS_ID}", graph_error(403, "accessDenied"))

        await run_full_sync(synced, db, checkpoints)

        assert OPS_ID in checkpoints.values_for(FILTERED_SITES_SYNC_POINT_KEY)["ids"]

    async def test_a_site_never_synced_is_not_added_while_held(
        self, connector: Any, api: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        serve_eng_and_ops(api)
        set_filters(connector, site_ids=sites("in", SITE_ID, NO_SUCH_SITE))

        await run_full_sync(connector, db, checkpoints)

        assert OPS_ID not in db.record_groups
        assert not OPS_RECORDS & set(db.records)

    async def test_once_fixed_the_filter_applies(self, synced: Any, db: Any, checkpoints: Any) -> None:  # noqa: ANN401
        set_filters(synced, site_ids=sites("in", NO_SUCH_SITE))
        await run_full_sync(synced, db, checkpoints)

        set_filters(synced, site_ids=sites("in", SITE_ID))
        await run_full_sync(synced, db, checkpoints)

        assert OPS_ID not in db.record_groups
        assert {"i1", "i2"} <= set(db.records)

    async def test_an_excluded_site_that_does_not_exist_removes_nothing_and_is_not_told(
        self, synced: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        before = set(db.records)
        set_filters(synced, site_ids=sites("not_in", NO_SUCH_SITE))

        await run_full_sync(synced, db, checkpoints)

        assert set(db.records) == before
        assert site_notices(synced) == []

    async def test_a_site_listed_no_more_that_graph_still_has_is_kept_while_the_filter_holds(
        self, synced: Any, api: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        api.on("GET", "/v1.0/sites", page([]))
        api.on("GET", f"/v1.0/sites/{OPS_ID}", graph_error(403, "accessDenied"))
        set_filters(synced, site_ids=sites("in", SITE_ID, NO_SUCH_SITE))

        unlinked = await run_full_sync(synced, db, checkpoints)

        assert unlinked == set()

    async def test_a_site_removed_then_included_while_held_is_removed_again_by_a_later_exclusion(
        self, synced: Any, api: Any, db: Any,  # noqa: ANN401
    ) -> None:
        delta_pages(api, {"d1": page([], delta_link=delta_url("d1"))})
        set_filters(synced, site_ids=sites("in", SITE_ID))
        await synced.run_sync()
        assert OPS_ID not in db.record_groups

        set_filters(synced, site_ids=sites("in", SITE_ID, OPS_ID, NO_SUCH_SITE))
        await synced.run_sync()
        assert OPS_ID in db.record_groups

        set_filters(synced, site_ids=sites("in", SITE_ID))
        await synced.run_sync()

        assert OPS_ID not in db.record_groups

    @pytest.mark.parametrize("between", [{}, {"site_ids": sites("not_in", NO_SUCH_SITE)}], ids=["cleared", "not_in"])
    async def test_an_entry_told_is_told_again_after_the_filter_left_in(
        self, synced: Any, db: Any, checkpoints: Any, between: dict[str, Any],  # noqa: ANN401
    ) -> None:
        set_filters(synced, site_ids=sites("in", NO_SUCH_SITE))
        await run_full_sync(synced, db, checkpoints)
        set_filters(synced, **between)
        await run_full_sync(synced, db, checkpoints)
        assert len(site_notices(synced)) == 1

        set_filters(synced, site_ids=sites("in", NO_SUCH_SITE))
        await run_full_sync(synced, db, checkpoints)

        assert len(site_notices(synced)) == 2

    async def test_each_change_of_the_entries_not_found_is_told_even_back_to_one_told_before(
        self, synced: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        for missing in (NO_SUCH_SITE, NOR_THIS_SITE, NO_SUCH_SITE):
            set_filters(synced, site_ids=sites("in", missing))
            await run_full_sync(synced, db, checkpoints)

        assert [missing in n["message"] for n in site_notices(synced)] == [True, False, True]


class TestASiteTheListingLeavesOutThatGraphStillHas:
    async def test_a_reader_removed_from_it_loses_it(
        self, synced: Any, api: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        readers(api, OPS_REST, sp_user(11, "ana@contoso.com"), sp_user(12, "bo@contoso.com"))
        await run_full_sync(synced, db, checkpoints)
        assert site_readable_by(db, OPS_ID, "bo@contoso.com")
        api.on("GET", "/v1.0/sites", page([]))
        readers(api, OPS_REST, sp_user(11, "ana@contoso.com"))

        await run_full_sync(synced, db, checkpoints)

        assert OPS_RECORDS <= set(db.records)
        assert site_readable_by(db, OPS_ID, "ana@contoso.com") and not site_readable_by(db, OPS_ID, "bo@contoso.com")
