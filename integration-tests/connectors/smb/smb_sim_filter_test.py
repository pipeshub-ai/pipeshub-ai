# pyright: ignore-file

"""SMB on the simulator: sync filters (folders, extensions, dates), indexing settings and manual indexing.

One connector is re-filtered step by step: after each sync it holds exactly what the filter keeps, so every
newly excluded item has left and every newly included one has arrived. Cases are listed in SMB_SIM_ITS.md.
"""

import asyncio
import statistics
import time
from collections.abc import Callable

import pytest

from connectors.smb.sim_world import AUTOMATIC, FOLDER_MIME, SmbSimWorld, succeeded

pytestmark = [pytest.mark.integration, pytest.mark.smb_sim, pytest.mark.asyncio(loop_scope="session")]

OFF = "AUTO_INDEX_OFF"
OFFLINE = 0x1000
EDGE = "Platform/Edge cases"


def rel(ext: str) -> str:
    return ext.split("/", 1)[1]


def under(ext: str, folder: str) -> bool:
    path, folder = rel(ext).casefold(), folder.casefold()
    return path == folder or path.startswith(f"{folder}/")


def folders_in(expected: dict, *folders: str) -> dict:
    """Include: what is in a chosen folder, and the folders above it."""
    return {e: r for e, r in expected.items()
            if any(under(e, f) or f.casefold().startswith(f"{rel(e).casefold()}/") for f in folders)}


def files_where(expected: dict, keep: Callable[[str, dict], bool]) -> dict:
    """A file filter: folders always stay."""
    return {e: r for e, r in expected.items() if r["kind"] == "folder" or keep(e, r)}


def extension(ext: str) -> str | None:
    stem, _, suffix = ext.rsplit("/", 1)[-1].rpartition(".")
    return suffix.lower() if stem and suffix else None


def listed(operator: str, values: list[str], kind: str = "list") -> dict:
    return {"operator": operator, "type": kind, "value": values}


def dated(operator: str, start: int | None = None, end: int | None = None) -> dict:
    return {"operator": operator, "type": "datetime", "value": {"start": start, "end": end}}


async def step(w: SmbSimWorld, label: str, sync: dict, expected: dict) -> None:
    ids = await w.by_external_id()
    assert succeeded(await w.refilter(sync)), label
    await w.assert_matches(label, expected)
    now = await w.by_external_id()
    assert not [e for e in ids.keys() & now.keys() if ids[e]["id"] != now[e]["id"]], (
        f"{label}: records that stayed were created again")
    gone = [r["id"] for e, r in ids.items() if e not in now]
    if gone:
        await w.assert_everyone(gone[:20], {"admin": w.admin()}, can_open=False, label=label)


async def test_smb_sim_flt_001_folder_filter(smb_world: SmbSimWorld) -> None:
    w = smb_world
    everything = w.sim.expected()
    assert succeeded(await w.start(sync={"folder_paths": listed("in", [EDGE])}))
    await w.assert_matches("include one folder", folders_in(everything, EDGE))

    await step(w, "include widened", {"folder_paths": listed("in", [EDGE, "Search"])},
               folders_in(everything, EDGE, "Search"))
    await step(w, "one folder dropped", {"folder_paths": listed("in", ["Search"])},
               folders_in(everything, "Search"))
    await step(w, "exclude, written with a backslash", {"folder_paths": listed("not_in", ["Platform\\Edge cases"])},
               {e: r for e, r in everything.items() if not under(e, EDGE)})
    await step(w, "wildcard", {"folder_paths": listed("in", ["*/Edge cases"])}, folders_in(everything, EDGE))
    await step(w, "filter cleared", {}, everything)


async def test_smb_sim_flt_002_extension_filter(smb_world: SmbSimWorld) -> None:
    w = smb_world
    everything = w.sim.expected()
    assert succeeded(await w.start())
    for operator, values in (("in", ["pdf", "txt"]), ("not_in", ["pdf"]), ("in", ["docx"])):
        expected = files_where(everything, lambda e, _r, o=operator, v=values: (extension(e) in v) == (o == "in"))
        await step(w, f"{operator} {values}", {"file_extensions": listed(operator, values, "multiselect")}, expected)
    await step(w, "filter cleared", {}, everything)


async def test_smb_sim_flt_003_date_filters(smb_world: SmbSimWorld) -> None:
    w = smb_world
    everything = w.sim.expected()
    files = [r for r in everything.values() if r["kind"] == "file"]
    modified = int(statistics.median(r["mtime_ms"] for r in files)) + 1500
    created = int(statistics.median(r["ctime_ms"] for r in files)) + 1500
    later = modified + 200 * 86_400_000
    assert succeeded(await w.start())
    cases = (
        ("modified after", {"modified": dated("is_after", start=modified)}, lambda r: r["mtime_ms"] >= modified),
        ("modified before", {"modified": dated("is_before", end=modified)}, lambda r: r["mtime_ms"] <= modified),
        ("modified between", {"modified": dated("is_between", start=modified, end=later)},
         lambda r: modified <= r["mtime_ms"] <= later),
        ("created after", {"created": dated("is_after", start=created)}, lambda r: r["ctime_ms"] >= created),
    )
    for label, sync, keep in cases:
        expected = files_where(everything, lambda _e, r, k=keep: k(r))
        assert 0 < sum(r["kind"] == "file" for r in expected.values()) < len(files), label
        await step(w, label, sync, expected)
    await step(w, "filter cleared", {}, everything)


def file_statuses(records: dict, expected: dict) -> dict[str, str]:
    return {e: records[e]["indexingStatus"] for e, r in expected.items() if r["kind"] == "file"}


async def test_smb_sim_idx_001_manual_indexing_then_on_demand(smb_world: SmbSimWorld) -> None:
    w = smb_world
    assert succeeded(await w.start("home"))
    expected = w.sim.expected("home")
    records = await w.by_external_id()
    statuses = file_statuses(records, expected)
    assert statuses and set(statuses.values()) == {OFF}

    chosen = next(iter(statuses))
    w.client.reindex_record(records[chosen]["id"])
    deadline = time.monotonic() + 120
    while (await w.by_external_id())[chosen]["indexingStatus"] == OFF:
        assert time.monotonic() < deadline, f"{chosen} was never queued for indexing"
        await asyncio.sleep(3)
    others = file_statuses(await w.by_external_id(), expected)
    assert {s for e, s in others.items() if e != chosen} == {OFF}


async def test_smb_sim_idx_002_files_on_slower_storage_are_not_read_unasked(smb_world: SmbSimWorld) -> None:
    w = smb_world
    assert succeeded(await w.start("archive$", indexing=AUTOMATIC))
    expected = w.sim.expected("archive$")
    offline = {e for e, r in expected.items() if r["attrs"] & OFFLINE}
    assert offline and expected.keys() - offline
    statuses = file_statuses(await w.by_external_id(), expected)
    assert {statuses[e] for e in offline} == {OFF}
    assert OFF not in {statuses[e] for e in expected.keys() - offline}


async def test_smb_sim_idx_003_manual_indexing_switched_on_later(smb_world: SmbSimWorld) -> None:
    w = smb_world
    assert succeeded(await w.start(sync={"folder_paths": listed("in", ["Web"])}, indexing=AUTOMATIC))
    before = await w.by_external_id()
    assert before

    assert succeeded(await w.refilter({"folder_paths": listed("in", ["Web", "Data"])}))
    new = {e: r["indexingStatus"] for e, r in (await w.by_external_id()).items()
           if e not in before and r["mimeType"] != FOLDER_MIME}
    assert new and set(new.values()) == {OFF}
