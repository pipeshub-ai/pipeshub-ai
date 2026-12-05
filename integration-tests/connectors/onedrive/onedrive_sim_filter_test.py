# pyright: ignore-file

"""
OneDrive on the Microsoft Graph simulator: sync filters and indexing settings
=============================================================================

  TC-ODSIM-FLT-001  file_extensions: In keeps only files of those extensions (folders stay); switched to Not in, the
                    excluded files leave and the others arrive, for every person
  TC-ODSIM-FLT-002  modified: only files modified after a moment; switched to created before another, the scope
                    follows (folders always stay)
  TC-ODSIM-IDX-001  Manual indexing: records are synced but not indexed until one is indexed on demand
  TC-ODSIM-IDX-002  Index Shared Items off: shared files are synced but not indexed; files nobody else may open are
"""

import asyncio
import time
from collections import Counter
from typing import Any

import pytest
import requests

from connectors.onedrive.graph_sim_world import (
    NOT_INDEXED,
    GraphWorld,
    Scope,
    date_filter,
    iso_ms,
    onedrive_known,
    succeeded,
)

INDEX_WAIT_SEC = 300


def _ext(item: dict[str, Any]) -> str | None:
    name = item.get("name", "")
    return name.rsplit(".", 1)[-1].lower() if "." in name else None


def _is_file(item: dict[str, Any]) -> bool:
    return "file" in item


def _cut(times: list[int]) -> int:
    """A whole second between the two middle distinct times (the product drops a bound's milliseconds)."""
    t = sorted(set(times))
    k = len(t) // 2
    return (t[k - 1] + t[k]) // 2 // 1000 * 1000


@pytest.mark.integration
@pytest.mark.onedrive_sim
@pytest.mark.asyncio(loop_scope="session")
class TestOneDriveSimFilters:

    async def test_tc_odsim_flt_001_file_extensions(self, onedrive_sim_world: GraphWorld) -> None:
        w = onedrive_sim_world
        meta = w.oracle().meta
        common = [e for e, _ in Counter(_ext(m) for m in meta.values() if _is_file(m) and _ext(m)).most_common(3)]
        assert len(common) >= 2, f"too few extensions to filter on: {common}"
        keep_in, drop = common[:2], common[0]
        assert succeeded(await w.start(filters={"file_extensions": {"operator": "in", "type": "multiselect",
                                                                    "value": keep_in}}))
        await w.assert_matches_source(f"Extensions In {keep_in}",
                                      Scope(lambda m: not _is_file(m) or _ext(m) in keep_in), allow=onedrive_known(w))
        await w.set_filters({"file_extensions": {"operator": "not_in", "type": "multiselect", "value": [drop]}})
        assert succeeded(await w.enable())
        await w.assert_matches_source(f"Extensions Not in [{drop}]",
                                      Scope(lambda m: not _is_file(m) or _ext(m) != drop), allow=onedrive_known(w))

    async def test_tc_odsim_flt_002_dates(self, onedrive_sim_world: GraphWorld) -> None:
        w = onedrive_sim_world
        files = [m for m in w.oracle().meta.values() if _is_file(m)]
        mod = _cut([iso_ms(m["lastModifiedDateTime"]) for m in files])
        assert succeeded(await w.start(filters=date_filter("modified", after_ms=mod)))
        await w.assert_matches_source("modified after the middle file",
                                      Scope(lambda m: not _is_file(m) or iso_ms(m["lastModifiedDateTime"]) >= mod), allow=onedrive_known(w))
        made = _cut([iso_ms(m["createdDateTime"]) for m in files])
        await w.set_filters(date_filter("created", before_ms=made))
        assert succeeded(await w.enable())
        await w.assert_matches_source("created before the middle file",
                                      Scope(lambda m: not _is_file(m) or iso_ms(m["createdDateTime"]) <= made), allow=onedrive_known(w))


@pytest.mark.integration
@pytest.mark.onedrive_sim
@pytest.mark.asyncio(loop_scope="session")
class TestOneDriveSimIndexing:

    async def test_tc_odsim_idx_001_manual_indexing(self, onedrive_sim_world: GraphWorld) -> None:
        w = onedrive_sim_world
        assert succeeded(await w.start(manual_indexing=True))
        records = [r for r in await w.records() if r["recordName"] and "." in r["recordName"]]
        assert records and {r["indexingStatus"] for r in records} == {NOT_INDEXED}, (
            f"with manual indexing every file waits: {Counter(r['indexingStatus'] for r in records)}")
        # As the file's owner (a reader may not index it; the org admin need not be in the organisation).
        owners = w.synced_people()
        email, one = next((e, r) for e in sorted(set(w.people) & set(owners)) if owners[e]["active"]
                          for own in [w.sim.drive_items(owners[e]["oid"])] for r in records if r["externalRecordId"] in own)
        user = w.people[email]
        resp = await asyncio.to_thread(requests.post, f"{user.base_url}{w.client._reindex_record_path(one['id'])}",
                                       headers=user.headers, timeout=60)
        assert resp.status_code < 300, f"indexing {one['recordName']} on demand: HTTP {resp.status_code} {resp.text[:300]}"
        deadline = time.monotonic() + INDEX_WAIT_SEC
        while next(r for r in await w.records() if r["id"] == one["id"])["indexingStatus"] == NOT_INDEXED:
            assert time.monotonic() < deadline, f"indexing {one['recordName']} on demand never started"
            await asyncio.sleep(10)
        others = [r for r in await w.records() if r["id"] != one["id"] and r["id"] in {x["id"] for x in records}]
        assert {r["indexingStatus"] for r in others} == {NOT_INDEXED}, "indexing one record on demand indexed others"

    async def test_tc_odsim_idx_002_shared_items_not_indexed(self, onedrive_sim_world: GraphWorld) -> None:
        w = onedrive_sim_world
        assert succeeded(await w.start(manual_indexing=False,
                                       indexing={"shared": {"operator": "is", "type": "boolean", "value": False}}))
        o = w.oracle()
        records = [r for r in await w.records() if r["recordName"] and _is_file(o.meta.get(r["externalRecordId"], {}))]
        # A file is shared when someone but its owner may open it (Graph's `shared` facet).
        shared = {r["id"] for r in records if "shared" in o.meta[r["externalRecordId"]]}
        assert shared and len(shared) < len(records), f"{len(shared)} of {len(records)} files are shared"
        status = {r["id"]: r["indexingStatus"] for r in records}
        assert all(status[i] == NOT_INDEXED for i in shared), (
            f"shared files indexed with Index Shared Items off: {Counter(status[i] for i in shared)}")
        private = [i for i in status if i not in shared]
        assert not [i for i in private if status[i] == NOT_INDEXED], (
            f"files nobody else may open wait for manual indexing: {Counter(status[i] for i in private)}")
