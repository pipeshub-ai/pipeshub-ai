"""Box Personal against random histories of a Box account.

Each history mixes changes (create, upload, rename, move, trash, restore, delete, share, unshare), what Box does to a
reader (events repeated or out of order, reads and listings that fail for a while, a token or a stream position it no
longer takes) and what happens to PipesHub (a run stopped half way, a restart, a reindex, an item the user deletes
there). Once Box answers again, two more runs must leave exactly what the user sees in Box and the filters keep, each
under its folder and name, with no walk of All Files to put it right."""

from __future__ import annotations

import random
from typing import TYPE_CHECKING

import pytest
from box_personal_fakes import (
    USER_ID,
    World,
    extension_filter,
    filters,
    folder_filter,
)

from app.config.constants.arangodb import DeleteSource
from app.connectors.core.base.connector.failure_notices import (
    RenewalUnavailableError,
    SyncIncompleteError,
)
from app.connectors.core.registry.filters import FilterCollection
from app.connectors.sources.box_personal.entries import FileFilters, place_of

if TYPE_CHECKING:
    from app.sources.client.box.box import BoxResponse

STEPS = 25
SEEDS = 10


class _History:
    def __init__(self, world: World, seed: int) -> None:
        self.world, self.box, self.rng = world, world.box, random.Random(seed)
        self.next_id = 100
        self.log: list[str] = []
        for folder_id, parent in (("11", "0"), ("12", "11"), ("13", "0"), ("14", "13")):
            self.box.add(folder_id, "folder", f"F{folder_id}", parent=parent)
        for n, parent in enumerate(("0", "11", "12", "13", "14")):
            self.box.add(f"5{n}", "file", f"a{n}.{'txt' if n % 2 else 'pdf'}", parent=parent)

    # ---- the account ----

    def _active(self, kind: str | None = None) -> list[str]:
        return [i for i, item in self.box.items.items() if self.box._visible(i) and kind in (None, item["type"])]

    def _inside(self, item_id: str, folder_id: str) -> bool:
        while item_id != "0":
            if item_id == folder_id:
                return True
            item_id = self.box.items[item_id]["parent"]
        return False

    def _pick(self, items: list[str]) -> str | None:
        return self.rng.choice(items) if items else None

    def _event(self, event_type: str, item_id: str, kind: str) -> None:
        self.log.append(f"{event_type} {kind} {item_id}")
        self.box.event(event_type, item_id, kind)
        if self.rng.random() < 0.15:
            self.box.event(event_type, item_id, kind)
        # Events may come out of order, but only among those not read yet.
        read = int((self.world.points.points.get("box_personal_changes") or {}).get("position") or 0)
        if len(self.box.events) - read >= 2 and self.rng.random() < 0.15:
            self.box.events[-1], self.box.events[-2] = self.box.events[-2], self.box.events[-1]

    def change(self) -> None:
        kind = self.rng.choice(["file", "folder"])
        act = self.rng.choice(["new", "new", "edit", "rename", "move", "move", "trash", "restore", "delete", "tree"])
        item_id = self._pick(self._active(kind))
        folder = self._pick(["0", *self._active("folder")]) or "0"
        if act in ("new", "tree"):
            self.next_id += 1
            new = str(self.next_id)
            ending = "" if kind == "folder" else self.rng.choice([".txt", ".pdf"])
            self.box.add(new, kind, f"n{new}{ending}", parent=folder)
            if act == "tree" and kind == "folder":
                # A folder uploaded or shared with what it holds: one event, for the folder.
                for _ in range(3):
                    self.next_id += 1
                    self.box.add(str(self.next_id), "file", f"n{self.next_id}.txt", parent=new)
                self._event(self.rng.choice(["ITEM_UPLOAD", "COLLAB_ADD_COLLABORATOR", "ITEM_COPY"]), new, kind)
            else:
                self._event("ITEM_CREATE" if kind == "folder" else "ITEM_UPLOAD", new, kind)
        elif act == "restore":
            gone = [i for i, item in self.box.items.items()
                    if item["item_status"] == "trashed" and (item["parent"] == "0" or self.box._visible(item["parent"]))]
            back = self._pick(gone)
            if back:
                self.box.items[back]["item_status"] = "active"
                self._event("ITEM_UNDELETE_VIA_TRASH", back, self.box.items[back]["type"])
        elif item_id is None:
            return
        elif act == "edit" and kind == "file":
            self.box.items[item_id]["sha1"] = f"sha-{self.rng.random()}"
            self._event("ITEM_UPLOAD", item_id, kind)
        elif act == "rename":
            self.box.items[item_id]["name"] = f"r{self.rng.randrange(10**6)}" + (
                "" if kind == "folder" else self.rng.choice([".txt", ".pdf"]))
            self._event("ITEM_RENAME", item_id, kind)
        elif act == "move" and not self._inside(folder, item_id):
            self.box.items[item_id]["parent"] = folder
            self._event("ITEM_MOVE", item_id, kind)
        elif act == "trash":
            self.box.items[item_id]["item_status"] = "trashed"
            self._event("ITEM_TRASH", item_id, kind)
        elif act == "delete":
            for each in [i for i in list(self.box.items) if self._inside(i, item_id)]:
                del self.box.items[each]
            self._event(self.rng.choice(["ITEM_TRASH", "COLLAB_REMOVE_COLLABORATOR"]), item_id, kind)

    # ---- what goes wrong ----

    def trouble(self) -> None:
        self.box.failing_reads.clear()
        self.box.failing_listings.clear()
        for item_id in self.box.items:
            if self.rng.random() < 0.08:
                self.box.failing_reads[item_id] = self.rng.choice([500, 503, 429])
            if self.box.items[item_id]["type"] == "folder" and self.rng.random() < 0.12:
                self.box.failing_listings[item_id] = 503
        if self.rng.random() < 0.1:
            self.log.append("token expired")
            self.box.accepted_tokens = set()
        if self.rng.random() < 0.05:
            self.log.append("position refused")
            self.box.refused_positions = {str((self.world.points.points.get("box_personal_changes") or {}).get("position"))}

    async def run(self, *, may_stop: bool) -> None:
        listing, left = type(self.box).folders_get_folder_items, self.rng.randrange(6)
        stops = may_stop and self.rng.random() < 0.25

        async def stopping(folder_id: str, **kwargs: object) -> BoxResponse:
            nonlocal left
            left -= 1
            if stops and left < 0:
                raise RenewalUnavailableError("stopped")
            return await listing(self.box, folder_id, **kwargs)

        self.box.folders_get_folder_items = stopping  # type: ignore[method-assign]
        self.log.append(f"sync stops={stops} reads={self.box.failing_reads} lists={self.box.failing_listings}")
        try:
            await self.world.sync()
        except (SyncIncompleteError, RenewalUnavailableError) as e:
            self.log.append(f"  {type(e).__name__}")
        if self.rng.random() < 0.3:
            self.log.append("  restart")
            self.world.connector = self.world._connector()
            self.world.connector.tokens.access_token = self.box.token

    async def reindex(self) -> None:
        stored = list(self.world.store.records.values())
        if stored:
            chosen = self.rng.sample(stored, min(3, len(stored)))
            self.log.append(f"reindex {[r.external_record_id for r in chosen]}")
            await self.world.connector.reindex_records(chosen)

    def delete_in_pipeshub(self) -> None:
        item_id = self._pick(sorted(self.world.store.records))
        if item_id:
            self.log.append(f"deleted in PipesHub {item_id}")
            self.world.store.user_deletes(item_id)

    # ---- what must be stored ----

    def _left_deleted(self, item_id: str | None, parents: dict[str, str | None]) -> bool:
        """The user deleted it in PipesHub, or a folder it is in. Such a folder stays in the trash as it was, so what
        is added to it in Box later has no folder to be compared by."""
        met: set[str] = set()
        while item_id and item_id not in met:
            trashed = self.world.store.trash.get(item_id)
            if trashed is not None and trashed.delete_source == DeleteSource.USER:
                return True
            met.add(item_id)
            item_id = parents.get(item_id)
        return False

    def stored(self) -> dict[str, tuple[str, str | None]]:
        store = self.world.store
        parents = {i: r.parent_external_record_id for i, r in {**store.trash, **store.records}.items()}
        return {i: (r.record_name, r.parent_external_record_id) for i, r in store.records.items()
                if not self._left_deleted(i, parents) and not self._left_deleted(i, self._box_parents())}

    def _box_parents(self) -> dict[str, str | None]:
        return {i: item["parent"] for i, item in self.box.items.items()}

    async def expected(self) -> tuple[dict[str, tuple[str, str | None]], frozenset[str]]:
        """What the user sees, did not delete in PipesHub and the filters keep, and the chosen folders not there."""
        scope = await self.world.connector._located(self.world.connector.folder_scope(self.world.sync_filters))
        files = FileFilters.from_filters(self.world.sync_filters)
        kept = {}
        for item_id in self._active():
            if self._left_deleted(item_id, self._box_parents()):
                continue
            shown = self.box.view(self.box.items[item_id])
            if scope.outcome(place_of(shown)).in_scope and files.keeps(shown):
                parent = shown["path_collection"]["entries"][-1]["id"]
                kept[item_id] = (shown["name"], None if parent == "0" else parent)
        return kept, scope.missing


FILTERS = {
    "none": FilterCollection(),
    "types": filters(extension_filter(["txt"])),
    "folders": filters(folder_filter(["12", "13"])),
    "not folders": filters(folder_filter(["13"], exclude=True)),
}


async def play(world: World, seed: int, chosen: str) -> None:
    await world.sign_in()
    world.sync_filters = FILTERS[chosen]
    history = _History(world, seed)
    await history.run(may_stop=False)
    for _ in range(STEPS):
        for _ in range(history.rng.randrange(4)):
            history.change()
        if history.rng.random() < 0.3:
            await history.reindex()
        if history.rng.random() < 0.05:
            history.delete_in_pipeshub()
        if history.rng.random() < 0.5:
            history.trouble()
            await history.run(may_stop=True)
    world.box.failing_reads.clear()
    world.box.failing_listings.clear()
    world.box.refused_positions.clear()
    walked = [args for args, _ in world.box.called("folders_get_folder_items")].count(("0",))
    await history.run(may_stop=False)
    await history.run(may_stop=False)

    walks = [args for args, _ in world.box.called("folders_get_folder_items")].count(("0",)) - walked
    # Only a chosen folder that moved, went or came back costs a walk, once.
    assert walks <= (1 if chosen == "folders" else 0), "\n".join(history.log)
    stored, (expected, missing) = history.stored(), await history.expected()
    if missing:
        # While a chosen folder is missing the filter removes nothing, so more may be stored. The user is told, and
        # takes it out of the filter; a saved filter starts the sync over.
        assert {i: at for i, at in stored.items() if i in expected} == expected, "\n".join(history.log)
        world.sync_filters = filters(folder_filter(sorted({"12", "13"} - missing))) if len(missing) < 2 else FILTERS["none"]
        world.points.points.clear()
        await history.run(may_stop=False)
        stored, (expected, missing) = history.stored(), await history.expected()
    assert stored == expected, "\n".join(history.log)
    assert not missing
    assert {r.external_record_group_id for r in world.store.records.values()} <= {USER_ID}


@pytest.mark.parametrize("chosen", FILTERS)
async def test_random_histories_end_as_box_shows_them(monkeypatch: pytest.MonkeyPatch, chosen: str) -> None:
    for seed in range(SEEDS):
        await play(World(monkeypatch), seed, chosen)
