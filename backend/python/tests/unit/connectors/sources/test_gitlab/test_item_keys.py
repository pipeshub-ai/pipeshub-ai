"""``ItemKeys``: the stored merge requests get a key of their own, whatever happens on the way."""

from __future__ import annotations

import asyncio
import logging
import random
from types import SimpleNamespace
from typing import Any

import pytest

from app.connectors.sources.gitlab import item_keys
from app.connectors.sources.gitlab.item_keys import (
    LAST_SYNC,
    ItemKeys,
    is_in_line,
    issue_key,
    last_sync,
    merge_request_key,
)
from app.models.entities import RecordType
from app.services.graph_db.conditions import holds

CONNECTOR = "conn-1"
WORK, REQUESTS = "11-work-items", "11-merge-requests"


class Stopped(Exception):
    """The process ends here."""


class Store:
    """The records of a graph store, their type documents and permissions, and the processor's and the sync point's part in it.

    Each call gives other tasks their turn first. ``stop_at``: the call with this number does not happen, nor any after."""

    def __init__(self) -> None:
        self.records: dict[str, dict[str, Any]] = {}
        self.details: dict[str, set[str]] = {"tickets": set(), "prs": set()}
        self.permissions: dict[str, set[str]] = {}
        self.points: dict[str, dict[str, Any]] = {}
        self.calls: list[str] = []
        self.stop_at: int | None = None
        self.delete_answer: dict[str, Any] = {"success": True}
        self.data_store_provider = SimpleNamespace(graph_provider=self)

    def add(self, key: str, external_id: str, *kinds: str, group: str = WORK, parent: str | None = None, **more: Any) -> None:  # noqa: ANN401
        """``kinds``: what the record has been; it is the last of them now."""
        self.records[key] = {"_key": key, "connectorId": CONNECTOR, "externalRecordId": external_id, "recordType": kinds[-1],
                             "externalGroupId": group, "externalParentId": parent, **more}
        for kind in kinds:
            if kind != "FILE":
                self.details["tickets" if kind == "TICKET" else "prs"].add(key)

    def state(self) -> dict[str, tuple]:
        return {k: (r["externalRecordId"], r["externalParentId"], r["recordType"]) for k, r in sorted(self.records.items())}

    async def _call(self, name: str) -> None:
        await asyncio.sleep(0)
        self.calls.append(name)
        if self.stop_at is not None and len(self.calls) >= self.stop_at:
            raise Stopped(name)

    async def get_documents_paginated(self, collection: str, *, limit: int, filters: dict, sort_field: str, after_key: str,
                                      return_fields: list[str], raise_on_error: bool) -> list[dict]:
        await self._call("page")
        assert (collection, sort_field, raise_on_error) == ("records", "_key", True)
        rows = [r for k, r in sorted(self.records.items()) if k > after_key
                and all(r.get(f) == v for f, v in filters.items())]
        return [{f: r.get(f) for f in return_fields} for r in rows[:limit]]

    async def get_nodes_by_filters(self, collection: str, filters: dict, *, return_fields: list[str], raise_on_error: bool) -> list[dict]:
        await self._call("files")
        assert collection == "records" and raise_on_error
        return [{f: r.get(f) for f in return_fields} for r in self.records.values() if all(r.get(f) == v for f, v in filters.items())]

    async def get_nodes_by_field_in(self, collection: str, field: str, values: list[str], *, return_fields: list[str],
                                    raise_on_error: bool) -> list[dict]:
        await self._call(f"details {collection}")
        assert field == "_key" and raise_on_error
        return [{"_key": k} for k in values if k in self.details[collection]]

    async def keys_with_edges(self, collection: str, keys: list[str], *, match: tuple) -> set[str]:
        await self._call("permissions")
        assert [(m.collection, m.direction) for m in match] == [("permission", "in")]
        return {k for k in keys if self.permissions.get(k)}

    async def update_nodes_if(self, collection: str, updates: dict[str, dict], conditions: list) -> list[str]:
        await self._call("write")
        done = [k for k in updates if k in self.records and all(holds(c, self.records[k]) for c in conditions)]
        for key in done:
            self.records[key].update(updates[key])
        return done

    async def get_records_by_external_ids(self, connector_id: str, external_ids: list[str]) -> dict[str, Any]:
        await self._call("holders")
        return {r["externalRecordId"]: SimpleNamespace(id=k) for k, r in self.records.items()
                if r["connectorId"] == connector_id and r["externalRecordId"] in external_ids}

    async def get_record_by_external_id(self, connector_id: str, external_id: str) -> Any:  # noqa: ANN401
        for k, r in self.records.items():
            if (r["connectorId"], r["externalRecordId"]) == (connector_id, external_id):
                return SimpleNamespace(id=k, record_type=RecordType(r["recordType"]), external_record_id=external_id,
                                       external_record_group_id=r["externalGroupId"], source_updated_at=None)
        return None

    async def on_records_deleted_cascade(self, ids: list[str], connector_id: str, *, include_trashed_roots: bool, soft_delete: bool) -> dict:
        await self._call("delete")
        assert connector_id == CONNECTOR and include_trashed_roots and soft_delete is False, "for good, also what is in the trash"
        if self.delete_answer["success"]:
            for key in ids:
                gone = self.records.pop(key, None)
                for child in [k for k, r in self.records.items() if gone and r["recordType"] == "FILE" and r.get("under") == key]:
                    del self.records[child]
        return self.delete_answer

    async def read_sync_point(self, key: str) -> dict:
        return dict(self.points.get(key, {}))

    async def update_sync_point(self, key: str, data: dict) -> None:
        await self._call("mark")
        self.points[key] = {**self.points.get(key, {}), **data}

    async def update_sync_point_if(self, key: str, expected: dict, data: dict) -> bool:
        fits = key in self.points and all(self.points[key].get(k) == v for k, v in expected.items())
        if fits:
            await self.update_sync_point(key, data)
        return fits

    async def create_sync_point_if_absent(self, key: str, data: dict) -> bool:
        if key in self.points:
            return False
        await self.update_sync_point(key, data)
        return True


def keys_of(store: Store) -> ItemKeys:
    return ItemKeys(store, CONNECTOR, store, logging.getLogger("item-keys"))


def filled() -> Store:
    s = Store()
    s.add("i1", "1", "TICKET")
    s.add("m1", "501", "PULL_REQUEST", group=REQUESTS)
    s.add("f1", "https://g/f1", "FILE", group=REQUESTS, parent="501", under="m1")
    s.add("m2", "502", "PULL_REQUEST", group=REQUESTS, isDeleted=True)
    s.add("m3", "503", "PULL_REQUEST", group="12-merge-requests")
    s.add("f3", "https://g/f3", "FILE", group="12-merge-requests", parent="503", under="m3")
    s.add("i2", "2", "PULL_REQUEST", "TICKET")
    s.add("m4", "4", "TICKET", "PULL_REQUEST", group=REQUESTS)
    s.add("f4", "https://g/f4", "FILE", parent="4", under="m4")
    s.add("m5", "5", "PULL_REQUEST", group=REQUESTS)
    s.permissions["m5"] = {"author"}
    s.add("f6", "https://g/f6", "FILE", parent="1", under="i1")
    s.add("m9", merge_request_key(509), "PULL_REQUEST", group=REQUESTS)
    s.add("x1", "501", "PULL_REQUEST", group=REQUESTS)
    s.records["x1"]["connectorId"] = "conn-2"
    return s


IN_LINE = {
    "i1": ("1", None, "TICKET"), "f6": ("https://g/f6", "1", "FILE"),
    "m1": (merge_request_key(501), None, "PULL_REQUEST"), "f1": ("https://g/f1", merge_request_key(501), "FILE"),
    "m2": (merge_request_key(502), None, "PULL_REQUEST"),
    "m3": (merge_request_key(503), None, "PULL_REQUEST"), "f3": ("https://g/f3", merge_request_key(503), "FILE"),
    "m9": (merge_request_key(509), None, "PULL_REQUEST"), "x1": ("501", None, "PULL_REQUEST"),
}


@pytest.fixture(params=[500, 2], ids=["one page", "pages of two"])
def pages(request, monkeypatch) -> None:
    monkeypatch.setattr(item_keys, "_ROWS", request.param)


def test_the_two_kinds_never_share_a_key() -> None:
    assert issue_key(77) == "77" and merge_request_key(77) == "gitlab-merge-request-77"


async def test_merge_requests_and_their_files_get_the_new_key_and_shared_records_go(pages) -> None:
    store = filled()

    assert await keys_of(store).bring_in_line() == 3

    assert store.state() == IN_LINE


async def test_it_is_done_once_until_the_mark_goes(pages) -> None:
    store = filled()
    await keys_of(store).bring_in_line()
    store.calls.clear()

    assert await keys_of(store).bring_in_line() == 0
    assert store.calls == []

    store.points.clear()        # a full sync deletes the sync points
    assert await keys_of(store).bring_in_line() == 0
    assert store.state() == IN_LINE and "delete" not in store.calls


@pytest.mark.parametrize("before", [{}, {"last_sync_time": 1000}], ids=["never synced", "synced before"])
async def test_the_mark_of_a_sync_that_ends_meanwhile_stays(before: dict) -> None:
    """A reindex or the service start goes through the records while a sync ends and writes a newer mark."""
    store = filled()
    if before:
        store.points[LAST_SYNC] = before
    call, ended = store._call, []

    async def sync_ends(name: str) -> None:
        if name == "delete" and not ended:
            ended.append(True)
            store.points[LAST_SYNC] = last_sync(2000)
        await call(name)

    store._call = sync_ends
    await keys_of(store).bring_in_line()

    assert ended and store.points[LAST_SYNC] == last_sync(2000)


async def test_a_sync_keeps_the_mark_and_a_sync_of_an_older_version_drops_it() -> None:
    store = filled()
    await store.update_sync_point(LAST_SYNC, {"last_sync_time": 1000})      # as every version writes it
    await keys_of(store).bring_in_line()
    await store.update_sync_point(LAST_SYNC, last_sync(2000))
    assert is_in_line(await store.read_sync_point(LAST_SYNC))

    store.add("m7", "507", "PULL_REQUEST", group=REQUESTS)
    await store.update_sync_point(LAST_SYNC, {"last_sync_time": 3000})
    assert not is_in_line(await store.read_sync_point(LAST_SYNC))

    await keys_of(store).bring_in_line()
    assert store.records["m7"]["externalRecordId"] == merge_request_key(507)
    assert is_in_line(await store.read_sync_point(LAST_SYNC))


async def test_stopped_anywhere_the_next_run_ends_the_same(pages) -> None:
    whole = filled()
    await keys_of(whole).bring_in_line()
    for stop_at in range(1, len(whole.calls) + 1):
        store = filled()
        store.stop_at = stop_at
        with pytest.raises(Stopped):
            await keys_of(store).bring_in_line()
        assert not is_in_line(store.points.get(LAST_SYNC, {})), "not marked as done"
        assert store.records.keys() >= IN_LINE.keys(), "nothing good is deleted on the way"

        store.stop_at = None
        await keys_of(store).bring_in_line()

        assert store.state() == IN_LINE, f"stopped at call {stop_at}"


@pytest.mark.parametrize("seed", range(40))
async def test_two_at_once_end_the_same(pages, seed) -> None:
    store, luck = filled(), random.Random(seed)

    async def one() -> None:
        for _ in range(luck.randrange(12)):
            await asyncio.sleep(0)
        await keys_of(store).bring_in_line()

    await asyncio.gather(one(), one())

    assert store.state() == IN_LINE


async def test_a_record_that_becomes_an_issue_meanwhile_is_not_moved(monkeypatch) -> None:
    """An older version still runs: between the read and the write it stores issue 501 over the merge request."""
    store = Store()
    store.add("m1", "501", "PULL_REQUEST", group=REQUESTS)
    holders = store.get_records_by_external_ids

    async def then_the_issue(*args: object) -> dict:
        found = await holders(*args)
        store.add("m1", "501", "PULL_REQUEST", "TICKET")
        return found

    monkeypatch.setattr(store, "get_records_by_external_ids", then_the_issue)
    await keys_of(store).bring_in_line()

    assert store.records == {}, "it was both, so it goes"


HOUR = 3_600_000


@pytest.mark.parametrize(("read_up_to", "read_from"), [(9 * HOUR, 4 * HOUR), (4 * HOUR, 4 * HOUR), (HOUR, HOUR), (None, None)])
async def test_after_an_older_version_its_copies_go_and_what_it_read_is_listed_again(read_up_to, read_from) -> None:
    """The record that moved stays, with the links to it. Its last sync before the older version began at hour 5."""
    store = Store()
    checkpoint = f"GITLAB/{REQUESTS}/"
    if read_up_to:
        store.points[checkpoint] = {"last_sync_time": read_up_to}
    store.points[LAST_SYNC] = {**last_sync(5 * HOUR), "last_sync_time": 9 * HOUR}
    store.add("own", merge_request_key(501), "PULL_REQUEST", group=REQUESTS)
    store.add("again", "501", "PULL_REQUEST", group=REQUESTS)
    store.add("file", "https://g/f", "FILE", group=REQUESTS, parent="501", under="again")

    await keys_of(store).bring_in_line()

    assert store.state() == {"own": (merge_request_key(501), None, "PULL_REQUEST")}
    assert store.points.get(checkpoint, {}).get("last_sync_time") == read_from


async def test_the_first_time_no_checkpoint_moves() -> None:
    store = filled()
    store.points[f"GITLAB/{REQUESTS}/"] = {"last_sync_time": 9 * HOUR}
    store.points[LAST_SYNC] = {"last_sync_time": 9 * HOUR}

    await keys_of(store).bring_in_line()

    assert store.points[f"GITLAB/{REQUESTS}/"] == {"last_sync_time": 9 * HOUR}


async def test_a_delete_that_fails_is_not_marked_as_done() -> None:
    store = filled()
    store.delete_answer = {"success": False, "reason": "locked"}

    with pytest.raises(RuntimeError, match="locked"):
        await keys_of(store).bring_in_line()

    assert not is_in_line(store.points.get(LAST_SYNC, {}))


async def test_an_issue_finds_its_record_and_never_a_merge_request() -> None:
    store = filled()
    keys = keys_of(store)

    assert (await keys.stored_issue(1)).id == "i1"
    assert await keys.stored_issue(9999) is None

    assert await keys.stored_issue(501) is None
    assert store.records["m1"]["externalRecordId"] == merge_request_key(501)
    assert store.records["f1"]["externalParentId"] == merge_request_key(501)

    assert await keys.stored_issue(4) is None
    assert "m4" not in store.records and "f4" not in store.records
