# pyright: ignore-file

"""Azure Blob connector against the connectors-simulator (marker ``azure_blob_sim``). Cases: AZURE_BLOB_SIM_ITS.md."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from connectors.azure_blob.sim_source import AzureBlobSource
from connectors.object_storage_sim.cases import AccessCases, EdgeCases, FilterCases, SyncCases
from connectors.object_storage_sim.world import (
    World,
    base_layout,
    sim_from_env,
    succeeded,
)

EMPTY_SEGMENT = (
    "an empty path segment ('double//slash.txt') makes a second folder record 'double/' with an empty name: "
    "app/connectors/sources/azure_blob/connector.py:173 splits the name without skipping empty segments"
)

pytestmark = [pytest.mark.integration, pytest.mark.azure_blob_sim, pytest.mark.asyncio(loop_scope="session")]

# Long enough for a first sync, short enough to wait out.
SAS_LIFETIME_SEC = 120


@pytest.fixture(scope="session")
def azure_blob_sim():
    return sim_from_env("AZURE_BLOB_SIM_URL", "azureblob")


@pytest.fixture
def storage_source(azure_blob_sim) -> AzureBlobSource:
    return AzureBlobSource(azure_blob_sim)


class TestAzureBlobSimAccess(AccessCases):

    async def test_acc_003_what_a_sas_may_read(self, storage_world: World) -> None:
        """A read-and-list SAS syncs and streams; with a list-only SAS nobody reads content."""
        w = storage_world
        w.load(base_layout())
        assert succeeded(await w.start(auth=w.source.connection(w.source.sas())))
        await w.assert_matches_source("a read and list SAS")
        record = await w.record_of("docs", "guides/setup.md")
        resp = w.stream(record["id"])
        assert resp.status_code == 200 and resp.content.startswith(f"{w.b('docs')}/guides/setup.md ".encode()), (
            f"streaming with the SAS: HTTP {resp.status_code} {resp.content[:200]!r}")
        before = await w.ids()
        await w.disable()
        w.set_auth(w.source.connection(w.source.sas(read=False)))
        resp = w.client.request("POST", f"/api/v1/connectors/{w.connector_id}/toggle", json={"type": "sync"})
        assert resp.status_code < 500, f"enabling with a list-only SAS: HTTP {resp.status_code} {resp.text[:300]}"
        await w._wait_idle()
        assert await w.ids() == before, "records changed when the SAS lost its Read permission"
        resp = w.stream(record["id"])
        assert 400 <= resp.status_code < 500, f"opening with a list-only SAS: HTTP {resp.status_code} {resp.text[:300]}"


class TestAzureBlobSimSync(SyncCases):

    async def test_sync_008_metadata_and_tier_changes(self, storage_world: World) -> None:
        """A metadata or tier change moves nothing: same records, same ids."""
        w = storage_world
        assert succeeded(await w.start(base_layout()))
        before = await w.ids()
        w.source.client.get_blob_client(w.b("docs"), "readme.md").set_blob_metadata({"reviewed": "yes"})
        w.source.client.get_blob_client(w.b("docs"), "notes.txt").set_standard_blob_tier("Archive")
        assert succeeded(await w.sync())
        await w.assert_matches_source("after a metadata change and an archive")
        assert await w.ids() == before


class TestAzureBlobSimFilters(FilterCases):
    pass


class TestAzureBlobSimEdges(EdgeCases):
    ODD_KEYS = [
        "unicode/café.txt", "unicode/café.txt", "unicode/smile \U0001f600.md", "unicode/ملف.txt",
        "unicode/日本語.txt", "chars/a+b&c#d?f;g=h.txt", "chars/100%25.txt", "chars/it's \"quoted\" [1] (2).txt",
        "chars/ spaced name .txt", "case/README.md", "case/readme.md",
    ]
    # The SDK takes 5,000 blobs a page.
    PAGED_KEYS = 5100
    CONTINUATION_QUERY = "marker="
    THROTTLE_CODES = (503,)
    KNOWN_BUGS = {"test_edge_003_folder_markers_and_empty_segments": EMPTY_SEGMENT}

    async def expire_credentials(self, w: World) -> dict[str, Any]:
        w.load(base_layout())
        sas = w.source.sas(lifetime_sec=SAS_LIFETIME_SEC)
        assert succeeded(await w.start(auth=w.source.connection(sas)))
        await asyncio.sleep(SAS_LIFETIME_SEC)
        return w.source.auth()

    async def test_edge_003_folder_markers_and_empty_segments(self, storage_world: World) -> None:
        w = storage_world
        w.make("folders")
        for key in ("double//slash.txt", "markers/empty/", "markers/a/b/", "plain/", "plain/file.txt"):
            w.put("folders", key, b"" if key.endswith("/") else None)
        assert succeeded(await w.start())
        await w.assert_matches_source("an empty path segment and folder markers")
