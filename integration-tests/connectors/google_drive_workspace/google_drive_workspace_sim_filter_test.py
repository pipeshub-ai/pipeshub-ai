# pyright: ignore-file

"""
Google Drive (Workspace) on the simulator: sync and indexing filters
===================================================================

Each sync-filter test syncs with a filter, compares every probed person with Google narrowed to what the filter
keeps, then changes the filter and compares again: newly excluded items leave everyone, newly included ones arrive.

  TC-GDSIM-FLT-001  file_extensions: only files of the chosen extensions (folders stay); switching to Google Docs
  TC-GDSIM-FLT-002  drive_ids: one shared drive (My Drives stay); switching to another drive
  TC-GDSIM-FLT-003  folder_ids: only a chosen folder's subtree
  TC-GDSIM-FLT-004  modified after a date, then created before a date (folders always pass, by design)
  TC-GDSIM-FLT-005  drive_ids keeps out items of excluded drives shared directly with someone [known bug: strict xfail]
  TC-GDSIM-IDX-001  Manual indexing: every record is synced but left AUTO_INDEX_OFF until indexed on demand
"""

import asyncio
import os
import time
from collections.abc import Callable, Iterable
from datetime import datetime

import pytest

from connectors.google_drive_workspace.drive_sim_world import (
    FOLDER,
    Difference,
    DriveWorld,
    Scope,
    succeeded,
    unreadable_discoverable_share,
)

GOOGLE_DOC = "application/vnd.google-apps.document"
NOT_INDEXED = "AUTO_INDEX_OFF"


def _ms(rfc3339: str) -> int:
    return int(datetime.fromisoformat(rfc3339).timestamp() * 1000)


def _all_meta(w: DriveWorld) -> dict[str, dict]:
    must, _, _ = w.oracle()
    readers = {i: e for e, ids in must.items() for i in ids}
    return w.meta(set(readers), readers)


def _between(times: Iterable[int]) -> int:
    """A whole second between the two middle distinct times: the product drops a bound's milliseconds, so a cut
    on an item's own time would decide that item by rounding."""
    t = sorted(set(times))
    k = len(t) // 2
    return (t[k - 1] + t[k]) // 2 // 1000 * 1000


def _date(op: str, ms: int) -> dict:
    start, end = (ms, None) if op == "is_after" else (None, ms)
    return {"operator": op, "type": "datetime", "value": {"start": start, "end": end}}


async def _check(w: DriveWorld, label: str, scope: Scope, extra: Callable[[Difference], bool] | None = None) -> None:
    known = unreadable_discoverable_share(w)
    await w.assert_matches_source(label, scope=scope, allow=lambda p: known(p) or bool(extra and extra(p)))


def _other_drive_shared_directly(w: DriveWorld, kept: str) -> Callable[[Difference], bool]:
    """STALE on an item of an excluded shared drive: the connector takes it in through a synced non-member's
    shared-with-me listing, where the DRIVE_IDS filter is not applied (TC-GDSIM-FLT-005)."""

    def allow(p: Difference) -> bool:
        meta = w._meta.get(p.item, {})
        if p.kind != "STALE" or not meta.get("driveId") or meta.get("driveId") == kept:
            return False
        via = set(w.sim.explain(p.person, [p.item]).get(p.item, {}).get("via") or [])
        return bool(via & {"user", "group", "nested-group"}) and "drive-member" not in via

    return allow


async def _drive_ids(w: DriveWorld, allow_known: bool) -> None:
    drives = sorted({m["driveId"] for m in _all_meta(w).values() if m.get("driveId")})
    assert len(drives) >= 2, f"the account has too few shared drives with content: {drives}"
    for i, drive in enumerate(drives[:2]):
        values = {"drive_ids": {"operator": "in", "type": "list", "value": [drive]}}
        if i == 0:
            assert succeeded(await w.start(filters=values))
        else:
            await w.set_filters(values)
            assert succeeded(await w.enable())
        await _check(w, f"with only shared drive {drive}", Scope(lambda m, d=drive: m.get("driveId") in (None, d)),
                     _other_drive_shared_directly(w, drive) if allow_known else None)


@pytest.mark.integration
@pytest.mark.google_drive_workspace_sim
@pytest.mark.asyncio(loop_scope="session")
class TestGoogleDriveSimFilters:

    async def test_tc_gdsim_flt_001_file_extensions(self, drive_world: DriveWorld) -> None:
        w = drive_world
        assert succeeded(await w.start(filters={"file_extensions": {"operator": "in", "type": "multiselect",
                                                                     "value": ["pdf"]}}))
        await _check(w, "with only .pdf files", Scope(lambda m: m.get("mimeType") == FOLDER
                                                      or m.get("fileExtension") == "pdf"))
        await w.set_filters({"file_extensions": {"operator": "in", "type": "multiselect", "value": [GOOGLE_DOC]}})
        assert succeeded(await w.enable())
        await _check(w, "after switching to Google Docs", Scope(lambda m: m.get("mimeType") in (FOLDER, GOOGLE_DOC)))

    async def test_tc_gdsim_flt_002_drive_ids(self, drive_world: DriveWorld) -> None:
        await _drive_ids(drive_world, allow_known=True)

    @pytest.mark.xfail(strict=True, reason=(
        "An item of a shared drive the DRIVE_IDS filter excludes still arrives through a synced non-member's "
        "shared-with-me listing (the filter is applied to drive listings only), and the drive's members see it"))
    async def test_tc_gdsim_flt_005_drive_ids_excludes_direct_shares(self, drive_world: DriveWorld) -> None:
        await _drive_ids(drive_world, allow_known=False)

    async def test_tc_gdsim_flt_003_folder_ids(self, drive_world: DriveWorld) -> None:
        w = drive_world
        meta = _all_meta(w)
        children: dict[str, set[str]] = {}
        for i, m in meta.items():
            for p in m.get("parents") or []:
                children.setdefault(p, set()).add(i)

        def subtree(root: str) -> set[str]:
            out, todo = set(), [root]
            while todo:
                for c in children.get(todo.pop(), ()):
                    if c not in out:
                        out.add(c)
                        todo.append(c)
            return out

        folders = sorted((i for i, m in meta.items() if m.get("mimeType") == FOLDER and not m.get("driveId")),
                         key=lambda i: -len(subtree(i)))
        root = folders[0]
        keep = subtree(root) | {root}
        assert succeeded(await w.start(filters={"folder_ids": {"operator": "in", "type": "list", "value": [root]}}))
        await _check(w, f"with only folder {root}", Scope(lambda m: m.get("id") in keep))

    async def test_tc_gdsim_flt_004_dates(self, drive_world: DriveWorld) -> None:
        w = drive_world
        cut = _between(_ms(m["modifiedTime"]) for m in _all_meta(w).values() if m.get("modifiedTime"))
        assert succeeded(await w.start(filters={"modified": _date("is_after", cut)}))
        await _check(w, "modified after the median", Scope(lambda m: m.get("mimeType") == FOLDER
                                                         or _ms(m.get("modifiedTime") or "1970-01-01T00:00:00Z") >= cut))
        ccut = _between(_ms(m["createdTime"]) for m in _all_meta(w).values() if m.get("createdTime"))
        await w.set_filters({"created": _date("is_before", ccut)})
        assert succeeded(await w.enable())
        await _check(w, "created before the median", Scope(lambda m: m.get("mimeType") == FOLDER
                                                        or _ms(m.get("createdTime") or "2999-01-01T00:00:00Z") <= ccut))

    async def test_tc_gdsim_idx_001_manual_indexing(self, drive_world: DriveWorld) -> None:
        w = drive_world
        assert succeeded(await w.start(manual_indexing=True))
        records = [r for r in await w.records() if r.get("recordType") == "FILE" and r.get("mimeType") != FOLDER]
        assert records, "nothing was synced"
        indexed = [r for r in records if r.get("indexingStatus") != NOT_INDEXED]
        assert not indexed, f"{len(indexed)} record(s) were indexed with manual indexing on: {indexed[:5]}"
        # Indexed on demand by the admin, so one of the records the admin may open.
        admin_sees = w.kh_listing(w.people[os.getenv("PIPESHUB_TEST_USER_EMAIL", "").lower()])
        target = next(r for r in records if r["id"] in admin_sees)
        w.client.reindex_record(target["id"])
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            status = next(r for r in await w.records() if r["id"] == target["id"]).get("indexingStatus")
            if status != NOT_INDEXED:
                break
            await asyncio.sleep(5)
        assert status != NOT_INDEXED, "a record indexed on demand stayed AUTO_INDEX_OFF"
        still = [r for r in await w.records() if r["id"] != target["id"] and r.get("indexingStatus") not in (NOT_INDEXED, None)
                 and r.get("mimeType") != FOLDER]
        assert not still, f"indexing one record indexed others: {still[:5]}"
