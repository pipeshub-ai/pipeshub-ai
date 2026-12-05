# pyright: ignore-file

"""
S3 on the simulator – odd keys, big listings, throttling, errors and credentials
================================================================================

What a real bucket rarely shows on demand: keys with unicode, ``../`` and ``//`` segments, listings of several pages
cut off half-way, 503 SlowDown, a bucket that keeps failing, keys that stop working and STS sessions that expire. Each
test checks that the next sync still leaves PipesHub matching the simulator's oracle (sim_world.py). A fault that never
fired fails the test: it would prove nothing.

  TC-S3SIM-EDGE-001  Keys with unicode (NFC and NFD), emoji, Arabic, Japanese, ``+&#%?;=``, quotes and spaces, case
                     variants, and ``.``/``..`` segments each get a record; the ones without dot segments stream
                     their own bytes
  TC-S3SIM-EDGE-002  A key with a ``.`` or ``..`` segment streams its bytes (strict xfail: the presigned URL is
                     fetched with its dot segments removed, so S3 refuses the signature)
  TC-S3SIM-EDGE-003  An empty path segment (``a//b.txt``) and folder markers (``x/a/b/``) give the folders S3 has
                     (strict xfail: a marker is stored under its key with the slash, so a marker-only folder has no
                     record of its path, a marker beside files makes a second one, and its parents cannot be opened)
  TC-S3SIM-EDGE-004  A bucket of 2,050 objects (three listing pages) arrives whole, and an incremental sync after
                     changes in it is right
  TC-S3SIM-EDGE-005  A listing cut off after its first page (500s on every continuation) keeps what it had, removes
                     nothing, and the next sync resumes and completes
  TC-S3SIM-EDGE-006  A saved listing position the store refuses (the bucket was deleted and made again) is dropped:
                     the bucket is listed from the start and its old objects are removed
  TC-S3SIM-EDGE-007  503 SlowDown on listings and reads during a first sync lose nothing
  TC-S3SIM-EDGE-008  A bucket whose every request fails: the other buckets still sync, its records are kept, and the
                     next clean sync catches up
  TC-S3SIM-EDGE-009  The key is deactivated: the sync fails and keeps every record; reactivated, the next one catches
                     up; a rotated key pasted into the connector works
  TC-S3SIM-EDGE-010  IAM role mode across accounts (bucket policies name the role) syncs what the role may read;
                     every STS session then ends early, and the next run loses nothing
  TC-S3SIM-EDGE-011  A run that can list none of its chosen buckets (the key deactivated) does not report success
                     (strict xfail: it does)
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest
from connectors.s3.sim_world import S3World, base_layout, bucket_fault, multiselect, succeeded

ODD_KEYS = [
    "unicode/café.txt",
    "unicode/café.txt",
    "unicode/smile \U0001f600.md",
    "unicode/ملف.txt",
    "unicode/日本語.txt",
    "chars/a+b&c#d%e?f;g=h.txt",
    "chars/it's \"quoted\" [1] (2).txt",
    "chars/ spaced name .txt",
    "case/README.md",
    "case/readme.md",
    "case/ReadMe.MD",
]
DOT_KEYS = ["dots/../up.txt", "dots/./same-dir.txt", "../escape.txt"]
NOTHING_READ = (
    "a run whose every chosen bucket is refused ends 'succeeded': app/connectors/sources/s3/base_connector.py:525-564 "
    "(_report_bucket_problems) only notifies for unreadable and unlisted buckets and raises for failed ones, so a "
    "deactivated key with buckets chosen in the filter reads nothing and reports success (without the filter, "
    "ListBuckets fails and the run fails)"
)
DOT_SEGMENTS = (
    "a key with a '.' or '..' segment cannot be streamed: app/utils/streaming.py:206 fetches the presigned URL with "
    "aiohttp, whose URL handling removes dot segments, so S3 is asked for another key and refuses the signature "
    "(fix: request yarl.URL(signed_url, encoded=True))"
)
FOLDER_MARKERS = (
    "a folder marker ('a/b/', what the S3 console's Create folder writes) is stored as a record of its key with the "
    "trailing slash, not as the folder a/b (app/connectors/sources/s3/base_connector.py:1264), and parent folders are "
    "built for files only (:1039): a marker beside files under it makes a second record of the folder ('plain/' next "
    "to 'plain'), a marker-only folder has no record of its own path, and the parent placeholders made for it "
    "('markers', 'markers/a') answer 404 even to the connector's owner"
)

@pytest.mark.integration
@pytest.mark.s3_sim
@pytest.mark.asyncio(loop_scope="session")
class TestS3SimEdges:

    async def test_tc_s3sim_edge_001_odd_keys(self, s3_world: S3World) -> None:
        w = s3_world
        assert succeeded(await w.start({"odd": ODD_KEYS + DOT_KEYS}))
        await w.assert_matches_source("keys with unicode, odd characters and dot segments")
        ids = await w.ids()
        bucket = w.b("odd")
        wrong = {}
        for key in ODD_KEYS:
            resp = w.stream(ids[f"{bucket}/{key}"])
            if resp.status_code != 200 or not resp.content.startswith(f"{bucket}/{key} ".encode()):
                wrong[key] = (resp.status_code, resp.content[:80])
        assert not wrong, f"objects that did not stream their own bytes: {wrong}"

    @pytest.mark.xfail(strict=True, reason=DOT_SEGMENTS)
    async def test_tc_s3sim_edge_002_dot_segment_keys_stream(self, s3_world: S3World) -> None:
        w = s3_world
        assert succeeded(await w.start({"dots": DOT_KEYS}))
        ids = await w.ids()
        bucket = w.b("dots")
        wrong = {}
        for key in DOT_KEYS:
            resp = w.stream(ids[f"{bucket}/{key.lstrip('/')}"])
            if resp.status_code != 200 or not resp.content.startswith(f"{bucket}/{key} ".encode()):
                wrong[key] = (resp.status_code, resp.content[:80])
        assert not wrong, f"objects that did not stream their own bytes: {wrong}"

    @pytest.mark.xfail(strict=True, reason=FOLDER_MARKERS)
    async def test_tc_s3sim_edge_003_empty_segments_and_folder_markers(self, s3_world: S3World) -> None:
        w = s3_world
        w.make_bucket("folders")
        for key in ("double//slash.txt", "markers/empty/", "markers/a/b/", "plain/", "plain/file.txt"):
            w.put("folders", key, b"" if key.endswith("/") else None)
        assert succeeded(await w.start())
        await w.assert_matches_source("an empty path segment and folder markers")

    async def test_tc_s3sim_edge_004_three_listing_pages(self, s3_world: S3World) -> None:
        w = s3_world
        w.make_bucket("big")
        keys = [f"bulk/{i % 10}/obj-{i:05d}.txt" for i in range(2050)]
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda k: w.put("big", k), keys))
        assert succeeded(await w.start())
        await w.assert_matches_source("a bucket of 2,050 objects", open_records=False)
        w.put("big", "bulk/new/arrived.txt")
        w.delete("big", keys[1500])
        w.rename("big", keys[2040], "bulk/renamed/obj.txt")
        assert succeeded(await w.sync())
        await w.assert_matches_source("after changes in it", open_records=False)

    async def test_tc_s3sim_edge_005_listing_cut_off_resumes(self, s3_world: S3World) -> None:
        w = s3_world
        w.make_bucket("big")
        keys = [f"bulk/{i % 10}/obj-{i:05d}.txt" for i in range(1200)]
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda k: w.put("big", k), keys))
        await w.start(enable=False)
        w.sim.set_faults(bucket_fault(w.b("big"), 500, query_regex="continuation-token"))
        await w.enable()
        assert w.sim.faults_fired(f"/{w.b('big')}"), "no continuation was ever refused"
        w.sim.clear_faults()
        first_page = sorted(keys)[:1000]
        stored = await w.ids()
        held = {k for k in first_page if f"{w.b('big')}/{k}" in stored}
        assert held == set(first_page), f"the first page was not kept: {len(held)} of 1000"
        assert len([e for e in stored if e.endswith(".txt")]) == 1000, "records beyond the first page appeared"
        assert succeeded(await w.sync())
        await w.assert_matches_source("after the next sync resumed the listing", open_records=False)

    async def test_tc_s3sim_edge_006_refused_position_lists_again(self, s3_world: S3World) -> None:
        w = s3_world
        w.make_bucket("big")
        keys = [f"bulk/{i % 10}/obj-{i:05d}.txt" for i in range(1100)]
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda k: w.put("big", k), keys))
        await w.start(enable=False)
        w.sim.set_faults(bucket_fault(w.b("big"), 500, query_regex="continuation-token"))
        await w.enable()
        assert w.sim.faults_fired(f"/{w.b('big')}"), "no continuation was ever refused"
        w.sim.clear_faults()
        # The bucket is deleted and made again under its name: the saved position belongs to the old one.
        w.drop_bucket(w.b("big"))
        w.admin.create_bucket(Bucket=w.b("big"))
        fresh = [f"fresh/{i % 5}/obj-{i:05d}.txt" for i in range(400)]
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda k: w.put("big", k), fresh))
        assert succeeded(await w.sync())
        await w.assert_matches_source("after the refused position was dropped", open_records=False)

    async def test_tc_s3sim_edge_007_slowdown(self, s3_world: S3World) -> None:
        w = s3_world
        await w.start(base_layout(), enable=False)
        w.sim.set_faults(*(bucket_fault(w.b(name), 503, every_nth=2, max_times=4) for name in ("docs", "data", "media")))
        assert succeeded(await w.enable())
        assert w.sim.faults_fired(f"/its3-{w.run}-"), "no 503 was served"
        w.sim.clear_faults()
        await w.assert_matches_source("after a first sync with 503 SlowDown")

    async def test_tc_s3sim_edge_008_one_bucket_keeps_failing(self, s3_world: S3World) -> None:
        w = s3_world
        assert succeeded(await w.start(base_layout()))
        w.put("docs", "guides/after.md")
        w.put("media", "images/after.png")
        w.delete("media", "deck.pptx")
        w.sim.set_faults(bucket_fault(w.b("media"), 500))
        await w.sync()
        assert w.sim.faults_fired(f"/{w.b('media')}"), "media was never asked for"
        w.sim.clear_faults()
        assert await w.record_of("docs", "guides/after.md") is not None, "a failing bucket stopped the others"
        assert await w.record_of("media", "deck.pptx") is not None, "a bucket that failed to list lost records"
        await w.assert_matches_source(
            "after media failed", allow=lambda p: p["id"].startswith(w.b("media")) and p["type"] in ("MISSING", "STALE"))
        assert succeeded(await w.sync())
        await w.assert_matches_source("after the next clean sync")

    async def test_tc_s3sim_edge_009_key_deactivated_and_rotated(self, s3_world: S3World) -> None:
        w = s3_world
        assert succeeded(await w.start(base_layout()))
        before = await w.ids()
        w.set_key_status("Inactive")
        w.put("docs", "guides/while-off.md")
        assert not succeeded(await w.sync()), "a sync with a deactivated key passed for a success"
        assert await w.ids() == before, "a sync with a deactivated key changed the records"
        w.set_key_status("Active")
        assert succeeded(await w.sync())
        await w.assert_matches_source("after the key was reactivated")
        # Rotation: a new key, the old one deleted, the new one pasted into the connector.
        old = w.access_key
        w.key_name = f"its3-sync2-{w.run}"
        w.make_key()
        w.sim.ops({"op": "delete_principal", "access_key": old})
        w.put("data", "exports/after-rotation.csv")
        await w.disable()
        w.set_auth({"authType": "ACCESS_KEY", "accessKey": w.access_key, "secretKey": w.secret})
        assert succeeded(await w.enable())
        await w.assert_matches_source("after the key was rotated")

    async def test_tc_s3sim_edge_010_role_across_accounts_and_expired_sessions(self, s3_world: S3World) -> None:
        w = s3_world
        role = "arn:aws:iam::111111111111:role/pipeshub-s3-reader"
        w.load(base_layout())
        for name in ("docs", "data", "media"):
            w.set_policy(name, {"Version": "2012-10-17", "Statement": [{
                "Effect": "Allow", "Principal": {"AWS": role},
                "Action": ["s3:ListBucket", "s3:GetObject", "s3:GetBucketLocation"],
                "Resource": [f"arn:aws:s3:::{w.b(name)}", f"arn:aws:s3:::{w.b(name)}/*"]}]})
        # The role's own account has other buckets: the sync is limited to this run's.
        assert succeeded(await w.start(role=role, sync_filters={"buckets": multiselect(list(w.made_buckets))}))
        await w.assert_matches_source("synced through the role's sessions, across accounts")
        # Every session ends before the expiry it was issued with. The connector keeps its credentials between runs
        # and botocore renews them only near that expiry, so the next run may read nothing; it must lose nothing.
        before = await w.ids()
        w.sim.ops({"op": "expire_sessions"})
        w.put("docs", "guides/after-expiry.md")
        await w.sync()
        assert set(before) <= set(await w.ids()), "a run with expired sessions removed records"
        await w.assert_matches_source(
            "after every session expired",
            allow=lambda p: p["type"] == "MISSING" and p["id"].startswith(f"{w.b('docs')}/guides/after-expiry.md"))

    @pytest.mark.xfail(strict=True, reason=NOTHING_READ)
    async def test_tc_s3sim_edge_011_no_chosen_bucket_readable_is_not_success(self, s3_world: S3World) -> None:
        w = s3_world
        await w.start(base_layout(), enable=False)
        w.set_filters({"buckets": multiselect(list(w.made_buckets))})
        assert succeeded(await w.enable())
        w.set_key_status("Inactive")
        outcome = await w.sync()
        assert not succeeded(outcome), "a run that could list none of its chosen buckets reported success"
