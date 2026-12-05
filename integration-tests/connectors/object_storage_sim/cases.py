# pyright: ignore-file

"""The cases the three object storage suites share. Each suite subclasses these classes (so they are collected under
its own name and marker) and says what differs: ``KNOWN_BUGS`` (test name -> why it fails today), ``ODD_KEYS``,
``PAGED_KEYS`` and the credential hooks. ``world.py`` says what a comparison with the source checks."""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any

import pytest
from connectors.object_storage_sim.world import (
    NOT_INDEXED,
    PEOPLE,
    World,
    base_layout,
    date_filter,
    list_filter,
    multiselect,
    succeeded,
)

EVERYONE = ["admin", *PEOPLE]
INDEX_WAIT_SEC = 180


def ext_of(key: str) -> str | None:
    name = key.rsplit("/", 1)[-1]
    return name.rsplit(".", 1)[-1].lower() if "." in name else None


def files_of(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [r for r in records if "." in r["externalRecordId"].rsplit("/", 1)[-1]]


class Cases:
    KNOWN_BUGS: dict[str, str] = {}

    @pytest.fixture(autouse=True)
    def _known_bug(self, request: pytest.FixtureRequest) -> None:
        reason = self.KNOWN_BUGS.get(request.node.originalname)
        if reason:
            request.applymarker(pytest.mark.xfail(strict=True, raises=AssertionError, reason=reason))


class AccessCases(Cases):

    async def test_acc_001_who_the_connector_is_given_to(self, storage_world: World) -> None:
        """Fifteen people: not shared, only the creator opens the records; given to two people and a team, exactly
        those; shared with everyone, all; taken back, those lose them; a full sync re-opens nothing."""
        w = storage_world
        assert succeeded(await w.start(base_layout()))
        if not w.managed:
            await w.assert_matches_source("team connector, every member", probe=EVERYONE)
            return
        await w.assert_matches_source("not shared: its creator only", probe=EVERYONE)
        w.grant(users=["granted-1", "granted-2"], teams=["team-a"])
        await w.assert_matches_source("given to two people and team-a", probe=EVERYONE)
        w.share_with_everyone(True)
        await w.assert_matches_source("shared with everyone", probe=EVERYONE)
        w.share_with_everyone(False)
        w.revoke(users=["granted-2"], teams=["team-a"])
        await w.assert_matches_source("everyone off, granted-2 and team-a taken back", probe=EVERYONE)
        assert succeeded(await w.sync(full=True))
        await w.assert_matches_source("after a full sync", probe=EVERYONE)

    async def test_acc_002_a_personal_connector_is_its_creators(self, storage_world: World) -> None:
        w = storage_world
        assert succeeded(await w.start(base_layout(), scope="personal"))
        await w.assert_matches_source("personal connector", probe=EVERYONE)


class SyncCases(Cases):

    async def test_sync_001_add_overwrite_delete_rename_move(self, storage_world: World) -> None:
        w = storage_world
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
        w.rename("docs", "reports/2026/q1.pdf", "moved/q1.pdf", to="data")
        assert succeeded(await w.sync())
        await w.assert_matches_source("after adds, an overwrite, deletes, a rename and moves")
        after = await w.ids()
        assert after[f"{docs}/readme.md"] == before[f"{docs}/readme.md"], "an overwrite made a new record"
        assert f"{data}/exports/new.csv" in after
        resp = w.stream(after[f"{docs}/readme.md"])
        assert resp.status_code == 200 and resp.content == b"readme, second edition", (
            f"the overwritten file streams old bytes: HTTP {resp.status_code} {resp.content[:100]!r}")
        kept = {
            "a rename": (f"{docs}/guides/faq.txt", f"{docs}/guides/faq-renamed.txt"),
            "a move to another folder": (f"{docs}/reports/2025/q4.pdf", f"{docs}/archive/2025/q4.pdf"),
        }
        changed = [what for what, (old, new) in kept.items() if after[new] != before[old]]
        assert not changed, f"these made a new record: {changed}"
        moved = w.stream(after[f"{data}/moved/q1.pdf"])
        assert moved.status_code == 200 and moved.content.startswith(f"{docs}/reports/2026/q1.pdf ".encode()), (
            f"the file moved across containers: HTTP {moved.status_code} {moved.content[:100]!r}")

    async def test_sync_002_deleted_then_restored(self, storage_world: World) -> None:
        w = storage_world
        w.make("docs")
        w.put("docs", "keep.txt")
        w.put("docs", "gone/back.txt", b"the same bytes both times")
        assert succeeded(await w.start())
        w.delete("docs", "gone/back.txt")
        assert succeeded(await w.sync())
        await w.assert_matches_source("after a delete")
        w.put("docs", "gone/back.txt", b"the same bytes both times")
        assert succeeded(await w.sync())
        await w.assert_matches_source("after the file came back")

    async def test_sync_003_equal_content_is_not_a_move(self, storage_world: World) -> None:
        """Two files with the same bytes each have a record; deleting one keeps the other; a copy made later does not
        take the original's record."""
        w = storage_world
        w.make("docs")
        same = b"identical bytes in several places " * 8
        w.put("docs", "a/one.txt", same)
        w.put("docs", "b/two.txt", same)
        assert succeeded(await w.start())
        await w.assert_matches_source("two files with equal content")
        before = await w.ids()
        w.put("docs", "c/three.txt", same)
        assert succeeded(await w.sync())
        await w.assert_matches_source("after a third copy")
        after = await w.ids()
        assert {k: after.get(k) for k in before} == before, "a copy changed the originals' record ids"
        w.delete("docs", "a/one.txt")
        assert succeeded(await w.sync())
        await w.assert_matches_source("after one of the three was deleted")

    async def test_sync_004_folder_renamed(self, storage_world: World) -> None:
        w = storage_world
        assert succeeded(await w.start(base_layout()))
        for key in ("reports/2026/q1.pdf", "reports/2026/q2.pdf", "reports/2026/drafts/q3.docx", "reports/2025/q4.pdf"):
            w.rename("docs", key, "annual/" + key.split("/", 1)[1])
        self.remove_empty_folders(w, "docs", ["reports/2026/drafts", "reports/2026", "reports/2025", "reports"])
        assert succeeded(await w.sync())
        await w.assert_matches_source("after the reports folder was renamed")

    def remove_empty_folders(self, w: World, short: str, folders: list[str]) -> None:
        """Only a source with real directories has any left to remove."""

    async def test_sync_005_full_resync(self, storage_world: World) -> None:
        w = storage_world
        assert succeeded(await w.start(base_layout()))
        before = await w.ids()
        docs = w.b("docs")
        w.put("docs", "guides/unseen.md")
        w.delete("docs", "guides/setup.md")
        assert succeeded(await w.sync(full=True))
        after = await w.ids()
        kept = {ext: rid for ext, rid in before.items() if ext != f"{docs}/guides/setup.md"}
        assert {ext: after.get(ext) for ext in kept} == kept, "a full resync changed record ids"
        assert f"{docs}/guides/unseen.md" in after, "the full resync missed a file it never saw"
        await w.assert_matches_source("after a full resync")

    async def test_sync_006_containers_added_and_deleted(self, storage_world: World) -> None:
        w = storage_world
        layout = {f"team{i}": [f"{p}/{d}/file-{n}.txt" for p in ("alpha", "beta") for d in ("x", "y/z") for n in range(3)]
                  for i in range(5)}
        assert succeeded(await w.start(layout))
        await w.assert_matches_source("five containers of nested folders")
        w.load({"late": ["in/a/late file.txt", "top.md"]})
        w.drop("team3")
        assert succeeded(await w.sync())
        assert await w.record_of("late", "top.md") is not None, "a new container was not picked up"
        # A connector may want a second look before it takes a container for deleted.
        await w.assert_matches_source("after a new container and one run after a deletion",
                                      allow=lambda p: p["type"] == "STALE" and p["id"].startswith(w.b("team3")))
        assert succeeded(await w.sync())
        await w.assert_matches_source("after a second run")

    async def test_sync_007_edited_and_renamed_between_syncs(self, storage_world: World) -> None:
        w = storage_world
        assert succeeded(await w.start(base_layout()))
        w.delete("docs", "notes.txt")
        w.put("docs", "notes-final.txt", b"rewritten under a new name")
        assert succeeded(await w.sync())
        await w.assert_matches_source("after a file was rewritten under a new name")


class FilterCases(Cases):

    async def test_flt_001_container_filter(self, storage_world: World) -> None:
        w = storage_world
        key = w.source.container_filter
        await w.start(base_layout(), enable=False)
        docs, data = w.b("docs"), w.b("data")
        w.set_filters({key: multiselect([docs, data])})
        assert succeeded(await w.enable())
        await w.assert_matches_source("containers In [docs, data]", lambda c, k, d: c in (docs, data))
        assert succeeded(await w.change_filters({key: multiselect([docs], "not_in")}))
        await w.assert_matches_source("containers Not in [docs]", lambda c, k, d: c != docs)

    async def test_flt_002_folder_filter(self, storage_world: World) -> None:
        w = storage_world

        def inside(path: str, is_dir: bool, folder: str) -> bool:
            return f"{path}/".startswith(f"{folder}/") if is_dir else path.startswith(f"{folder}/")

        def included(c: str, k: str, d: bool) -> bool:
            # The chosen folder, what is in it, and the folders above it.
            return inside(k, d, "reports/2026") or (d and "reports/2026/".startswith(f"{k}/"))

        def excluded(c: str, k: str, d: bool) -> bool:
            return not (inside(k, d, "reports/2026") or inside(k, d, "images"))

        assert succeeded(await w.start(base_layout(), sync_filters={"folder_paths": list_filter(["reports/2026"])}))
        await w.assert_matches_source("folders In [reports/2026]", included)
        assert succeeded(await w.change_filters({"folder_paths": list_filter(["reports/2026", "images"], "not_in")}))
        await w.assert_matches_source("folders Not in [reports/2026, images]", excluded)

    async def test_flt_003_extension_filter(self, storage_world: World) -> None:
        w = storage_world
        assert succeeded(await w.start(base_layout(), sync_filters={"file_extensions": multiselect(["pdf", "md"])}))
        await w.assert_matches_source("extensions In [pdf, md]", lambda c, k, d: d or ext_of(k) in ("pdf", "md"))
        assert succeeded(await w.change_filters({"file_extensions": multiselect(["txt"], "not_in")}))
        await w.assert_matches_source("extensions Not in [txt]", lambda c, k, d: d or ext_of(k) != "txt")

    async def _date_filter(self, w: World, field: str) -> None:
        old_keys = {("docs", "guides/setup.md"), ("docs", "guides/faq.txt"), ("data", "raw/2026/01/events.json")}
        layout = base_layout()
        w.load({short: [k for k in keys if (short, k) in old_keys] for short, keys in layout.items()})
        await asyncio.sleep(3)
        cutoff = int(time.time() * 1000)
        await asyncio.sleep(3)
        for short, keys in layout.items():
            w.put_many(short, [k for k in keys if (short, k) not in old_keys])
        old = {f"{w.b(short)}/{k}" for short, k in old_keys}

        await w.start(enable=False)
        w.set_filters({field: date_filter(after_ms=cutoff)})
        assert succeeded(await w.enable())
        await w.assert_matches_source(f"{field} after the cutoff", lambda c, k, d: d or f"{c}/{k}" not in old)
        assert succeeded(await w.change_filters({field: date_filter(before_ms=cutoff)}))
        await w.assert_matches_source(f"{field} before the cutoff", lambda c, k, d: d or f"{c}/{k}" in old)

    async def test_flt_004_modified_date_filter(self, storage_world: World) -> None:
        await self._date_filter(storage_world, "modified")

    async def test_flt_005_created_date_filter(self, storage_world: World) -> None:
        await self._date_filter(storage_world, "created")

    async def test_idx_001_manual_indexing(self, storage_world: World) -> None:
        w = storage_world
        assert succeeded(await w.start(base_layout(), manual_indexing=True))
        files = files_of(await w.records())
        assert files and {r["indexingStatus"] for r in files} == {NOT_INDEXED}, (
            f"with manual indexing every file waits: {sorted({str(r['indexingStatus']) for r in files})}")
        one = await w.record_of("docs", "guides/setup.md")
        resp = w.reindex(one["id"])
        assert resp.status_code < 300, f"indexing setup.md on demand: HTTP {resp.status_code} {resp.text[:300]}"
        deadline = time.monotonic() + INDEX_WAIT_SEC
        while (await w.record_of("docs", "guides/setup.md"))["indexingStatus"] == NOT_INDEXED:
            assert time.monotonic() < deadline, "indexing setup.md on demand never started"
            await asyncio.sleep(5)
        file_ids = {r["id"] for r in files} - {one["id"]}
        others = [r for r in await w.records() if r["id"] in file_ids]
        assert {r["indexingStatus"] for r in others} <= {NOT_INDEXED}, "indexing one record on demand indexed others"

    async def test_idx_002_automatic_then_manual(self, storage_world: World) -> None:
        w = storage_world
        assert succeeded(await w.start(base_layout(), manual_indexing=False))
        files = files_of(await w.records())
        assert files and not [r for r in files if r["indexingStatus"] == NOT_INDEXED], (
            "with automatic indexing no file should wait for manual indexing")
        await w.disable()
        w.set_filters(manual_indexing=True)
        w.put("docs", "guides/waits.md")
        assert succeeded(await w.enable())
        waits = await w.record_of("docs", "guides/waits.md")
        assert waits is not None, "the new file was not synced"
        assert waits["indexingStatus"] == NOT_INDEXED, f"a file synced under manual indexing is {waits['indexingStatus']}"


class EdgeCases(Cases):
    ODD_KEYS: list[str] = []
    # More files than one listing page holds.
    PAGED_KEYS = 0
    # The query parameter of a listing's second and later pages.
    CONTINUATION_QUERY = ""
    THROTTLE_CODES = (503,)

    async def expire_credentials(self, w: World) -> dict[str, Any]:
        """Start ``w`` on a credential, then make the source refuse it. Returns the auth that works again."""
        raise NotImplementedError

    async def test_edge_001_odd_names(self, storage_world: World) -> None:
        w = storage_world
        w.make("odd")
        for key in self.ODD_KEYS:
            w.put("odd", key)
        assert succeeded(await w.start())
        await w.assert_matches_source("names with unicode and odd characters")
        ids = await w.ids()
        await self.assert_streams_own_bytes(w, ids, "odd", self.ODD_KEYS)

    async def assert_streams_own_bytes(self, w: World, ids: dict[str, str], short: str, keys: list[str]) -> None:
        bucket = w.b(short)
        wrong = {}
        for key in keys:
            resp = w.stream(ids[f"{bucket}/{key.lstrip('/')}"])
            if resp.status_code != 200 or not resp.content.startswith(f"{bucket}/{key} ".encode()):
                wrong[key] = (resp.status_code, resp.content[:80])
        assert not wrong, f"files that did not stream their own bytes: {wrong}"

    async def test_edge_004_pages_and_a_listing_cut_off(self, storage_world: World) -> None:
        w = storage_world
        w.make("big")
        keys = [f"bulk/obj-{i:05d}.txt" for i in range(self.PAGED_KEYS)]
        w.put_many("big", keys)
        assert succeeded(await w.start())
        await w.assert_matches_source(f"{len(keys)} files in one folder", open_records=False)
        before = await w.ids()
        # A full sync whose listing is refused after the first page removes nothing.
        w.sim.set_faults(w.fault("big", 500, query_regex=self.CONTINUATION_QUERY))
        await w.sync(full=True)
        assert w.sim.faults_fired(w.b("big")), "no second page was ever asked for"
        w.sim.clear_faults()
        lost = set(before) - set(await w.ids())
        assert not lost, f"{len(lost)} records removed after a listing cut off after its first page"
        w.put("big", "bulk/new-arrival.txt")
        w.delete("big", keys[-3])
        w.rename("big", keys[-2], "bulk/zz-renamed.txt")
        assert succeeded(await w.sync())
        await w.assert_matches_source("after the next sync", open_records=False)

    async def test_edge_005_large_file(self, storage_world: World) -> None:
        """A 40 MiB file, more than one ranged download, streams byte for byte."""
        w = storage_world
        w.make("big")
        data = os.urandom(1024 * 1024) * 40
        w.put("big", "large/forty.bin", data)
        assert succeeded(await w.start())
        await w.assert_matches_source("a 40 MiB file")
        resp = w.stream((await w.ids())[f"{w.b('big')}/large/forty.bin"])
        assert resp.status_code == 200 and len(resp.content) == len(data) and resp.content == data, (
            f"streaming 40 MiB: HTTP {resp.status_code}, {len(resp.content)} bytes")

    async def test_edge_006_throttled_first_sync(self, storage_world: World) -> None:
        w = storage_world
        await w.start(base_layout(), enable=False)
        w.sim.set_faults(*(w.fault(short, code, every_nth=2, max_times=2)
                           for short in ("docs", "data", "media") for code in self.THROTTLE_CODES))
        assert succeeded(await w.enable())
        assert w.sim.faults_fired(f"its-{w.run}-"), "nothing was throttled"
        w.sim.clear_faults()
        await w.assert_matches_source("after a throttled first sync")

    async def test_edge_007_one_container_keeps_failing(self, storage_world: World) -> None:
        w = storage_world
        assert succeeded(await w.start(base_layout()))
        w.put("docs", "guides/after.md")
        w.put("media", "images/after.png")
        w.delete("media", "deck.pptx")
        w.sim.set_faults(w.fault("media", 500))
        await w.sync()
        assert w.sim.faults_fired(w.b("media")), "media was never asked for"
        w.sim.clear_faults()
        assert await w.record_of("docs", "guides/after.md") is not None, "a failing container stopped the others"
        assert await w.record_of("media", "deck.pptx") is not None, "a container that failed to list lost records"
        await w.assert_matches_source(
            "after media failed", allow=lambda p: p["id"].startswith(w.b("media")) and p["type"] in ("MISSING", "STALE"))
        assert succeeded(await w.sync())
        await w.assert_matches_source("after the next clean sync")

    async def test_edge_008_credential_refused_then_replaced(self, storage_world: World) -> None:
        """A refused credential removes nothing; a working one pasted in catches up."""
        w = storage_world
        fresh = await self.expire_credentials(w)
        before = await w.ids()
        assert before, "the first sync stored nothing"
        w.put("docs", "guides/while-off.md")
        await w.sync()
        assert await w.ids() == before, "a sync with a refused credential changed the records"
        await w.disable()
        w.set_auth(fresh)
        assert succeeded(await w.enable())
        await w.assert_matches_source("after a working credential was pasted")

    async def test_edge_010_a_refused_sync_is_not_success(self, storage_world: World) -> None:
        w = storage_world
        await self.expire_credentials(w)
        assert not succeeded(await w.sync()), "a sync with a refused credential passed for a success"

    async def test_edge_009_no_chosen_container_readable_is_not_success(self, storage_world: World) -> None:
        w = storage_world
        await w.start(base_layout(), enable=False)
        w.set_filters({w.source.container_filter: multiselect(list(w.source.made))})
        assert succeeded(await w.enable())
        before = await w.ids()
        w.sim.set_faults(*(w.fault(short, 403, method=method) for short in ("docs", "data", "media")
                           for method in ("GET", "HEAD")))
        outcome = await w.sync()
        assert w.sim.faults_fired(f"its-{w.run}-"), "no container was asked for"
        w.sim.clear_faults()
        assert await w.ids() == before, "a run that could read nothing changed the records"
        assert not succeeded(outcome), "a run that could read none of its chosen containers reported success"
