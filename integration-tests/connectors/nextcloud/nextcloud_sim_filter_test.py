# pyright: ignore-file

"""
Nextcloud against the simulator: sync filters and indexing settings (marker ``nextcloud_sim``)
=============================================================================================

The Nextcloud connector offers a file-extension filter (In, Not in) and a modified-date filter; it has no path or
folder filter, and folders are never filtered out (connector.py, _should_include_file). Each step must leave the
sync account's connector holding exactly the oracle's items the filter keeps (sim_world.py; ``in_scope`` is the
filter's rule over the oracle's items), the edge-case folder's names included (dot files, no extension, upper case).

  NC-SIM-FLT-01  Extensions In [txt, md], then Not in [txt]: what the change leaves out goes, what it lets in comes
  NC-SIM-FLT-02  a file renamed across the extension filter goes or comes in one incremental sync; the filter cleared
  NC-SIM-FLT-03  Modified after a cutoff, then before it
  NC-SIM-IDX-01  manual indexing: every file is synced but waits, until one is indexed on demand
  NC-SIM-IDX-02  automatic indexing with the Files indexing filter off: files are synced but not indexed
"""

import asyncio
import time
from typing import Any

import pytest
import requests
from connectors.nextcloud.sim_world import (
    NOT_INDEXED,
    SYNC_EMAIL,
    SYNC_UID,
    NextcloudWorld,
    extension_filter,
    long_case,
    modified_filter,
    succeeded,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.nextcloud_sim,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.timeout(3600),
]

INDEX_WAIT_SEC = 180
FILES_OFF = {"files": {"operator": "is", "type": "boolean", "value": False}}


def ext(item: dict[str, Any]) -> str | None:
    """The extension the connector reads from a name (connector.py, _should_include_file)."""
    return item["name"].rsplit(".", 1)[-1].lower() if "." in item["name"] else None


async def test_nc_sim_flt_01_extension_filter_and_change(nextcloud_world: NextcloudWorld) -> None:
    world = nextcloud_world
    sync = await world.connect(SYNC_EMAIL, sync_filters=extension_filter(["txt", "md"]))
    await world.assert_matches_source("Extensions In [txt, md]", lambda i: i["isFolder"] or ext(i) in ("txt", "md"))
    assert succeeded(await world.change_filters(sync, extension_filter(["txt"], "not_in")))
    await world.assert_matches_source("Extensions Not in [txt]", lambda i: i["isFolder"] or ext(i) != "txt")


async def test_nc_sim_flt_02_renamed_across_the_filter(nextcloud_world: NextcloudWorld) -> None:
    world, sim = nextcloud_world, nextcloud_world.sim
    sim.mkcol(SYNC_UID, "it-filter")
    sim.put(SYNC_UID, "it-filter/notes.txt", "becomes markdown")
    sim.put(SYNC_UID, "it-filter/spec.md", "becomes text")
    sync = await world.connect(SYNC_EMAIL, sync_filters=extension_filter(["md"]))
    sim.move(SYNC_UID, "it-filter/notes.txt", "it-filter/notes.md")
    sim.move(SYNC_UID, "it-filter/spec.md", "it-filter/spec.txt")
    assert succeeded(await world.sync(sync))
    await world.assert_matches_source("after renames across Extensions In [md]",
                                      lambda i: i["isFolder"] or ext(i) == "md")
    assert succeeded(await world.change_filters(sync, {}))
    await world.assert_matches_source("after the filter was cleared")


@long_case
async def test_nc_sim_flt_03_modified_date_filter(nextcloud_world: NextcloudWorld) -> None:
    world, sim = nextcloud_world, nextcloud_world.sim
    times = sorted({i["mtime"] for i in sim.expected(SYNC_UID)["items"] if not i["isFolder"]})
    # A whole second between two files' times near the middle (the filter keeps whole seconds), so no file sits on
    # the cutoff.
    middle = len(times) // 2
    below = next(t for t, after in zip(times[middle:-1], times[middle + 1:], strict=True) if after - t >= 2)
    cutoff_s = below + 1
    cutoff_ms = cutoff_s * 1000
    sync = await world.connect(SYNC_EMAIL, sync_filters=modified_filter(after_ms=cutoff_ms))
    await world.assert_matches_source("Modified after the cutoff", lambda i: i["isFolder"] or i["mtime"] > cutoff_s)
    assert succeeded(await world.change_filters(sync, modified_filter(before_ms=cutoff_ms)))
    await world.assert_matches_source("Modified before the cutoff", lambda i: i["isFolder"] or i["mtime"] < cutoff_s)


async def _files(world: NextcloudWorld) -> dict[str, dict[str, Any]]:
    folders = {i["fileId"] for i in world.sim.expected(SYNC_UID)["items"] if i["isFolder"]}
    return {r["externalRecordId"]: r for r in await world.records() if r["externalRecordId"] not in folders}


async def test_nc_sim_idx_01_manual_indexing(nextcloud_world: NextcloudWorld) -> None:
    world, sim = nextcloud_world, nextcloud_world.sim
    sync = await world.connect(SYNC_EMAIL, manual_indexing=True)
    await world.assert_matches_source("manual indexing")
    files = await _files(world)
    assert files and {r["indexingStatus"] for r in files.values()} == {NOT_INDEXED}, (
        f"with manual indexing every file waits: {sorted({str(r['indexingStatus']) for r in files.values()})}")

    sim.put(SYNC_UID, "it-indexing-waits.txt", "a new file under manual indexing")
    assert succeeded(await world.sync(sync))
    new = await world.record_of(world.item_at("it-indexing-waits.txt")["fileId"])
    assert new is not None and new["indexingStatus"] == NOT_INDEXED, new

    owner = world.people[SYNC_EMAIL]
    resp = await asyncio.to_thread(requests.post, f"{owner.base_url}{world.admin._reindex_record_path(new['id'])}",
                                   headers=owner.headers, timeout=owner.timeout)
    assert resp.status_code < 300, f"indexing on demand: HTTP {resp.status_code} {resp.text[:300]}"
    deadline = time.monotonic() + INDEX_WAIT_SEC
    while (await world.record_of(new["externalRecordId"]))["indexingStatus"] == NOT_INDEXED:
        assert time.monotonic() < deadline, "indexing on demand never started"
        await asyncio.sleep(5)
    others = [r for ext_id, r in (await _files(world)).items() if ext_id != new["externalRecordId"]]
    assert {r["indexingStatus"] for r in others} == {NOT_INDEXED}, "indexing one file on demand indexed others"


@long_case
async def test_nc_sim_idx_02_files_indexing_filter_off(nextcloud_world: NextcloudWorld) -> None:
    world = nextcloud_world
    await world.connect(SYNC_EMAIL, manual_indexing=False, sync_filters=extension_filter(["txt", "md"]),
                        enable=False)
    world.set_filters(world.connectors[0], extension_filter(["txt", "md"]), manual_indexing=False, indexing=FILES_OFF)
    assert succeeded(await world.enable(world.connectors[0]))
    await world.assert_matches_source("Files indexing off", lambda i: i["isFolder"] or ext(i) in ("txt", "md"))
    files = await _files(world)
    queued = [r["recordName"] for r in files.values() if r["indexingStatus"] != NOT_INDEXED]
    assert files and not queued, f"files were queued for indexing with the Files indexing filter off: {queued[:10]}"
