"""A permission change written through the processor drops the connector's cached
access lists once it has committed, so a user who lost access stops finding the
records in search without waiting for the sync to end or the entry to expire."""

import asyncio
from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import Connectors, OriginTypes
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.models.entities import AppRole, AppUserGroup, FileRecord, RecordType, User

ORG = "org-1"
CONNECTOR = "conn-1"
_NOTIFY = (
    "app.connectors.core.base.data_processor.data_source_entities_processor."
    "notify_connector_permissions_changed"
)


@pytest.fixture
def events() -> list:
    return []


@pytest.fixture
def notify(events) -> Iterator[AsyncMock]:
    async def record(connector_id, org_id=None) -> None:
        events.append(("drop", connector_id, org_id))

    with patch(_NOTIFY, new=AsyncMock(side_effect=record)) as mock:
        yield mock


def _placed_record(parent: str | None) -> FileRecord:
    return FileRecord(
        id="rec-1", external_record_id="ext-1", record_name="a.txt", record_type=RecordType.FILE, version=0,
        origin=OriginTypes.CONNECTOR, connector_name=Connectors.GOOGLE_DRIVE_WORKSPACE, connector_id=CONNECTOR,
        external_record_group_id="drive-1", record_group_id="rg-1", parent_external_record_id=parent, is_file=True,
    )


def _processor(tx_store, events) -> DataSourceEntitiesProcessor:
    async def commit(*_exc_info) -> bool:
        events.append("commit")
        return False

    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=tx_store)
    ctx.__aexit__ = AsyncMock(side_effect=commit)
    provider = MagicMock()
    provider.transaction = MagicMock(return_value=ctx)
    proc = DataSourceEntitiesProcessor(MagicMock(), provider, AsyncMock())
    proc.org_id = ORG
    proc.messaging_producer = AsyncMock()
    return proc


def _record() -> FileRecord:
    return FileRecord(
        id="rec-1",
        org_id=ORG,
        external_record_id="ext-1",
        record_name="plan.txt",
        origin=OriginTypes.CONNECTOR.value,
        connector_name=Connectors.GOOGLE_DRIVE,
        connector_id=CONNECTOR,
        record_type=RecordType.FILE,
        version=1,
        mime_type="text/plain",
        is_file=True,
        extension="txt",
        size_in_bytes=1,
        weburl="https://example.com/plan.txt",
    )


def _user() -> User:
    return User(id="user-key", email="ana@example.com", org_id=ORG)


def _dropped_after_commit(events) -> None:
    assert events[-1] == ("drop", CONNECTOR, ORG)
    assert "commit" in events[: events.index(("drop", CONNECTOR, ORG))]


class TestRemovalsDropTheConnector:
    async def test_member_removed_from_group(self, notify, events) -> None:
        tx = AsyncMock()
        tx.get_user_by_email = AsyncMock(return_value=_user())
        tx.get_user_group_by_external_id = AsyncMock(return_value=MagicMock(id="grp-key", name="Finance"))
        tx.batch_delete_edges = AsyncMock(return_value=1)
        proc = _processor(tx, events)

        assert await proc.on_user_group_member_removed("grp-ext", "ana@example.com", CONNECTOR) is True

        _dropped_after_commit(events)

    async def test_member_who_was_not_in_the_group_drops_nothing(self, notify, events) -> None:
        tx = AsyncMock()
        tx.get_user_by_email = AsyncMock(return_value=_user())
        tx.get_user_group_by_external_id = AsyncMock(return_value=MagicMock(id="grp-key", name="Finance"))
        tx.batch_delete_edges = AsyncMock(return_value=0)
        proc = _processor(tx, events)

        assert await proc.on_user_group_member_removed("grp-ext", "ana@example.com", CONNECTOR) is False

        notify.assert_not_called()

    async def test_group_deleted(self, notify, events) -> None:
        tx = AsyncMock()
        tx.get_user_group_by_external_id = AsyncMock(return_value=MagicMock(id="grp-key", name="Finance"))
        proc = _processor(tx, events)

        await proc.on_user_group_deleted("grp-ext", CONNECTOR)

        _dropped_after_commit(events)

    async def test_role_deleted(self, notify, events) -> None:
        tx = AsyncMock()
        tx.get_app_role_by_external_id = AsyncMock(return_value=MagicMock(id="role-key", name="Viewer"))
        proc = _processor(tx, events)

        await proc.on_app_role_deleted("role-ext", CONNECTOR)

        _dropped_after_commit(events)

    async def test_record_group_deleted(self, notify, events) -> None:
        tx = AsyncMock()
        tx.get_record_group_by_external_id = AsyncMock(return_value=MagicMock(id="rg-key", name="Shared"))
        proc = _processor(tx, events)

        with patch(
            "app.connectors.core.base.data_processor.data_source_entities_processor.is_soft_delete_enabled",
            new=AsyncMock(return_value=False),
        ):
            assert await proc.on_record_group_deleted("rg-ext", CONNECTOR) is True

        _dropped_after_commit(events)

    async def test_record_unshared_from_a_user(self, notify, events) -> None:
        tx = AsyncMock()
        tx.get_user_by_email = AsyncMock(return_value=_user())
        tx.batch_delete_edges = AsyncMock(return_value=1)
        tx.get_record_by_key = AsyncMock(return_value={"id": "rec-1", "connectorId": CONNECTOR})
        proc = _processor(tx, events)

        await proc.delete_permission_from_record("rec-1", "ana@example.com")

        tx.get_record_by_key.assert_awaited_once_with("rec-1", raise_on_error=True)
        _dropped_after_commit(events)

    async def test_unshare_with_the_callers_connector_reads_no_record(self, notify, events) -> None:
        tx = AsyncMock()
        tx.get_user_by_email = AsyncMock(return_value=_user())
        tx.batch_delete_edges = AsyncMock(return_value=1)
        proc = _processor(tx, events)

        await proc.delete_permission_from_record("rec-1", "ana@example.com", connector_id=CONNECTOR)

        tx.get_record_by_key.assert_not_called()
        _dropped_after_commit(events)

    async def test_unreadable_record_fails_before_the_delete(self, notify, events) -> None:
        """Read after the delete, a failed lookup lost the drop for good: the edge
        was gone, so the retry found nothing to delete and never dropped either."""
        tx = AsyncMock()
        tx.get_user_by_email = AsyncMock(return_value=_user())
        tx.get_record_by_key = AsyncMock(side_effect=RuntimeError("graph down"))
        tx.batch_delete_edges = AsyncMock(return_value=1)
        proc = _processor(tx, events)

        with pytest.raises(RuntimeError):
            await proc.delete_permission_from_record("rec-1", "ana@example.com")

        tx.batch_delete_edges.assert_not_called()
        notify.assert_not_called()

    async def test_users_own_grants_go_from_many_records_in_one_write_per_batch(self, notify, events) -> None:
        tx = AsyncMock()
        tx.get_user_by_email = AsyncMock(return_value=_user())
        # Each store's edge shape: ArangoDB `_from`; Neo4j and PostgreSQL from_collection / from_id.
        tx.get_edges_to_node = AsyncMock(side_effect=[
            [{"_from": "users/user-key"}, {"_from": "groups/g-1"}],
            [{"from_collection": "users", "from_id": "user-key"}, {"from_collection": "users", "from_id": "other"}],
            [],
        ])
        tx.batch_delete_edges = AsyncMock(return_value=2)
        proc = _processor(tx, events)

        removed = await proc.remove_user_grants_from_records(["rec-1", "rec-2", "rec-3"], {"ana@example.com"}, CONNECTOR)

        assert removed == 2
        edges = tx.batch_delete_edges.await_args.args[0]
        assert [(e["from_id"], e["to_id"]) for e in edges] == [("user-key", "rec-1"), ("user-key", "rec-2")]
        tx.batch_delete_edges.assert_awaited_once()
        _dropped_after_commit(events)

    async def test_a_batch_that_fails_after_an_earlier_one_deleted_still_drops_the_connector(
        self, notify, events
    ) -> None:
        tx = AsyncMock()
        tx.get_user_by_email = AsyncMock(return_value=_user())
        tx.get_edges_to_node = AsyncMock(side_effect=[[{"_from": "users/user-key"}], RuntimeError("graph down")])
        tx.batch_delete_edges = AsyncMock(return_value=1)
        proc = _processor(tx, events)

        with pytest.raises(RuntimeError):
            await proc.remove_user_grants_from_records(["rec-1", "rec-2"], {"ana@example.com"}, CONNECTOR, batch=1)

        tx.batch_delete_edges.assert_awaited_once()
        assert events[-1] == ("drop", CONNECTOR, ORG), "the first batch's deletes may have committed"

    async def test_an_unreadable_record_fails_the_removal(self, notify, events) -> None:
        tx = AsyncMock()
        tx.get_user_by_email = AsyncMock(return_value=_user())
        tx.get_edges_to_node = AsyncMock(side_effect=RuntimeError("graph down"))
        proc = _processor(tx, events)

        with pytest.raises(RuntimeError):
            await proc.remove_user_grants_from_records(["rec-1"], {"ana@example.com"}, CONNECTOR)

        tx.batch_delete_edges.assert_not_called()

    async def test_every_grant_on_records_goes_whoever_holds_it_in_one_write_per_batch(self, notify, events) -> None:
        tx = AsyncMock()
        tx.get_edges_to_node = AsyncMock(side_effect=[
            [{"_from": "users/user-key"}, {"_from": "groups/g-1"}],
            [{"from_collection": "organizations", "from_id": ORG}, {"from_collection": "users", "from_id": "other"}],
            [],
        ])
        tx.batch_delete_edges = AsyncMock(side_effect=[2, 2])
        proc = _processor(tx, events)

        removed = await proc.remove_grants_from_records(["rec-1", "rec-2", "rec-3"], CONNECTOR, batch=1)

        assert removed == 4
        batches = [[(e["from_collection"], e["from_id"], e["to_id"]) for e in call.args[0]] for call in tx.batch_delete_edges.await_args_list]
        assert batches == [[("users", "user-key", "rec-1"), ("groups", "g-1", "rec-1")],
                           [("organizations", ORG, "rec-2"), ("users", "other", "rec-2")]]
        assert tx.get_edges_to_node.await_args_list[0].args == ("records/rec-1", "permission")
        _dropped_after_commit(events)

    async def test_records_holding_no_grant_drop_nothing(self, notify, events) -> None:
        tx = AsyncMock()
        tx.get_edges_to_node = AsyncMock(return_value=[])
        proc = _processor(tx, events)

        assert await proc.remove_grants_from_records(["rec-1"], CONNECTOR) == 0
        assert await proc.remove_grants_from_records([], CONNECTOR) == 0

        tx.batch_delete_edges.assert_not_called()
        notify.assert_not_called()

    async def test_a_removal_that_fails_after_a_batch_deleted_still_drops_the_connector(self, notify, events) -> None:
        tx = AsyncMock()
        tx.get_edges_to_node = AsyncMock(side_effect=[[{"_from": "users/user-key"}], RuntimeError("graph down")])
        tx.batch_delete_edges = AsyncMock(return_value=1)
        proc = _processor(tx, events)

        with pytest.raises(RuntimeError):
            await proc.remove_grants_from_records(["rec-1", "rec-2"], CONNECTOR, batch=1)

        tx.batch_delete_edges.assert_awaited_once()
        assert events[-1] == ("drop", CONNECTOR, ORG), "the first batch's deletes may have committed"

    async def test_record_unshared_from_a_group_deletes_that_groups_edge(self, notify, events) -> None:
        tx = AsyncMock()
        tx.get_user_group_by_external_id = AsyncMock(return_value=MagicMock(id="g-1"))
        tx.batch_delete_edges = AsyncMock(return_value=1)
        proc = _processor(tx, events)

        await proc.delete_group_permission_from_record("rec-1", "workspace-members", CONNECTOR)

        edges = tx.batch_delete_edges.await_args.args[0]
        assert [(e["from_id"], e["to_id"]) for e in edges] == [("g-1", "rec-1")]
        _dropped_after_commit(events)

    async def test_record_unshared_from_a_group_the_store_does_not_hold_deletes_nothing(self, notify, events) -> None:
        tx = AsyncMock()
        tx.get_user_group_by_external_id = AsyncMock(return_value=None)
        proc = _processor(tx, events)

        await proc.delete_group_permission_from_record("rec-1", "workspace-members", CONNECTOR)

        tx.batch_delete_edges.assert_not_called()
        notify.assert_not_called()

    async def test_every_grant_on_an_owners_records_goes_for_a_member_or_a_person(self, notify, events) -> None:
        tx = AsyncMock()
        tx.get_users_by_emails = AsyncMock(return_value={"ana@example.com": _user()})
        tx.get_people_by_emails = AsyncMock(return_value={"bo@example.com": ["person-key"]})
        tx.remove_grants_on_records_owned_by = AsyncMock(return_value=3)
        proc = _processor(tx, events)

        removed = await proc.remove_grants_on_records_owned_by(
            CONNECTOR, ["Ana@Example.com", "bo@example.com", "cy@example.com"], ["box-ana"],
        )

        assert removed == 3
        tx.remove_grants_on_records_owned_by.assert_awaited_once_with(CONNECTOR, ["person-key", "user-key"], ["box-ana"])
        # A record names a person only while no member holds the email: every unmatched one in one read, by the org's key.
        tx.get_people_by_emails.assert_awaited_once_with(["bo@example.com", "cy@example.com"], ORG)
        _dropped_after_commit(events)

    async def test_every_person_sharing_an_owners_address_loses_the_grants(self, notify, events) -> None:
        """Two people can hold one address; content linked to either is the owner's."""
        tx = AsyncMock()
        tx.get_users_by_emails = AsyncMock(return_value={})
        tx.get_people_by_emails = AsyncMock(return_value={"bo@example.com": ["person-1", "person-2"]})
        tx.remove_grants_on_records_owned_by = AsyncMock(return_value=2)
        proc = _processor(tx, events)

        assert await proc.remove_grants_on_records_owned_by(CONNECTOR, ["bo@example.com"]) == 2
        tx.remove_grants_on_records_owned_by.assert_awaited_once_with(CONNECTOR, ["person-1", "person-2"], [])
        _dropped_after_commit(events)

    async def test_an_owners_drive_alone_is_enough_to_take_the_grants(self, notify, events) -> None:
        """Records written before owners were stored are found through the owner's drive even when no owner node matches."""
        tx = AsyncMock()
        tx.get_users_by_emails = AsyncMock(return_value={})
        tx.get_people_by_emails = AsyncMock(return_value={})
        tx.remove_grants_on_records_owned_by = AsyncMock(return_value=2)
        proc = _processor(tx, events)

        assert await proc.remove_grants_on_records_owned_by(CONNECTOR, ["gone@example.com"], ["box-gone"]) == 2
        tx.remove_grants_on_records_owned_by.assert_awaited_once_with(CONNECTOR, [], ["box-gone"])
        _dropped_after_commit(events)

    async def test_an_owners_records_are_read_by_the_same_owners_and_drives(self, notify, events) -> None:
        tx = AsyncMock()
        tx.get_users_by_emails = AsyncMock(return_value={"ana@example.com": _user()})
        tx.get_records_owned_by = AsyncMock(return_value=[{"externalRecordId": "x-1", "mimeType": "text/plain"}])
        proc = _processor(tx, events)

        assert await proc.get_records_owned_by(CONNECTOR, ["ana@example.com"], ["box-ana"]) == [
            {"externalRecordId": "x-1", "mimeType": "text/plain"},
        ]
        tx.get_records_owned_by.assert_awaited_once_with(CONNECTOR, ["user-key"], ["box-ana"])
        tx.get_people_by_emails.assert_not_awaited()
        assert await proc.get_records_owned_by(CONNECTOR, [], []) == []
        notify.assert_not_called()

    async def test_record_group_grantees_are_read_once_for_the_groups_asked(self, notify, events) -> None:
        tx = AsyncMock()
        tx.get_record_group_grantees = AsyncMock(return_value={"box-ana": ["user-key"]})
        proc = _processor(tx, events)

        assert await proc.get_record_group_grantees(CONNECTOR, ["box-ana", "box-bo", "box-ana", ""]) == {"box-ana": ["user-key"]}
        tx.get_record_group_grantees.assert_awaited_once_with(CONNECTOR, ["box-ana", "box-bo"])
        assert await proc.get_record_group_grantees(CONNECTOR, []) == {}
        notify.assert_not_called()

    async def test_an_owner_whose_records_hold_no_grant_drops_nothing(self, notify, events) -> None:
        """Run on every sync for every owner the source hides: finding nothing to take must not drop the cache each time."""
        tx = AsyncMock()
        tx.get_users_by_emails = AsyncMock(return_value={"ana@example.com": _user()})
        tx.remove_grants_on_records_owned_by = AsyncMock(return_value=0)
        proc = _processor(tx, events)

        assert await proc.remove_grants_on_records_owned_by(CONNECTOR, ["ana@example.com"]) == 0
        notify.assert_not_called()

    async def test_a_failed_removal_of_an_owners_grants_still_drops_the_connector(self, notify, events) -> None:
        tx = AsyncMock()
        tx.get_users_by_emails = AsyncMock(return_value={"ana@example.com": _user()})
        tx.remove_grants_on_records_owned_by = AsyncMock(side_effect=RuntimeError("graph down"))
        proc = _processor(tx, events)

        with pytest.raises(RuntimeError):
            await proc.remove_grants_on_records_owned_by(CONNECTOR, ["ana@example.com"])
        assert events[-1] == ("drop", CONNECTOR, ORG), "part of it may have committed"

    async def test_record_that_stops_inheriting_loses_its_edges_to_the_records_it_inherited_from(self, notify, events) -> None:
        tx = AsyncMock()
        tx.get_edges_from_node = AsyncMock(return_value=[{"_from": "records/rec-1", "_to": "records/parent-1"}])
        proc = _processor(tx, events)

        await proc.stop_inheriting_permissions("rec-1", CONNECTOR)

        tx.delete_inherit_permissions_relation_record.assert_awaited_once_with("rec-1", "parent-1")
        _dropped_after_commit(events)

    async def test_record_that_stops_inheriting_from_a_record_group_loses_that_edge_too(self, notify, events) -> None:
        tx = AsyncMock()
        tx.get_edges_from_node = AsyncMock(return_value=[{"_from": "records/rec-1", "_to": "recordGroups/rg-1"}])
        proc = _processor(tx, events)

        await proc.stop_inheriting_permissions("rec-1", CONNECTOR)

        tx.delete_inherit_permissions_relation_record_group.assert_awaited_once_with("rec-1", "rg-1")
        tx.delete_inherit_permissions_relation_record.assert_not_called()

    @pytest.mark.parametrize("parent", ["folder-1", None], ids=["in-a-folder", "at-the-root"])
    async def test_a_record_taken_out_of_its_place_keeps_its_group_and_its_own_grants(self, notify, events, parent) -> None:
        tx = AsyncMock()
        record = _placed_record(parent)
        tx.get_record_by_external_id = AsyncMock(return_value=record)
        above = "records/parent-1" if parent else "recordGroups/rg-1"
        tx.get_edges_from_node = AsyncMock(return_value=[{"_from": "records/rec-1", "_to": above}])
        proc = _processor(tx, events)
        proc._link_record_to_group = AsyncMock()

        assert await proc.forget_record_place(record) is True

        if parent:
            tx.delete_inherit_permissions_relation_record.assert_awaited_once_with("rec-1", "parent-1")
            tx.delete_parent_child_edge_to_record.assert_awaited_once_with("rec-1")
            tx.batch_update_nodes.assert_awaited_once_with([{"id": "rec-1", "externalParentId": None}], "records")
            linked = proc._link_record_to_group.await_args.args[0]
            assert (linked.parent_external_record_id, linked.inherit_permissions) == (None, False)
        else:
            tx.delete_inherit_permissions_relation_record_group.assert_awaited_once_with("rec-1", "rg-1")
            tx.batch_update_nodes.assert_not_awaited()
        tx.batch_delete_edges.assert_not_awaited()
        _dropped_after_commit(events)

    async def test_a_deadlock_repeats_the_whole_write_in_one_real_transaction(self, notify, events) -> None:
        """Real on every store (``explicit``), so one stopped partway leaves neither the folder nor the edge alone."""
        deadlock = type("TransientError", (Exception,), {})
        tx = AsyncMock()
        tx.get_record_by_external_id = AsyncMock(return_value=_placed_record("folder-ext"))
        tx.get_edges_from_node = AsyncMock(return_value=[{"_to": "records/folder-1"}])
        tx.delete_parent_child_edge_to_record = AsyncMock(side_effect=[deadlock("DeadlockDetected"), None])
        proc = _processor(tx, events)
        proc._link_record_to_group = AsyncMock()
        begin = MagicMock(side_effect=proc.data_store_provider.transaction)
        proc.data_store_provider.transaction = begin

        assert await proc.forget_record_place(_placed_record("folder-ext")) is True

        assert [c.kwargs for c in begin.call_args_list] == [{"explicit": True}] * 2
        assert tx.delete_inherit_permissions_relation_record.await_count == 2 and tx.batch_update_nodes.await_count == 1
        notify.assert_called_once()

    async def test_a_repeat_after_a_stop_before_the_drop_writes_nothing_and_drops_the_lists(self, notify, events) -> None:
        """The write is stored and the run stops before the cached access lists are dropped: the repeat drops them."""
        tx = AsyncMock()
        tx.get_record_by_external_id = AsyncMock(return_value=_placed_record("folder-ext"))
        tx.get_edges_from_node = AsyncMock(return_value=[{"_to": "records/folder-1"}])
        proc = _processor(tx, events)
        proc._link_record_to_group = AsyncMock()
        with patch(_NOTIFY, new=AsyncMock(side_effect=asyncio.CancelledError)), pytest.raises(asyncio.CancelledError):
            await proc.forget_record_place(_placed_record("folder-ext"))
        assert events == ["commit"]
        notify.assert_not_called()

        tx.reset_mock()
        tx.get_record_by_external_id.return_value = _placed_record(None)
        tx.get_edges_from_node.return_value = []
        assert await proc.forget_record_place(_placed_record(None)) is False

        assert [c[0] for c in tx.mock_calls] == ["get_record_by_external_id", "get_edges_from_node"]
        assert events[1:] == ["commit", ("drop", CONNECTOR, ORG)]

    @pytest.mark.parametrize("stored", ["deleted", "placed-elsewhere"])
    async def test_a_record_deleted_or_placed_again_since_it_was_read_is_left_alone(self, notify, events, stored) -> None:
        tx = AsyncMock()
        tx.get_record_by_external_id = AsyncMock(return_value=None if stored == "deleted" else _placed_record("folder-2"))
        proc = _processor(tx, events)

        assert await proc.forget_record_place(_placed_record("folder-1")) is False

        assert [c[0] for c in tx.mock_calls] == ["get_record_by_external_id"]
        notify.assert_not_called()

    async def test_whether_a_record_inherits_is_not_answered_by_a_failed_read_when_told_to_raise(self, notify, events) -> None:
        async def edges(*_: object, raise_on_error: bool = False) -> list:
            if raise_on_error:
                raise ConnectionError("the store did not answer")
            return []  # what the stores answer for a failed read otherwise

        tx = AsyncMock()
        tx.get_edges_from_node = AsyncMock(side_effect=edges)
        proc = _processor(tx, events)

        assert await proc.inheritance_when_unreadable("records", "rec-1") is False
        with pytest.raises(ConnectionError):
            await proc.inheritance_when_unreadable("records", "rec-1", raise_on_error=True)

    async def test_record_that_inherits_nothing_has_nothing_to_stop(self, notify, events) -> None:
        tx = AsyncMock()
        tx.get_edges_from_node = AsyncMock(return_value=[])
        proc = _processor(tx, events)

        await proc.stop_inheriting_permissions("rec-1", CONNECTOR)

        tx.delete_inherit_permissions_relation_record.assert_not_called()
        notify.assert_not_called()

    async def test_user_access_removed_from_a_folder_item(self, notify, events) -> None:
        tx = AsyncMock()
        proc = _processor(tx, events)

        await proc.remove_user_access_to_record(CONNECTOR, "ext-1", "user-key")

        _dropped_after_commit(events)

    async def test_record_permissions_replaced(self, notify, events) -> None:
        tx = AsyncMock()
        tx.get_edges_from_node = AsyncMock(return_value=[{"to_id": "rg-key"}])
        tx.get_record_group_by_external_id = AsyncMock(return_value=None)
        proc = _processor(tx, events)
        record = _record()
        record.shared_with_me_record_group_ids = []

        await proc.on_updated_record_permissions(record, [])

        tx.replace_record_permissions.assert_awaited_once()
        _dropped_after_commit(events)

    async def test_existing_group_membership_rewritten(self, notify, events) -> None:
        tx = AsyncMock()
        tx.get_user_group_by_external_id = AsyncMock(return_value=MagicMock(id="grp-key"))
        proc = _processor(tx, events)
        group = AppUserGroup(
            app_name=Connectors.GOOGLE_DRIVE, connector_id=CONNECTOR,
            source_user_group_id="grp-ext", name="Finance", org_id=ORG,
        )

        await proc.on_new_user_groups([(group, [])])

        tx.replace_edges_to.assert_awaited_once()
        _dropped_after_commit(events)

    async def test_new_group_drops_nothing(self, notify, events) -> None:
        tx = AsyncMock()
        tx.get_user_group_by_external_id = AsyncMock(return_value=None)
        proc = _processor(tx, events)
        group = AppUserGroup(
            app_name=Connectors.GOOGLE_DRIVE, connector_id=CONNECTOR,
            source_user_group_id="grp-ext", name="Finance", org_id=ORG,
        )

        await proc.on_new_user_groups([(group, [])])

        notify.assert_not_called()

    async def test_existing_role_membership_rewritten(self, notify, events) -> None:
        tx = AsyncMock()
        tx.get_app_role_by_external_id = AsyncMock(return_value=MagicMock(id="role-key"))
        proc = _processor(tx, events)
        role = AppRole(
            app_name=Connectors.GOOGLE_DRIVE, connector_id=CONNECTOR,
            source_role_id="role-ext", name="Viewer", org_id=ORG,
        )

        await proc.on_new_app_roles([(role, [])])

        _dropped_after_commit(events)

    async def test_record_moved_to_another_group(self, notify, events) -> None:
        proc = _processor(AsyncMock(), events)
        proc.messaging_producer.send_messages = AsyncMock(return_value=[True])

        await proc._publish_membership_sync([("vrid-1", CONNECTOR), ("vrid-2", CONNECTOR)])

        notify.assert_awaited_once_with(CONNECTOR, ORG)

    async def test_failed_write_drops_nothing(self, notify, events) -> None:
        tx = AsyncMock()
        tx.get_user_by_email = AsyncMock(return_value=_user())
        tx.get_user_group_by_external_id = AsyncMock(return_value=MagicMock(id="grp-key", name="Finance"))
        tx.batch_delete_edges = AsyncMock(side_effect=RuntimeError("graph down"))
        proc = _processor(tx, events)

        with pytest.raises(RuntimeError):
            await proc.on_user_group_member_removed("grp-ext", "ana@example.com", CONNECTOR)

        notify.assert_not_called()


class TestTheAffectedOrgIsDropped:
    async def test_record_permissions_use_the_records_org(self, notify, events) -> None:
        tx = AsyncMock()
        tx.get_edges_from_node = AsyncMock(return_value=[{"to_id": "rg-key"}])
        tx.get_record_group_by_external_id = AsyncMock(return_value=None)
        proc = _processor(tx, events)
        record = _record()
        record.org_id = "org-9"
        record.shared_with_me_record_group_ids = []

        await proc.on_updated_record_permissions(record, [])

        notify.assert_awaited_once_with(CONNECTOR, "org-9")

    async def test_processor_org_is_the_fallback(self, notify, events) -> None:
        proc = _processor(AsyncMock(), events)

        await proc._access_changed([CONNECTOR])

        notify.assert_awaited_once_with(CONNECTOR, ORG)


def _existing(group_id: str = "rg-key") -> FileRecord:
    existing = _record()
    existing.record_group_id = group_id
    return existing


class TestInheritedAccessRemovedInPlace:
    """A record that stays in its group but stops inheriting from it loses that
    group's access without moving, so no membership refresh ever covered it."""

    async def test_inherit_edge_removed_marks_the_connector(self, events) -> None:
        tx = AsyncMock()
        tx.link_record_to_group = AsyncMock(return_value=1)
        proc = _processor(tx, events)
        record = _record()
        record.inherit_permissions = False
        narrowed: set[str] = set()

        moved = await proc._link_record_to_group(record, "rg-key", tx, _existing(), narrowed)

        assert moved is False
        assert narrowed == {CONNECTOR}
        tx.link_record_to_group.assert_awaited_once()
        # The write counts what it removed; reading the edge first cost a round trip per record per sync.
        tx.get_edge.assert_not_called()

    async def test_no_inherit_edge_to_remove_marks_nothing(self, events) -> None:
        tx = AsyncMock()
        tx.link_record_to_group = AsyncMock(return_value=0)
        proc = _processor(tx, events)
        record = _record()
        record.inherit_permissions = False
        narrowed: set[str] = set()

        await proc._link_record_to_group(record, "rg-key", tx, _existing(), narrowed)

        assert narrowed == set()
        tx.get_edge.assert_not_called()

    async def test_still_inheriting_reads_nothing(self, events) -> None:
        tx = AsyncMock()
        tx.link_record_to_group = AsyncMock(return_value=0)
        proc = _processor(tx, events)
        record = _record()
        record.inherit_permissions = True
        narrowed: set[str] = set()

        await proc._link_record_to_group(record, "rg-key", tx, _existing(), narrowed)

        tx.get_edge.assert_not_called()
        assert narrowed == set()

    async def test_leaving_a_group_marks_the_connector(self, events) -> None:
        tx = AsyncMock()
        tx.link_record_to_group = AsyncMock(return_value=0)
        proc = _processor(tx, events)
        narrowed: set[str] = set()

        await proc._link_record_to_group(_record(), "rg-new", tx, _existing("rg-old"), narrowed)

        assert narrowed == {CONNECTOR}

    async def test_metadata_update_drops_after_commit(self, notify, events) -> None:
        tx = AsyncMock()
        tx.get_record_by_external_id = AsyncMock(return_value=None)
        proc = _processor(tx, events)

        async def narrowing(record, permissions, tx_store, moved, **kwargs) -> tuple[None, list]:
            kwargs["narrowed_connectors"].add(CONNECTOR)
            return None, []

        with patch.object(proc, "_process_record", new=AsyncMock(side_effect=narrowing)):
            await proc.on_record_metadata_update(_record())

        _dropped_after_commit(events)

    async def test_content_update_drops_after_commit(self, notify, events) -> None:
        proc = _processor(AsyncMock(), events)

        async def narrowing(record, permissions, tx_store, moved, **kwargs) -> tuple[None, list]:
            kwargs["narrowed_connectors"].add(CONNECTOR)
            return None, []

        with patch.object(proc, "_process_record", new=AsyncMock(side_effect=narrowing)):
            await proc.on_record_content_update(_record())

        _dropped_after_commit(events)


class TestTrashingDropsTheConnector:
    async def test_group_kept_for_the_trash(self, notify, events) -> None:
        tx = AsyncMock()
        tx.get_record_group_by_external_id = AsyncMock(return_value=MagicMock(id="rg-key", name="Shared"))
        tx.get_edges_to_node = AsyncMock(
            side_effect=lambda node, _collection: [{"_from": "records/rec-1"}] if node == "recordGroups/rg-key" else []
        )
        tx.get_record_by_key = AsyncMock(return_value={"recordGroupId": "rg-key"})
        tx.batch_update_nodes = AsyncMock(return_value=True)
        proc = _processor(tx, events)

        with patch(
            "app.connectors.core.base.data_processor.data_source_entities_processor.is_soft_delete_enabled",
            new=AsyncMock(return_value=True),
        ), patch.object(
            proc, "on_records_deleted_cascade", new=AsyncMock(return_value={"success": True})
        ) as trash:
            assert await proc.on_record_group_deleted("rg-ext", CONNECTOR) is True

        assert trash.await_args.args == (["rec-1"], CONNECTOR)
        assert trash.await_args.kwargs["soft_delete"] is True
        tx.batch_update_nodes.assert_awaited_once()
        tx.delete_nodes_and_edges.assert_not_called()
        _dropped_after_commit(events)

    async def test_trashed_records(self, notify, events) -> None:
        tx = AsyncMock()
        tx.soft_delete_records = AsyncMock(return_value={
            "soft_deleted_records": [{"record_id": "rec-1", "virtual_record_id": "vrid-1"}],
            "virtual_record_ids": ["vrid-1"],
            "org_id": ORG,
        })
        proc = _processor(tx, events)

        with patch(
            "app.connectors.core.base.data_processor.data_source_entities_processor.notify_kb_records_changed",
            new=AsyncMock(),
        ):
            await proc.on_records_soft_deleted(["rec-1"], CONNECTOR, delete_source="CONNECTOR")

        _dropped_after_commit(events)

    async def test_nothing_trashed_drops_nothing(self, notify, events) -> None:
        tx = AsyncMock()
        tx.soft_delete_records = AsyncMock(return_value={"soft_deleted_records": [], "virtual_record_ids": []})
        proc = _processor(tx, events)

        await proc.on_records_soft_deleted(["rec-1"], CONNECTOR, delete_source="CONNECTOR")

        notify.assert_not_called()


class TestAFailedGroupWrite:
    async def test_is_raised_and_marks_nothing(self, events) -> None:
        """The write is one statement or one transaction, so a failed one removed no edge."""
        tx = AsyncMock()
        tx.link_record_to_group = AsyncMock(side_effect=RuntimeError("graph down"))
        proc = _processor(tx, events)
        record = _record()
        record.inherit_permissions = False
        narrowed: set[str] = set()

        with pytest.raises(RuntimeError):
            await proc._link_record_to_group(record, "rg-key", tx, _existing(), narrowed)

        tx.get_edge.assert_not_called()
        assert narrowed == set()


def _deadlock() -> Exception:
    class TransientError(Exception):
        pass

    return TransientError("{neo4j_code: Neo.TransientError.Transaction.DeadlockDetected}")


class TestDropSurvivesARetriedWrite:
    """Without explicit transactions the inherit-edge delete commits on its own.
    A later step that deadlocks reruns the method, the retry finds no edge, and
    only the failed attempt knew the access had gone."""

    @pytest.fixture(autouse=True)
    def _no_backoff(self, monkeypatch) -> None:
        monkeypatch.setattr(
            "app.connectors.core.base.data_store.graph_data_store.asyncio.sleep", AsyncMock()
        )

    def _attempts(self, proc, tx) -> AsyncMock:
        tx.link_record_to_group = AsyncMock(side_effect=[1, 0])
        calls = {"n": 0}

        async def process(record, permissions, tx_store, moved=None, **kwargs) -> tuple[None, list]:
            calls["n"] += 1
            record.inherit_permissions = False
            await proc._link_record_to_group(
                record, "rg-key", tx_store, _existing(), kwargs["narrowed_connectors"]
            )
            if calls["n"] == 1:
                raise _deadlock()
            return None, []

        return AsyncMock(side_effect=process)

    async def test_content_update(self, notify, events) -> None:
        tx = AsyncMock()
        proc = _processor(tx, events)

        with patch.object(proc, "_process_record", new=self._attempts(proc, tx)):
            await proc.on_record_content_update(_record())

        assert tx.link_record_to_group.await_count == 2
        notify.assert_awaited_once_with(CONNECTOR, ORG)
        assert events.index("commit") < events.index(("drop", CONNECTOR, ORG))

    async def test_new_records(self, notify, events) -> None:
        tx = AsyncMock()
        tx.get_record_by_external_id = AsyncMock(return_value=None)
        proc = _processor(tx, events)

        with patch.object(proc, "_process_record", new=self._attempts(proc, tx)), patch.object(
            proc, "_snapshot_old_paths", new=AsyncMock(return_value={})
        ):
            await proc.on_new_records([(_record(), [])])

        notify.assert_awaited_once_with(CONNECTOR, ORG)
