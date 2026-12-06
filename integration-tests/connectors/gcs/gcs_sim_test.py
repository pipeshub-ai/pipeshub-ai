# pyright: ignore-file

"""Google Cloud Storage connector against the connectors-simulator (marker ``gcs_sim``). Cases: GCS_SIM_ITS.md."""

from __future__ import annotations

from typing import Any

import pytest
from connectors.gcs.sim_source import GcsSource
from connectors.object_storage_sim.cases import AccessCases, EdgeCases, FilterCases, SyncCases
from connectors.object_storage_sim.world import (
    World,
    base_layout,
    sim_from_env,
    succeeded,
)

GCS = "app/connectors/sources/google_cloud_storage/connector.py"
REVOKED_KEPT = (
    f"a bucket the service account may no longer list keeps every record, after a full sync too: {GCS}:996 marks the "
    "listing failed and :875 then removes nothing"
)
DELETED_BUCKET_KEPT = (
    f"a deleted bucket's records stay (through two incremental and two full syncs): {GCS}:560-624 syncs only the "
    "buckets Google lists and never looks for stored ones that are gone (the Azure Blob and S3 connectors do)"
)
LIST_FAILURE_SUCCEEDS = (
    f"a run that cannot list the project's buckets ends 'succeeded': {GCS}:567-570 logs the failure and returns"
)
NOTHING_READ = (
    f"a run whose every chosen bucket is refused ends 'succeeded': {GCS}:624-638 and :996 log each failed bucket and "
    "the run completes"
)
ESCAPES = (
    f"names holding a percent escape or a '.'/'..' segment cannot be opened: {GCS}:1440 unquotes the stored name "
    "before signing (404), and app/utils/streaming.py fetches the signed URL with dot segments removed (403)"
)
FOLDER_MARKERS = (
    f"a folder marker 'a/b/' is stored under its key with the slash, not as the folder a/b, and parents are built for "
    f"files only ({GCS}:818, :170): markers duplicate folders, a marker-only folder is missing and the parents made "
    "for it answer 404 even to the owner"
)

BLOCKS_SERVICE = (
    "while GCS answers 500, the whole connector service stops answering (health included, 85 s measured): "
    "app/sources/external/gcs/gcs.py list_blobs is async but calls the synchronous google-cloud-storage client, "
    "whose retries sleep on the event loop"
)

pytestmark = [pytest.mark.integration, pytest.mark.gcs_sim, pytest.mark.asyncio(loop_scope="session")]


@pytest.fixture(scope="session")
def gcs_sim():
    return sim_from_env("GCS_SIM_URL", "gcs")


@pytest.fixture
def storage_source(gcs_sim) -> GcsSource:
    return GcsSource(gcs_sim)


class TestGcsSimAccess(AccessCases):
    KNOWN_BUGS = {"test_acc_004_bucket_grant_revoked": REVOKED_KEPT}

    async def test_acc_003_what_the_account_may_read(self, storage_world: World) -> None:
        """A bucket the account is not granted has no records; a bucket it may list but not read has records whose
        content is refused cleanly."""
        w = storage_world
        w.load(base_layout())
        vault, listed = w.b("vault"), w.b("listed")
        w.source.create(vault, grant=False)
        w.source.create(listed, grant=False)
        w.source.made += [vault, listed]
        w.source.grant(listed, role="roles/storage.legacyBucketReader")
        w.put("vault", "secret.txt")
        w.put("listed", "deep/unreadable.txt")
        await w.start()
        await w.assert_matches_source("a bucket not granted, a bucket list-only")
        assert not [e for e in await w.ids() if e.startswith(vault)]
        refused = await w.record_of("listed", "deep/unreadable.txt")
        resp = w.stream(refused["id"])
        assert 400 <= resp.status_code < 500, f"opening an object GCS refuses: HTTP {resp.status_code} {resp.text[:300]}"
        allowed = await w.record_of("docs", "guides/setup.md")
        resp = w.stream(allowed["id"])
        assert resp.status_code == 200 and resp.content.startswith(f"{w.b('docs')}/guides/setup.md ".encode()), (
            f"streaming a readable object: HTTP {resp.status_code} {resp.content[:200]!r}")

    async def test_acc_004_bucket_grant_revoked(self, storage_world: World) -> None:
        w = storage_world
        assert succeeded(await w.start(base_layout()))
        await w.assert_matches_source("before the grant was removed")
        w.source.revoke(w.b("media"))
        await w.sync()
        await w.sync(full=True)
        await w.assert_matches_source("after media's grant was removed and a full sync")


class TestGcsSimSync(SyncCases):
    KNOWN_BUGS = {"test_sync_006_containers_added_and_deleted": DELETED_BUCKET_KEPT}

    async def test_sync_008_versioned_bucket(self, storage_world: World) -> None:
        """Versioning on: an overwrite keeps the record, a delete (a noncurrent generation stays) removes it, writing
        the name again brings a record back."""
        w = storage_world
        w.source.create(w.b("versions"), versioning=True)
        w.source.made.append(w.b("versions"))
        w.put("versions", "a.txt")
        w.put("versions", "b.txt")
        assert succeeded(await w.start())
        before = await w.ids()
        w.put("versions", "a.txt", b"second generation")
        w.delete("versions", "b.txt")
        assert succeeded(await w.sync())
        await w.assert_matches_source("after a new generation and a delete")
        assert (await w.ids())[f"{w.b('versions')}/a.txt"] == before[f"{w.b('versions')}/a.txt"]
        w.put("versions", "b.txt", b"back again")
        assert succeeded(await w.sync())
        await w.assert_matches_source("after the name was written again")


class TestGcsSimFilters(FilterCases):
    pass


class TestGcsSimEdges(EdgeCases):
    ODD_KEYS = [
        "unicode/café.txt", "unicode/café.txt", "unicode/smile \U0001f600.md", "unicode/ملف.txt",
        "unicode/日本語.txt", "chars/a+b&c#d?f;g=h.txt", "chars/it's \"quoted\" [1] (2).txt",
        "chars/ spaced name .txt", "case/README.md", "case/readme.md",
    ]
    # The connector asks for 100 objects a page.
    PAGED_KEYS = 350
    CONTINUATION_QUERY = "pageToken"
    THROTTLE_CODES = (429, 503)
    KNOWN_BUGS = {
        "test_edge_002_percent_escapes_and_dot_segments": ESCAPES,
        "test_edge_003_folder_markers_and_empty_segments": FOLDER_MARKERS,
        "test_edge_009_no_chosen_container_readable_is_not_success": NOTHING_READ,
        "test_edge_010_a_refused_sync_is_not_success": LIST_FAILURE_SUCCEEDS,
        "test_edge_012_api_answers_while_a_bucket_fails": BLOCKS_SERVICE,
    }

    async def expire_credentials(self, w: World) -> dict[str, Any]:
        assert succeeded(await w.start(base_layout()))
        src = w.source
        # The replacement: a second account with the same grants.
        second = f"sync2@{src.project}.iam.gserviceaccount.com"
        src.add_account(second, "roles/storage.bucketViewer")
        for container in src.made:
            src.grant(container, second)
        src.ops({"op": "set_service_account", "email": src.sync_account, "disabled": True},
                {"op": "expire_tokens"})
        fresh = src.auth(second)
        src.sync_account = second
        return fresh

    async def test_edge_002_percent_escapes_and_dot_segments(self, storage_world: World) -> None:
        w = storage_world
        keys = ["pct/percent%2Fnot-a-slash.txt", "pct/100%25.txt", "dots/../up.txt", "dots/./same.txt"]
        w.make("odd")
        for key in keys:
            w.put("odd", key)
        assert succeeded(await w.start())
        ids = await w.ids()
        assert {f"{w.b('odd')}/{k}" for k in keys} <= set(ids), f"names missing: {sorted(ids)}"
        await self.assert_streams_own_bytes(w, ids, "odd", keys)

    async def test_edge_003_folder_markers_and_empty_segments(self, storage_world: World) -> None:
        w = storage_world
        w.make("folders")
        for key in ("double//slash.txt", "markers/empty/", "markers/a/b/", "plain/", "plain/file.txt"):
            w.put("folders", key, b"" if key.endswith("/") else None)
        assert succeeded(await w.start())
        await w.assert_matches_source("an empty path segment and folder markers")

    async def test_edge_011_tokens_expired(self, storage_world: World) -> None:
        w = storage_world
        assert succeeded(await w.start(base_layout()))
        w.source.ops({"op": "expire_tokens"})
        w.put("docs", "guides/after-expiry.md")
        assert succeeded(await w.sync()), "the connector did not sign in again"
        await w.assert_matches_source("after every access token expired")

    async def test_edge_012_api_answers_while_a_bucket_fails(self, storage_world: World) -> None:
        w = storage_world
        assert succeeded(await w.start(base_layout()))
        w.sim.set_faults(w.fault("media", 500))
        w.slowest_api = 0.0
        await w.sync()
        assert w.sim.faults_fired(w.b("media")), "media was never asked for"
        assert w.slowest_api < 30, f"the API took {w.slowest_api:.0f}s to answer for the connector during the sync"
