"""The fake graph's access rule, pinned to the processor's (``FakeBoxRecordsDb``, which every Box behaviour test reads).

A behaviour test is only as good as the fakes' model of the graph. These pin the parts the Box walk relies on: a parent
of another record group lends no audience (``DataSourceEntitiesProcessor._parent_in_other_group``); a record written
with ``inherit_permissions`` off is read through its own grants only; and, with ``inherit_at_write``, what a record
inherits from is fixed when it is written, as the graph's edges are, so a write order the processor does not mend shows.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from box_behaviour_fakes import FakeBoxRecordsDb

from app.config.constants.arangodb import Connectors, OriginTypes
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.models.entities import AppUser, FileRecord, RecordType
from app.models.permission import EntityType, Permission, PermissionType
from tests.unit.connectors.core.test_data_source_entities_processor import (
    _make_processor,
    _make_tx_store,
)

CONNECTOR = "box-1"
DRIVES = ("u-ann", "u-cat")                                        # the ones that are stored


def record(external_id: str, *, parent: str | None = None, group: str | None = "u-ann", inherits: bool = True) -> FileRecord:
    return FileRecord(
        id=f"rec-{external_id}",
        org_id="org-1",
        external_record_id=external_id,
        external_record_group_id=group,
        record_group_id=f"rg-{group}" if group in DRIVES else None,
        parent_external_record_id=parent,
        record_name=external_id,
        origin=OriginTypes.CONNECTOR.value,
        connector_name=Connectors.BOX,
        connector_id=CONNECTOR,
        record_type=RecordType.FILE,
        version=1,
        mime_type="text/plain",
        is_file=True,
        inherit_permissions=inherits,
    )


def grant(email: str) -> Permission:
    return Permission(email=email, type=PermissionType.READ, entity_type=EntityType.USER)


async def stored(*, inherit_at_write: bool = False) -> FakeBoxRecordsDb:
    db = FakeBoxRecordsDb(inherit_at_write=inherit_at_write)
    await db.on_new_app_users([
        AppUser(app_name=Connectors.BOX, connector_id=CONNECTOR, source_user_id=f"u-{n}", email=f"{n}@acme.test", full_name=n)
        for n in ("ann", "bob")
    ])
    db.active_emails |= {"ann@acme.test", "bob@acme.test"}
    await db.on_new_record_groups([(SimpleNamespace(external_group_id=drive, id=f"rg-{drive}"), []) for drive in DRIVES])
    return db


async def the_processor_leaves(before: FileRecord, after: FileRecord) -> bool:
    """Whether the processor takes the stored record out of ann's drive when it writes it again so."""
    processor, store = _make_processor(), _make_tx_store()
    store.get_record_by_external_id = AsyncMock(side_effect=lambda *, connector_id, external_id, **_: before if external_id == "file" else None)
    store.get_record_group_by_external_id = AsyncMock(side_effect=lambda *, connector_id, external_id: SimpleNamespace(
        id=f"rg-{external_id}", is_deleted_at_source=False) if external_id in DRIVES else None)
    store.link_record_to_group = AsyncMock(return_value=0)
    await processor._process_record(after, [], store)
    return any(c.kwargs["leaving_group_id"] == "rg-u-ann" for c in store.link_record_to_group.await_args_list)


class TestTheCrossGroupRule:
    @pytest.mark.parametrize(("mine", "theirs"), [
        ("u-ann", "u-ann"), ("u-ann", "u-cat"), ("u-ann", None), (None, "u-cat"), (None, None),
        ("u-out", "u-out"), ("u-out", "u-cat"), ("u-out", None), ("u-ann", "u-out"), (None, "u-out"),
    ])
    async def test_the_fakes_rule_is_the_processors(self, mine: str | None, theirs: str | None) -> None:
        """u-out's drive is named but not stored, as that of an owner who was never synced."""
        child, parent = record("child", parent="top", group=mine), record("top", group=theirs)

        fakes = (await stored())._in_other_group(child, parent)
        processor = DataSourceEntitiesProcessor._parent_in_other_group(
            parent, child.record_group_id if child.external_record_group_id else None, child.external_record_group_id,
        )

        assert fakes is processor

    @pytest.mark.parametrize("inherit_at_write", [False, True], ids=["read-time", "write-time"])
    @pytest.mark.parametrize("shared", [[], ["0S:bob@acme.test"]], ids=["", "listing a Shared with Me"])
    @pytest.mark.parametrize("names", [None, "u-out", "u-cat"], ids=["no drive", "a drive that is not stored", "cat's drive"])
    @pytest.mark.parametrize("left_behind", [False, True], ids=["", "its node names no drive any more"])
    async def test_a_write_takes_a_record_out_of_the_drive_it_is_in_as_the_processor_does(
        self, left_behind: bool, names: str | None, shared: list[str], inherit_at_write: bool,
    ) -> None:
        """A file at the top of ann's drive is written again under a folder of someone else."""
        db = await stored(inherit_at_write=inherit_at_write)
        db.record_group_permissions["u-ann"] = [grant("ann@acme.test")]
        await db.on_new_records([(record("file"), []), (record("top", group=names), [])])
        before, after = record("file"), record("file", parent="top", group=names)
        if left_behind:
            before = record("file", parent="top", group=None)
            await db.on_new_records([(before, [])])
        after.shared_with_me_record_group_ids = list(shared)

        await db.on_new_records([(after, [])])

        leaves = await the_processor_leaves(before, after)
        assert ("file" not in db.readable("ann@acme.test")) is leaves is (not left_behind and bool(names or shared))
        found = {r["externalRecordId"] for r in await db.get_records_owned_by(CONNECTOR, [], ["u-ann"])}
        assert ("file" in found) is not leaves, "the stores find a drive's records by that link"

    async def test_a_parent_of_another_drive_lends_no_audience(self) -> None:
        """bob reads Top (in cat's drive); a file under it in ann's drive is not read through it."""
        db = await stored()
        await db.on_new_records([(record("top", group="u-cat"), [grant("bob@acme.test")])])
        await db.on_new_records([(record("child", parent="top", group="u-ann"), [])])

        assert db.readable("bob@acme.test") == {"top"}

    async def test_a_parent_in_the_same_drive_lends_its_audience(self) -> None:
        db = await stored()
        await db.on_new_records([(record("top"), [grant("bob@acme.test")]), (record("child", parent="top"), [])])

        assert db.readable("bob@acme.test") == {"top", "child"}


class TestTheInheritFlag:
    @pytest.mark.parametrize("inherit_at_write", [False, True], ids=["read time", "write time"])
    async def test_a_record_that_inherits_nothing_is_read_only_through_its_own_grants(self, inherit_at_write: bool) -> None:
        db = await stored(inherit_at_write=inherit_at_write)
        await db.on_new_records([(record("top"), [grant("bob@acme.test")])])
        await db.on_new_records([(record("child", parent="top", inherits=False), [])])

        assert db.readable("bob@acme.test") == {"top"}
        assert await db.get_users_with_permission_to_node("rec-child", "records") == []


class TestInheritanceFixedAtWrite:
    async def test_a_child_written_before_its_parent_joins_its_drive_keeps_its_drives_audience(self) -> None:
        """Sub is written into cat's drive while Team, above it, is still stored in ann's: Sub inherits cat's drive.
        Team joins cat's drive later, and the processor does not link Sub to it again, so Team's reader bob does not
        read Sub. Read-time inheritance would hide this."""
        db = await stored(inherit_at_write=True)
        await db.on_new_records([(record("team", group="u-ann"), [grant("bob@acme.test")])])
        await db.on_new_records([(record("sub", parent="team", group="u-cat"), [])])
        await db.on_new_records([(record("team", group="u-cat"), [grant("bob@acme.test")])])

        assert db.readable("bob@acme.test") == {"team"}
        assert db.inherits["sub"] == ("group", "u-cat")

    async def test_written_parents_first_a_child_inherits_from_its_parent(self) -> None:
        db = await stored(inherit_at_write=True)
        await db.on_new_records([(record("team", group="u-cat"), [grant("bob@acme.test")])])
        await db.on_new_records([(record("sub", parent="team", group="u-cat"), [])])

        assert db.readable("bob@acme.test") == {"team", "sub"}

    async def test_a_child_left_in_another_drive_takes_its_own_drives_audience(self) -> None:
        """Team leaves ann's drive for cat's; Sub, still stored in ann's, stops inheriting from it
        (``_hand_children_back_to_their_groups``)."""
        db = await stored(inherit_at_write=True)
        await db.on_new_records([(record("team", group="u-ann"), [grant("bob@acme.test")])])
        await db.on_new_records([(record("sub", parent="team", group="u-ann"), [])])
        assert db.readable("bob@acme.test") == {"team", "sub"}

        await db.on_new_records([(record("team", group="u-cat"), [grant("bob@acme.test")])])

        assert db.inherits["sub"] == ("group", "u-ann")
        assert db.readable("bob@acme.test") == {"team"}

    @pytest.mark.parametrize("group", [None, "u-out"])
    async def test_a_child_keeps_its_parent_when_that_leaves_for_a_drive_that_is_not_stored(self, group: str | None) -> None:
        """Only a folder that joins a stored drive hands its children back."""
        db = await stored(inherit_at_write=True)
        await db.on_new_records([(record("team", group="u-ann"), [grant("bob@acme.test")])])
        await db.on_new_records([(record("sub", parent="team", group="u-ann"), [])])

        await db.on_new_records([(record("team", group=group), [grant("bob@acme.test")])])

        assert db.inherits["sub"] == ("parent", "team")

    async def test_a_child_written_under_a_folder_not_stored_yet_inherits_from_it_once_it_is(self) -> None:
        """A placeholder stands in for a folder not stored yet: the child inherits from it, and from the folder once
        it is written in the same drive."""
        db = await stored(inherit_at_write=True)
        await db.on_new_records([(record("sub", parent="team"), [])])
        assert db.readable("bob@acme.test") == set()

        await db.on_new_records([(record("team"), [grant("bob@acme.test")])])

        assert db.readable("bob@acme.test") == {"team", "sub"}


class TestTheUnlink:
    """A full sync's unlink takes every edge of the records it missed and keeps their nodes, as the Neo4j and ArangoDB
    providers do (``unlink_nodes_missed_by_full_sync``, through ``_delete_all_edges_for_nodes``). The fakes do the
    same (``FakeBoxRecordsDb.unlink``), so a behaviour test sees what the stores keep after it."""

    async def test_an_unlinked_record_keeps_its_node_and_is_read_by_nobody(self) -> None:
        db = await stored()
        await db.on_new_records([(record("top"), [grant("bob@acme.test")]), (record("child", parent="top"), [])])
        assert db.readable("bob@acme.test") == {"top", "child"}

        db.unlink("top")

        assert "top" in db.records and not db.live("top") and db.live("child")
        assert (await db.get_record_by_external_id(CONNECTOR, "top")).id == "rec-top"
        assert db.access("top") == set()
        # Its edges went, the one its child inherited through among them.
        assert db.readable("bob@acme.test") == set() and db.readable("ann@acme.test") == set()

    async def test_an_unlinked_record_is_no_longer_owned_but_is_still_found_by_its_place(self) -> None:
        """Its owner's edges go with the rest, so a read by owner or drive no longer finds it; its stored fields stay,
        so a read of what is stored under a folder still does."""
        db = await stored()
        await db.on_new_records([(record("top"), []), (record("child", parent="top"), [])])

        db.unlink("child")

        owned = await db.get_records_owned_by(CONNECTOR, ["ann@acme.test"], ["u-ann"])
        assert [r["externalRecordId"] for r in owned] == ["top"]
        assert [r.external_record_id for r in await db.get_records_by_parent(CONNECTOR, "top")] == ["child"]

    async def test_a_record_written_again_after_its_unlink_is_linked_again(self) -> None:
        db = await stored()
        await db.on_new_records([(record("top"), [grant("bob@acme.test")])])
        db.unlink("top")

        await db.on_new_records([(record("top"), [grant("bob@acme.test")])])

        assert db.live("top") and db.readable("bob@acme.test") == {"top"}
