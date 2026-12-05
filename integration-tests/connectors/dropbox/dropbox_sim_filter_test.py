# pyright: ignore-file

"""
Dropbox on the simulator – sync filters and indexing settings
=============================================================

Every sync filter the Dropbox connector offers (file extensions, modified date, created date; it has no folder
filter), In and Not in, and a change of each: only the items the filters keep have live records, and the people who
may read them still open exactly those (sim_world.py; ``in_scope`` is the filter's rule over the oracle's items).
Folders are never filtered out (connector.py, _pass_extension_filter and _pass_date_filters).

  TC-DBXSIM-FLT-001  File extensions In [txt, md]; changed to Not in [txt]: newly left-out files go, others come back
  TC-DBXSIM-FLT-002  Modified after a cutoff keeps the newer files; changed to created before it, only the old ones
  TC-DBXSIM-FLT-003  A file renamed across the extension filter, and a filter cleared
  TC-DBXSIM-IDX-001  Manual indexing: records are synced but not indexed until one is indexed on demand
  TC-DBXSIM-IDX-002  Automatic indexing, then manual: a new file waits
  TC-DBXSIM-IDX-003  "Index Shared Items" off: shared items are synced but not indexed; the rest are
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest
import requests
from connectors.dropbox.sim_instances import filter_team
from connectors.dropbox.sim_world import (
    NOT_INDEXED,
    DropboxWorld,
    date_filter,
    extension_filter,
    long_case,
    succeeded,
)

INDEX_WAIT_SEC = 180
DAY_MS = 86_400_000
# Keys of filter_team's files modified 40 days ago; each was also created then or earlier (report and old-spec 60
# days ago, sheet 40: the simulator's created date defaults to the modified one).
OLD = {"report", "sheet", "old-spec"}


def ext(item: dict[str, Any]) -> str | None:
    return item["name"].rsplit(".", 1)[-1].lower() if "." in item["name"] else None


@pytest.mark.integration
@pytest.mark.dropbox_sim
@pytest.mark.asyncio(loop_scope="session")
class TestDropboxSimFilters:

    async def test_tc_dbxsim_flt_001_extension_filter(self, dropbox_world: DropboxWorld) -> None:
        w = dropbox_world
        assert succeeded(await w.start(filter_team(), sync_filters=extension_filter(["txt", "md"])))
        await w.assert_matches_source("Extensions In [txt, md]", lambda i: i["folder"] or ext(i) in ("txt", "md"))
        assert succeeded(await w.change_filters(extension_filter(["txt"], "not_in")))
        await w.assert_matches_source("Extensions Not in [txt]", lambda i: i["folder"] or ext(i) != "txt")

    @long_case
    async def test_tc_dbxsim_flt_002_date_filters(self, dropbox_world: DropboxWorld) -> None:
        w = dropbox_world
        await w.start(filter_team(), enable=False)
        cutoff = w.sim.expected()["now_ms"] - 20 * DAY_MS
        w.set_filters(date_filter("modified", after_ms=cutoff))
        assert succeeded(await w.enable())
        await w.assert_matches_source("Modified after the cutoff", lambda i: i["folder"] or i["key"] not in OLD)
        assert succeeded(await w.change_filters(date_filter("created", before_ms=cutoff)))
        await w.assert_matches_source("Created before the cutoff", lambda i: i["folder"] or i["key"] in OLD)

    @long_case
    async def test_tc_dbxsim_flt_003_renamed_across_filter_and_cleared(self, dropbox_world: DropboxWorld) -> None:
        w = dropbox_world
        assert succeeded(await w.start(filter_team(), sync_filters=extension_filter(["md"])))
        w.ops({"op": "rename", "item": "notes", "name": "notes.md"}, {"op": "rename", "item": "q3", "name": "q3.txt"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after notes.txt became .md and q3.md became .txt",
                                      lambda i: i["folder"] or ext(i) == "md")
        assert succeeded(await w.change_filters({}))
        await w.assert_matches_source("after the filter was cleared")


@pytest.mark.integration
@pytest.mark.dropbox_sim
@pytest.mark.asyncio(loop_scope="session")
class TestDropboxSimIndexing:

    async def _index_on_demand(self, w: DropboxWorld, key: str, as_key: str) -> None:
        record = await w.record_of(key)
        user = w.probed[w.email(as_key)]
        resp = await asyncio.to_thread(requests.post, f"{user.base_url}{w.client._reindex_record_path(record['id'])}",
                                       headers=user.headers, timeout=user.timeout)
        assert resp.status_code < 300, f"indexing {key} on demand: HTTP {resp.status_code} {resp.text[:300]}"
        deadline = time.monotonic() + INDEX_WAIT_SEC
        while (await w.record_of(key))["indexingStatus"] == NOT_INDEXED:
            assert time.monotonic() < deadline, f"indexing {key} on demand never started"
            await asyncio.sleep(5)

    async def test_tc_dbxsim_idx_001_manual_indexing(self, dropbox_world: DropboxWorld) -> None:
        w = dropbox_world
        assert succeeded(await w.start(filter_team(), manual_indexing=True))
        records = await w.records()
        assert records and {r["indexingStatus"] for r in records} == {NOT_INDEXED}, (
            f"with manual indexing every record waits: {sorted({r['indexingStatus'] for r in records})}")
        await self._index_on_demand(w, "q3", "alice")
        one = (await w.record_of("q3"))["id"]
        others = [r for r in await w.records() if r["id"] != one]
        assert {r["indexingStatus"] for r in others} == {NOT_INDEXED}, "indexing one record on demand indexed others"

    @long_case
    async def test_tc_dbxsim_idx_002_automatic_then_manual(self, dropbox_world: DropboxWorld) -> None:
        w = dropbox_world
        assert succeeded(await w.start(filter_team(), manual_indexing=False))
        files = {i["id"] for i in w.sim.expected()["items"] if not i["folder"] and i["readers"]}
        waiting = [r["recordName"] for r in await w.records()
                   if r["externalRecordId"] in files and r["indexingStatus"] == NOT_INDEXED]
        assert not waiting, f"with automatic indexing no file should wait for manual indexing: {waiting}"
        await w.disable()
        w.set_filters(manual_indexing=True)
        w.ops({"op": "add_file", "key": "waits", "in": "projects", "name": "waits.txt"})
        assert succeeded(await w._run(lambda: w.client.toggle_sync(w.connector_id, enable=True)))
        waits = await w.record_of("waits")
        assert waits is not None, "the new file was not synced"
        assert waits["indexingStatus"] == NOT_INDEXED, f"a file synced under manual indexing is {waits['indexingStatus']}"

    @long_case
    async def test_tc_dbxsim_idx_003_shared_items_not_indexed(self, dropbox_world: DropboxWorld) -> None:
        w = dropbox_world
        shared_off = {"shared": {"operator": "is", "type": "boolean", "value": False}}
        await w.start(filter_team(), enable=False)
        w.set_filters(manual_indexing=False, indexing=shared_off)
        assert succeeded(await w.enable())
        items = {i["id"]: i for i in w.sim.expected()["items"] if not i["folder"] and i["readers"]}
        status = {items[r["externalRecordId"]]["key"]: r["indexingStatus"] for r in await w.records()
                  if r["externalRecordId"] in items}
        # notes.txt is shared on its own; spec.md sits in a team folder, logo.png in a shared folder.
        shared = {"notes", "todo", "spec", "logo", "palette", "draft"}
        private = {"q3", "olga-file", "ned-file", "readme"}
        assert {k: status[k] for k in shared} == dict.fromkeys(shared, NOT_INDEXED), (
            f"shared items were queued for indexing with Index Shared Items off: {status}")
        assert not [k for k in private if status[k] == NOT_INDEXED], f"private files were not queued: {status}"
        await w.assert_matches_source("with Index Shared Items off")
