"""The schedule of Box share end dates (``expiry.py``): what a read gives it, the size of a key, and how two processes'
writes meet.

Box removes a collaboration at its ``expires_at`` and logs no event then
(https://developer.box.com/reference/post-collaborations/), so the connector keeps the dates its complete reads found.
"""

from __future__ import annotations

import copy
import gc
import json
import logging
import weakref
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.configuration_service import NO_CHANGE
from app.config.secret_keys import classify
from app.connectors.sources.box import events, expiry
from app.connectors.sources.box.acl import (
    AclRead,
    AclStatus,
    collabs_to_permissions,
    read_item_acl,
)
from app.connectors.sources.box.expiry import Entry, ExpirySchedule
from app.models.permission import EntityType, Permission, PermissionType
from app.sources.client.box.box import BoxResponse
from app.utils.encryption.encryption_service import EncryptionService
from tests.support.log_capture import logged_line

NOW = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
NOW_S = int(NOW.timestamp())
# What etcd takes in a request by default (https://etcd.io/docs/v3.5/dev-guide/limit/).
ETCD_REQUEST = 1536 * 1024


class Store:
    """KV whose rewrites are compare-and-set, as ``ConfigurationService.update_config``; two schedules may share it.
    ``between``: what another process does between this one's read and its write, once. If that changes the key, the
    write is lost, and ``mutate`` runs again on what the key holds then."""

    def __init__(self) -> None:
        self.kv: dict[str, Any] = {}
        self.writes = self.lost = 0
        self.between: Any = None

    async def get_config(self, key: str, default: Any = None, **_: Any) -> Any:  # noqa: ANN401
        return copy.deepcopy(self.kv.get(key, default))

    async def update_config(self, key: str, mutate: Any, **_: Any) -> bool:  # noqa: ANN401
        while True:
            before = copy.deepcopy(self.kv.get(key))
            new = mutate(copy.deepcopy(before))
            if new is NO_CHANGE:
                return True
            if (other := self.between) is not None:
                self.between = None
                await other()
            if self.kv.get(key) == before:
                self.kv[key] = copy.deepcopy(new)
                self.writes += 1
                return True
            self.lost += 1

    async def delete_config(self, key: str, **_: Any) -> bool:  # noqa: ANN401
        return self.kv.pop(key, None) is not None

    def refuse(self, method: str, when: Any) -> None:  # noqa: ANN401
        """``method`` raises for a key ``when`` takes."""
        real = getattr(self, method)

        async def refused(key: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            if when(key):
                raise RuntimeError("kv down")
            return await real(key, *args, **kwargs)

        setattr(self, method, refused)

    def unsaved(self, when: Any) -> None:  # noqa: ANN401
        """``update_config`` answers False for a key ``when`` takes, and writes nothing: a refusal told by the answer."""
        real = self.update_config

        async def not_saved(key: str, *args: Any, **kwargs: Any) -> bool:  # noqa: ANN401
            if when(key):
                return False
            return await real(key, *args, **kwargs)

        self.update_config = not_saved  # type: ignore[method-assign]


class Connector(SimpleNamespace):
    """A stand-in connector the schedule can hold weakly (a plain ``SimpleNamespace`` cannot be)."""


def connector(store: Store) -> Connector:
    return Connector(connector_id="box-1", config_service=store, logger=logging.getLogger("test.box.expiry"))


MARKS = "/services/connectors/box-1/box/marks"


@pytest.fixture(autouse=True)
def taken(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """The grants taken, by item and grantee: the stand-in connector has no graph."""
    grants: list[tuple[str, str]] = []

    async def revoke(_self: object, revocation: events.Revocation) -> str:
        grants.append((revocation.item_id, revocation.principal_id))
        return events.APPLIED

    monkeypatch.setattr(events.EventReconciler, "_revoke", revoke)
    return grants


def schedule(store: Store, groups: dict[str, set[str]] | None = None) -> ExpirySchedule:
    stand_in = connector(store)
    held = ExpirySchedule(stand_in)  # type: ignore[arg-type]
    # As the connector holds it: a reconciler stores marks for it (``_hand_to_marks``).
    stand_in._expiries, stand_in._group_members = held, groups or {}
    # The schedule holds its connector weakly; here the schedule the test holds keeps it alive.
    held.stand_in = stand_in  # type: ignore[attr-defined]
    held.start_run()
    return held


def replace_size(key: str, value: object) -> int:
    """The bytes that replacing ``value`` by one as large sends to etcd: the new one, and the stored one it is compared with
    (``etcd3_store._swap``). A connector's keys are encrypted, and the ciphertext is written in hex."""
    assert classify(key) == "secret"
    cipher = EncryptionService("aes-256-gcm", "00" * 32, logging.getLogger("test.box.expiry"))
    return 2 * len(cipher.encrypt(json.dumps(value)).encode())


def stand_ins(store: Store) -> dict[str, str]:
    """The marks stored, by item: their event type."""
    return {m["id"]: m["event_type"] for m in (store.kv.get(MARKS) or {}).get("marks") or []}


class Owing:
    """A reconciler a date is handed to, held weakly by the schedule."""


def read(*grants: expiry.Expiry, at: int, past_end: int = 0) -> AclRead:
    permissions = tuple(
        Permission(external_id=i, email=None, type=PermissionType.READ,
                   entity_type=EntityType.GROUP if kind == "GROUP" else EntityType.USER)
        for _, kind, i in grants
    )
    return AclRead(AclStatus.FULL, permissions, expiring=tuple(grants), read_s=at, past_end=past_end)


def kept(store: Store) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for value in store.kv.values():
        out.update((value or {}).get("items") or {})
    return out


def collab(user_id: str, expires_at: object = None, kind: str = "user") -> dict[str, Any]:
    return {"type": "collaboration", "id": f"c-{user_id}", "role": "viewer", "status": "accepted",
            "accessible_by": {"type": kind, "id": user_id, "login": f"{user_id}@acme.test"}, "expires_at": expires_at}


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(expiry, "utc_now", lambda: NOW)


class TestTheDates:
    @pytest.mark.parametrize(("value", "seconds"), [
        (None, None), ("", None),
        ("2026-06-01T12:00:00Z", NOW_S), ("2026-06-01T05:00:00-07:00", NOW_S), ("2026-06-01T12:00:00", NOW_S),
        (NOW, NOW_S),
        ("in a week", float("-inf")),
    ])
    def test_an_end_date_is_read_as_seconds_and_one_that_is_not_a_date_has_passed(self, value, seconds) -> None:
        assert expiry.ends_at({"expires_at": value}) == seconds

    def test_a_share_whose_date_has_come_grants_nothing_and_one_still_ahead_grants(self) -> None:
        entries = [
            collab("u-past", "2026-06-01T11:59:59Z"), collab("u-now", "2026-06-01T12:00:00Z"),
            collab("u-ahead", "2026-06-01T12:00:01Z"), collab("u-none"), collab("u-bad", "soon"),
        ]
        assert [p.external_id for p in collabs_to_permissions(entries, "fold-1")] == ["u-ahead", "u-none"]

    def test_a_groups_share_box_still_lists_past_its_date_grants_nothing_as_a_users_does(self) -> None:
        """Box's API: the collaboration "will be automatically removed" at its date; its help page: auto-expiration does
        not apply to groups. A share grants only by the date Box lists now, so one Box keeps a day on still grants
        nothing (PipesHub shows less, never more), and nothing more is read for it. A later date, or none, grants."""
        a_day_on = NOW_S + 86400
        for kind, grantee in (("group", "g-eng"), ("user", "u-bob")):
            listed = collab(grantee, "2026-06-01T11:00:00Z", kind)
            assert collabs_to_permissions([listed], "fold-1") == []
            assert collabs_to_permissions([listed], "fold-1", a_day_on) == []
            assert expiry.next_check(listed, NOW_S) is None
            moved = collab(grantee, "2026-06-02T12:00:00Z", kind)
            assert [p.external_id for p in collabs_to_permissions([moved], "fold-1")] == [grantee]
            assert expiry.next_check(moved, NOW_S) == a_day_on
            assert [p.external_id for p in collabs_to_permissions([collab(grantee, None, kind)], "fold-1")] == [grantee]
        unreadable = collab("g-ops", "soon", "group")
        assert collabs_to_permissions([unreadable], "fold-1") == []
        assert expiry.next_check(unreadable, NOW_S) is None

    async def test_a_full_read_says_when_its_grants_end_rounded_up_and_when_it_was_made_rounded_down(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(expiry, "utc_now", lambda: NOW + timedelta(milliseconds=600))
        ds = MagicMock()
        ds.collaborations_get_folder_collaborations = AsyncMock(return_value=BoxResponse(success=True, data={
            "entries": [collab("u-bob", "2026-06-02T08:00:00.250Z"), collab("g-eng", "2026-06-03T00:00:00Z", "group"),
                        collab("u-old", "2026-06-01T12:00:00.500Z"), collab("u-carol")],
            "next_marker": None,
        }))

        acl = await read_item_acl(ds, "fold-1", "folder")

        assert [p.external_id for p in acl.permissions] == ["u-bob", "g-eng", "u-carol"]
        bob_ends = int(datetime(2026, 6, 2, 8, 0, 1, tzinfo=timezone.utc).timestamp())
        group_ends = int(datetime(2026, 6, 3, tzinfo=timezone.utc).timestamp())
        assert acl.expiring == ((bob_ends, "USER", "u-bob"), (group_ends, "GROUP", "g-eng"))
        assert acl.read_s == NOW_S

    async def test_a_full_read_counts_the_shares_that_would_grant_had_their_date_not_come(self) -> None:
        """A share still pending, one that shows only names and one made on a parent grant nothing whatever their date,
        so they are not shares whose date took access."""
        past = "2026-06-01T11:00:00Z"
        ds = MagicMock()
        ds.collaborations_get_folder_collaborations = AsyncMock(return_value=BoxResponse(success=True, data={
            "entries": [collab("u-bob", past), collab("g-eng", past, "group"), collab("u-carol", "2026-06-03T00:00:00Z"),
                        {**collab("u-invited", past), "status": "pending"}, {**collab("u-up", past), "role": "uploader"},
                        {**collab("u-above", past), "item": {"type": "folder", "id": "fold-0"}}],
            "next_marker": None,
        }))

        acl = await read_item_acl(ds, "fold-1", "folder")

        assert [p.external_id for p in acl.permissions] == ["u-carol"]
        assert acl.past_end == 2


OTHER_SHAPES = {
    "text": "not json at all", "a list": [1, 2, 3], "no items": {"version": 2}, "items as a list": {"items": ["f-1"]},
    "items null": {"items": None}, "an entry as a mapping": {"items": {"f-1": {"read_s": 1, "expiring": []}}},
    "an entry as text": {"items": {"f-1": "junk"}}, "an entry with a third part": {"items": {"f-1": [1, [], "x"]}},
    "a date that is not a number": {"items": {"f-1": [1, [["soon", "USER", "u-1"]]]}},
    "a date with no end": {"items": {"f-1": [1, [[float("inf"), "USER", "u-1"]]]}},
    "a date with no grantee": {"items": {"f-1": [1, [[2, "USER"]]]}},
    "another kind of grantee": {"items": {"f-1": [1, [[2, "TEAM", "t-1"]]]}},
}


class TestAKeyOfAnotherShape:
    """A key whose value this version did not write holds back its own items' dates: not known is not none."""

    @pytest.mark.parametrize("shape", OTHER_SHAPES)
    def test_what_this_version_does_not_write_is_not_read_as_no_dates(self, shape: str) -> None:
        good = {"f-2": [NOW_S, [[NOW_S + 5, "GROUP", "g-eng"]]]}
        value = OTHER_SHAPES[shape]
        assert expiry._entries(value) is None
        if isinstance(value, dict) and isinstance(value.get("items"), dict):
            assert expiry._entries({"items": {**good, **value["items"]}}) is None
        assert expiry._entries({"items": good}) == {"f-2": Entry(NOW_S, ((NOW_S + 5, "GROUP", "g-eng"),))}
        assert expiry._entries(None) == expiry._entries({"items": {}}) == {}

    @pytest.mark.parametrize("shape", OTHER_SHAPES)
    async def test_it_is_logged_once_a_run_and_never_written_over(self, shape: str, caplog: pytest.LogCaptureFixture) -> None:
        """The run reads the key, writes a read of one of its items, then drops a date it handed over: the value stays,
        the read is kept with a mark, and the log says which key once."""
        store = Store()
        held = schedule(store)
        shard = expiry.shard_of("f-1")
        store.kv[held.path(shard)] = copy.deepcopy(OTHER_SHAPES[shape])
        caplog.set_level("WARNING", logger="test.box.expiry")

        assert await held.due(NOW_S) == {}
        assert held.unreadable == {shard}
        await held.note("f-1", read((NOW_S + 100, "USER", "u-bob"), at=NOW_S))
        assert await held.flush() is True
        owing = Owing()
        held.handed = {"f-1": expiry._Handed(((NOW_S - 10, "USER", "u-bob"),), weakref.ref(owing))}
        assert await held.drop(owing, []) is False  # type: ignore[arg-type]

        assert held.unwritable == {shard} and held.faulted
        assert store.kv[held.path(shard)] == OTHER_SHAPES[shape]
        assert stand_ins(store) == {"f-1": expiry.EXPIRY_UNWRITTEN}
        assert len(caplog.records) == 1
        assert logged_line(caplog.records, logging.WARNING, "box.expiry.schedule_shape_unknown").shards == [shard]
        held.start_run()
        assert not held.faulted
        caplog.clear()
        await held.due(NOW_S)
        assert len(caplog.records) == 1
        assert logged_line(caplog.records, logging.WARNING, "box.expiry.schedule_shape_unknown").shards == [shard]


class TestAReadKeptWithAMark:
    """A read whose key cannot take it is stored with a mark on its item, and whoever loads the marks holds that read."""

    @staticmethod
    async def refused(*grants: expiry.Expiry) -> tuple[Store, Any]:
        """A process whose read of ``f-1`` its key refused, so that it is kept with a mark. ``put`` lets the key take
        writes again."""
        store = Store()
        held = schedule(store)
        write = store.update_config
        store.refuse("update_config", lambda key: key == held.path(expiry.shard_of("f-1")))
        await held.note("f-1", read(*grants, at=NOW_S))
        assert await held.flush() is True
        assert kept(store) == {}

        def put() -> None:
            store.update_config = write  # type: ignore[method-assign]

        return store, put

    async def test_the_next_process_acts_on_its_dates_and_writes_it_once_the_key_takes_it(self) -> None:
        ends = (NOW_S + 100, "USER", "u-bob")
        store, put = await self.refused(ends, (NOW_S + 900, "GROUP", "g-eng"))
        held = schedule(store)
        marks = events.EventReconciler(held.stand_in)  # type: ignore[arg-type]
        assert await marks.load()

        assert held.holds("f-1")
        assert held.reads_now(marks.marks["item:f-1"]) is False
        assert await held.due(NOW_S + 99) == {}
        assert await held.due(NOW_S + 100) == {"f-1": (ends,)}
        put()
        assert await marks.save()
        assert kept(store) == {"f-1": [NOW_S, [[NOW_S + 100, "USER", "u-bob"], [NOW_S + 900, "GROUP", "g-eng"]]]}
        assert stand_ins(store) == {}

    @pytest.mark.parametrize("newer", ["held", "written"])
    async def test_it_does_not_replace_a_newer_read(self, newer: str) -> None:
        """Another process read the item since, and its date had moved later: held by it (the key still refuses), or
        written by it in this run. The marks loaded after that hold the older read, which changes nothing."""
        store, put = await self.refused((NOW_S + 100, "USER", "u-bob"))
        held = schedule(store)
        await held.note("f-1", read((NOW_S + 900, "USER", "u-bob"), at=NOW_S + 10))
        if newer == "written":
            put()
            assert await held._write_notes(None) == []
            assert held._notes == {}

        assert await events.EventReconciler(held.stand_in).load()  # type: ignore[arg-type]

        assert await held.due(NOW_S + 100) == {}
        assert await held.due(NOW_S + 900) == {"f-1": ((NOW_S + 900, "USER", "u-bob"),)}

    async def test_a_mark_whose_read_cannot_be_made_out_has_its_item_read_again(self) -> None:
        store, _ = await self.refused((NOW_S + 100, "USER", "u-bob"))
        store.kv[MARKS]["marks"][0]["dates"] = {"read_s": NOW_S}
        held = schedule(store)
        marks = events.EventReconciler(held.stand_in)  # type: ignore[arg-type]
        assert await marks.load()
        assert not held.holds("f-1")
        assert held.reads_now(marks.marks["item:f-1"]) is True

    async def test_a_mark_that_stands_in_for_a_read_gives_way_to_any_other_need_of_the_item(self) -> None:
        """The clean-up of a filter owes a read of an item whose date its key refuses. The mark there is for the date, which
        the process holds, so it would not read the item, and would go once the key takes the date."""
        store, put = await self.refused((NOW_S + 100, "USER", "u-bob"))
        held = schedule(store)
        marks = events.EventReconciler(held.stand_in)  # type: ignore[arg-type]
        assert await marks.load()
        mark = marks.marks["item:f-1"]
        assert held.reads_now(mark) is False

        marks._add(events.Mark("item", "f-1", "file", "u-alice", narrowing=True))

        assert held.reads_now(mark) is None, "read as any other mark"
        put()
        assert await marks.save()
        assert stand_ins(store) == {"f-1": ""} and kept(store) == {"f-1": [NOW_S, [[NOW_S + 100, "USER", "u-bob"]]]}

    async def test_a_date_that_goes_and_comes_back_is_stored_again(self) -> None:
        """The key keeps refusing. A later read finds no date, and the marks saved then hold none; the next finds the
        same date again. It must reach the stored marks, or the next process would not know it."""
        store, _ = await self.refused((NOW_S + 100, "USER", "u-bob"))
        held = schedule(store)
        marks = events.EventReconciler(held.stand_in)  # type: ignore[arg-type]
        assert await marks.load()
        await held.note("f-1", read(at=NOW_S + 10))
        assert await marks.save()
        assert expiry._kept_with_marks(store.kv[MARKS]["marks"]) == {}

        await held.note("f-1", read((NOW_S + 100, "USER", "u-bob"), at=NOW_S + 20))
        assert await held.flush() is True

        assert expiry._kept_with_marks(store.kv[MARKS]["marks"]) == {"f-1": Entry(NOW_S + 20, ((NOW_S + 100, "USER", "u-bob"),))}

    async def test_marks_written_back_without_the_read_are_given_it_again_by_the_process_that_holds_it(self) -> None:
        """An older version of the connector runs in between, on the same store: it does not know the read kept with a
        mark, and writes the mark back without it. The key keeps refusing, so the process that still holds the read
        stores it again. Without that, a restart would lose the date, and the share would never end."""
        ends = (NOW_S + 100, "USER", "u-bob")
        store, _ = await self.refused(ends)
        held = schedule(store)
        assert await events.EventReconciler(held.stand_in).load()  # type: ignore[arg-type]
        assert held.holds("f-1")
        del store.kv[MARKS]["marks"][0]["dates"]
        assert await events.EventReconciler(held.stand_in).load()  # type: ignore[arg-type]

        assert await held.flush() is True

        assert expiry._kept_with_marks(store.kv[MARKS]["marks"]) == {"f-1": Entry(NOW_S, (ends,))}

    async def test_a_whole_keys_worth_of_them_fits_in_one_write_to_the_store(self) -> None:
        """As many dated items as one key holds, with 20-character ids, each kept with a mark, and 50 ordinary marks beside
        them: within what etcd takes in a request by default."""
        held = schedule(Store())
        long_id = "9" * 20
        stored = []
        for n in range(expiry.SHARD_CAP):
            item_id = f"{n:020d}"
            held._notes[item_id] = Entry(NOW_S, ((NOW_S + n, "GROUP", long_id),))
            mark = events.Mark("item", item_id, acl=True, narrowing=True, event_type=expiry.EXPIRY_UNWRITTEN)
            stored.append(held.stored(mark))
            back = events.Mark.from_value(stored[-1])
            assert back is not None and (back.key, back.acl, back.narrowing, back.event_type, back.revocations) == (
                f"item:{item_id}", True, True, expiry.EXPIRY_UNWRITTEN, [])
        ordinary = [events.Mark("item", f"{n:020d}", acl=True, event_type="COLLABORATION_INVITE").as_value() for n in range(50)]
        assert replace_size(MARKS, {"marks": stored + ordinary}) < ETCD_REQUEST


class TestTheSchedule:
    def test_a_full_key_fits_in_one_write_to_the_store(self) -> None:
        long_id = "9" * 20
        items = {f"{n:020d}": Entry(NOW_S, ((NOW_S + n, "GROUP", long_id),)).as_value() for n in range(expiry.SHARD_CAP)}
        assert replace_size(schedule(Store()).path(0), {"items": items}) < ETCD_REQUEST

    async def test_a_read_replaces_the_dates_kept_for_its_item(self, taken) -> None:
        store = Store()
        held = schedule(store)
        await held.note("f-1", read((NOW_S + 100, "USER", "u-bob"), (NOW_S + 50, "GROUP", "g-eng"), at=NOW_S))
        assert await held.flush()
        assert kept(store) == {"f-1": [NOW_S, [[NOW_S + 50, "GROUP", "g-eng"], [NOW_S + 100, "USER", "u-bob"]]]}

        await held.note("f-1", read((NOW_S + 900, "USER", "u-bob"), at=NOW_S + 10))
        assert await held.flush()
        assert kept(store) == {"f-1": [NOW_S + 10, [[NOW_S + 900, "USER", "u-bob"]]]}
        assert taken == [("f-1", "g-eng")]                               # no longer shared with it

        await held.note("f-1", read(at=NOW_S + 20))
        assert await held.flush()
        assert kept(store) == {}
        assert taken == [("f-1", "g-eng"), ("f-1", "u-bob")]

    async def test_an_items_last_read_says_how_many_shares_box_lists_past_their_date(self) -> None:
        """Read twice in a run, with Box's removal in between: the owner is not told of a share Box no longer lists."""
        held = schedule(Store())
        await held.note("f-1", read(at=NOW_S, past_end=2))
        await held.note("f-2", read(at=NOW_S, past_end=1))
        assert held.past_end == {"f-1": 2, "f-2": 1}

        await held.note("f-1", read(at=NOW_S + 5))

        assert held.past_end == {"f-2": 1}

    async def test_the_reads_of_items_nobody_is_named_on_share_one_empty_set(self) -> None:
        """A full walk keeps a read for each of its items, millions in a large company."""
        held = schedule(Store())
        for n in range(3):
            await held.note(f"f-{n}", read(at=NOW_S))
        await held.note("f-shared", read((NOW_S + 10, "USER", "u-bob"), at=NOW_S))
        assert held._read["f-shared"] == (NOW_S, {"u-bob"}, frozenset())
        assert {id(who) for _, *grantees in held._read.values() for who in grantees if not who} == {id(expiry._NOBODY)}

    async def test_the_same_dates_are_not_written_again(self) -> None:
        store = Store()
        held = schedule(store)
        await held.note("f-1", read((NOW_S + 100, "USER", "u-bob"), at=NOW_S))
        await held.flush()
        writes = store.writes

        await held.note("f-1", read((NOW_S + 100, "USER", "u-bob"), at=NOW_S + 5))
        await held.flush()

        assert store.writes == writes

    async def test_an_item_with_no_end_date_that_the_schedule_does_not_hold_is_not_written(self) -> None:
        """A walk reads millions of items; only those the schedule holds need clearing."""
        store = Store()
        held = schedule(store)
        for n in range(50):
            await held.note(f"f-{n}", read(at=NOW_S))
        assert await held.flush()
        assert store.writes == 0 and held._notes == {}

    @pytest.mark.parametrize("newer_first", [False, True])
    async def test_of_two_processes_reads_the_newer_stands_whichever_writes_last(self, newer_first) -> None:
        store = Store()
        one, two = schedule(store), schedule(store)
        await one.note("f-1", read((NOW_S + 100, "USER", "u-bob"), at=NOW_S))
        await two.note("f-1", read((NOW_S + 900, "USER", "u-bob"), at=NOW_S + 60))
        for held in (two, one) if newer_first else (one, two):
            assert await held.flush()
        assert kept(store) == {"f-1": [NOW_S + 60, [[NOW_S + 900, "USER", "u-bob"]]]}

    async def test_two_processes_writing_one_key_at_once_lose_no_date(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """One's write loses to two's write of another item: both dates are kept. Then one's drop of a date it handed over
        loses to two's newer read of that item, with a later date: only the date handed over goes."""
        monkeypatch.setattr(expiry, "shard_of", lambda _item_id: 0)
        store = Store()
        one, two = schedule(store), schedule(store)
        await one.note("f-1", read((NOW_S + 10, "USER", "u-bob"), at=NOW_S - 100))
        await two.note("f-2", read((NOW_S + 20, "USER", "u-carol"), at=NOW_S - 100))
        store.between = two.flush
        assert await one.flush()
        assert store.lost == 1
        assert kept(store) == {"f-1": [NOW_S - 100, [[NOW_S + 10, "USER", "u-bob"]]],
                               "f-2": [NOW_S - 100, [[NOW_S + 20, "USER", "u-carol"]]]}
        owing = Owing()
        one.handed = {"f-1": expiry._Handed(((NOW_S + 10, "USER", "u-bob"),), weakref.ref(owing))}
        await two.note("f-1", read((NOW_S + 10, "USER", "u-bob"), (NOW_S + 900, "GROUP", "g-eng"), at=NOW_S))
        store.between = two.flush

        assert await one.drop(owing, [])  # type: ignore[arg-type]

        assert store.lost == 2
        assert kept(store) == {"f-1": [NOW_S, [[NOW_S + 900, "GROUP", "g-eng"]]],
                               "f-2": [NOW_S - 100, [[NOW_S + 20, "USER", "u-carol"]]]}

    async def test_a_key_that_gets_room_while_it_is_written_takes_the_share_and_leaves_its_grant(
        self, monkeypatch: pytest.MonkeyPatch, taken,
    ) -> None:
        """A full key has no room for one's share, but one's write loses to two's, which empties the key: the share is kept,
        and its grant is not removed."""
        monkeypatch.setattr(expiry, "SHARD_CAP", 1)
        monkeypatch.setattr(expiry, "shard_of", lambda _item_id: 0)
        store = Store()
        one, two = schedule(store), schedule(store)
        await two.note("f-soon", read((NOW_S + 10, "USER", "u-a"), at=NOW_S - 100))
        await two.flush()
        await one.note("f-late", read((NOW_S + 40, "USER", "u-d"), at=NOW_S))
        await two.note("f-soon", read(at=NOW_S))
        store.between = two.flush

        assert await one.flush()

        assert store.lost == 1
        assert kept(store) == {"f-late": [NOW_S, [[NOW_S + 40, "USER", "u-d"]]]}
        assert taken == [("f-soon", "u-a")]                              # as two read it: not shared any more

    async def test_what_was_handed_over_leaves_by_value_so_a_date_read_since_stays(self) -> None:
        store = Store()
        one = schedule(store)
        await one.note("f-1", read((NOW_S - 10, "USER", "u-bob"), (NOW_S + 500, "USER", "u-carol"), at=NOW_S - 100))
        await one.flush()
        owing, other = Owing(), Owing()
        one.handed = {"f-1": expiry._Handed(((NOW_S - 10, "USER", "u-bob"),), weakref.ref(owing))}
        # Another process read the item since, and found Bob's share moved later.
        two = schedule(store)
        await two.note("f-1", read((NOW_S + 3600, "USER", "u-bob"), (NOW_S + 500, "USER", "u-carol"), at=NOW_S))
        await two.flush()

        # Only the save of the marks it was handed to drops it.
        assert await one.drop(other, [])  # type: ignore[arg-type]
        assert set(one.handed) == {"f-1"}
        assert await one.drop(owing, [])  # type: ignore[arg-type]

        assert kept(store) == {"f-1": [NOW_S, [[NOW_S + 500, "USER", "u-carol"], [NOW_S + 3600, "USER", "u-bob"]]]}
        assert one.handed == {}

    async def test_what_is_due_is_what_has_passed_and_is_not_already_owed_or_handed(self) -> None:
        store = Store()
        held = schedule(store)
        await held.note("f-past", read((NOW_S - 1, "USER", "u-bob"), (NOW_S + 60, "USER", "u-carol"), at=NOW_S - 5))
        await held.note("f-now", read((NOW_S, "GROUP", "g-eng"), at=NOW_S - 5))
        await held.note("f-ahead", read((NOW_S + 1, "USER", "u-bob"), at=NOW_S - 5))
        await held.flush()

        assert await held.due(NOW_S) == {"f-past": ((NOW_S - 1, "USER", "u-bob"),), "f-now": ((NOW_S, "GROUP", "g-eng"),)}
        owing = Owing()
        held.owe({"f-past": ((NOW_S - 1, "USER", "u-bob"),)}, owing, read_first=True)  # type: ignore[arg-type]
        held.handed = {"f-now": expiry._Handed(((NOW_S, "GROUP", "g-eng"),), weakref.ref(owing))}
        assert await held.due(NOW_S) == {}
        assert await held.due(NOW_S, owed_too=True) == {"f-past": ((NOW_S - 1, "USER", "u-bob"),)}

    def test_the_schedule_keeps_neither_its_connector_nor_a_reconciler_alive(self) -> None:
        """The connector holds its schedule and a reconciler holds the connector: a strong reference back from either
        would keep a connector dropped without cleanup(), and its threads, alive until the garbage collector runs."""

        class Reconciler:
            pass

        box, reconciler = connector(Store()), Reconciler()
        box.expiries = ExpirySchedule(box)  # type: ignore[arg-type]
        due = {"f-1": ((NOW_S - 10, "USER", "u-bob"),)}
        box.expiries.owe(due, reconciler, read_first=True)  # type: ignore[arg-type]
        reconciler.c = box  # type: ignore[attr-defined]  # as EventReconciler holds its connector
        gone = weakref.ref(box)
        gc.disable()
        try:
            del box, reconciler
            assert gone() is None
        finally:
            gc.enable()

    async def test_only_the_save_of_the_marks_a_date_was_handed_to_settles_it(self) -> None:
        """Another reconciler's save, which never held the item's mark, takes no grant before that mark's read is
        tried: the date stays owed until the owing reconciler saves."""
        revoked: list[tuple[str, str]] = []
        seers: list[str] = []

        class Reconciler:
            def __init__(self, name: str) -> None:
                self.name = name
                self.marks: dict[str, events.Mark] = {}
                self._failed_this_run: set[str] = set()

            def _add(self, mark: events.Mark) -> None:
                self.marks[mark.key] = mark

            async def _revoke(self, revocation: events.Revocation) -> str:
                revoked.append((self.name, revocation.item_id))
                return events.APPLIED

            async def _seer_marks(self, users: list[str], **_: Any) -> None:  # noqa: ANN401
                seers.extend(f"{self.name}:{u}" for u in users)

        held = schedule(Store())
        due = {"f-1": ((NOW_S - 10, "USER", "u-bob"),)}
        owing, other = Reconciler("owing"), Reconciler("other")
        owing._add(events.Mark("item", "f-1", acl=True, narrowing=True, event_type=expiry.EXPIRY_PASSED))
        held.owe(due, owing, read_first=True)

        await held.hand_over(other)

        assert (revoked, seers, held.handed) == ([], [], {})
        assert set(held.owed) == {"f-1"}

        owing._failed_this_run.add("item:f-1")
        await held.hand_over(owing)

        assert (revoked, seers) == ([("owing", "f-1")], ["owing:u-bob"])
        assert held.owed == {}
        assert {item: handed.passed for item, handed in held.handed.items()} == due
        assert held.handed["f-1"].reconciler() is owing

    async def test_a_schedule_that_cannot_be_read_gives_nothing_due_and_says_so(self) -> None:
        store = Store()
        store.get_config = AsyncMock(side_effect=RuntimeError("kv down"))  # type: ignore[method-assign]
        held = schedule(store)
        assert await held.due(NOW_S) == {}
        assert held.unreadable == set(range(expiry.SHARDS))
        assert held.faulted

    async def test_a_key_that_cannot_be_read_holds_back_only_its_own_items(self) -> None:
        store = Store()
        held = schedule(store)
        first, other = "f-0", next(f"f-{n}" for n in range(1, 99) if expiry.shard_of(f"f-{n}") != expiry.shard_of("f-0"))
        for item in (first, other):
            await held.note(item, read((NOW_S - 10, "USER", "u-bob"), at=NOW_S - 100))
        assert await held.flush()
        bad = held.path(expiry.shard_of(other))
        store.refuse("get_config", lambda key: key == bad)
        held.start_run()

        assert await held.due(NOW_S) == {first: ((NOW_S - 10, "USER", "u-bob"),)}
        assert held.unreadable == {expiry.shard_of(other)}
        # A read of an item in that key with no date writes nothing: what the key holds for it is not known.
        await held.note(other, read(at=NOW_S))
        assert other not in held._notes

    async def test_a_key_that_could_not_be_read_knows_what_it_holds_for_an_item_once_it_takes_its_read(self) -> None:
        """The key could not be read when the run started, but takes a read of Bob's dated share: the swap read what it
        holds for that item. A later read in the run that finds the date gone is written too, so no stale date is left
        to take Bob's grant away once it passes."""
        store = Store()
        held = schedule(store)
        bad = held.path(expiry.shard_of("f-0"))
        store.refuse("get_config", lambda key: key == bad)
        assert await held.due(NOW_S) == {}
        assert held.unreadable == {expiry.shard_of("f-0")}
        await held.note("f-0", read((NOW_S + 100, "USER", "u-bob"), at=NOW_S))
        assert await held.flush()
        assert kept(store) == {"f-0": [NOW_S, [[NOW_S + 100, "USER", "u-bob"]]]}

        await held.note("f-0", read(at=NOW_S + 10))
        assert await held.flush()

        assert kept(store) == {}

    @pytest.mark.parametrize("refusal", ["raises", "answers False"])
    async def test_a_read_whose_key_cannot_be_written_is_kept_as_a_mark_until_the_key_takes_it(self, refusal: str) -> None:
        """The flush stores a mark that stands in for the read (``EXPIRY_UNWRITTEN``), so what waits on the flush (the
        stream position, a walk checkpoint) moves on; the process keeps the read, needs no read of the item for that
        mark, and writes it once the key takes writes again. A store may refuse the write by raising or by its answer."""
        store = Store()
        held = schedule(store)
        await held.note("f-1", read((NOW_S + 100, "USER", "u-bob"), at=NOW_S))
        key = held.path(expiry.shard_of("f-1"))
        write = store.update_config
        if refusal == "raises":
            store.refuse("update_config", lambda k: k == key)
        else:
            store.unsaved(lambda k: k == key)

        assert await held.flush() is True

        assert stand_ins(store) == {"f-1": expiry.EXPIRY_UNWRITTEN}
        assert held.unwritable == {expiry.shard_of("f-1")} and held.faulted
        assert held.holds("f-1")
        marks_written = store.writes
        assert await held.flush() is True
        assert store.writes == marks_written
        store.update_config = write  # type: ignore[method-assign]
        assert await held.flush() is True
        assert kept(store) == {"f-1": [NOW_S, [[NOW_S + 100, "USER", "u-bob"]]]}
        assert not held.holds("f-1")

    async def test_a_reconcilers_save_carries_the_stand_in_and_drops_it_once_the_key_takes_the_read(self) -> None:
        store = Store()
        held = schedule(store)
        marks = events.EventReconciler(held.stand_in)  # type: ignore[arg-type]
        assert await marks.load()
        await held.note("f-1", read((NOW_S + 100, "USER", "u-bob"), at=NOW_S))
        key = held.path(expiry.shard_of("f-1"))
        write = store.update_config
        store.refuse("update_config", lambda k: k == key)

        assert await marks.save() is True

        assert stand_ins(store) == {"f-1": expiry.EXPIRY_UNWRITTEN}
        store.update_config = write  # type: ignore[method-assign]
        assert await marks.save() is True
        assert stand_ins(store) == {}
        assert kept(store) == {"f-1": [NOW_S, [[NOW_S + 100, "USER", "u-bob"]]]}

    async def test_a_read_kept_neither_by_its_key_nor_as_a_mark_fails_the_flush_and_stays_for_the_next(self) -> None:
        store = Store()
        held = schedule(store)
        await held.note("f-1", read((NOW_S + 100, "USER", "u-bob"), at=NOW_S))
        write = store.update_config
        store.update_config = AsyncMock(side_effect=RuntimeError("kv down"))  # type: ignore[method-assign]
        assert await held.flush() is False
        assert stand_ins(store) == {}
        store.update_config = write  # type: ignore[method-assign]
        assert await held.flush() is True
        assert kept(store) == {"f-1": [NOW_S, [[NOW_S + 100, "USER", "u-bob"]]]}


class TestTheReadsARunMakes:
    async def test_a_run_reads_at_most_its_cap_of_items_for_their_end_dates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(expiry, "EXPIRY_READS_PER_RUN", 2)
        held = schedule(Store())
        due = {f"f-{n}": ((NOW_S - 10 + n, "USER", "u-bob"),) for n in range(3)}

        assert held.within_cap(due) == (["f-0", "f-1"], ["f-2"])
        assert held.may_read("f-0") and not held.may_read("f-9")
        assert held.reads == 2
        held.start_run()
        assert held.may_read("f-2") and held.reads == 1

    async def test_past_the_cap_the_grant_goes_once_and_the_date_waits_for_a_later_read(self) -> None:
        revoked: list[str] = []

        class Reconciler(Owing):
            def __init__(self) -> None:
                self.marks: dict[str, events.Mark] = {}
                self._failed_this_run: set[str] = set()

            async def _revoke(self, revocation: events.Revocation) -> str:
                revoked.append(revocation.item_id)
                return events.APPLIED

            async def _seer_marks(self, users: list[str], **_: Any) -> None:  # noqa: ANN401
                pass

        held = schedule(Store())
        due = {"f-1": ((NOW_S - 10, "USER", "u-bob"),)}
        first = Reconciler()
        held.owe(due, first, read_first=True, read=False)  # type: ignore[arg-type]
        await held.hand_over(first)  # type: ignore[arg-type]
        assert (revoked, held.owed, held.handed) == (["f-1"], {}, {})
        held.start_run()
        second = Reconciler()
        held.owe(due, second, read_first=True, read=False)  # type: ignore[arg-type]
        await held.hand_over(second)  # type: ignore[arg-type]
        # Not removed again while its date waits; the read a later run makes settles it.
        assert revoked == ["f-1"]
        held.start_run()
        third = Reconciler()
        held.owe(due, third, read_first=True)  # type: ignore[arg-type]
        await held.note("f-1", read(at=NOW_S))
        await held.hand_over(third)  # type: ignore[arg-type]
        assert revoked == ["f-1"]
        assert set(held.handed) == {"f-1"}
        assert held._withheld == set()

    @pytest.mark.parametrize("answer", [events.UNSURE, events.FAILED])
    async def test_past_the_cap_a_removal_that_did_not_apply_is_tried_again_by_the_next_run(self, answer: str) -> None:
        """Its grantee was not found (no linked account yet), or the graph was down. Once it applies it is not repeated."""
        answers = [answer, events.APPLIED]
        revoked: list[str] = []

        class Reconciler(Owing):
            def __init__(self) -> None:
                self.marks: dict[str, events.Mark] = {}

            async def _revoke(self, revocation: events.Revocation) -> str:
                revoked.append(revocation.item_id)
                return answers.pop(0)

        held = schedule(Store())
        due = {"f-1": ((NOW_S - 10, "USER", "u-bob"),)}
        for _ in range(3):
            held.start_run()
            reconciler = Reconciler()
            held.owe(due, reconciler, read_first=True, read=False)  # type: ignore[arg-type]
            await held.hand_over(reconciler)  # type: ignore[arg-type]

        assert revoked == ["f-1", "f-1"]
        assert held.handed == {}

    @pytest.mark.parametrize("within_cap", [True, False])
    @pytest.mark.parametrize("read_after", [True, False])
    async def test_a_read_whose_write_failed_keeps_only_the_shares_it_grants_after_their_date(
        self, read_after: bool, within_cap: bool,
    ) -> None:
        """Bob's and Carol's shares of an item came to the same date, and its mark failed. Read after the date, it says that
        Bob's has a later one now. Read before the date, while both still ran, it says nothing about who has access now."""
        revoked: list[str] = []

        class Reconciler(Owing):
            def __init__(self) -> None:
                self.marks = {"item:f-1": events.Mark("item", "f-1", acl=True, narrowing=True)}
                self._failed_this_run = {"item:f-1"}

            async def _revoke(self, revocation: events.Revocation) -> str:
                revoked.append(revocation.principal_id)
                return events.APPLIED

            async def _seer_marks(self, users: list[str], **_: Any) -> None:  # noqa: ANN401
                pass

        held = schedule(Store())
        reconciler = Reconciler()
        held.owe({"f-1": ((NOW_S - 10, "USER", "u-bob"), (NOW_S - 10, "USER", "u-carol"))}, reconciler, read_first=True, read=within_cap)  # type: ignore[arg-type]
        if read_after:
            await held.note("f-1", read((NOW_S + 900, "USER", "u-bob"), at=NOW_S))
        else:
            await held.note("f-1", read((NOW_S - 10, "USER", "u-bob"), (NOW_S - 10, "USER", "u-carol"), at=NOW_S - 20))

        await held.hand_over(reconciler)  # type: ignore[arg-type]

        assert revoked == (["u-carol"] if read_after else ["u-bob", "u-carol"])
        if within_cap:
            assert ("u-bob" in held.ended_at_root) is not read_after

    @pytest.mark.parametrize(("granted", "left_at_root"), [
        ("the user", False), ("a group of the user's", False), ("someone else", True),
    ])
    async def test_a_user_whose_share_passed_keeps_shared_with_me_only_while_the_read_still_grants_them(
        self, granted, left_at_root,
    ) -> None:
        class Reconciler(Owing):
            def __init__(self) -> None:
                self.marks: dict[str, events.Mark] = {}
                self._failed_this_run: set[str] = set()

            async def _revoke(self, revocation: events.Revocation) -> str:
                return events.APPLIED

            async def _seer_marks(self, users: list[str], **_: Any) -> None:  # noqa: ANN401
                pass

        held = schedule(Store(), groups={"g-ops": {"u-bob"}})
        due = {"f-1": ((NOW_S - 10, "USER", "u-bob"),)}
        owing = Reconciler()
        held.owe(due, owing, read_first=True)  # type: ignore[arg-type]
        grant = {"the user": (NOW_S + 900, "USER", "u-bob"), "a group of the user's": (NOW_S + 900, "GROUP", "g-ops"),
                 "someone else": (NOW_S + 900, "USER", "u-carol")}[granted]
        await held.note("f-1", read(grant, at=NOW_S))

        await held.hand_over(owing)  # type: ignore[arg-type]

        assert ("f-1" in held.ended_at_root.get("u-bob", set())) is left_at_root


    @pytest.mark.parametrize("item_mark", ["applied", "not tried", "tried, not settled"])
    async def test_an_ended_share_is_settled_by_its_items_mark_only_once_that_is_applied(self, item_mark: str) -> None:
        """The item was read after the date, without Bob, by its mark or by something else in the run. Only a mark that was
        applied, and so is gone, says that this read was written: else the grant goes here."""
        revoked: list[str] = []

        class Reconciler(Owing):
            def __init__(self) -> None:
                self.marks = {} if item_mark == "applied" else {"item:f-1": events.Mark("item", "f-1", narrowing=True)}
                self._failed_this_run = {"item:f-1"} if item_mark == "tried, not settled" else set()

            async def _revoke(self, revocation: events.Revocation) -> str:
                revoked.append(revocation.principal_id)
                return events.APPLIED

            async def _seer_marks(self, users: list[str], **_: Any) -> None:  # noqa: ANN401
                pass

        held = schedule(Store())
        reconciler = Reconciler()
        await held.note("f-1", read((NOW_S - 10, "USER", "u-bob"), at=NOW_S - 20))
        held.owe({"f-1": ((NOW_S - 10, "USER", "u-bob"),)}, reconciler, read_first=True)  # type: ignore[arg-type]
        await held.note("f-1", read(at=NOW_S))

        await held.hand_over(reconciler)  # type: ignore[arg-type]

        assert revoked == ([] if item_mark == "applied" else ["u-bob"])
        assert set(held.handed) == {"f-1"} and held._gone == {}

    @pytest.mark.parametrize(("then", "goes"), [("nothing", [("f-1", "u-bob")]), ("a read that gives it again", [])])
    async def test_a_dated_share_that_an_items_read_no_longer_gives_goes_with_the_next_flush(
        self, taken, then: str, goes: list[tuple[str, str]],
    ) -> None:
        """The read replaces the entry that named the share, and its own write may fail: the grant would stay with no date.
        Not when a later read gives the share again first."""
        held = schedule(Store())
        both = ((NOW_S + 10, "USER", "u-bob"), (NOW_S + 20, "USER", "u-carol"))
        await held.note("f-1", read(*both, at=NOW_S - 100))
        assert await held.flush()
        await held.note("f-1", read(both[1], at=NOW_S))
        if then != "nothing":
            await held.note("f-1", read((NOW_S + 900, "USER", "u-bob"), both[1], at=NOW_S + 1))

        assert await held.flush() and await held.flush()

        assert taken == goes

    @pytest.mark.parametrize("trouble", ["the process stops", "the graph refuses"])
    async def test_a_date_leaves_the_schedule_only_once_its_grant_is_gone(
        self, monkeypatch: pytest.MonkeyPatch, taken, trouble: str,
    ) -> None:
        """Bob's share came to its date, and a read of the item no longer gives it. The process stops as it removes the grant,
        or the graph refuses: another process still finds the date, and nothing that waits for the flush is saved."""
        revoke = events.EventReconciler._revoke

        class Stopped(BaseException):
            pass

        async def no_removal(_self: object, _revocation: events.Revocation) -> str:
            if trouble == "the process stops":
                raise Stopped
            return events.FAILED

        store = Store()
        held = schedule(store)
        await held.note("f-1", read((NOW_S - 10, "USER", "u-bob"), at=NOW_S - 100))
        assert await held.flush()
        await held.note("f-1", read(at=NOW_S))
        monkeypatch.setattr(events.EventReconciler, "_revoke", no_removal)

        if trouble == "the process stops":
            with pytest.raises(Stopped):
                await held.flush()
        else:
            assert await held.flush() is False

        assert await schedule(store).due(NOW_S) == {"f-1": ((NOW_S - 10, "USER", "u-bob"),)}
        monkeypatch.setattr(events.EventReconciler, "_revoke", revoke)
        assert await held.flush() is True
        assert taken == [("f-1", "u-bob")] and kept(store) == {}

    async def test_past_the_cap_the_shares_that_end_latest_keep_no_grant(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(expiry, "SHARD_CAP", 3)
        monkeypatch.setattr(expiry, "shard_of", lambda _item_id: 0)
        revoked: list[tuple[str, str, str]] = []

        class Reconciler:
            def __init__(self, _connector: object) -> None:
                pass

            async def _revoke(self, revocation: events.Revocation) -> str:
                revoked.append((revocation.item_id, revocation.principal_type, revocation.principal_id))
                return events.APPLIED

        monkeypatch.setattr(events, "EventReconciler", Reconciler)
        store = Store()
        held = schedule(store)
        await held.note("f-soon", read((NOW_S + 10, "USER", "u-a"), (NOW_S + 20, "USER", "u-b"), at=NOW_S))
        await held.note("f-mid", read((NOW_S + 30, "USER", "u-c"), at=NOW_S))
        await held.note("f-late", read((NOW_S + 40, "USER", "u-d"), at=NOW_S))

        assert await held.flush()

        assert set(kept(store)) == {"f-soon", "f-mid"}
        assert revoked == [("f-late", "USER", "u-d")]

    async def test_a_share_with_no_room_whose_removal_the_graph_refuses_fails_each_flush_until_it_is_removed(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(expiry, "SHARD_CAP", 1)
        monkeypatch.setattr(expiry, "shard_of", lambda _item_id: 0)
        answers = [events.FAILED, events.FAILED, events.APPLIED]
        revoked: list[str] = []

        class Reconciler:
            def __init__(self, _connector: object) -> None:
                pass

            async def _revoke(self, revocation: events.Revocation) -> str:
                revoked.append(revocation.item_id)
                return answers.pop(0)

        monkeypatch.setattr(events, "EventReconciler", Reconciler)
        store = Store()
        held = schedule(store)
        await held.note("f-soon", read((NOW_S + 10, "USER", "u-a"), at=NOW_S))
        await held.note("f-late", read((NOW_S + 40, "USER", "u-d"), at=NOW_S))

        assert not await held.flush()
        assert set(kept(store)) == {"f-soon"}
        assert not await held.flush()
        assert await held.flush()
        assert await held.flush()
        assert revoked == ["f-late", "f-late", "f-late"]
