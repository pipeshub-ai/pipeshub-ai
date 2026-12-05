# pyright: ignore-file

"""
S3 on the simulator – what reaches PipesHub, and when
=====================================================

S3 has no change feed the connector reads: each run lists the buckets, processes what changed since the last run
(by LastModified), finds moves by ETag, and removes the records of keys a complete listing no longer has. After each
run the graph and every probed person's access must match the simulator's oracle (sim_world.py).

  TC-S3SIM-SYNC-001  Added, overwritten, deleted, renamed and moved objects (a rename is a copy and a delete): one
                     incremental sync; an overwrite and a rename keep their record
  TC-S3SIM-SYNC-002  A versioned bucket: a new version keeps the record, a delete marker removes it, deleting the
                     delete marker brings the object (and a record) back
  TC-S3SIM-SYNC-003  An object whose LastModified is older than the last sync (a multipart upload started before
                     it) is still picked up by the next incremental sync
  TC-S3SIM-SYNC-004  A full resync keeps every record id, picks up an object it never saw, and drops deleted ones
  TC-S3SIM-SYNC-005  Many buckets and prefixes: a new bucket is picked up by an incremental sync; a deleted bucket's
                     records go after two runs (one NoSuchBucket could come from a store restarted without its data)
"""

import time

import pytest
from connectors.s3.sim_world import S3World, base_layout, succeeded


def now_ms() -> int:
    return int(time.time() * 1000)


@pytest.mark.integration
@pytest.mark.s3_sim
@pytest.mark.asyncio(loop_scope="session")
class TestS3SimSync:

    async def test_tc_s3sim_sync_001_add_overwrite_delete_rename(self, s3_world: S3World) -> None:
        w = s3_world
        assert succeeded(await w.start(base_layout()))
        before = await w.ids()
        docs, data = w.b("docs"), w.b("data")
        w.put("docs", "guides/new-page.md")
        w.put("data", "exports/new.csv")
        w.put("docs", "readme.md", b"readme, second edition")
        w.delete("docs", "notes.txt")
        w.delete("data", "raw/2026/02/events.json")
        w.rename("docs", "guides/faq.txt", "guides/faq-renamed.txt")
        w.rename("docs", "reports/2025/q4.pdf", "archive/2025/q4.pdf")
        assert succeeded(await w.sync())
        await w.assert_matches_source("after adds, an overwrite, deletes, a rename and a move")
        after = await w.ids()
        assert after[f"{docs}/readme.md"] == before[f"{docs}/readme.md"], "an overwrite made a new record"
        assert after[f"{docs}/guides/faq-renamed.txt"] == before[f"{docs}/guides/faq.txt"], "a rename made a new record"
        assert after[f"{docs}/archive/2025/q4.pdf"] == before[f"{docs}/reports/2025/q4.pdf"], "a move made a new record"
        assert f"{data}/exports/new.csv" not in before and f"{data}/exports/new.csv" in after
        resp = w.stream(after[f"{docs}/readme.md"])
        assert resp.status_code == 200 and resp.content == b"readme, second edition", (
            f"the overwritten object streams its old bytes: HTTP {resp.status_code} {resp.content[:100]!r}")

    async def test_tc_s3sim_sync_002_versions_and_delete_markers(self, s3_world: S3World) -> None:
        w = s3_world
        assert succeeded(await w.start(base_layout(), versioned=["docs"]))
        before = await w.ids()
        docs = w.b("docs")
        w.put("docs", "readme.md", b"version two")
        marker = w.delete("docs", "notes.txt")
        assert marker.get("DeleteMarker"), f"a delete in a versioned bucket made no delete marker: {marker}"
        assert succeeded(await w.sync())
        await w.assert_matches_source("after a new version and a delete marker")
        after = await w.ids()
        assert after[f"{docs}/readme.md"] == before[f"{docs}/readme.md"], "a new version made a new record"
        assert f"{docs}/notes.txt" not in after, "an object behind a delete marker is still stored"
        # Deleting the delete marker restores the previous version: the object is listed again, with its old date.
        w.delete("docs", "notes.txt", version_id=marker["VersionId"])
        assert succeeded(await w.sync())
        await w.assert_matches_source("after the delete marker was removed")
        resp = w.stream((await w.ids())[f"{docs}/notes.txt"])
        assert resp.status_code == 200 and resp.content.startswith(f"{docs}/notes.txt".encode()), (
            f"the restored object: HTTP {resp.status_code} {resp.content[:100]!r}")

    async def test_tc_s3sim_sync_003_late_dated_object(self, s3_world: S3World) -> None:
        w = s3_world
        assert succeeded(await w.start(base_layout()))
        started = now_ms()
        w.put("data", "raw/2026/03/late.json")
        w.date("data", started - 3_600_000, key="raw/2026/03/late.json")
        assert succeeded(await w.sync())
        assert await w.record_of("data", "raw/2026/03/late.json") is not None, (
            "an object dated before the last sync was never picked up")
        await w.assert_matches_source("after an object dated an hour back arrived")

    async def test_tc_s3sim_sync_004_full_resync(self, s3_world: S3World) -> None:
        w = s3_world
        assert succeeded(await w.start(base_layout()))
        before = await w.ids()
        docs = w.b("docs")
        w.put("docs", "guides/unseen.md")
        w.date("docs", now_ms() - 86_400_000, key="guides/unseen.md")
        w.delete("docs", "guides/setup.md")
        assert succeeded(await w.sync(full=True))
        after = await w.ids()
        kept = {ext: rid for ext, rid in before.items() if ext != f"{docs}/guides/setup.md"}
        assert {ext: after.get(ext) for ext in kept} == kept, "a full resync changed record ids"
        assert f"{docs}/guides/unseen.md" in after, "the full resync missed an object it never saw"
        await w.assert_matches_source("after a full resync")

    async def test_tc_s3sim_sync_005_many_buckets_new_and_deleted(self, s3_world: S3World) -> None:
        w = s3_world
        layout = {f"team{i}": [f"{p}/{d}/file-{n}.txt" for p in ("alpha", "beta") for d in ("x", "y/z") for n in range(3)]
                  for i in range(8)}
        assert succeeded(await w.start(layout))
        await w.assert_matches_source("eight buckets of nested prefixes")
        w.load({"late": ["in/a/late bucket.txt", "top.md"]})
        w.drop_bucket(w.b("team3"))
        assert succeeded(await w.sync())
        assert await w.record_of("late", "top.md") is not None, "a new bucket was not picked up"
        # One NoSuchBucket is not taken for proof: the deleted bucket's records may stay until the next run.
        await w.assert_matches_source("after a new bucket and one run after a deletion",
                                      allow=lambda p: p["type"] == "STALE" and p["id"].startswith(w.b("team3")))
        assert succeeded(await w.sync())
        await w.assert_matches_source("after a second run")
