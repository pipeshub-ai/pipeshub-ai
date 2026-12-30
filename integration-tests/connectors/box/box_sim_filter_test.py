# pyright: ignore-file

"""
Box on the simulator – sync filters and indexing settings
=========================================================

Every sync filter the Box connector offers, In and Not in, and a change of each: only the items the filters keep have
live records, and the people who may read them still open exactly those (sim_world.py; ``in_scope`` is the filter's
rule over the oracle's items).

  TC-BOXSIM-FLT-001  Folders In [Docs] keeps Docs and what is in it; changed to Not in [Docs], Docs goes and the
                     rest comes back
  TC-BOXSIM-FLT-002  Owners In [dan] (by login), then Not in [dan] (by Box id)
  TC-BOXSIM-FLT-003  File extensions In [txt, md]; changed to Not in [txt]
  TC-BOXSIM-FLT-004  Created after a date keeps only newer files; Modified before a date keeps only older files
  TC-BOXSIM-FLT-005  A narrowed filter deletes the records it newly leaves out (strict xfail: they are kept, unlinked)
  TC-BOXSIM-IDX-001  Manual indexing: records are synced but not indexed until one is indexed on demand
  TC-BOXSIM-IDX-002  Automatic indexing: records are queued for indexing; switched to manual, a new file waits
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime
from typing import Any

import pytest
import requests
from connectors.box.box_sim_access_test import is_external_denial
from connectors.box.sim_instances import base_enterprise
from connectors.box.sim_world import (
    NOT_INDEXED,
    BoxWorld,
    date_filter,
    is_orphan,
    list_filter,
    succeeded,
)

INDEX_WAIT_SEC = 180
UNLINKED_KEPT = ("a sync filter change leaves the records of newly excluded items in the graph: the full sync takes "
                 "their grants off (app/services/graph_db/common/full_sync_unlink.py, unlink_missed) but deletes none")


def kept_unlinked(problem: dict[str, Any]) -> bool:
    """Known: the full sync after a filter change keeps what it newly leaves out, with no grants (UNLINKED_KEPT);
    TC-BOXSIM-FLT-005 holds that one to account."""
    return is_external_denial(problem) or is_orphan(problem)


def ancestry(w: BoxWorld) -> dict[str, list[str]]:
    """Each item's ids from itself up to its top folder."""
    parents = {i["id"]: i["parent"] for i in w.sim.expected()["items"]}
    chains: dict[str, list[str]] = {}
    for item_id in parents:
        chain, cur = [], item_id
        while cur:
            chain.append(cur)
            cur = parents.get(cur)
        chains[item_id] = chain
    return chains


def ms(iso: str) -> int:
    return int(datetime.fromisoformat(iso).timestamp() * 1000)


@pytest.mark.integration
@pytest.mark.box_sim
@pytest.mark.asyncio(loop_scope="session")
class TestBoxSimFilters:

    async def test_tc_boxsim_flt_001_folder_filter(self, box_world: BoxWorld) -> None:
        w = box_world
        await w.start(base_enterprise(), enable=False)
        docs = w.key("docs")
        w.set_filters({"folder_ids": list_filter([docs])})
        assert succeeded(await w.enable())
        chains = ancestry(w)
        await w.assert_matches_source("Folders In [Docs]", lambda i: docs in chains[i["id"]], allow=is_external_denial)
        assert succeeded(await w.change_filters({"folder_ids": list_filter([docs], "not_in")}))
        await w.assert_matches_source("Folders Not in [Docs]", lambda i: docs not in chains[i["id"]],
                                      allow=is_external_denial)

    async def test_tc_boxsim_flt_002_owner_filter(self, box_world: BoxWorld) -> None:
        w = box_world
        await w.start(base_enterprise(), enable=False)
        dan = w.key("dan")
        w.set_filters({"owner_ids": list_filter([w.login_of("dan")])})
        assert succeeded(await w.enable())
        await w.assert_matches_source("Owners In [dan]", lambda i: i["owner"] == dan, allow=is_external_denial)
        assert succeeded(await w.change_filters({"owner_ids": list_filter([dan], "not_in")}))
        await w.assert_matches_source("Owners Not in [dan]", lambda i: i["owner"] != dan, allow=is_external_denial)

    async def test_tc_boxsim_flt_003_extension_filter(self, box_world: BoxWorld) -> None:
        w = box_world

        def ext(item: dict[str, Any]) -> str | None:
            return item["name"].rsplit(".", 1)[-1].lower() if "." in item["name"] else None

        assert succeeded(await w.start(base_enterprise(),
                                       sync_filters={"file_extensions": {"operator": "in", "type": "multiselect",
                                                                         "value": ["txt", "md"]}}))
        await w.assert_matches_source("Extensions In [txt, md]",
                                      lambda i: i["type"] == "folder" or ext(i) in ("txt", "md"),
                                      allow=is_external_denial)
        assert succeeded(await w.change_filters({"file_extensions": {"operator": "not_in", "type": "multiselect",
                                                                     "value": ["txt"]}}))
        await w.assert_matches_source("Extensions Not in [txt]", lambda i: i["type"] == "folder" or ext(i) != "txt",
                                      allow=kept_unlinked)

    async def test_tc_boxsim_flt_004_date_filters(self, box_world: BoxWorld) -> None:
        w = box_world
        await w.start(base_enterprise(), enable=False)
        # Files made after the load are newer than every file of the enterprise; plan.txt, edited after it, is the
        # one file modified late.
        w.ops({"op": "add_file", "key": "late1", "parent": "docs", "name": "late1.txt"},
              {"op": "add_file", "key": "late2", "parent": "pub", "name": "late2.txt"},
              {"op": "edit", "item": "plan"})
        cutoff = ms(w.sim.item_info(w.key("late1"))["created_at"]) - 500
        info = {i["id"]: w.sim.item_info(i["id"]) for i in w.sim.expected()["items"]
                if i["type"] == "file" and not i["trashed"]}
        created = {i: ms(x["created_at"]) for i, x in info.items()}
        modified = {i: ms(x["modified_at"]) for i, x in info.items()}
        w.set_filters({"created": date_filter(after_ms=cutoff)})
        assert succeeded(await w.enable())
        await w.assert_matches_source("Created after the cutoff",
                                      lambda i: i["type"] == "folder" or created.get(i["id"], 0) >= cutoff,
                                      allow=is_external_denial)
        assert succeeded(await w.change_filters({"modified": date_filter(before_ms=cutoff)}))
        await w.assert_matches_source("Modified before the cutoff",
                                      lambda i: i["type"] == "folder" or modified.get(i["id"], 0) <= cutoff,
                                      allow=kept_unlinked)

    @pytest.mark.xfail(strict=True, reason=UNLINKED_KEPT)
    async def test_tc_boxsim_flt_005_narrowed_filter_deletes_records(self, box_world: BoxWorld) -> None:
        w = box_world
        assert succeeded(await w.start(base_enterprise()))
        assert succeeded(await w.change_filters({"file_extensions": {"operator": "not_in", "type": "multiselect",
                                                                     "value": ["txt"]}}))
        await w.assert_matches_source("Extensions narrowed to Not in [txt]",
                                      lambda i: i["type"] == "folder" or not i["name"].lower().endswith(".txt"),
                                      allow=is_external_denial)


@pytest.mark.integration
@pytest.mark.box_sim
@pytest.mark.asyncio(loop_scope="session")
class TestBoxSimIndexing:

    async def test_tc_boxsim_idx_001_manual_indexing(self, box_world: BoxWorld) -> None:
        w = box_world
        assert succeeded(await w.start(base_enterprise(), manual_indexing=True))
        records = await w.records()
        assert records and {r["indexingStatus"] for r in records} == {NOT_INDEXED}, (
            f"with manual indexing every record waits: {sorted({r['indexingStatus'] for r in records})}")
        one = await w.record_of("plan")
        # As the owner: the org admin is no Box user, so it may not open (or index) the record.
        alice = w.probed[w.login_of("alice")]
        resp = await asyncio.to_thread(requests.post, f"{alice.base_url}{w.client._reindex_record_path(one['id'])}",
                                       headers=alice.headers, timeout=alice.timeout)
        assert resp.status_code < 300, f"indexing plan.txt on demand: HTTP {resp.status_code} {resp.text[:300]}"
        deadline = time.monotonic() + INDEX_WAIT_SEC
        while (await w.record_of("plan"))["indexingStatus"] == NOT_INDEXED:
            assert time.monotonic() < deadline, "indexing plan.txt on demand never started"
            await asyncio.sleep(5)
        others = [r for r in await w.records() if r["id"] != one["id"]]
        assert {r["indexingStatus"] for r in others} == {NOT_INDEXED}, "indexing one record on demand indexed others"

    async def test_tc_boxsim_idx_002_automatic_then_manual(self, box_world: BoxWorld) -> None:
        w = box_world
        assert succeeded(await w.start(base_enterprise(), manual_indexing=False))
        files = [r for r in await w.records() if r["externalRecordId"] in
                 {i["id"] for i in w.sim.expected()["items"] if i["type"] == "file"}]
        assert files and not [r for r in files if r["indexingStatus"] == NOT_INDEXED], (
            "with automatic indexing no file should wait for manual indexing")
        await w.disable()
        w.set_filters(manual_indexing=True)
        w.ops({"op": "add_file", "key": "waits", "parent": "docs", "name": "waits.txt"})
        assert succeeded(await w._run(lambda: w.client.toggle_sync(w.connector_id, enable=True)))
        waits = await w.record_of("waits")
        assert waits is not None, "the new file was not synced"
        assert waits["indexingStatus"] == NOT_INDEXED, f"a file synced under manual indexing is {waits['indexingStatus']}"
