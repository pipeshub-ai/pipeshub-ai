# pyright: ignore-file

"""
S3 on the simulator – sync filters and indexing settings
========================================================

Every sync filter the S3 connector offers, In and Not in, and a change of each: only the objects the filters keep
(and the folders their keys imply) have live records, and the people given the connector open exactly those
(sim_world.py; ``in_scope(bucket, key)`` is the filter's rule).

  TC-S3SIM-FLT-001  Bucket Names In [docs, data]; changed to Not in [docs]: docs goes, media comes
  TC-S3SIM-FLT-002  Folders In [reports/2026]; changed to Not in [reports/2026, images]
  TC-S3SIM-FLT-003  File Extensions In [pdf, md]; changed to Not in [txt]
  TC-S3SIM-FLT-004  Modified after a cutoff keeps the newer objects; changed to before it, the older ones
  TC-S3SIM-IDX-001  Manual indexing: records are synced but not indexed until one is indexed on demand
  TC-S3SIM-IDX-002  Automatic indexing: records are queued for indexing; switched to manual, a new object waits
"""

from __future__ import annotations

import asyncio
import time

import pytest
from connectors.s3.sim_world import (
    NOT_INDEXED,
    S3World,
    base_layout,
    date_filter,
    list_filter,
    multiselect,
    succeeded,
)

INDEX_WAIT_SEC = 180


def ext_of(key: str) -> str | None:
    name = key.rsplit("/", 1)[-1]
    return name.rsplit(".", 1)[-1].lower() if "." in name else None


@pytest.mark.integration
@pytest.mark.s3_sim
@pytest.mark.asyncio(loop_scope="session")
class TestS3SimFilters:

    async def test_tc_s3sim_flt_001_bucket_filter(self, s3_world: S3World) -> None:
        w = s3_world
        await w.start(base_layout(), enable=False)
        docs, data = w.b("docs"), w.b("data")
        w.set_filters({"buckets": multiselect([docs, data])})
        assert succeeded(await w.enable())
        await w.assert_matches_source("Buckets In [docs, data]", lambda b, k: b in (docs, data))
        assert succeeded(await w.change_filters({"buckets": multiselect([docs], "not_in")}))
        await w.assert_matches_source("Buckets Not in [docs]", lambda b, k: b != docs)

    async def test_tc_s3sim_flt_002_folder_filter(self, s3_world: S3World) -> None:
        w = s3_world
        assert succeeded(await w.start(base_layout(), sync_filters={"folder_paths": list_filter(["reports/2026"])}))
        await w.assert_matches_source("Folders In [reports/2026]", lambda b, k: k.startswith("reports/2026/"))
        assert succeeded(await w.change_filters({"folder_paths": list_filter(["reports/2026", "images"], "not_in")}))
        await w.assert_matches_source("Folders Not in [reports/2026, images]",
                                      lambda b, k: not k.startswith(("reports/2026/", "images/")))

    async def test_tc_s3sim_flt_003_extension_filter(self, s3_world: S3World) -> None:
        w = s3_world
        assert succeeded(await w.start(base_layout(), sync_filters={"file_extensions": multiselect(["pdf", "md"])}))
        await w.assert_matches_source("Extensions In [pdf, md]", lambda b, k: ext_of(k) in ("pdf", "md"))
        assert succeeded(await w.change_filters({"file_extensions": multiselect(["txt"], "not_in")}))
        await w.assert_matches_source("Extensions Not in [txt]", lambda b, k: ext_of(k) != "txt")

    async def test_tc_s3sim_flt_004_modified_date_filter(self, s3_world: S3World) -> None:
        w = s3_world
        await w.start(base_layout(), enable=False)
        old = int(time.time() * 1000) - 400 * 86_400_000
        # guides/ and raw/ were last written over a year ago; everything else now.
        w.date("docs", old, prefix="guides/")
        w.date("data", old, prefix="raw/")
        cutoff = old + 30 * 86_400_000

        def is_old(bucket: str, key: str) -> bool:
            return (bucket == w.b("docs") and key.startswith("guides/")) or (bucket == w.b("data") and key.startswith("raw/"))

        w.set_filters({"modified": date_filter(after_ms=cutoff)})
        assert succeeded(await w.enable())
        await w.assert_matches_source("Modified after the cutoff", lambda b, k: not is_old(b, k))
        assert succeeded(await w.change_filters({"modified": date_filter(before_ms=cutoff)}))
        await w.assert_matches_source("Modified before the cutoff", is_old)


@pytest.mark.integration
@pytest.mark.s3_sim
@pytest.mark.asyncio(loop_scope="session")
class TestS3SimIndexing:

    async def test_tc_s3sim_idx_001_manual_indexing(self, s3_world: S3World) -> None:
        w = s3_world
        assert succeeded(await w.start(base_layout(), manual_indexing=True))
        files = [r for r in await w.records() if "." in r["externalRecordId"].rsplit("/", 1)[-1]]
        assert files and {r["indexingStatus"] for r in files} == {NOT_INDEXED}, (
            f"with manual indexing every file waits: {sorted({str(r['indexingStatus']) for r in files})}")
        one = await w.record_of("docs", "guides/setup.md")
        resp = w.client.request("POST", w.client._reindex_record_path(one["id"]))
        assert resp.status_code < 300, f"indexing setup.md on demand: HTTP {resp.status_code} {resp.text[:300]}"
        deadline = time.monotonic() + INDEX_WAIT_SEC
        while (await w.record_of("docs", "guides/setup.md"))["indexingStatus"] == NOT_INDEXED:
            assert time.monotonic() < deadline, "indexing setup.md on demand never started"
            await asyncio.sleep(5)
        file_ids = {r["id"] for r in files} - {one["id"]}
        others = [r for r in await w.records() if r["id"] in file_ids]
        assert {r["indexingStatus"] for r in others} <= {NOT_INDEXED}, "indexing one record on demand indexed others"

    async def test_tc_s3sim_idx_002_automatic_then_manual(self, s3_world: S3World) -> None:
        w = s3_world
        assert succeeded(await w.start(base_layout(), manual_indexing=False))
        files = [r for r in await w.records() if "." in r["externalRecordId"].rsplit("/", 1)[-1]]
        assert files and not [r for r in files if r["indexingStatus"] == NOT_INDEXED], (
            "with automatic indexing no file should wait for manual indexing")
        await w.disable()
        w.set_filters(manual_indexing=True)
        w.put("docs", "guides/waits.md")
        assert succeeded(await w.enable())
        waits = await w.record_of("docs", "guides/waits.md")
        assert waits is not None, "the new object was not synced"
        assert waits["indexingStatus"] == NOT_INDEXED, f"an object synced under manual indexing is {waits['indexingStatus']}"
