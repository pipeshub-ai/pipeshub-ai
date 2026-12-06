# pyright: ignore-file

"""
Local FS on a headless desktop – many people, single files, filters and indexing settings
==========================================================================================

  TC-LFSSIM-PAR-001   Fourteen other members and the admin open none of the owner's files; the owner opens all
  TC-LFSSIM-SYNC-009  A file renamed and a file moved on their own; a file deleted and later created again
  TC-LFSSIM-SYNC-010  A full sync keeps every record id and picks up a file written while the app was closed
  TC-LFSSIM-FILT-001  A "not in" extension filter; changing it removes the newly excluded files and adds the
                      newly included ones
  TC-LFSSIM-FILT-002  A modified-date filter keeps only newer files
  TC-LFSSIM-FILT-003  Without subfolders only the top-level files sync
  TC-LFSSIM-IDX-001   Manual indexing: new files are synced and not indexed until one is asked for
"""

import os
import time
from typing import Any

import pytest
from connectors.local_fs.local_fs_sim_world import TREE, LocalFsWorld, succeeded
from connectors.local_fs.local_fs_source_helper import external_record_id
from helper.record_access import record_access_status
from helper.second_user import (
    NO_ACCESS_STATUSES,
    SecondUser,
    create_second_user,
    delete_second_user,
)
from helper.sim_indexing import UNINDEXED, index_on_demand, indexing_statuses


async def _ready(w: LocalFsWorld, **kwargs: Any) -> None:
    for rel, content in TREE.items():
        w.write(rel, content)
    await w.create_connector(**kwargs)
    assert succeeded(await w.enable())


async def _files(w: LocalFsWorld) -> dict[str, str]:
    """Relative path -> record id of the live file records, for the paths now on disk."""
    live = {r["externalRecordId"]: r["id"] for r in await w.records()}
    on_disk = [p.relative_to(w.folder).as_posix() for p in w.folder.rglob("*") if p.is_file()]
    found = {rel: live[external_record_id(w.connector_id, rel)] for rel in on_disk
             if external_record_id(w.connector_id, rel) in live}
    return found


async def _refilter(w: LocalFsWorld, sync_values: dict[str, Any]) -> None:
    """Save new sync filters the way the app does (connector off), turn it on again and sync."""
    toggle = f"/api/v1/connectors/{w.connector_id}/toggle"
    await w._wait_idle()
    resp = w._owner("POST", toggle, json={"type": "sync"})
    assert resp.status_code < 300, f"disable: {resp.status_code} {resp.text[:300]}"
    resp = w._owner("PUT", f"/api/v1/connectors/{w.connector_id}/config/filters-sync",
                    json={"filters": {"sync": {"values": sync_values}}})
    assert resp.status_code < 300, f"saving filters: {resp.status_code} {resp.text[:300]}"
    assert succeeded(await w.enable())


def _extensions(operator: str, *values: str) -> dict[str, Any]:
    return {"file_extensions": {"operator": operator, "value": list(values), "type": "multiselect"}}


@pytest.mark.integration
@pytest.mark.local_fs_sim
@pytest.mark.asyncio(loop_scope="session")
class TestLocalFsSimGaps:

    async def test_tc_lfssim_par_001_nobody_but_the_owner(self, local_fs_world: LocalFsWorld) -> None:
        w = local_fs_world
        await _ready(w)
        await w.assert_matches("first sync")
        others: list[SecondUser] = []
        try:
            for _ in range(13):
                others.append(create_second_user(w.client))
            w.client._ensure_access_token()
            admin = SecondUser(user_id="", graph_id="", email="the admin", base_url=w.client.base_url,
                               token=w.client._headers()["Authorization"].split(" ", 1)[1],
                               timeout=w.client.timeout_seconds)
            people = [*others, w.other, admin]
            records = await _files(w)
            assert len(records) == len(TREE)
            for rel, record_id in records.items():
                assert record_access_status(w.owner, record_id) == 200, rel
                opened = {p.email: record_access_status(p, record_id) for p in people}
                wrong = {who: status for who, status in opened.items() if status not in NO_ACCESS_STATUSES}
                assert not wrong, f"{rel}: {wrong}"
        finally:
            for user in others:
                delete_second_user(w.client, user)

    async def test_tc_lfssim_sync_009_single_files(self, local_fs_world: LocalFsWorld) -> None:
        w = local_fs_world
        await _ready(w)
        before = await _files(w)
        w.move("readme.txt", "about.txt")
        w.move("reports/q1.pdf", "docs/q1.pdf")
        w.remove("docs/plan.md")
        assert succeeded(await w.sync())
        await w.assert_matches("after a rename, a move and a delete")
        after = await _files(w)
        assert after["about.txt"] == before["readme.txt"], "a renamed file got a new record"
        assert after["docs/q1.pdf"] == before["reports/q1.pdf"], "a moved file got a new record"
        w.write("docs/plan.md", TREE["docs/plan.md"])
        assert succeeded(await w.sync())
        await w.assert_matches("after the deleted file was created again")

    async def test_tc_lfssim_sync_010_full_sync_keeps_ids(self, local_fs_world: LocalFsWorld) -> None:
        w = local_fs_world
        await _ready(w)
        before = await _files(w)
        w.desktop.quit()
        w.write("late/unseen.txt", "written while the app was closed")
        w.launch_desktop()
        assert succeeded(await w.sync(full=True))
        await w.assert_matches("after a full sync")
        after = await _files(w)
        assert {rel: after[rel] for rel in before} == before, "a full sync changed record ids"

    async def test_tc_lfssim_filt_001_extensions_not_in(self, local_fs_world: LocalFsWorld) -> None:
        w = local_fs_world
        for rel, content in TREE.items():
            w.write(rel, content)
        w.filters = {"sync": {"values": _extensions("not_in", "pdf", "png")}}
        await w.create_connector()
        assert succeeded(await w.enable())
        assert set(await _files(w)) == {r for r in TREE if not r.endswith((".pdf", ".png"))}
        await _refilter(w, _extensions("not_in", "txt"))
        want = {r for r in TREE if not r.endswith(".txt")}
        assert set(await _files(w)) == want, "after the excluded extensions changed"
        live = {r["externalRecordId"] for r in await w.records()}
        assert external_record_id(w.connector_id, "readme.txt") not in live

    async def test_tc_lfssim_filt_002_modified_date(self, local_fs_world: LocalFsWorld) -> None:
        w = local_fs_world
        old = time.time() - 30 * 86400
        for rel, content in TREE.items():
            w.write(rel, content)
            if rel.startswith("reports/") or rel == "readme.txt":
                os.utime(w.path(rel), (old, old))
        cutoff = int((time.time() - 7 * 86400) * 1000)
        w.filters = {"sync": {"values": {"modified": {
            "operator": "is_after", "type": "datetime", "value": {"start": cutoff, "end": None}}}}}
        await w.create_connector()
        assert succeeded(await w.enable())
        want = {r for r in TREE if not (r.startswith("reports/") or r == "readme.txt")}
        assert set(await _files(w)) == want, "with a modified-after filter"
        await _refilter(w, {})
        assert set(await _files(w)) == set(TREE), "after the filter was cleared"

    async def test_tc_lfssim_filt_003_without_subfolders(self, local_fs_world: LocalFsWorld) -> None:
        w = local_fs_world
        for rel, content in TREE.items():
            w.write(rel, content)
        w.write("top.md", "also top level")
        # The scope is the desktop watcher's: started first, so create_connector starts it with the setting.
        w.launch_desktop()
        await w.create_connector(include_subfolders=False)
        assert succeeded(await w.enable())
        assert set(await _files(w)) == {"readme.txt", "top.md"}
        w.write("docs/new.txt", "in a subfolder")
        w.write("second.txt", "top level")
        assert succeeded(await w.sync())
        assert set(await _files(w)) == {"readme.txt", "top.md", "second.txt"}

    async def test_tc_lfssim_idx_001_manual_indexing(self, local_fs_world: LocalFsWorld) -> None:
        w = local_fs_world
        w.filters = {"indexing": {"values": {
            "enable_manual_sync": {"operator": "is", "type": "boolean", "value": True}}}}
        await _ready(w)
        w.write("later.txt", "added after the first sync")
        assert succeeded(await w.sync())
        await w.assert_matches("with manual indexing")
        rows = await indexing_statuses(w.graph, w.connector_id)
        files = await _files(w)
        statuses = {r["id"]: r["status"] for r in rows}
        wrong = {rel: statuses[i] for rel, i in files.items() if statuses[i] != UNINDEXED}
        assert not wrong, wrong
        await index_on_demand(w.owner, w.graph, w.connector_id, files["later.txt"])
