# pyright: ignore-file

"""Azure Files connector against the connectors-simulator (marker ``azure_files_sim``). Cases:
AZURE_FILES_SIM_ITS.md."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from connectors.azure_files.sim_source import AzureFilesSource
from connectors.object_storage_sim.cases import AccessCases, EdgeCases, FilterCases, SyncCases
from connectors.object_storage_sim.world import (
    World,
    base_layout,
    sim_from_env,
    succeeded,
)

pytestmark = [pytest.mark.integration, pytest.mark.azure_files_sim, pytest.mark.asyncio(loop_scope="session")]

SAS_LIFETIME_SEC = 120
TRAILING_DOT = (
    "a file whose name ends in a dot is listed but cannot be streamed: the connector never sends "
    "x-ms-allow-trailing-dot (app/sources/client/azure/azure_files.py), so the service drops the dot"
)


@pytest.fixture(scope="session")
def azure_files_sim():
    return sim_from_env("AZURE_FILES_SIM_URL", "azurefiles")


@pytest.fixture
def storage_source(azure_files_sim) -> AzureFilesSource:
    return AzureFilesSource(azure_files_sim)


class TestAzureFilesSimAccess(AccessCases):

    async def test_acc_003_what_a_sas_may_read(self, storage_world: World) -> None:
        """A read-and-list SAS syncs and streams; a list-only SAS is refused when pasted and removes nothing."""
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
        assert 400 <= resp.status_code < 500, f"enabling with a list-only SAS: HTTP {resp.status_code} {resp.text[:300]}"
        assert await w.ids() == before


class TestAzureFilesSimSync(SyncCases):

    async def test_sync_004_folder_renamed(self, storage_world: World) -> None:
        """A real directory rename: the files keep their records."""
        w = storage_world
        assert succeeded(await w.start(base_layout()))
        before = await w.ids()
        docs = w.b("docs")
        w.source.share(docs).get_directory_client("reports").rename_directory("annual")
        assert succeeded(await w.sync())
        await w.assert_matches_source("after the reports directory was renamed")
        after = await w.ids()
        moved = {k: v for k, v in before.items() if k.startswith(f"{docs}/reports/") and "." in k.rsplit("/", 1)[-1]}
        changed = [k for k, rid in moved.items() if after[k.replace("/reports/", "/annual/", 1)] != rid]
        assert moved and not changed, f"a directory rename made new records for {changed}"

    async def test_sync_008_empty_directories(self, storage_world: World) -> None:
        w = storage_world
        w.load(base_layout())
        w.source.make_dirs(w.b("docs"), "empty/nested")
        assert succeeded(await w.start())
        await w.assert_matches_source("empty directories")
        w.source.share(w.b("docs")).get_directory_client("empty/nested").delete_directory()
        assert succeeded(await w.sync())
        await w.assert_matches_source("after an empty directory was deleted")


class TestAzureFilesSimFilters(FilterCases):
    pass


class TestAzureFilesSimEdges(EdgeCases):
    # FileREST refuses " \ : | < > * ? in names.
    ODD_KEYS = [
        "unicode/café.txt", "unicode/café.txt", "unicode/smile \U0001f600.md", "unicode/ملف.txt",
        "unicode/日本語.txt", "chars/a+b&c#d;g=h.txt", "chars/100%25.txt", "chars/it's [1] (2).txt",
        "chars/ lead space.txt", "dots/.hidden", "dots/many.dots.in.name.txt",
    ]
    # The connector asks for 5,000 entries a directory page.
    PAGED_KEYS = 5100
    CONTINUATION_QUERY = "marker="
    THROTTLE_CODES = (503,)
    KNOWN_BUGS = {"test_edge_002_trailing_dot_name": TRAILING_DOT}

    async def expire_credentials(self, w: World) -> dict[str, Any]:
        w.load(base_layout())
        sas = w.source.sas(lifetime_sec=SAS_LIFETIME_SEC)
        assert succeeded(await w.start(auth=w.source.connection(sas)))
        await asyncio.sleep(SAS_LIFETIME_SEC)
        return w.source.auth()

    async def test_edge_002_trailing_dot_name(self, storage_world: World) -> None:
        w = storage_world
        key = "dots/ends with dot."
        w.make("odd")
        w.put("odd", key)
        assert succeeded(await w.start())
        ids = await w.ids()
        assert f"{w.b('odd')}/{key}" in ids, f"the name is missing: {sorted(ids)}"
        await self.assert_streams_own_bytes(w, ids, "odd", [key])
