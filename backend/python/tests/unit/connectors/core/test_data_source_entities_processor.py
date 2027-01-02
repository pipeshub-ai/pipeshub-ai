"""Tests targeting uncovered lines in data_source_entities_processor.py.

Focuses on:
- on_new_record_groups: parent/child relations, app edge, role/org/group permissions
- migrate_group_permissions_to_user: all branches
- on_app_role_deleted, on_record_group_deleted
- on_user_group_member_removed/added
- on_new_user_groups, on_new_app_roles: user-not-found paths
- _handle_related_external_records: edge deletion logging
- _link_record_to_group: group change, shared_with_me, inherit_permissions
- _handle_record_permissions: ROLE entity type
- add/delete_permission_to_record, get_app_creator_user
- _create_placeholder_parent_record: PULL_REQUEST type
- _delete_group_organization_edges
- update_record_group_name error path
- on_new_app_users error path
"""

import logging
import uuid
from typing import Never
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import (
    AccessRule,
    CollectionNames,
    DeleteSource,
    MimeTypes,
    OriginTypes,
    ProgressStatus,
    RecordRelations,
)
from app.config.constants.arangodb import (
    Connectors as ConnectorsEnum,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    ARANGO_NODE_ID_PARTS,
    PERMISSION_HIERARCHY,
    DataSourceEntitiesProcessor,
    RecordGroupWithPermissions,
    UserGroupWithMembers,
)
from app.connectors.core.sync.sync_progress import (
    ChangeKind,
    SyncProgress,
    reset_current_sync_progress,
    set_current_sync_progress,
)
from app.models.entities import (
    AppRole,
    AppUser,
    AppUserGroup,
    FileRecord,
    Person,
    ProjectRecord,
    PullRequestRecord,
    Record,
    RecordGroup,
    RecordGroupType,
    RecordType,
    RelatedExternalRecord,
    SQLTableRecord,
    SQLViewRecord,
    TicketRecord,
    User,
)
from app.models.permission import EntityType, Permission, PermissionType
from app.services.graph_db.common.record_visibility import RecordVisibility
from tests.support.log_capture import assert_not_logged_mock

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_processor():
    """Build a DataSourceEntitiesProcessor with all dependencies mocked."""
    logger = MagicMock()
    data_store_provider = MagicMock()
    config_service = AsyncMock()
    config_service.get_config.return_value = None    # no saved connector state
    proc = DataSourceEntitiesProcessor(logger, data_store_provider, config_service)
    proc.org_id = "org-1"
    proc.messaging_producer = AsyncMock()
    # Default: every record exists, every publish is acked, every CAS wins.
    # Tests that care override these.
    data_store_provider.get_existing_record_keys = AsyncMock(
        side_effect=lambda ids: set(ids)
    )
    data_store_provider.compare_and_set_indexing_status = AsyncMock(
        side_effect=lambda ids, expected, new_status: list(ids)
    )
    proc.messaging_producer.send_messages = AsyncMock(
        side_effect=lambda topic, messages: [True] * len(messages)
    )
    # Title events have their own tests (test_dsp_record_title_events.py); here they would only share send_messages.
    proc._publish_record_titles = AsyncMock()
    return proc


def _make_record(**overrides):
    """Build a minimal FileRecord for testing."""
    defaults = {
        "org_id": "org-1",
        "external_record_id": "ext-1",
        "record_name": "test_file.txt",
        "origin": OriginTypes.CONNECTOR.value,
        "connector_name": ConnectorsEnum.GOOGLE_MAIL,
        "connector_id": "conn-1",
        "record_type": RecordType.FILE,
        "version": 1,
        "mime_type": "text/plain",
        "source_created_at": 1000,
        "source_updated_at": 2000,
    }
    defaults.update(overrides)
    return FileRecord(
        is_file=True,
        extension="txt",
        size_in_bytes=100,
        weburl="https://example.com",
        **defaults,
    )


def _make_tx_store():
    """Create a fully mocked transaction store."""
    tx_store = AsyncMock()
    tx_store.replace_record_refs = AsyncMock(return_value=[])
    tx_store.attach_link_keys = AsyncMock(return_value={"keys": [], "holders": []})
    tx_store.get_record_by_external_id = AsyncMock(return_value=None)
    tx_store.batch_upsert_records = AsyncMock()
    tx_store.batch_create_edges = AsyncMock()
    tx_store.get_record_group_by_external_id = AsyncMock(return_value=None)
    tx_store.batch_upsert_record_groups = AsyncMock()
    tx_store.create_record_group_relation = AsyncMock()
    tx_store.create_record_relation = AsyncMock()
    tx_store.get_record_by_key = AsyncMock(return_value=None)
    tx_store.batch_upsert_nodes = AsyncMock()
    tx_store.get_user_by_email = AsyncMock(return_value=None)
    tx_store.get_users_by_emails = AsyncMock(return_value={})
    tx_store.get_user_group_by_external_id = AsyncMock(return_value=None)
    tx_store.get_all_orgs = AsyncMock(return_value=[{"_key": "org-1", "id": "org-1"}])
    tx_store.get_existing_keys = AsyncMock(side_effect=lambda _collection, keys: set(keys))
    tx_store.delete_edges_to = AsyncMock(return_value=0)
    tx_store.delete_edges_from = AsyncMock(return_value=0)
    tx_store.delete_edges_between_collections = AsyncMock(return_value=0)
    tx_store.replace_record_entity_relations = AsyncMock()
    tx_store.delete_parent_child_edge_to_record = AsyncMock()
    tx_store.delete_edge = AsyncMock(return_value=True)
    tx_store.get_edge = AsyncMock(return_value=None)
    tx_store.create_inherit_permissions_relation_record_group = AsyncMock()
    tx_store.delete_inherit_permissions_relation_record_group = AsyncMock()
    tx_store.delete_edges_by_relationship_types = AsyncMock(return_value=0)
    tx_store.batch_create_entity_relations = AsyncMock()
    tx_store.get_edges_from_node = AsyncMock(return_value=[])
    tx_store.delete_record_by_key = AsyncMock()
    tx_store.delete_single_record = AsyncMock(return_value={"success": True, "eventData": None})
    tx_store.get_app_role_by_external_id = AsyncMock(return_value=None)
    tx_store.batch_upsert_app_users = AsyncMock()
    tx_store.batch_upsert_user_groups = AsyncMock()
    tx_store.batch_upsert_app_roles = AsyncMock()
    tx_store.get_users = AsyncMock(return_value=[])
    tx_store.get_app_users = AsyncMock(return_value=[])
    tx_store.delete_user_group_by_id = AsyncMock()
    tx_store.delete_nodes_and_edges = AsyncMock()
    tx_store.get_app_creator_user = AsyncMock(return_value=None)
    tx_store.create_record_groups_relation = AsyncMock()
    tx_store.get_edges_to_node = AsyncMock(return_value=[])
    tx_store.batch_upsert_node_relations = AsyncMock()
    return tx_store


def _make_ctx(tx_store):
    """Create async context manager mock wrapping a tx_store."""
    ctx = AsyncMock()
    ctx.__aenter__ = AsyncMock(return_value=tx_store)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return ctx


# ===========================================================================
# _create_placeholder_parent_record - PULL_REQUEST type (line 205)
# ===========================================================================


class TestPlaceholdersAreRestricted:
    """A stand-in whose permissions nobody has read is RESTRICTED."""

    def test_a_placeholder_parent_record_is_restricted(self) -> None:
        from app.config.constants.arangodb import AccessRule

        stub = _make_processor()._create_placeholder_parent_record("ext-parent", RecordType.FILE, _make_record())
        assert stub.is_placeholder and stub.access_rule == AccessRule.RESTRICTED

    def test_a_placeholder_is_never_shown_as_queued(self) -> None:
        # No indexing event is published for a stub, so QUEUED would never move.
        from app.config.constants.arangodb import ProgressStatus

        stub = _make_processor()._create_placeholder_parent_record("ext-parent", RecordType.TICKET, _make_record())
        assert stub.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value

    @pytest.mark.asyncio
    async def test_withdraw_app_user_access_deletes_each_user_app_relation(self) -> None:
        from app.config.constants.arangodb import CollectionNames, Connectors
        from app.models.entities import AppUser

        proc, tx_store = _make_processor(), _make_tx_store()
        tx_store.delete_edge = AsyncMock()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        user = AppUser(id="node-1", app_name=Connectors.JIRA, connector_id="c", source_user_id="a", email="a@x.com", full_name="a")

        await proc.withdraw_app_user_access("conn-1", [user, user])

        tx_store.delete_edge.assert_awaited_once_with(
            "node-1", CollectionNames.USERS.value, "conn-1", CollectionNames.APPS.value,
            CollectionNames.USER_APP_RELATION.value,
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("drop_grants", [True, False])
    async def test_withdraw_takes_the_users_own_grants_only_when_asked(self, drop_grants: bool) -> None:
        from app.config.constants.arangodb import Connectors
        from app.models.entities import AppUser

        proc, tx_store = _make_processor(), _make_tx_store()
        order: list[str] = []
        tx_store.delete_edge = AsyncMock(side_effect=lambda *a: order.append("link"))
        tx_store.remove_user_access_to_connector = AsyncMock(side_effect=lambda *a: order.append("grants"))
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        user = AppUser(id="node-1", app_name=Connectors.JIRA, connector_id="c", source_user_id="a", email="a@x.com", full_name="a")

        await proc.withdraw_app_user_access("conn-1", [user], drop_grants=drop_grants)

        if drop_grants:
            tx_store.remove_user_access_to_connector.assert_awaited_once_with("conn-1", "node-1")
            # Where each statement commits alone, a failure after the first leaves the safe state.
            assert order == ["grants", "link"]
        else:
            tx_store.remove_user_access_to_connector.assert_not_awaited()
            assert order == ["link"]

    @pytest.mark.asyncio
    async def test_withdraw_drops_the_access_cache_when_a_later_delete_fails(self) -> None:
        # Without explicit transactions the first delete has already committed.
        from app.config.constants.arangodb import Connectors
        from app.models.entities import AppUser

        proc, tx_store = _make_processor(), _make_tx_store()
        tx_store.delete_edge = AsyncMock(side_effect=[None, RuntimeError("boom")])
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        proc._access_changed = AsyncMock()
        users = [
            AppUser(id=f"node-{i}", app_name=Connectors.JIRA, connector_id="c", source_user_id=str(i),
                    email=f"{i}@x.com", full_name=str(i))
            for i in (1, 2)
        ]

        with pytest.raises(RuntimeError):
            await proc.withdraw_app_user_access("conn-1", users)

        proc._access_changed.assert_awaited_once_with({"conn-1"})

    @pytest.mark.asyncio
    async def test_a_placeholder_parent_group_is_restricted(self) -> None:
        from app.config.constants.arangodb import AccessRule
        from app.models.entities import RecordGroup, RecordGroupType

        proc, tx_store = _make_processor(), _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        group = RecordGroup(
            name="child", external_group_id="ext-child", group_type=RecordGroupType.DRIVE,
            connector_name=ConnectorsEnum.GOOGLE_MAIL, connector_id="conn-1",
            parent_external_group_id="ext-missing-parent",
        )
        await proc.on_new_record_groups([(group, [])])

        placeholders = [
            g for call in tx_store.batch_upsert_record_groups.await_args_list for g in call.args[0]
            if g.external_group_id == "ext-missing-parent"
        ]
        assert [g.access_rule for g in placeholders] == [AccessRule.RESTRICTED]


class TestAccessRuleFollowsTheSource:
    """A restriction can change at the source without a content edit. The
    record's revision is then unchanged; the upsert every stored record gets
    carries the rule, or it would stay OPEN (an over-share) until the content
    moved."""

    @staticmethod
    def _existing(rule, *, revision="rev-1") -> MagicMock:
        from app.config.constants.arangodb import AccessRule

        existing = MagicMock()
        existing.id = "existing-id"
        existing.weburl = "https://example.com"
        existing.external_revision_id = revision
        existing.record_group_id = None
        existing.is_placeholder = False
        existing.access_rule = AccessRule(rule)
        return existing

    @staticmethod
    def _written(tx_store) -> "Record":
        tx_store.batch_upsert_records.assert_awaited_once()
        return tx_store.batch_upsert_records.await_args.args[0][0]

    @pytest.mark.asyncio
    async def test_a_changed_rule_is_written_without_a_content_edit(self) -> None:
        from app.config.constants.arangodb import AccessRule

        proc, tx_store = _make_processor(), _make_tx_store()
        tx_store.get_record_by_external_id.return_value = self._existing("OPEN")
        tx_store.batch_update_nodes = AsyncMock()
        record = _make_record(external_revision_id="rev-1", access_rule=AccessRule.RESTRICTED)

        await proc._process_record(record, [], tx_store)

        written = self._written(tx_store)
        assert written.id == "existing-id" and written.access_rule == AccessRule.RESTRICTED

    @pytest.mark.asyncio
    async def test_an_unchanged_rule_is_written_as_it_was(self) -> None:
        from app.config.constants.arangodb import AccessRule

        proc, tx_store = _make_processor(), _make_tx_store()
        tx_store.get_record_by_external_id.return_value = self._existing("STRICT")
        tx_store.batch_update_nodes = AsyncMock()
        record = _make_record(external_revision_id="rev-1", access_rule=AccessRule.STRICT)

        await proc._process_record(record, [], tx_store)

        assert self._written(tx_store).access_rule == AccessRule.STRICT
        tx_store.batch_update_nodes.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_placeholder_does_not_reset_a_real_records_rule(self) -> None:
        from app.config.constants.arangodb import AccessRule

        proc, tx_store = _make_processor(), _make_tx_store()
        tx_store.get_record_by_external_id.return_value = self._existing("RESTRICTED")
        tx_store.batch_update_nodes = AsyncMock()
        record = _make_record(external_revision_id="rev-1", is_placeholder=True)

        await proc._process_record(record, [], tx_store)

        assert self._written(tx_store).access_rule == AccessRule.RESTRICTED
        tx_store.batch_update_nodes.assert_not_called()


class TestSourceTimesTheSourceDoesNotGive:
    """A record sent with a source time as None keeps the stored one (a connector that fills it later), unless it names
    that time in ``source_times_not_given``: its source has none, so a time an older build made up does not stay."""

    @staticmethod
    def _existing() -> MagicMock:
        existing = TestAccessRuleFollowsTheSource._existing("OPEN")
        existing.source_created_at = 1_600_000_000_000
        existing.source_updated_at = 1_600_000_100_000
        return existing

    @pytest.mark.asyncio
    async def test_a_time_the_source_does_not_give_is_stored_empty(self) -> None:
        proc, tx_store = _make_processor(), _make_tx_store()
        tx_store.get_record_by_external_id.return_value = self._existing()
        tx_store.batch_update_nodes = AsyncMock()
        record = _make_record(external_revision_id="rev-1", source_created_at=None, source_updated_at=None,
                              source_times_not_given=frozenset({"source_created_at", "source_updated_at"}))

        await proc._process_record(record, [], tx_store)

        written = TestAccessRuleFollowsTheSource._written(tx_store)
        assert written.source_created_at is None and written.source_updated_at is None

    @pytest.mark.asyncio
    async def test_a_time_only_left_out_keeps_the_stored_one(self) -> None:
        proc, tx_store = _make_processor(), _make_tx_store()
        tx_store.get_record_by_external_id.return_value = self._existing()
        tx_store.batch_update_nodes = AsyncMock()
        record = _make_record(external_revision_id="rev-1", source_created_at=None, source_updated_at=None,
                              source_times_not_given=frozenset({"source_created_at"}))

        await proc._process_record(record, [], tx_store)

        written = TestAccessRuleFollowsTheSource._written(tx_store)
        assert written.source_created_at is None
        assert written.source_updated_at == 1_600_000_100_000


class TestAPlaceholderWritesNoContentEdges:
    """A stub names no one and links nothing. Connectors save stubs through the
    same record save (ancestor backfills), and a real sync of the same record
    can land first; the stub's empty lists must not replace the real record's
    links, people or mentions."""

    @staticmethod
    def _stub(record_class: type[Record], record_type: RecordType, **fields: object) -> Record:
        return record_class(
            id="rec-1", org_id="org-1", external_record_id="ext-1", record_name="r",
            origin=OriginTypes.CONNECTOR.value, connector_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1", version=1, source_created_at=1000, source_updated_at=2000,
            record_type=record_type, is_placeholder=True, **fields,
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("make", [
        lambda c: c._stub(TicketRecord, RecordType.TICKET, assignee_email="a@x.com", related_external_records=[]),
        lambda c: c._stub(_MessageRecord, RecordType.MESSAGE, related_external_records=[]),
    ])
    async def test_a_stub_saved_over_the_real_record_leaves_its_edges(self, make) -> None:
        proc, tx_store = _make_processor(), _make_tx_store()
        existing = TestAccessRuleFollowsTheSource._existing("OPEN")
        tx_store.get_record_by_external_id.return_value = existing
        tx_store.batch_update_nodes = AsyncMock()

        await proc._process_record(make(self), [], tx_store)

        tx_store.delete_edges_by_relationship_types.assert_not_awaited()
        tx_store.delete_edges_from.assert_not_awaited()
        tx_store.delete_edges_to.assert_not_awaited()
        tx_store.get_user_by_email.assert_not_awaited()


class TestCreatePlaceholderPullRequest:
    def test_pull_request_type(self):
        """Creates PullRequestRecord placeholder for PULL_REQUEST type."""
        proc = _make_processor()
        record = _make_record()

        result = proc._create_placeholder_parent_record(
            "parent-ext-1", RecordType.PULL_REQUEST, record
        )

        assert isinstance(result, PullRequestRecord)
        assert result.external_record_id == "parent-ext-1"


# ===========================================================================
# _handle_related_external_records - edge deletion logged (lines 275-329)
# ===========================================================================


class TestHandleRelatedExternalRecordsEdgeDeletion:
    @pytest.mark.asyncio
    async def test_logs_when_edges_deleted(self):
        """Logs when existing edges are deleted (deleted_count > 0)."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        record = _make_record()
        record.id = "rec-1"
        # Make it return > 0 to hit the logging branch
        tx_store.delete_edges_by_relationship_types.return_value = 3

        await proc._handle_related_external_records(record, [], tx_store)

        proc.logger.debug.assert_called()

    @pytest.mark.asyncio
    async def test_warning_on_delete_edges_exception(self):
        """Logs warning when delete_edges_by_relationship_types raises."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        record = _make_record()
        record.id = "rec-1"
        tx_store.delete_edges_by_relationship_types.side_effect = RuntimeError("db fail")

        await proc._handle_related_external_records(record, [], tx_store)

        proc.logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_creates_placeholder_and_upserts(self):
        """Creates placeholder record and upserts it when related record not found."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.get_record_by_external_id.return_value = None

        record = _make_record()
        record.id = "rec-1"
        record.external_record_group_id = "ext-grp-1"
        record.record_group_type = "DRIVE"

        rel_ext = RelatedExternalRecord(
            external_record_id="related-ext",
            record_type=RecordType.TICKET,
            relation_type=RecordRelations.DEPENDS_ON,
        )

        await proc._handle_related_external_records(record, [rel_ext], tx_store)

        # Should have upserted the placeholder
        tx_store.batch_upsert_records.assert_awaited()


# ===========================================================================
# _link_record_to_group - shared_with_me not found (line 400)
# ===========================================================================


class TestLinkRecordToGroupSharedNotFound:
    @pytest.mark.asyncio
    async def test_shared_with_me_group_not_found_logs_warning(self):
        """Logs warning when shared_with_me record group is not found."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        record = _make_record()
        record.id = "rec-1"
        record.shared_with_me_record_group_ids = ["0S:ana@acme.example"]  # the id Google Drive gives one
        record.inherit_permissions = True

        # shared_with_me group lookup returns None
        tx_store.get_record_group_by_external_id.return_value = None

        await proc._link_record_to_group(record, "group-1", tx_store)

        proc.logger.warning.assert_called()
        # Verify the warning message contains the expected text
        warning_calls = [str(c) for c in proc.logger.warning.call_args_list]
        assert any("rec-1" in w for w in warning_calls)
        assert_not_logged_mock(proc.logger, "ana@acme.example")


# ===========================================================================
# _handle_record_permissions - ROLE entity type (lines 619-660)
# ===========================================================================


class TestHandleRecordPermissionsRole:
    @pytest.mark.asyncio
    async def test_role_permission_with_known_role(self):
        """Creates permission edge for known role."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        mock_role = MagicMock()
        mock_role.id = "role-1"
        tx_store.get_app_role_by_external_id.return_value = mock_role

        record = _make_record()
        record.id = "rec-1"

        permission = MagicMock()
        permission.entity_type = EntityType.ROLE.value
        permission.external_id = "ext-role-1"
        permission.email = None
        permission.to_arango_permission = MagicMock(
            return_value={"_from": "r/1", "_to": "rec/1"}
        )

        await proc._handle_record_permissions(record, [permission], tx_store)

        tx_store.get_app_role_by_external_id.assert_awaited_once()
        tx_store.batch_create_edges.assert_awaited()

    @pytest.mark.asyncio
    async def test_role_permission_unknown_role_skipped(self):
        """Skips permission when role not found."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.get_app_role_by_external_id.return_value = None

        record = _make_record()
        record.id = "rec-1"

        permission = MagicMock()
        permission.entity_type = EntityType.ROLE.value
        permission.external_id = "ext-role-1"
        permission.email = None

        await proc._handle_record_permissions(record, [permission], tx_store)

        proc.logger.warning.assert_called()
        tx_store.batch_create_edges.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_role_permission_no_external_id(self):
        """Skips role permission when no external_id."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        record = _make_record()
        record.id = "rec-1"

        permission = MagicMock()
        permission.entity_type = EntityType.ROLE.value
        permission.external_id = None
        permission.email = None

        await proc._handle_record_permissions(record, [permission], tx_store)

        # Role not found (None external_id means no lookup), logs warning
        proc.logger.warning.assert_called()
        tx_store.batch_create_edges.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_group_permission_no_external_id(self):
        """Skips group permission when no external_id."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        record = _make_record()
        record.id = "rec-1"

        permission = MagicMock()
        permission.entity_type = EntityType.GROUP.value
        permission.external_id = None
        permission.email = None

        await proc._handle_record_permissions(record, [permission], tx_store)

        proc.logger.warning.assert_called()
        tx_store.batch_create_edges.assert_not_awaited()


# ===========================================================================
# on_new_record_groups - parent/child, app edge, permissions (lines 1022-1149)
# ===========================================================================


class TestOnNewRecordGroupsAdvanced:
    @pytest.mark.asyncio
    async def test_creates_app_edge_when_no_parent(self):
        """Creates BELONGS_TO edge to app when no parent record group edge."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        # No parent edge exists
        tx_store.get_edges_from_node.return_value = [
            {"_to": f"{CollectionNames.ORGS.value}/org-1"}
        ]

        rg = RecordGroup(
            external_group_id="ext-g1",
            name="Gmail - ana@acme.example",
            group_type="DRIVE",
            connector_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
        )

        await proc.on_new_record_groups([(rg, [])])

        assert_not_logged_mock(proc.logger, "ana@acme.example")
        # Should create 2 edges: org relation + app relation
        assert tx_store.batch_create_edges.call_count >= 2

    @pytest.mark.asyncio
    async def test_skips_app_edge_when_parent_group_edge_exists(self):
        """Does not create app edge when parent record group edge already exists."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        # Parent record group edge exists
        tx_store.get_edges_from_node.return_value = [
            {"_to": f"{CollectionNames.RECORD_GROUPS.value}/parent-rg-id"}
        ]

        rg = RecordGroup(
            external_group_id="ext-g1",
            name="Test Group",
            group_type="DRIVE",
            connector_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
        )

        await proc.on_new_record_groups([(rg, [])])

        # Should only have org relation, not app relation
        assert tx_store.batch_create_edges.call_count == 1

    @pytest.mark.asyncio
    async def test_creates_parent_child_relation(self):
        """Creates BELONGS_TO edge to parent record group."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        parent_rg = MagicMock()
        parent_rg.id = "parent-rg-id"
        parent_rg.name = "Parent Group"

        # First call returns None (for existing check), second returns parent
        call_count = [0]
        async def mock_get_rg(connector_id, external_id):
            call_count[0] += 1
            if external_id == "parent-ext":
                return parent_rg
            return None
        tx_store.get_record_group_by_external_id.side_effect = mock_get_rg

        rg = RecordGroup(
            external_group_id="ext-g1",
            name="Child Group",
            group_type="DRIVE",
            connector_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
            parent_external_group_id="parent-ext",
        )

        await proc.on_new_record_groups([(rg, [])])

        # Should create edges for org + parent
        assert tx_store.batch_create_edges.call_count >= 2

    @pytest.mark.asyncio
    async def test_creates_inherit_permissions_edge(self):
        """Creates INHERIT_PERMISSIONS edge when inherit_permissions is True."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        parent_rg = MagicMock()
        parent_rg.id = "parent-rg-id"
        parent_rg.name = "Parent Group"

        async def mock_get_rg(connector_id, external_id):
            if external_id == "parent-ext":
                return parent_rg
            return None
        tx_store.get_record_group_by_external_id.side_effect = mock_get_rg

        rg = RecordGroup(
            external_group_id="ext-g1",
            name="Child Group",
            group_type="DRIVE",
            connector_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
            parent_external_group_id="parent-ext",
            inherit_permissions=True,
        )

        await proc.on_new_record_groups([(rg, [])])

        # Should include INHERIT_PERMISSIONS batch_create_edges call
        all_calls = tx_store.batch_create_edges.call_args_list
        collections_used = [c.kwargs.get("collection") or c[1].get("collection", "") for c in all_calls]
        assert CollectionNames.INHERIT_PERMISSIONS.value in collections_used

    @pytest.mark.asyncio
    async def test_parent_not_found_creates_placeholder_parent(self):
        """When parent external id is missing in the store, upserts a placeholder RecordGroup."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        tx_store.get_record_group_by_external_id.return_value = None

        parent_external = "parent-ext-nonexistent"
        rg = RecordGroup(
            external_group_id="ext-g1",
            name="Child Group",
            group_type="DRIVE",
            connector_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
            parent_external_group_id=parent_external,
        )

        await proc.on_new_record_groups([(rg, [])])

        upserted_groups = []
        for call in tx_store.batch_upsert_record_groups.call_args_list:
            args, _kwargs = call
            upserted_groups.extend(args[0])
        assert any(
            getattr(g, "external_group_id", None) == parent_external
            for g in upserted_groups
        ), "Expected placeholder parent RecordGroup to be upserted"

    @pytest.mark.asyncio
    async def test_user_permission_in_record_group(self):
        """Creates USER permission edge for record group."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        mock_user = MagicMock()
        mock_user.id = "user-1"
        tx_store.get_user_by_email.return_value = mock_user

        rg = RecordGroup(
            external_group_id="ext-g1",
            name="Test Group",
            group_type="DRIVE",
            connector_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
        )

        perm = Permission(
            email="user@example.com",
            type=PermissionType.READ,
            entity_type=EntityType.USER,
        )

        await proc.on_new_record_groups([(rg, [perm])])

        # Should create permission edges
        all_calls = tx_store.batch_create_edges.call_args_list
        collections_used = [c.kwargs.get("collection") or c[1].get("collection", "") for c in all_calls]
        assert CollectionNames.PERMISSION.value in collections_used

    @pytest.mark.asyncio
    async def test_user_permission_not_found(self):
        """Logs warning when user for permission not found."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        tx_store.get_user_by_email.return_value = None
        # Model an email that belongs to nobody: no user, no existing person.
        tx_store.get_person_by_email = AsyncMock(return_value=None)
        tx_store.upsert_person_by_email = AsyncMock(return_value="person-1")

        rg = RecordGroup(
            external_group_id="ext-g1",
            name="Test Group",
            group_type="DRIVE",
            connector_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
        )

        perm = Permission(
            email="unknown@example.com",
            type=PermissionType.READ,
            entity_type=EntityType.USER,
        )

        await proc.on_new_record_groups([(rg, [perm])])

        # bc2517dfb routed this through _resolve_principal: an email belonging to no
        # user is now represented as a Person and keeps its permission edge, instead
        # of being dropped with a warning.
        tx_store.upsert_person_by_email.assert_awaited()
        edges = tx_store.batch_create_edges.await_args.args[0]
        assert edges[0]["from_collection"] == CollectionNames.PEOPLE.value

    @pytest.mark.asyncio
    async def test_group_permission_in_record_group(self):
        """Creates GROUP permission edge for record group."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        mock_group = MagicMock()
        mock_group.id = "group-1"
        tx_store.get_user_group_by_external_id.return_value = mock_group

        rg = RecordGroup(
            external_group_id="ext-g1",
            name="Test Group",
            group_type="DRIVE",
            connector_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
        )

        perm = Permission(
            external_id="ext-grp-perm",
            type=PermissionType.READ,
            entity_type=EntityType.GROUP,
        )

        await proc.on_new_record_groups([(rg, [perm])])

        all_calls = tx_store.batch_create_edges.call_args_list
        collections_used = [c.kwargs.get("collection") or c[1].get("collection", "") for c in all_calls]
        assert CollectionNames.PERMISSION.value in collections_used

    @pytest.mark.asyncio
    async def test_group_permission_not_found(self):
        """Logs warning when group for permission not found."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        tx_store.get_user_group_by_external_id.return_value = None

        rg = RecordGroup(
            external_group_id="ext-g1",
            name="Test Group",
            group_type="DRIVE",
            connector_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
        )

        perm = Permission(
            external_id="ext-grp-perm",
            type=PermissionType.READ,
            entity_type=EntityType.GROUP,
        )

        await proc.on_new_record_groups([(rg, [perm])])

        proc.logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_role_permission_in_record_group(self):
        """Creates ROLE permission edge for record group."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        mock_role = MagicMock()
        mock_role.id = "role-1"
        tx_store.get_app_role_by_external_id.return_value = mock_role

        rg = RecordGroup(
            external_group_id="ext-g1",
            name="Test Group",
            group_type="DRIVE",
            connector_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
        )

        perm = Permission(
            external_id="ext-role-perm",
            type=PermissionType.READ,
            entity_type=EntityType.ROLE,
        )

        await proc.on_new_record_groups([(rg, [perm])])

        all_calls = tx_store.batch_create_edges.call_args_list
        collections_used = [c.kwargs.get("collection") or c[1].get("collection", "") for c in all_calls]
        assert CollectionNames.PERMISSION.value in collections_used

    @pytest.mark.asyncio
    async def test_role_permission_not_found(self):
        """Logs warning when role for permission not found."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        tx_store.get_app_role_by_external_id.return_value = None

        rg = RecordGroup(
            external_group_id="ext-g1",
            name="Test Group",
            group_type="DRIVE",
            connector_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
        )

        perm = Permission(
            external_id="ext-role-perm",
            type=PermissionType.READ,
            entity_type=EntityType.ROLE,
        )

        await proc.on_new_record_groups([(rg, [perm])])

        proc.logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_org_permission_in_record_group(self):
        """Creates ORG permission edge for record group."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        rg = RecordGroup(
            external_group_id="ext-g1",
            name="Test Group",
            group_type="DRIVE",
            connector_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
        )

        perm = Permission(
            type=PermissionType.READ,
            entity_type=EntityType.ORG,
        )

        await proc.on_new_record_groups([(rg, [perm])])

        all_calls = tx_store.batch_create_edges.call_args_list
        collections_used = [c.kwargs.get("collection") or c[1].get("collection", "") for c in all_calls]
        assert CollectionNames.PERMISSION.value in collections_used

    @pytest.mark.asyncio
    async def test_parent_record_group_id_creates_relation(self):
        """A parent given by internal id gets the same edges as one given by
        external id: membership, hierarchy and inheritance, with or without grants."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        parent = RecordGroup(
            id="parent-rg-internal-id",
            external_group_id="ext-site",
            name="Site",
            group_type="DRIVE",
            connector_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
        )
        tx_store.get_record_group_by_id = AsyncMock(return_value=parent)

        rg = RecordGroup(
            external_group_id="ext-g1",
            name="Child Group",
            group_type="DRIVE",
            connector_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
            parent_record_group_id="parent-rg-internal-id",
            inherit_permissions=True,
        )

        await proc.on_new_record_groups([(rg, [])])

        written = {
            (c.kwargs.get("collection"), e["from_id"], e["to_id"])
            for c in tx_store.batch_create_edges.await_args_list
            for e in c.args[0]
        }
        assert (CollectionNames.BELONGS_TO.value, rg.id, "parent-rg-internal-id") in written
        assert (CollectionNames.NODE_RELATIONS.value, "parent-rg-internal-id", rg.id) in written
        assert (CollectionNames.INHERIT_PERMISSIONS.value, rg.id, "parent-rg-internal-id") in written

    @pytest.mark.asyncio
    async def test_replaced_edges_all_point_at_the_replaced_node(self) -> None:
        """replace_edges_to keeps an old edge whose source is in the new list, so every new edge must target to_id."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_record_group_by_external_id = AsyncMock(
            return_value=RecordGroup(id="rg-1", external_group_id="ext-g1", name="G", group_type="DRIVE",
                                     connector_name=ConnectorsEnum.GOOGLE_MAIL, connector_id="conn-1"),
        )
        rg = RecordGroup(external_group_id="ext-g1", name="G", group_type="DRIVE",
                         connector_name=ConnectorsEnum.GOOGLE_MAIL, connector_id="conn-1")
        org_grant = Permission(type=PermissionType.READ, entity_type=EntityType.ORG)

        await proc.on_new_record_groups([(rg, [org_grant])])

        to_id, to_collection, edges, _ = tx_store.replace_edges_to.await_args.args
        assert edges
        assert {(e["to_id"], e["to_collection"]) for e in edges} == {(to_id, to_collection)}

    @pytest.mark.asyncio
    async def test_unknown_grants_keep_the_stored_ones(self) -> None:
        """None means the connector could not read the grants."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_record_group_by_external_id = AsyncMock(
            return_value=RecordGroup(id="rg-1", external_group_id="ext-g1", name="G", group_type="DRIVE",
                                     connector_name=ConnectorsEnum.GOOGLE_MAIL, connector_id="conn-1"),
        )
        rg = RecordGroup(external_group_id="ext-g1", name="G", group_type="DRIVE",
                         connector_name=ConnectorsEnum.GOOGLE_MAIL, connector_id="conn-1")

        await proc.on_new_record_groups([(rg, None)])
        tx_store.replace_edges_to.assert_not_awaited()

        await proc.on_new_record_groups([(rg, [])])
        tx_store.replace_edges_to.assert_awaited_once_with(
            "rg-1", CollectionNames.RECORD_GROUPS.value, [], CollectionNames.PERMISSION.value
        )

    @pytest.mark.asyncio
    async def test_exception_in_on_new_record_groups(self):
        """Transaction error in on_new_record_groups is logged and re-raised."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.batch_upsert_record_groups.side_effect = RuntimeError("db error")
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        rg = RecordGroup(
            external_group_id="ext-g1",
            name="Test Group",
            group_type="DRIVE",
            connector_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
        )

        with pytest.raises(RuntimeError, match="db error"):
            await proc.on_new_record_groups([(rg, [])])

        proc.logger.error.assert_called()


# ===========================================================================
# on_new_record_groups - blob relocation for sync-driven group renames.
#
# Most connectors have no dedicated rename webhook (Dropbox's
# team_folder_rename -> update_record_group_name is the only one); every
# other connector's periodic/incremental sync re-pushes the group's current
# name through on_new_record_groups on every run, and a name change (a
# Confluence space renamed, a Jira project renamed, a shared drive renamed,
# etc.) surfaces here, in the existing_record_group-found branch -- not
# through update_record_group_name at all.
# ===========================================================================


class TestOnNewRecordGroupsKeepsAStoredAccessOnlyFlag:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(("stored", "written", "kept"), [(True, False, True), (False, True, True), (False, False, False)])
    async def test_a_sync_can_set_the_flag_but_not_clear_one_that_was_stored(self, stored, written, kept) -> None:
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        existing_rg = MagicMock()
        existing_rg.id = "rg-1"
        existing_rg.name = "Repo"
        existing_rg.access_only = stored
        tx_store.get_record_group_by_external_id.return_value = existing_rg
        rg = RecordGroup(external_group_id="ext-g1", name="Repo", group_type="DRIVE", connector_name=ConnectorsEnum.GOOGLE_MAIL,
                         connector_id="conn-1", access_only=written)
        await proc.on_new_record_groups([(rg, [])])
        assert tx_store.batch_upsert_record_groups.await_args.args[0][0].access_only is kept


class TestOnNewRecordGroupsMovesBlobsOnRename:
    @pytest.mark.asyncio
    async def test_existing_group_with_new_name_calls_move_record_tree(self):
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        existing_rg = MagicMock()
        existing_rg.id = "rg-1"
        existing_rg.name = "Old Project"
        tx_store.get_record_group_by_external_id.return_value = existing_rg

        mock_cleanup = AsyncMock()
        mock_cleanup.move_record_tree = AsyncMock(return_value={"moved": 1})

        async def _hierarchical_prefix(rg_id, cid, *, override_leaf_name=None, transaction=None):
            leaf = override_leaf_name or "New Project"
            return f"records/{cid}/{leaf}"

        mock_cleanup.build_record_group_hierarchical_prefix = AsyncMock(
            side_effect=_hierarchical_prefix
        )
        proc._get_storage_cleanup = MagicMock(return_value=mock_cleanup)

        rg = RecordGroup(
            external_group_id="ext-g1",
            name="New Project",
            group_type="DRIVE",
            connector_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
        )

        mock_cleanup.graph_provider.get_record_group_virtual_record_ids = AsyncMock(return_value=["v1", "v2"])
        await proc.on_new_record_groups([(rg, [])])

        # Named content only: another group whose name sanitizes the same shares the prefix.
        mock_cleanup.move_record_tree.assert_awaited_once_with(
            "org-1", "records/conn-1/Old Project", "records/conn-1/New Project",
            virtual_record_ids=["v1", "v2"],
        )

    @pytest.mark.asyncio
    async def test_existing_group_same_name_does_not_call_move_record_tree(self):
        """The common case (no rename, just a routine re-sync) must not fire
        a network call on every sync cycle."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        existing_rg = MagicMock()
        existing_rg.id = "rg-1"
        existing_rg.name = "Same Project"
        tx_store.get_record_group_by_external_id.return_value = existing_rg

        mock_cleanup = AsyncMock()
        mock_cleanup.build_record_group_hierarchical_prefix = AsyncMock(
            return_value="records/conn-1/Same Project"
        )
        proc._get_storage_cleanup = MagicMock(return_value=mock_cleanup)

        rg = RecordGroup(
            external_group_id="ext-g1",
            name="Same Project",
            group_type="DRIVE",
            connector_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
        )

        await proc.on_new_record_groups([(rg, [])])

        mock_cleanup.move_record_tree.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_new_group_no_existing_record_never_attempts_a_move(self):
        """Creation (existing_record_group is None) must not touch storage
        at all -- there's no old name to move from."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_record_group_by_external_id.return_value = None

        mock_cleanup = AsyncMock()
        proc._get_storage_cleanup = MagicMock(return_value=mock_cleanup)

        rg = RecordGroup(
            external_group_id="ext-g1",
            name="Brand New Project",
            group_type="DRIVE",
            connector_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
        )

        await proc.on_new_record_groups([(rg, [])])

        mock_cleanup.build_record_group_hierarchical_prefix.assert_not_awaited()
        mock_cleanup.move_record_tree.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_move_failure_is_logged_and_swallowed_not_raised(self):
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        existing_rg = MagicMock()
        existing_rg.id = "rg-1"
        existing_rg.name = "Old Project"
        tx_store.get_record_group_by_external_id.return_value = existing_rg

        mock_cleanup = AsyncMock()

        async def _hierarchical_prefix(rg_id, cid, *, override_leaf_name=None, transaction=None):
            leaf = override_leaf_name or "New Project"
            return f"records/{cid}/{leaf}"

        mock_cleanup.build_record_group_hierarchical_prefix = AsyncMock(
            side_effect=_hierarchical_prefix
        )
        mock_cleanup.move_record_tree.side_effect = Exception("node unreachable")
        proc._get_storage_cleanup = MagicMock(return_value=mock_cleanup)

        rg = RecordGroup(
            external_group_id="ext-g1",
            name="New Project",
            group_type="DRIVE",
            connector_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
        )

        await proc.on_new_record_groups([(rg, [])])

        proc.logger.error.assert_called()


# ===========================================================================
# on_new_user_groups - user not found (lines 1245-1275)
# ===========================================================================


class TestOnNewUserGroups:
    @pytest.mark.asyncio
    async def test_empty_list_skips(self):
        """Empty list logs warning."""
        proc = _make_processor()
        await proc.on_new_user_groups([])
        proc.logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_creates_new_user_group_with_members(self):
        """Creates user group and permission edges for known members."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        mock_user = MagicMock()
        mock_user.id = "user-internal-1"
        tx_store.get_user_by_email.return_value = mock_user
        tx_store.get_user_group_by_external_id.return_value = None

        ug = AppUserGroup(
            app_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
            source_user_group_id="ext-ug-1",
            name="Test Group",
        )

        member = AppUser(
            app_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
            source_user_id="src-user-1",
            email="member@example.com",
            full_name="Test Member",
        )

        await proc.on_new_user_groups([(ug, [member])])

        tx_store.batch_upsert_user_groups.assert_awaited()
        tx_store.batch_create_edges.assert_awaited()

    @staticmethod
    def _deadlock() -> Exception:
        class TransientError(Exception):
            pass

        return TransientError("{neo4j_code: Neo.TransientError.Transaction.DeadlockDetected}")

    @staticmethod
    def _group() -> AppUserGroup:
        return AppUserGroup(
            app_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
            source_user_group_id="ext-ug-1",
            name="Test Group",
        )

    @pytest.mark.asyncio
    async def test_a_deadlock_the_retry_gets_past_logs_no_error(self, monkeypatch) -> None:
        """Two syncs writing the same members deadlock, and the retry succeeds. An
        error here set off alerts for groups that were saved."""
        monkeypatch.setattr("app.connectors.core.base.data_store.graph_data_store.asyncio.sleep", AsyncMock())
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_user_group_by_external_id = AsyncMock(side_effect=[self._deadlock(), None])

        await proc.on_new_user_groups([(self._group(), [])])

        proc.logger.error.assert_not_called()
        warned = [str(call.args[0]) for call in proc.logger.warning.call_args_list]
        assert any("Transaction on_new_user_groups failed" in message for message in warned)
        tx_store.batch_upsert_user_groups.assert_awaited()

    @pytest.mark.asyncio
    async def test_a_deadlock_on_every_attempt_logs_one_error(self, monkeypatch) -> None:
        monkeypatch.setattr("app.connectors.core.base.data_store.graph_data_store.asyncio.sleep", AsyncMock())
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        async def deadlock(**_kwargs: object) -> Never:
            raise self._deadlock()

        tx_store.get_user_group_by_external_id = AsyncMock(side_effect=deadlock)

        with pytest.raises(Exception, match="DeadlockDetected"):
            await proc.on_new_user_groups([(self._group(), [])])

        assert tx_store.get_user_group_by_external_id.await_count == 6
        assert proc.logger.error.call_count == 1
        assert "Transaction on_new_user_groups failed" in str(proc.logger.error.call_args.args[0])

    @pytest.mark.asyncio
    async def test_a_failure_that_is_not_retried_still_logs_an_error(self) -> None:
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_user_group_by_external_id = AsyncMock(side_effect=ValueError("graph unreachable"))

        with pytest.raises(ValueError):
            await proc.on_new_user_groups([(self._group(), [])])

        proc.logger.error.assert_called_once()

    @pytest.mark.asyncio
    async def test_user_not_found_logs_warning(self):
        """Logs warning when member user not found."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        tx_store.get_user_by_email.return_value = None
        tx_store.get_user_group_by_external_id.return_value = None
        # Model an email that belongs to nobody: no user, no existing person.
        tx_store.get_person_by_email = AsyncMock(return_value=None)
        tx_store.upsert_person_by_email = AsyncMock(return_value="person-1")

        ug = AppUserGroup(
            app_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
            source_user_group_id="ext-ug-1",
            name="Test Group",
        )

        member = AppUser(
            app_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
            source_user_id="src-user-1",
            email="unknown@example.com",
            full_name="Unknown User",
        )

        await proc.on_new_user_groups([(ug, [member])])

        # bc2517dfb routed this through _resolve_principal: an email belonging to no
        # user is now represented as a Person and keeps its permission edge, instead
        # of being dropped with a warning.
        tx_store.upsert_person_by_email.assert_awaited()
        edges = tx_store.batch_create_edges.await_args.args[0]
        assert edges[0]["from_collection"] == CollectionNames.PEOPLE.value

    @pytest.mark.asyncio
    async def test_updates_existing_user_group(self):
        """Updates existing user group and deletes old permission edges."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        existing_ug = MagicMock()
        existing_ug.id = "existing-ug-id"
        tx_store.get_user_group_by_external_id.return_value = existing_ug

        ug = AppUserGroup(
            app_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
            source_user_group_id="ext-ug-1",
            name="Test Group",
        )

        await proc.on_new_user_groups([(ug, [])])

        assert ug.id == "existing-ug-id"
        tx_store.replace_edges_to.assert_awaited_once_with(
            "existing-ug-id", CollectionNames.GROUPS.value, [], CollectionNames.PERMISSION.value
        )
        tx_store.delete_edges_to.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_exception_logged_and_raised(self):
        """Transaction errors are logged and re-raised."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.batch_upsert_user_groups.side_effect = RuntimeError("db fail")
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        ug = AppUserGroup(
            app_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
            source_user_group_id="ext-ug-1",
            name="Test Group",
        )

        with pytest.raises(RuntimeError, match="db fail"):
            await proc.on_new_user_groups([(ug, [])])

        proc.logger.error.assert_called()


# ===========================================================================
# on_new_app_roles - user not found (lines 1306-1358)
# ===========================================================================


class TestOnNewAppRoles:
    @pytest.mark.asyncio
    async def test_empty_list_skips(self):
        """Empty list logs warning."""
        proc = _make_processor()
        await proc.on_new_app_roles([])
        proc.logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_creates_new_role_with_members(self):
        """Creates role and permission edges for known members."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        mock_user = MagicMock()
        mock_user.id = "user-internal-1"
        tx_store.get_user_by_email.return_value = mock_user
        tx_store.get_app_role_by_external_id.return_value = None

        role = AppRole(
            app_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
            source_role_id="ext-role-1",
            name="Admin Role",
        )

        member = AppUser(
            app_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
            source_user_id="src-user-1",
            email="member@example.com",
            full_name="Test Member",
        )

        await proc.on_new_app_roles([(role, [member])])

        tx_store.batch_upsert_app_roles.assert_awaited()
        tx_store.batch_create_edges.assert_awaited()

    @pytest.mark.asyncio
    async def test_user_not_found_logs_warning(self):
        """Logs warning when member user not found."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        tx_store.get_user_by_email.return_value = None
        tx_store.get_app_role_by_external_id.return_value = None

        role = AppRole(
            app_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
            source_role_id="ext-role-1",
            name="Admin Role",
        )

        member = AppUser(
            app_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
            source_user_id="src-user-1",
            email="unknown@example.com",
            full_name="Unknown User",
        )

        await proc.on_new_app_roles([(role, [member])])

        proc.logger.warning.assert_called()
        tx_store.batch_create_edges.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_updates_existing_role(self):
        """Updates existing role and deletes old permission edges."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        existing_role = MagicMock()
        existing_role.id = "existing-role-id"
        tx_store.get_app_role_by_external_id.return_value = existing_role

        role = AppRole(
            app_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
            source_role_id="ext-role-1",
            name="Admin Role",
        )

        await proc.on_new_app_roles([(role, [])])

        assert role.id == "existing-role-id"
        tx_store.replace_edges_to.assert_awaited_once_with(
            "existing-role-id", CollectionNames.ROLES.value, [], CollectionNames.PERMISSION.value
        )
        tx_store.delete_edges_to.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_exception_logged_and_raised(self):
        """Transaction errors are logged and re-raised."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.batch_upsert_app_roles.side_effect = RuntimeError("db fail")
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        role = AppRole(
            app_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
            source_role_id="ext-role-1",
            name="Admin Role",
        )

        with pytest.raises(RuntimeError, match="db fail"):
            await proc.on_new_app_roles([(role, [])])

        proc.logger.error.assert_called()


class TestGetUserGroupByExternalId:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("raise_on_error", [False, True])
    async def test_the_caller_chooses_whether_a_failed_read_is_raised(self, raise_on_error: bool) -> None:
        """A caller that acts on "no such group" has to be able to tell it from a read that failed."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        found = await proc.get_user_group_by_external_id("conn-1", "ext-grp", raise_on_error=raise_on_error)

        assert found is tx_store.get_user_group_by_external_id.return_value
        tx_store.get_user_group_by_external_id.assert_awaited_once_with(
            "conn-1", "ext-grp", raise_on_error=raise_on_error
        )


# ===========================================================================
# on_user_group_member_removed (lines 1425-1436)
# ===========================================================================


class TestOnUserGroupMemberRemoved:
    @pytest.mark.asyncio
    async def test_user_not_found(self):
        """Returns False when user not found."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_user_by_email.return_value = None

        result = await proc.on_user_group_member_removed("ext-grp", "unknown@test.com", "conn-1")

        assert result is False
        proc.logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_group_not_found(self):
        """Returns False when group not found."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        mock_user = MagicMock()
        mock_user.id = "user-1"
        tx_store.get_user_by_email.return_value = mock_user
        tx_store.get_user_group_by_external_id.return_value = None

        result = await proc.on_user_group_member_removed("ext-grp", "user@test.com", "conn-1")

        assert result is False

    @pytest.mark.asyncio
    async def test_edge_deleted_successfully(self):
        """Returns True when edge is deleted."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        mock_user = MagicMock()
        mock_user.id = "user-1"
        tx_store.get_user_by_email.return_value = mock_user

        mock_group = MagicMock()
        mock_group.id = "group-1"
        mock_group.name = "Test Group"
        tx_store.get_user_group_by_external_id.return_value = mock_group
        tx_store.batch_delete_edges.return_value = 1

        result = await proc.on_user_group_member_removed("ext-grp", "user@test.com", "conn-1")

        assert result is True
        # The delete that raises when it fails; delete_edge answers False on ArangoDB.
        tx_store.batch_delete_edges.assert_awaited_once_with(
            [{"from_id": "user-1", "from_collection": "users", "to_id": "group-1", "to_collection": "groups"}],
            collection="permission",
        )
        tx_store.delete_edge.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_edge_not_found(self):
        """Returns False when permission edge not found."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        mock_user = MagicMock()
        mock_user.id = "user-1"
        tx_store.get_user_by_email.return_value = mock_user

        mock_group = MagicMock()
        mock_group.id = "group-1"
        mock_group.name = "Test Group"
        tx_store.get_user_group_by_external_id.return_value = mock_group
        tx_store.batch_delete_edges.return_value = 0

        result = await proc.on_user_group_member_removed("ext-grp", "user@test.com", "conn-1")

        assert result is False
        proc.logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_a_failed_delete_is_raised(self) -> None:
        """Answered False, it read as "was not a member" and the user kept the group's access."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        mock_user = MagicMock()
        mock_user.id = "user-1"
        tx_store.get_user_by_email.return_value = mock_user
        mock_group = MagicMock()
        mock_group.id = "group-1"
        mock_group.name = "Test Group"
        tx_store.get_user_group_by_external_id.return_value = mock_group
        tx_store.batch_delete_edges.side_effect = RuntimeError("write conflict")

        with pytest.raises(RuntimeError, match="write conflict"):
            await proc.on_user_group_member_removed("ext-grp", "user@test.com", "conn-1")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("lookup", ["get_user_by_email", "get_user_group_by_external_id"])
    async def test_a_failed_lookup_is_raised(self, lookup: str) -> None:
        """Taken for "no such user" or "no such group", it returned with the membership in place."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        mock_user = MagicMock()
        mock_user.id = "user-1"
        tx_store.get_user_by_email.return_value = mock_user
        getattr(tx_store, lookup).side_effect = RuntimeError("read failed")

        with pytest.raises(RuntimeError, match="read failed"):
            await proc.on_user_group_member_removed("ext-grp", "user@test.com", "conn-1")

        assert getattr(tx_store, lookup).await_args.kwargs["raise_on_error"] is True
        tx_store.batch_delete_edges.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_transaction_that_cannot_start_is_raised(self) -> None:
        proc = _make_processor()
        tx_store = _make_tx_store()
        ctx = _make_ctx(tx_store)
        ctx.__aenter__.side_effect = RuntimeError("db fail")
        proc.data_store_provider.transaction.return_value = ctx

        with pytest.raises(RuntimeError, match="db fail"):
            await proc.on_user_group_member_removed("ext-grp", "user@test.com", "conn-1")


# ===========================================================================
# on_user_group_member_added (lines 1507-1563)
# ===========================================================================


class TestOnUserGroupMemberAdded:
    @pytest.mark.asyncio
    async def test_user_not_found(self):
        """Returns False when user not found."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_user_by_email.return_value = None

        result = await proc.on_user_group_member_added(
            "ext-grp", "unknown@test.com", PermissionType.READ, "conn-1"
        )

        assert result is False

    @pytest.mark.asyncio
    async def test_group_not_found(self):
        """Returns False when group not found."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        mock_user = MagicMock()
        mock_user.id = "user-1"
        tx_store.get_user_by_email.return_value = mock_user
        tx_store.get_user_group_by_external_id.return_value = None

        result = await proc.on_user_group_member_added(
            "ext-grp", "user@test.com", PermissionType.READ, "conn-1"
        )

        assert result is False

    @pytest.mark.asyncio
    async def test_edge_already_exists(self):
        """Returns False when permission edge already exists."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        mock_user = MagicMock()
        mock_user.id = "user-1"
        tx_store.get_user_by_email.return_value = mock_user

        mock_group = MagicMock()
        mock_group.id = "group-1"
        mock_group.name = "Test Group"
        tx_store.get_user_group_by_external_id.return_value = mock_group
        tx_store.get_edge.return_value = {"_key": "existing-edge"}

        result = await proc.on_user_group_member_added(
            "ext-grp", "user@test.com", PermissionType.READ, "conn-1"
        )

        assert result is False

    @pytest.mark.asyncio
    async def test_creates_new_permission_edge(self):
        """Creates permission edge and returns True on success."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        mock_user = MagicMock()
        mock_user.id = "user-1"
        tx_store.get_user_by_email.return_value = mock_user

        mock_group = MagicMock()
        mock_group.id = "group-1"
        mock_group.name = "Test Group"
        tx_store.get_user_group_by_external_id.return_value = mock_group
        tx_store.get_edge.return_value = None

        result = await proc.on_user_group_member_added(
            "ext-grp", "user@test.com", PermissionType.READ, "conn-1"
        )

        assert result is True
        tx_store.batch_create_edges.assert_awaited()

    @pytest.mark.asyncio
    async def test_exception_returns_false(self):
        """Returns False on exception."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        ctx = _make_ctx(tx_store)
        ctx.__aenter__.side_effect = RuntimeError("db fail")
        proc.data_store_provider.transaction.return_value = ctx

        result = await proc.on_user_group_member_added(
            "ext-grp", "user@test.com", PermissionType.READ, "conn-1"
        )

        assert result is False
        proc.logger.error.assert_called()


# ===========================================================================
# on_user_group_deleted (lines 1558-1563)
# ===========================================================================


class TestOnUserGroupDeleted:
    @pytest.mark.asyncio
    async def test_group_not_found_returns_true(self):
        """Returns True when group not found (already deleted)."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_user_group_by_external_id.return_value = None

        result = await proc.on_user_group_deleted("ext-grp", "conn-1")

        assert result is True

    @pytest.mark.asyncio
    async def test_deletes_group_successfully(self):
        """Deletes group and returns True."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        mock_group = MagicMock()
        mock_group.id = "group-1"
        mock_group.name = "Test Group"
        tx_store.get_user_group_by_external_id.return_value = mock_group

        result = await proc.on_user_group_deleted("ext-grp", "conn-1")

        assert result is True
        tx_store.delete_nodes_and_edges.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_failed_delete_is_raised(self) -> None:
        """Answered False, nobody had to look, and the group kept giving its members access."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        mock_group = MagicMock()
        mock_group.id = "group-1"
        mock_group.name = "Test Group"
        tx_store.get_user_group_by_external_id.return_value = mock_group
        tx_store.delete_nodes_and_edges.side_effect = RuntimeError("db fail")

        with pytest.raises(RuntimeError, match="db fail"):
            await proc.on_user_group_deleted("ext-grp", "conn-1")

    @pytest.mark.asyncio
    async def test_a_failed_lookup_is_raised(self) -> None:
        """Taken for "no such group", it was reported as already deleted, and stayed."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_user_group_by_external_id.side_effect = RuntimeError("read failed")

        with pytest.raises(RuntimeError, match="read failed"):
            await proc.on_user_group_deleted("ext-grp", "conn-1")

        assert tx_store.get_user_group_by_external_id.await_args.kwargs["raise_on_error"] is True
        tx_store.delete_nodes_and_edges.assert_not_awaited()


# ===========================================================================
# migrate_group_permissions_to_user (lines 1640-1744)
# ===========================================================================


class TestFailedPermissionWritesAreRaised:
    @pytest.mark.asyncio
    async def test_a_failed_record_permission_write_is_raised(self) -> None:
        """Logged and swallowed, it let the surrounding write commit the record with no permissions."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        user = MagicMock()
        user.id = "user-1"
        tx_store.get_user_by_email.return_value = user
        tx_store.batch_create_edges.side_effect = RuntimeError("write conflict")

        record = _make_record()
        record.id = "rec-1"
        perm = Permission(type=PermissionType.READ, entity_type=EntityType.USER.value, email="user@test.com")

        with pytest.raises(RuntimeError, match="write conflict"):
            await proc._handle_record_permissions(record, [perm], tx_store)

    @pytest.mark.asyncio
    async def test_a_failed_permission_rewrite_is_raised_before_anything_is_reported_done(self) -> None:
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_edges_from_node.return_value = [{"some": "edge"}]
        tx_store.replace_record_permissions.side_effect = RuntimeError("lock timeout")

        record = _make_record()
        record.id = "rec-1"

        with pytest.raises(RuntimeError, match="lock timeout"):
            await proc.on_updated_record_permissions(record, [])


class TestFailedPrincipalLookupsStopRewrites:
    """A lookup that cannot be read must not be taken for "no such principal": every one
    of these writes replaces what was there, so the principal would lose its access."""

    @staticmethod
    def _proc_and_store() -> tuple:
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_person_by_email = AsyncMock(return_value=None)
        tx_store.upsert_person_by_email = AsyncMock(return_value="person-1")
        return proc, tx_store

    @pytest.mark.asyncio
    async def test_record_permission_rewrite(self) -> None:
        proc, tx_store = self._proc_and_store()
        tx_store.get_edges_from_node.return_value = [{"some": "edge"}]
        tx_store.get_user_by_email.side_effect = RuntimeError("read failed")
        record = _make_record()
        record.id = "rec-1"
        perm = Permission(type=PermissionType.READ, entity_type=EntityType.USER.value, email="user@test.com")

        with pytest.raises(RuntimeError, match="read failed"):
            await proc.on_updated_record_permissions(record, [perm])

        tx_store.replace_record_permissions.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_record_permission_rewrite_keeps_an_absent_principal_out(self) -> None:
        """A principal that truly is not there is left out, as before."""
        proc, tx_store = self._proc_and_store()
        tx_store.get_edges_from_node.return_value = [{"some": "edge"}]
        tx_store.get_user_group_by_external_id.return_value = None
        record = _make_record()
        record.id = "rec-1"
        perm = Permission(type=PermissionType.READ, entity_type=EntityType.GROUP.value, external_id="gone")

        await proc.on_updated_record_permissions(record, [perm])

        tx_store.replace_record_permissions.assert_awaited_once()
        assert tx_store.replace_record_permissions.await_args.args[1] == []

    @pytest.mark.asyncio
    async def test_user_group_members(self) -> None:
        proc, tx_store = self._proc_and_store()
        existing = MagicMock()
        existing.id = "ug-1"
        tx_store.get_user_group_by_external_id.return_value = existing
        tx_store.get_user_by_email.side_effect = RuntimeError("read failed")
        group = AppUserGroup(
            app_name=ConnectorsEnum.GOOGLE_MAIL, connector_id="conn-1", source_user_group_id="ext-ug-1", name="G"
        )
        member = AppUser(
            app_name=ConnectorsEnum.GOOGLE_MAIL, connector_id="conn-1", source_user_id="s1",
            email="member@test.com", full_name="Member",
        )

        with pytest.raises(RuntimeError, match="read failed"):
            await proc.on_new_user_groups([(group, [member])])

        tx_store.replace_edges_to.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_app_role_members(self) -> None:
        proc, tx_store = self._proc_and_store()
        existing = MagicMock()
        existing.id = "role-1"
        tx_store.get_app_role_by_external_id.return_value = existing
        tx_store.get_user_by_email.side_effect = RuntimeError("read failed")
        role = AppRole(app_name=ConnectorsEnum.GOOGLE_MAIL, connector_id="conn-1", source_role_id="ext-r-1", name="R")
        member = AppUser(
            app_name=ConnectorsEnum.GOOGLE_MAIL, connector_id="conn-1", source_user_id="s1",
            email="member@test.com", full_name="Member",
        )

        with pytest.raises(RuntimeError, match="read failed"):
            await proc.on_new_app_roles([(role, [member])])

        assert tx_store.get_user_by_email.await_args.kwargs == {"raise_on_error": True, "org_id": proc.org_id}
        tx_store.replace_edges_to.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("entity_type", "lookup", "principal"),
        [
            (EntityType.USER, "get_user_by_email", {"email": "user@test.com"}),
            (EntityType.GROUP, "get_user_group_by_external_id", {"external_id": "ext-g"}),
            (EntityType.ROLE, "get_app_role_by_external_id", {"external_id": "ext-r"}),
        ],
    )
    async def test_record_group_permissions(self, entity_type: EntityType, lookup: str, principal: dict) -> None:
        proc, tx_store = self._proc_and_store()
        existing = MagicMock()
        existing.id = "rg-1"
        existing.name = "Drive"
        tx_store.get_record_group_by_external_id.return_value = existing
        getattr(tx_store, lookup).side_effect = RuntimeError("read failed")
        group = RecordGroup(
            external_group_id="ext-rg", name="Drive", group_type="DRIVE",
            connector_name=ConnectorsEnum.GOOGLE_MAIL, connector_id="conn-1",
        )
        perm = Permission(type=PermissionType.READ, entity_type=entity_type, **principal)

        with pytest.raises(RuntimeError, match="read failed"):
            await proc.on_new_record_groups([(group, [perm])])

        assert getattr(tx_store, lookup).await_args.kwargs["raise_on_error"] is True
        tx_store.replace_edges_to.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_external_app_users(self) -> None:
        proc, tx_store = self._proc_and_store()
        tx_store.get_user_by_email.side_effect = RuntimeError("read failed")

        with pytest.raises(RuntimeError, match="read failed"):
            await proc.on_external_app_users(["out@x.io"], "conn-1")

        tx_store.ensure_app_membership.assert_not_awaited()


class TestUpsertPermissionEdge:
    @staticmethod
    def _proc_with(existing_edge: dict | None) -> tuple:
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_edge.return_value = existing_edge
        return proc, tx_store

    @pytest.mark.asyncio
    async def test_a_changed_role_is_written_without_a_delete_first(self) -> None:
        """A delete first lost the grant when the write after it failed."""
        proc, tx_store = self._proc_with({"role": "READER"})
        perm = Permission(type=PermissionType.WRITE, entity_type=EntityType.USER.value)

        old = await proc.upsert_permission_edge("user-1", "users", "rec-1", "records", perm, connector_id="c1")

        assert old == {"role": "READER"}
        tx_store.delete_edge.assert_not_awaited()
        tx_store.batch_create_edges.assert_awaited_once()
        (edge,) = tx_store.batch_create_edges.await_args.args[0]
        assert (edge["from_id"], edge["to_id"], edge["role"]) == ("user-1", "rec-1", "WRITER")

    @pytest.mark.asyncio
    async def test_upgrade_only_keeps_a_higher_role(self) -> None:
        proc, tx_store = self._proc_with({"role": "OWNER"})
        perm = Permission(type=PermissionType.READ, entity_type=EntityType.USER.value)

        old = await proc.upsert_permission_edge("user-1", "users", "rec-1", "records", perm, upgrade_only=True, connector_id="c1")

        assert old == {"role": "OWNER"}
        tx_store.batch_create_edges.assert_not_awaited()


class TestMigrateGroupPermissionsToUser:
    @pytest.mark.asyncio
    async def test_no_tx_store_creates_transaction(self):
        """Creates transaction when tx_store is None."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        tx_store.get_user_by_email.return_value = None

        await proc.migrate_group_permissions_to_user("grp-1", "user@test.com", "conn-1")

        # Should have called transaction
        proc.data_store_provider.transaction.assert_called()

    @pytest.mark.asyncio
    async def test_user_not_found_returns_none(self):
        """Returns None when user not found."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.get_user_by_email.return_value = None

        result = await proc.migrate_group_permissions_to_user(
            "grp-1", "unknown@test.com", "conn-1", tx_store
        )

        assert result is False
        proc.logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_no_permission_edges_returns_none(self):
        """Returns None when no permission edges found for group."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        mock_user = MagicMock()
        mock_user.id = "user-1"
        tx_store.get_user_by_email.return_value = mock_user
        tx_store.get_edges_from_node.return_value = []

        result = await proc.migrate_group_permissions_to_user(
            "grp-1", "user@test.com", "conn-1", tx_store
        )

        assert result is True

    @pytest.mark.asyncio
    async def test_skips_edge_without_to(self):
        """Skips edges without _to field."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        mock_user = MagicMock()
        mock_user.id = "user-1"
        tx_store.get_user_by_email.return_value = mock_user

        # Edge without _to
        tx_store.get_edges_from_node.return_value = [{"_key": "e1"}]

        result = await proc.migrate_group_permissions_to_user(
            "grp-1", "user@test.com", "conn-1", tx_store
        )

        assert result is True
        tx_store.batch_create_edges.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_skips_edge_with_invalid_to_format(self):
        """Skips edges with _to that doesn't have collection/id format."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        mock_user = MagicMock()
        mock_user.id = "user-1"
        tx_store.get_user_by_email.return_value = mock_user

        # Edge with invalid _to (no slash)
        tx_store.get_edges_from_node.return_value = [{"_key": "e1", "_to": "noslash"}]

        result = await proc.migrate_group_permissions_to_user(
            "grp-1", "user@test.com", "conn-1", tx_store
        )

        assert result is True
        tx_store.batch_create_edges.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_creates_new_permission_edges(self):
        """Creates new permission edges when user has no existing permissions."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        mock_user = MagicMock()
        mock_user.id = "user-1"
        tx_store.get_user_by_email.return_value = mock_user

        tx_store.get_edges_from_node.return_value = [
            {"_key": "e1", "_to": f"{CollectionNames.RECORDS.value}/rec-1", "role": "READER"},
            {"_key": "e2", "_to": f"{CollectionNames.RECORDS.value}/rec-2", "role": "WRITER"},
        ]
        tx_store.get_edge.return_value = None  # No existing user permission

        result = await proc.migrate_group_permissions_to_user(
            "grp-1", "user@test.com", "conn-1", tx_store
        )

        assert result is True
        tx_store.batch_create_edges.assert_awaited_once()
        # Should have created 2 edges
        edges = tx_store.batch_create_edges.call_args[0][0]
        assert len(edges) == 2

    @pytest.mark.asyncio
    async def test_upgrades_existing_permission(self):
        """Upgrades permission when new level is higher."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        mock_user = MagicMock()
        mock_user.id = "user-1"
        tx_store.get_user_by_email.return_value = mock_user

        tx_store.get_edges_from_node.return_value = [
            {"_key": "e1", "_to": f"{CollectionNames.RECORDS.value}/rec-1", "role": "WRITER"},
        ]
        # User has existing READER permission
        tx_store.get_edge.return_value = {"_key": "existing", "role": "READER"}

        result = await proc.migrate_group_permissions_to_user(
            "grp-1", "user@test.com", "conn-1", tx_store
        )

        assert result is True
        # The upsert overwrites the edge: a delete first would lose it if the upsert failed.
        tx_store.delete_edge.assert_not_awaited()
        tx_store.batch_create_edges.assert_awaited_once()
        (edge,) = tx_store.batch_create_edges.await_args.args[0]
        assert (edge["from_id"], edge["to_id"], edge["role"]) == ("user-1", "rec-1", "WRITER")

    @pytest.mark.asyncio
    async def test_skips_existing_permission_same_or_higher(self):
        """Skips when existing permission is same or higher level."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        mock_user = MagicMock()
        mock_user.id = "user-1"
        tx_store.get_user_by_email.return_value = mock_user

        tx_store.get_edges_from_node.return_value = [
            {"_key": "e1", "_to": f"{CollectionNames.RECORDS.value}/rec-1", "role": "READER"},
        ]
        # User already has OWNER permission (higher)
        tx_store.get_edge.return_value = {"_key": "existing", "role": "OWNER"}

        result = await proc.migrate_group_permissions_to_user(
            "grp-1", "user@test.com", "conn-1", tx_store
        )

        assert result is True
        # No new edges created
        tx_store.batch_create_edges.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_invalid_role_string_uses_default(self):
        """Falls back to READ permission for invalid role strings."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        mock_user = MagicMock()
        mock_user.id = "user-1"
        tx_store.get_user_by_email.return_value = mock_user

        tx_store.get_edges_from_node.return_value = [
            {"_key": "e1", "_to": f"{CollectionNames.RECORDS.value}/rec-1", "role": "INVALID_ROLE"},
        ]
        tx_store.get_edge.return_value = None

        result = await proc.migrate_group_permissions_to_user(
            "grp-1", "user@test.com", "conn-1", tx_store
        )

        assert result is True
        tx_store.batch_create_edges.assert_awaited()

    @pytest.mark.asyncio
    async def test_exception_in_edge_processing_continues(self):
        """Continues processing when individual edge fails."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        mock_user = MagicMock()
        mock_user.id = "user-1"
        tx_store.get_user_by_email.return_value = mock_user

        tx_store.get_edges_from_node.return_value = [
            {"_key": "e1", "_to": f"{CollectionNames.RECORDS.value}/rec-1", "role": "READER"},
            {"_key": "e2", "_to": f"{CollectionNames.RECORDS.value}/rec-2", "role": "READER"},
        ]

        # First get_edge call raises, second returns None
        call_count = [0]
        async def mock_get_edge(**kwargs):
            call_count[0] += 1
            if call_count[0] == 1:
                raise RuntimeError("edge error")
            return None
        tx_store.get_edge.side_effect = mock_get_edge

        result = await proc.migrate_group_permissions_to_user(
            "grp-1", "user@test.com", "conn-1", tx_store
        )

        assert result is False                    # a grant was not moved: the caller keeps the group
        # Should log warning for first edge
        proc.logger.warning.assert_called()
        # Should still create edge for second
        tx_store.batch_create_edges.assert_awaited()


# ===========================================================================
# on_app_role_deleted (lines 1812-1846)
# ===========================================================================


class TestOnAppRoleDeleted:
    @pytest.mark.asyncio
    async def test_role_not_found(self):
        """Returns False when role not found."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_app_role_by_external_id.return_value = None

        result = await proc.on_app_role_deleted("ext-role-1", "conn-1")

        assert result is False
        proc.logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_deletes_role_successfully(self):
        """Deletes role and returns True."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        mock_role = MagicMock()
        mock_role.id = "role-internal-1"
        mock_role.name = "Admin"
        tx_store.get_app_role_by_external_id.return_value = mock_role

        result = await proc.on_app_role_deleted("ext-role-1", "conn-1")

        assert result is True
        tx_store.delete_nodes_and_edges.assert_awaited_once_with(
            ["role-internal-1"], CollectionNames.ROLES.value
        )

    @pytest.mark.asyncio
    async def test_a_failed_delete_is_raised(self) -> None:
        """Answered False, nobody had to look, and the role kept giving its members access."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        mock_role = MagicMock()
        mock_role.id = "role-internal-1"
        mock_role.name = "Admin"
        tx_store.get_app_role_by_external_id.return_value = mock_role
        tx_store.delete_nodes_and_edges.side_effect = RuntimeError("db fail")

        with pytest.raises(RuntimeError, match="db fail"):
            await proc.on_app_role_deleted("ext-role-1", "conn-1")

    @pytest.mark.asyncio
    async def test_a_failed_lookup_is_raised(self) -> None:
        """Taken for "no such role", the deletion was dropped and the role stayed."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_app_role_by_external_id.side_effect = RuntimeError("read failed")

        with pytest.raises(RuntimeError, match="read failed"):
            await proc.on_app_role_deleted("ext-role-1", "conn-1")

        assert tx_store.get_app_role_by_external_id.await_args.kwargs["raise_on_error"] is True
        tx_store.delete_nodes_and_edges.assert_not_awaited()


# ===========================================================================
# on_record_group_deleted (lines 1863-1900)
# ===========================================================================


class TestOnRecordGroupDeleted:
    @pytest.mark.asyncio
    async def test_group_not_found(self):
        """Returns False when group not found."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_record_group_by_external_id.return_value = None

        result = await proc.on_record_group_deleted("ext-grp-1", "conn-1")

        assert result is False
        proc.logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_deletes_group_successfully(self):
        """Deletes record group and returns True."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        mock_group = MagicMock()
        mock_group.id = "rg-internal-1"
        mock_group.name = "Test RG"
        tx_store.get_record_group_by_external_id.return_value = mock_group

        result = await proc.on_record_group_deleted("ext-grp-1", "conn-1")

        assert result is True
        tx_store.delete_nodes_and_edges.assert_awaited_once_with(
            ["rg-internal-1"], CollectionNames.RECORD_GROUPS.value
        )

    @pytest.mark.asyncio
    async def test_exception_returns_false(self):
        """Returns False on exception."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        mock_group = MagicMock()
        mock_group.id = "rg-internal-1"
        mock_group.name = "Test RG"
        tx_store.get_record_group_by_external_id.return_value = mock_group
        tx_store.delete_nodes_and_edges.side_effect = RuntimeError("db fail")

        result = await proc.on_record_group_deleted("ext-grp-1", "conn-1")

        assert result is False
        proc.logger.error.assert_called()

    @pytest.mark.asyncio
    async def test_the_subtree_goes_whichever_edge_shape_the_provider_returns(self) -> None:
        """Child groups and every record in them go with the group.
        Arango returns `_from`; Neo4j returns from_collection/from_id."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_record_group_by_external_id.return_value = MagicMock(id="g1", name="G")
        edges = {
            "recordGroups/g1": [{"_from": "records/r1"}, {"_from": "recordGroups/g2"}, {"_from": "records/r1"}],
            "recordGroups/g2": [{"from_collection": "records", "from_id": "r2"},
                                {"from_collection": "recordGroups", "from_id": "g1"}],
        }
        tx_store.get_edges_to_node = AsyncMock(side_effect=lambda node, _collection: edges[node])
        proc.GROUP_DELETE_BATCH = 1
        proc.on_records_deleted_cascade = AsyncMock(return_value={"success": True})

        assert await proc.on_record_group_deleted("ext-grp-1", "conn-1") is True

        deleted = [c.args[0] for c in proc.on_records_deleted_cascade.await_args_list]
        assert deleted == [["r1"], ["r2"]]
        # A record in the trash must not outlive its group.
        assert all(
            c.kwargs == {"cascade_children": False, "include_trashed_roots": True, "soft_delete": False}
            for c in proc.on_records_deleted_cascade.await_args_list
        )
        tx_store.delete_nodes_and_edges.assert_awaited_once_with(["g1", "g2"], CollectionNames.RECORD_GROUPS.value)

    @pytest.mark.asyncio
    async def test_with_the_trash_on_the_records_are_trashed_and_the_groups_kept(self) -> None:
        """The trash keeps a record's group and edges, so a restore puts it back."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_record_group_by_external_id.return_value = MagicMock(id="g1", name="G")
        tx_store.get_edges_to_node = AsyncMock(return_value=[{"_from": "records/r1"}])
        proc.on_records_deleted_cascade = AsyncMock(return_value={"success": True, "softDeleted": True})

        with patch("app.connectors.core.base.data_processor.data_source_entities_processor.is_soft_delete_enabled", AsyncMock(return_value=True)):
            assert await proc.on_record_group_deleted("ext-grp-1", "conn-1", trash_live_records=True) is True

        proc.on_records_deleted_cascade.assert_awaited_once_with(
            ["r1"], "conn-1", cascade_children=False, include_trashed_roots=True, soft_delete=True,
        )
        tx_store.delete_nodes_and_edges.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_with_the_trash_on_a_group_without_records_is_deleted(self) -> None:
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_record_group_by_external_id.return_value = MagicMock(id="g1", name="G")
        tx_store.get_edges_to_node = AsyncMock(return_value=[])

        with patch("app.connectors.core.base.data_processor.data_source_entities_processor.is_soft_delete_enabled", AsyncMock(return_value=True)):
            assert await proc.on_record_group_deleted("ext-grp-1", "conn-1") is True

        tx_store.delete_nodes_and_edges.assert_awaited_once_with(["g1"], CollectionNames.RECORD_GROUPS.value)

    @pytest.mark.asyncio
    async def test_the_group_stays_when_its_records_could_not_be_deleted(self) -> None:
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_record_group_by_external_id.return_value = MagicMock(id="g1", name="G")
        tx_store.get_edges_to_node = AsyncMock(return_value=[{"_from": "records/r1"}])
        proc.on_records_deleted_cascade = AsyncMock(return_value={"success": False, "reason": "db"})

        assert await proc.on_record_group_deleted("ext-grp-1", "conn-1") is False
        tx_store.delete_nodes_and_edges.assert_not_called()

    @staticmethod
    def _kept_for_the_trash(marked: bool | None) -> tuple:
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        group = MagicMock()
        group.id = "g1"
        group.name = "Team"
        tx_store.get_record_group_by_external_id.return_value = group
        edges = {
            "recordGroups/g1": [{"_from": "records/r1"}, {"_from": "recordGroups/g2"}],
            "recordGroups/g2": [],
        }
        tx_store.get_edges_to_node = AsyncMock(side_effect=lambda node, _collection: edges[node])
        tx_store.batch_update_nodes = AsyncMock(return_value=marked)
        proc.on_records_deleted_cascade = AsyncMock(return_value={"success": True, "softDeleted": True})
        return proc, tx_store

    @pytest.mark.asyncio
    async def test_groups_kept_for_the_trash_are_marked_for_the_purge(self) -> None:
        proc, tx_store = self._kept_for_the_trash(marked=True)

        with patch(
            "app.connectors.core.base.data_processor.data_source_entities_processor.is_soft_delete_enabled",
            AsyncMock(return_value=True),
        ):
            result = await proc.on_record_group_deleted("ext-grp-1", "conn-1")

        assert result is True
        tx_store.delete_nodes_and_edges.assert_not_awaited()
        [nodes, collection] = tx_store.batch_update_nodes.await_args.args
        assert collection == CollectionNames.RECORD_GROUPS.value
        # The child group is kept with the trashed records too, so the purge needs it marked.
        assert [n["id"] for n in nodes] == ["g1", "g2"]
        assert all(n["isDeletedAtSource"] is True for n in nodes)
        assert all(isinstance(n["deletedAtSourceTimestamp"], int) for n in nodes)

    @pytest.mark.asyncio
    async def test_a_kept_group_the_store_would_not_mark_is_retried(self) -> None:
        """Unmarked, the purge would never remove it, so the removal is reported as not done."""
        proc, tx_store = self._kept_for_the_trash(marked=False)

        with patch(
            "app.connectors.core.base.data_processor.data_source_entities_processor.is_soft_delete_enabled",
            AsyncMock(return_value=True),
        ):
            result = await proc.on_record_group_deleted("ext-grp-1", "conn-1")

        assert result is False
        tx_store.delete_nodes_and_edges.assert_not_awaited()


class TestHandleRecordGroupKeptForTheTrash:
    """A sync filing a record under a group kept only for the trash takes the group back first."""

    @staticmethod
    def _found(kept: bool) -> MagicMock:
        group = MagicMock()
        group.id = "rg-kept"
        group.is_deleted_at_source = kept
        return group

    @pytest.mark.asyncio
    async def test_a_kept_group_still_there_is_taken_back_and_used(self) -> None:
        proc, tx_store = _make_processor(), _make_tx_store()
        tx_store.get_record_group_by_external_id.return_value = self._found(kept=True)
        tx_store.take_back_kept_record_group = AsyncMock(return_value=True)
        record = _make_record(external_record_group_id="ext-g")

        assert await proc._handle_record_group(record, tx_store) == "rg-kept"

        tx_store.take_back_kept_record_group.assert_awaited_once_with("rg-kept")
        tx_store.batch_upsert_record_groups.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_kept_group_the_purge_removed_meanwhile_is_made_again(self) -> None:
        proc, tx_store = _make_processor(), _make_tx_store()
        tx_store.get_record_group_by_external_id.return_value = self._found(kept=True)
        tx_store.take_back_kept_record_group = AsyncMock(return_value=False)
        record = _make_record(external_record_group_id="ext-g", record_group_type=RecordGroupType.DRIVE)

        group_id = await proc._handle_record_group(record, tx_store)

        assert group_id and group_id != "rg-kept"
        [created] = tx_store.batch_upsert_record_groups.await_args.args[0]
        assert created.id == group_id and created.external_group_id == "ext-g"

    @pytest.mark.asyncio
    async def test_a_group_that_is_not_kept_costs_no_extra_write(self) -> None:
        proc, tx_store = _make_processor(), _make_tx_store()
        tx_store.get_record_group_by_external_id.return_value = self._found(kept=False)
        tx_store.take_back_kept_record_group = AsyncMock()

        assert await proc._handle_record_group(_make_record(external_record_group_id="ext-g"), tx_store) == "rg-kept"
        tx_store.take_back_kept_record_group.assert_not_awaited()


# ===========================================================================
# _delete_group_organization_edges (lines 1905-1921)
# ===========================================================================


class TestDeleteGroupOrganizationEdges:
    @pytest.mark.asyncio
    async def test_edge_deleted_successfully(self):
        """A deleted edge is a per-item line: DEBUG."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.delete_edge.return_value = True

        await proc._delete_group_organization_edges(tx_store, "grp-1")

        proc.logger.debug.assert_called()
        proc.logger.info.assert_not_called()

    @pytest.mark.asyncio
    async def test_edge_not_found(self):
        """Logs debug when no edge found."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.delete_edge.return_value = False

        await proc._delete_group_organization_edges(tx_store, "grp-1")

        proc.logger.debug.assert_called()

    @pytest.mark.asyncio
    async def test_exception_logged(self):
        """Logs error on exception."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.delete_edge.side_effect = RuntimeError("db fail")

        await proc._delete_group_organization_edges(tx_store, "grp-1")

        proc.logger.error.assert_called()


# ===========================================================================
# add_permission_to_record (lines 1926-1927)
# ===========================================================================


class TestAddPermissionToRecord:
    @pytest.mark.asyncio
    async def test_adds_permissions(self):
        """Delegates to _handle_record_permissions within transaction."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        mock_user = MagicMock()
        mock_user.id = "user-1"
        tx_store.get_user_by_email.return_value = mock_user

        record = _make_record()
        record.id = "rec-1"

        perm = MagicMock()
        perm.entity_type = EntityType.USER.value
        perm.email = "user@test.com"
        perm.external_id = None
        perm.to_arango_permission = MagicMock(return_value={"_from": "u/1", "_to": "r/1"})

        await proc.add_permission_to_record(record, [perm])

        tx_store.batch_create_edges.assert_awaited()


# ===========================================================================
# delete_permission_from_record (lines 1932-1949)
# ===========================================================================


class TestDeletePermissionFromRecord:
    @pytest.mark.asyncio
    async def test_user_not_found(self):
        """Logs warning when user not found."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_user_by_email.return_value = None

        await proc.delete_permission_from_record("rec-1", "unknown@test.com")

        proc.logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_deletes_permission_successfully(self):
        """Deletes permission edge and logs success."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        mock_user = MagicMock()
        mock_user.id = "user-1"
        tx_store.get_user_by_email.return_value = mock_user
        tx_store.batch_delete_edges.return_value = 1

        await proc.delete_permission_from_record("rec-1", "user@test.com")

        # The delete that raises when it fails; delete_edge answers False on ArangoDB.
        tx_store.batch_delete_edges.assert_awaited_once_with(
            [{"from_id": "user-1", "from_collection": "users", "to_id": "rec-1", "to_collection": "records"}],
            collection="permission",
        )
        tx_store.delete_edge.assert_not_awaited()
        proc.logger.debug.assert_called()

    @pytest.mark.asyncio
    async def test_a_failed_delete_is_raised(self) -> None:
        """Swallowed, it left the user with a permission the caller believed removed."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        mock_user = MagicMock()
        mock_user.id = "user-1"
        tx_store.get_user_by_email.return_value = mock_user
        tx_store.batch_delete_edges.side_effect = RuntimeError("write conflict")

        with pytest.raises(RuntimeError, match="write conflict"):
            await proc.delete_permission_from_record("rec-1", "user@test.com")

    @pytest.mark.asyncio
    async def test_a_failed_user_lookup_is_raised(self) -> None:
        """Taken for "no such user", it returned with the permission still in place."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_user_by_email.side_effect = RuntimeError("read failed")

        with pytest.raises(RuntimeError, match="read failed"):
            await proc.delete_permission_from_record("rec-1", "user@test.com")

        assert tx_store.get_user_by_email.await_args.kwargs == {"raise_on_error": True, "org_id": proc.org_id}
        tx_store.batch_delete_edges.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_delete_fails_logs_warning(self):
        """Logs a warning when there was no permission edge to delete."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        mock_user = MagicMock()
        mock_user.id = "user-1"
        tx_store.get_user_by_email.return_value = mock_user
        tx_store.batch_delete_edges.return_value = 0

        await proc.delete_permission_from_record("rec-1", "user@test.com")

        proc.logger.warning.assert_called()


# ===========================================================================
# get_app_creator_user (lines 1955-1956)
# ===========================================================================


class TestGetAppCreatorUser:
    @pytest.mark.asyncio
    async def test_returns_creator_user(self):
        """Returns creator user from tx_store."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        mock_user = User(email="creator@test.com", id="creator-1")
        tx_store.get_app_creator_user.return_value = mock_user

        result = await proc.get_app_creator_user("conn-1")

        assert result == mock_user
        tx_store.get_app_creator_user.assert_awaited_once_with("conn-1")

    @pytest.mark.asyncio
    async def test_returns_none_when_not_found(self):
        """Returns None when no creator user found."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_app_creator_user.return_value = None

        result = await proc.get_app_creator_user("conn-1")

        assert result is None


# ===========================================================================
# on_new_app_users - error path (lines 1176-1191)
# ===========================================================================


class TestOnExternalAppUsers:
    """Phase 3 -- flagged app membership for collaborators the connector identified as
    outside its workspace."""

    @pytest.mark.asyncio
    async def test_grants_flagged_membership_per_principal(self):
        """The flag is what gates the browse-hoisting branches; without it the
        collaborator sees the app but none of the records shared with them."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_user_by_email.return_value = None
        tx_store.get_person_by_email = AsyncMock(
            return_value=Person(id="p1", email="out@x.io")
        )
        tx_store.ensure_app_membership = AsyncMock()

        await proc.on_external_app_users(["out@x.io"], "conn-1")

        tx_store.ensure_app_membership.assert_awaited_once_with(
            "p1", CollectionNames.PEOPLE.value, "conn-1", is_external=True
        )

    @pytest.mark.asyncio
    async def test_resolves_a_platform_user_to_users_collection(self):
        """An external collaborator can already be a platform user -- someone outside the
        Google Workspace domain but inside PipesHub. They get the flag against their User
        node, not a duplicate Person."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_user_by_email.return_value = MagicMock(id="u1")
        tx_store.ensure_app_membership = AsyncMock()

        await proc.on_external_app_users(["member@other.com"], "conn-1")

        tx_store.ensure_app_membership.assert_awaited_once_with(
            "u1", CollectionNames.USERS.value, "conn-1", is_external=True
        )

    @pytest.mark.asyncio
    async def test_does_not_create_principals(self):
        """This resolves, it never creates: an email with no principal has no grant, so
        _handle_record_permissions did not create a Person for it and there is nothing to
        give membership to."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_user_by_email.return_value = None
        tx_store.get_person_by_email = AsyncMock(return_value=None)
        tx_store.upsert_person_by_email = AsyncMock(return_value=None)
        tx_store.ensure_app_membership = AsyncMock()

        await proc.on_external_app_users(["ghost@x.io"], "conn-1")

        tx_store.ensure_app_membership.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_empty_list_is_a_no_op(self):
        proc = _make_processor()
        await proc.on_external_app_users([], "conn-1")
        proc.data_store_provider.transaction.assert_not_called()


class TestOnNewAppUsers:
    @pytest.mark.asyncio
    async def test_empty_list_skips(self):
        """Empty list logs warning."""
        proc = _make_processor()
        await proc.on_new_app_users([])
        proc.logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_resolution_is_not_memoized(self):
        """Principal resolution must stay uncached.

        A Person becomes a User the instant its owner signs up or joins the workspace,
        and a connector instance is reused across syncs for the life of the process. Any
        cache keyed on email is therefore wrong from that instant until cleared, and the
        permission edges written in between land on the stale Person while the real User
        node gets none. This is the regression guard: if someone reintroduces
        memoization for the N+1, the second assertion fails.
        """
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        tx_store.get_user_by_email.return_value = None
        tx_store.get_person_by_email = AsyncMock(return_value=None)
        tx_store.upsert_person_by_email = AsyncMock(return_value="person-1")

        assert await proc._resolve_principal("alice@partner.com", tx_store) == (
            "person-1", CollectionNames.PEOPLE.value
        )

        # Alice joins; the very next resolution must see the User, with no reset call
        # in between.
        tx_store.get_user_by_email.return_value = MagicMock(id="user-alice")

        assert await proc._resolve_principal("alice@partner.com", tx_store) == (
            "user-alice", CollectionNames.USERS.value
        )

    @pytest.mark.asyncio
    async def test_upserts_users(self):
        """Upserts users within transaction."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        user = AppUser(
            app_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
            source_user_id="src-1",
            email="user@test.com",
            full_name="Test User",
        )

        await proc.on_new_app_users([user])

        tx_store.batch_upsert_app_users.assert_awaited_once_with([user], proc.org_id)

    @pytest.mark.asyncio
    async def test_exception_logged_and_raised(self):
        """Transaction errors are logged and re-raised."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.batch_upsert_app_users.side_effect = RuntimeError("db fail")
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        user = AppUser(
            app_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
            source_user_id="src-1",
            email="user@test.com",
            full_name="Test User",
        )

        with pytest.raises(RuntimeError, match="db fail"):
            await proc.on_new_app_users([user])

        proc.logger.error.assert_called()


# ===========================================================================
# update_record_group_name - error path (lines 1176-1178)
# ===========================================================================


class TestUpdateRecordGroupName:
    @pytest.mark.asyncio
    async def test_group_not_found(self):
        """Logs warning when group not found."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_record_group_by_external_id.return_value = None

        await proc.update_record_group_name("ext-folder", "New Name", connector_id="conn-1")

        proc.logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_renames_successfully(self):
        """Renames record group."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        existing = MagicMock()
        existing.id = "rg-1"
        tx_store.get_record_group_by_external_id.return_value = existing

        await proc.update_record_group_name(
            "ext-folder", "New Name", old_name="Old Name", connector_id="conn-1"
        )

        assert existing.name == "New Name"
        tx_store.batch_upsert_record_groups.assert_awaited()

    @pytest.mark.asyncio
    async def test_exception_logged_and_raised(self):
        """Errors are logged and re-raised."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        existing = MagicMock()
        existing.id = "rg-1"
        tx_store.get_record_group_by_external_id.return_value = existing
        tx_store.batch_upsert_record_groups.side_effect = RuntimeError("db fail")

        with pytest.raises(RuntimeError, match="db fail"):
            await proc.update_record_group_name(
                "ext-folder", "New Name", connector_id="conn-1"
            )

        proc.logger.error.assert_called()


# ===========================================================================
# update_record_group_name - blob relocation wiring: renaming a record group
# (space/project/drive/team-folder) moves every blob stored under its
# records/<connector_id>/<group_name>/... prefix, since group renames
# previously only updated the graph and never touched storage at all.
# ===========================================================================


class TestUpdateRecordGroupNameMovesBlobs:
    @pytest.mark.asyncio
    async def test_renaming_group_calls_move_record_tree_with_old_and_new_prefix(self):
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        existing = MagicMock()
        existing.id = "rg-1"
        existing.name = "Old Space"
        tx_store.get_record_group_by_external_id.return_value = existing

        mock_cleanup = AsyncMock()
        mock_cleanup.move_record_tree = AsyncMock(return_value={"moved": 1})

        async def _hierarchical_prefix(rg_id, cid, *, override_leaf_name=None, transaction=None):
            leaf = override_leaf_name or "New Space"
            return f"records/{cid}/{leaf}"

        mock_cleanup.build_record_group_hierarchical_prefix = AsyncMock(
            side_effect=_hierarchical_prefix
        )
        proc._get_storage_cleanup = MagicMock(return_value=mock_cleanup)

        mock_cleanup.graph_provider.get_record_group_virtual_record_ids = AsyncMock(return_value=["v9"])
        await proc.update_record_group_name(
            "ext-folder", "New Space", old_name="Old Space", connector_id="conn-1"
        )

        mock_cleanup.move_record_tree.assert_awaited_once_with(
            "org-1", "records/conn-1/Old Space", "records/conn-1/New Space",
            virtual_record_ids=["v9"],
        )

    @pytest.mark.asyncio
    async def test_old_prefix_captured_via_override_leaf_name(self):
        """Regression guard: the old prefix must use override_leaf_name so
        that renaming does not produce old_prefix == new_prefix (which would
        silently skip the move via the same-path short-circuit)."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        existing = MagicMock()
        existing.id = "rg-1"
        existing.name = "Old Space"
        tx_store.get_record_group_by_external_id.return_value = existing

        mock_cleanup = AsyncMock()
        mock_cleanup.move_record_tree = AsyncMock(return_value={"moved": 1})

        async def _hierarchical_prefix(rg_id, cid, *, override_leaf_name=None, transaction=None):
            leaf = override_leaf_name or "New Space"
            return f"records/{cid}/{leaf}"

        mock_cleanup.build_record_group_hierarchical_prefix = AsyncMock(
            side_effect=_hierarchical_prefix
        )
        proc._get_storage_cleanup = MagicMock(return_value=mock_cleanup)

        await proc.update_record_group_name(
            "ext-folder", "New Space", connector_id="conn-1"
        )

        args = mock_cleanup.move_record_tree.call_args.args
        _, old_prefix, new_prefix = args[0], args[1], args[2]
        assert old_prefix == "records/conn-1/Old Space"
        assert new_prefix == "records/conn-1/New Space"
        assert old_prefix != new_prefix

    @pytest.mark.asyncio
    async def test_same_name_rename_is_a_noop_no_move_call(self):
        """A rename event that doesn't actually change the name (or a name
        that sanitizes identically) must not fire a network call."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        existing = MagicMock()
        existing.id = "rg-1"
        existing.name = "Same Space"
        tx_store.get_record_group_by_external_id.return_value = existing

        mock_cleanup = AsyncMock()
        mock_cleanup.build_record_group_hierarchical_prefix = AsyncMock(
            return_value="records/conn-1/Same Space"
        )
        proc._get_storage_cleanup = MagicMock(return_value=mock_cleanup)

        await proc.update_record_group_name(
            "ext-folder", "Same Space", connector_id="conn-1"
        )

        mock_cleanup.move_record_tree.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_move_failure_is_logged_and_swallowed_not_raised(self):
        """Best-effort posture, matching every other move-tree call site:
        the graph rename must already be committed by the time this runs,
        so a Node-side failure is a warning, never a raised exception."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        existing = MagicMock()
        existing.id = "rg-1"
        existing.name = "Old Space"
        tx_store.get_record_group_by_external_id.return_value = existing

        mock_cleanup = AsyncMock()

        async def _hierarchical_prefix(rg_id, cid, *, override_leaf_name=None, transaction=None):
            leaf = override_leaf_name or "New Space"
            return f"records/{cid}/{leaf}"

        mock_cleanup.build_record_group_hierarchical_prefix = AsyncMock(
            side_effect=_hierarchical_prefix
        )
        mock_cleanup.move_record_tree.side_effect = Exception("node unreachable")
        proc._get_storage_cleanup = MagicMock(return_value=mock_cleanup)

        await proc.update_record_group_name(
            "ext-folder", "New Space", connector_id="conn-1"
        )

        proc.logger.error.assert_called()

    @pytest.mark.asyncio
    async def test_no_storage_cleanup_available_skips_move_silently(self):
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        existing = MagicMock()
        existing.id = "rg-1"
        existing.name = "Old Space"
        tx_store.get_record_group_by_external_id.return_value = existing

        proc._get_storage_cleanup = MagicMock(return_value=None)

        # Should not raise even though storage cleanup is unavailable.
        await proc.update_record_group_name(
            "ext-folder", "New Space", connector_id="conn-1"
        )
        assert existing.name == "New Space"


# ===========================================================================
# on_updated_record_permissions - additional branches (lines 730-752)
# ===========================================================================


class TestOnUpdatedRecordPermissionsAdditional:
    @pytest.mark.asyncio
    async def test_inherit_permissions_true_creates_edge(self):
        """Creates inherit permissions edge when inherit_permissions is True."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        record = _make_record()
        record.id = "rec-1"
        record.inherit_permissions = True
        record.external_record_group_id = "ext-grp-1"

        mock_rg = MagicMock()
        mock_rg.id = "rg-1"
        tx_store.get_record_group_by_external_id.return_value = mock_rg

        await proc.on_updated_record_permissions(record, [])

        tx_store.replace_record_permissions.assert_awaited_once_with("rec-1", [], "rg-1", inherit=True)

    @pytest.mark.asyncio
    async def test_inherit_permissions_false_deletes_edge(self):
        """Deletes inherit permissions edge when inherit_permissions is False."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        record = _make_record()
        record.id = "rec-1"
        record.inherit_permissions = False
        record.external_record_group_id = "ext-grp-1"

        mock_rg = MagicMock()
        mock_rg.id = "rg-1"
        tx_store.get_record_group_by_external_id.return_value = mock_rg

        await proc.on_updated_record_permissions(record, [])

        tx_store.replace_record_permissions.assert_awaited_once_with("rec-1", [], "rg-1", inherit=False)
        tx_store.delete_edge.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_exception_logged_and_raised(self):
        """Errors are logged and re-raised."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        # Force error on first call
        tx_store.get_edges_from_node.side_effect = RuntimeError("db fail")

        record = _make_record()
        record.id = "rec-1"
        record.inherit_permissions = False

        with pytest.raises(RuntimeError, match="db fail"):
            await proc.on_updated_record_permissions(record, [])

        proc.logger.error.assert_called()

    @staticmethod
    def _nested(inherit: bool) -> tuple:
        from app.config.constants.arangodb import AccessRule

        proc, tx_store = _make_processor(), _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_edges_from_node.return_value = [{"_to": "recordGroups/rg-1"}]
        tx_store.batch_update_nodes = AsyncMock()
        tx_store.create_inherit_permissions_relation_record = AsyncMock()
        tx_store.delete_inherit_permissions_relation_record = AsyncMock()
        parent = MagicMock()
        parent.id = "parent-1"
        tx_store.get_record_by_external_id.return_value = parent
        record = _make_record(
            parent_external_record_id="ext-parent", inherit_permissions=inherit,
            access_rule=AccessRule.RESTRICTED,
        )
        record.id = "rec-1"
        return proc, tx_store, record

    @pytest.mark.asyncio
    async def test_a_nested_record_that_stops_inheriting_leaves_its_parent(self) -> None:
        """SharePoint unique permissions: keeping the edge to the parent
        record would keep granting the parent's readers."""
        proc, tx_store, record = self._nested(inherit=False)
        await proc.on_updated_record_permissions(record, [])
        tx_store.delete_inherit_permissions_relation_record.assert_awaited_once_with("rec-1", "parent-1")
        tx_store.create_inherit_permissions_relation_record.assert_not_called()

    @pytest.mark.asyncio
    async def test_the_restriction_is_written_with_the_permissions(self) -> None:
        proc, tx_store, record = self._nested(inherit=True)
        await proc.on_updated_record_permissions(record, [])
        tx_store.create_inherit_permissions_relation_record.assert_awaited_once_with("rec-1", "parent-1")
        tx_store.batch_update_nodes.assert_awaited_once_with(
            [{"_key": "rec-1", "accessRule": "RESTRICTED"}], CollectionNames.RECORDS.value,
        )

    @pytest.mark.asyncio
    async def test_a_record_whose_group_is_not_stored_does_not_inherit_from_a_parent_of_another_group(self) -> None:
        """The same rule as _handle_parent_record: with the record's group not
        stored, a parent the source puts in another group lends it no audience."""
        proc, tx_store, record = self._nested(inherit=True)
        parent = _make_record(external_record_id="ext-parent", external_record_group_id="ext-a", record_group_id="rg-a")
        parent.id = "parent-1"
        tx_store.get_record_by_external_id.return_value = parent
        record.external_record_group_id = "ext-b"

        await proc.on_updated_record_permissions(record, [])

        tx_store.create_inherit_permissions_relation_record.assert_not_called()
        tx_store.delete_inherit_permissions_relation_record.assert_awaited_once_with("rec-1", "parent-1")

    @pytest.mark.asyncio
    async def test_no_belongs_to_edges_runs_process_record(self):
        """Runs _process_record when no BELONGS_TO edges exist."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        # No BELONGS_TO edges
        tx_store.get_edges_from_node.return_value = []

        record = _make_record()
        record.id = "rec-1"
        record.inherit_permissions = False
        record.external_record_group_id = None

        await proc.on_updated_record_permissions(record, [])

        # _process_record was called (it calls batch_upsert_records)
        proc.logger.debug.assert_called()
        tx_store.batch_upsert_records.assert_awaited()


# ===========================================================================
# _handle_parent_record - PARENT_CHILD relation type (line 251)
# ===========================================================================


class TestHandleParentRecordParentChild:
    @pytest.mark.asyncio
    async def test_non_attachment_creates_parent_child(self):
        """Non-attachment parent creates PARENT_CHILD relation."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        parent = _make_record(external_record_id="parent-ext")
        parent.id = "parent-id"
        tx_store.get_record_by_external_id.return_value = parent

        # record_type is FILE but parent_record_type is FILE (not in ATTACHMENT_CONTAINER_TYPES)
        record = _make_record()
        record.id = "child-id"
        record.parent_external_record_id = "parent-ext"
        record.parent_record_type = RecordType.FILE

        await proc._handle_parent_record(record, tx_store)

        call_args = tx_store.create_record_relation.call_args
        assert call_args[0][2] == RecordRelations.PARENT_CHILD.value

    @pytest.mark.asyncio
    async def test_parent_found_but_group_id_linked(self):
        """When placeholder parent is created with record group, links to group."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.get_record_by_external_id.return_value = None

        record = _make_record()
        record.id = "child-id"
        record.parent_external_record_id = "parent-ext"
        record.parent_record_type = RecordType.TICKET
        record.external_record_group_id = "ext-grp-1"
        record.record_group_type = "DRIVE"

        # Mock so _handle_record_group returns a group_id
        mock_group = MagicMock()
        mock_group.id = "grp-internal-1"
        tx_store.get_record_group_by_external_id.return_value = mock_group

        await proc._handle_parent_record(record, tx_store)

        tx_store.batch_upsert_records.assert_awaited()
        tx_store.link_record_to_group.assert_awaited()
        assert tx_store.link_record_to_group.await_args.args[1] == "grp-internal-1"

    @pytest.mark.asyncio
    async def test_existing_placeholder_parent_reanchored_to_group(self):
        """A pre-existing placeholder parent is re-anchored to its record group
        (restores the BELONGS_TO edge a full sync deletes)."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        parent = _make_record(external_record_id="parent-ext", is_placeholder=True)
        parent.id = "parent-id"
        parent.external_record_group_id = "ext-grp-1"
        tx_store.get_record_by_external_id.return_value = parent

        mock_group = MagicMock()
        mock_group.id = "grp-internal-1"
        tx_store.get_record_group_by_external_id.return_value = mock_group

        record = _make_record()
        record.id = "child-id"
        record.parent_external_record_id = "parent-ext"
        record.parent_record_type = RecordType.CONFLUENCE_PAGE

        await proc._handle_parent_record(record, tx_store)

        tx_store.link_record_to_group.assert_awaited_once()
        assert tx_store.link_record_to_group.await_args.args[:2] == ("parent-id", "grp-internal-1")
        tx_store.create_record_relation.assert_awaited()

    @pytest.mark.asyncio
    async def test_existing_real_parent_not_reanchored(self):
        """A pre-existing real (non-placeholder) parent is not re-anchored — it re-syncs itself."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        parent = _make_record(external_record_id="parent-ext")  # is_placeholder defaults False
        parent.id = "parent-id"
        tx_store.get_record_by_external_id.return_value = parent

        record = _make_record()
        record.id = "child-id"
        record.parent_external_record_id = "parent-ext"
        record.parent_record_type = RecordType.CONFLUENCE_PAGE

        await proc._handle_parent_record(record, tx_store)

        tx_store.create_record_group_relation.assert_not_awaited()
        tx_store.create_record_relation.assert_awaited()


# ===========================================================================
# _process_record - parent edge must be repointed before path computation
# ===========================================================================


class TestProcessRecordReparentOrdering:
    @pytest.mark.asyncio
    async def test_parent_edge_repointed_before_path_computed_on_reparent(self):
        """Regression test: when a record's parent changes, the PARENT_CHILD
        edge must be repointed (_handle_parent_record) BEFORE the new storage
        path is computed (build_record_path, called from
        _handle_updated_record). build_record_path walks the graph via the
        PARENT_CHILD edge (StorageCleanupHelper.graph_provider.get_record_path)
        to derive the ancestor chain -- if it runs before the edge is
        repointed, it computes the path from the STALE, pre-move ancestor
        chain instead of the new one.
        """
        proc = _make_processor()
        tx_store = _make_tx_store()

        call_order: list[str] = []

        existing = _make_record(id="rec-1", record_name="file.txt")
        existing.parent_external_record_id = "old-parent"
        existing.external_revision_id = "rev-old"
        existing.virtual_record_id = "vr-1"
        existing.record_group_id = None

        async def _get_by_external_id(connector_id, external_id):
            if external_id == existing.external_record_id:
                return existing
            # Parent-record lookup inside _handle_parent_record -- not found,
            # irrelevant to proving ordering here.
            return None

        tx_store.get_record_by_external_id = AsyncMock(side_effect=_get_by_external_id)

        async def _delete_edge(*args, **kwargs) -> None:
            call_order.append("delete_parent_child_edge_to_record")

        tx_store.delete_parent_child_edge_to_record = AsyncMock(side_effect=_delete_edge)

        mock_cleanup = AsyncMock()

        record = _make_record(id="rec-1", record_name="file.txt")
        record.parent_external_record_id = "new-parent"
        record.external_revision_id = "rev-new"

        async def _build_record_path(rec, transaction=None) -> str:
            # _process_record captures old_path from `existing` before any
            # mutation, then _handle_updated_record captures new_path from
            # `record` afterwards -- distinguish the two call sites by
            # object identity rather than by call count, since both go
            # through the same build_record_path method now.
            if rec is existing:
                call_order.append("build_record_path(old)")
            else:
                call_order.append("build_record_path(new)")
            return "records/conn-1/new-parent/file.txt"

        mock_cleanup.build_record_path = AsyncMock(side_effect=_build_record_path)
        proc._get_storage_cleanup = MagicMock(return_value=mock_cleanup)

        await proc._process_record(record, [], tx_store)

        assert call_order == [
            "build_record_path(old)",
            "delete_parent_child_edge_to_record",
            "build_record_path(new)",
        ], (
            f"old_path must be captured before the parent edge is repointed, "
            f"and the new path must be computed after -- but call order was: "
            f"{call_order}"
        )


# ===========================================================================
# name_changed alone must trigger a move (Task 6 bug fix): previously only
# parent_changed triggered a move, so renaming a record with no reparent
# left its blob stranded under the old name.
# ===========================================================================


class TestNameChangedTriggersMove:
    @pytest.mark.asyncio
    async def test_bare_rename_with_no_reparent_still_computes_a_move(self):
        """Regression test: previously only parent_changed triggered a move;
        renaming a record with no reparent left its blob stranded under the
        old path. name_changed OR parent_changed must trigger the move."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        existing_record = _make_record(id="rec1", record_name="OldName.txt")
        existing_record.parent_external_record_id = "p1"

        record = _make_record(id="rec1", record_name="NewName.txt")
        record.parent_external_record_id = "p1"

        mock_cleanup = AsyncMock()
        mock_cleanup.build_record_path = AsyncMock(
            return_value="records/conn-1/p1/NewName.txt"
        )
        proc._get_storage_cleanup = MagicMock(return_value=mock_cleanup)

        moves = await proc._handle_updated_record(
            record, existing_record, tx_store, old_path="records/conn-1/p1/OldName.txt"
        )

        assert moves == [
            (
                "org-1",
                "records/conn-1/p1/OldName.txt",
                "records/conn-1/p1/NewName.txt",
                None,
            )
        ]

    @pytest.mark.asyncio
    async def test_no_name_or_parent_change_computes_no_move(self):
        """Sanity counterpart: with neither name nor parent changed, no move
        is computed and build_record_path is never even attempted -- proves
        the regression test above is actually exercising the name_changed
        branch of the `or`, not some other path."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        existing_record = _make_record(id="rec1", record_name="Same.txt")
        existing_record.parent_external_record_id = "p1"

        record = _make_record(id="rec1", record_name="Same.txt")
        record.parent_external_record_id = "p1"

        mock_cleanup = AsyncMock()
        proc._get_storage_cleanup = MagicMock(return_value=mock_cleanup)

        moves = await proc._handle_updated_record(
            record, existing_record, tx_store, old_path="records/conn-1/p1/Same.txt"
        )

        assert moves == []
        mock_cleanup.build_record_path.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_vrid_falls_back_to_existing_record(self):
        """Connector-supplied records lack virtual_record_id (set during
        indexing).  The move tuple must fall back to existing_record's vrid
        so collision detection works for already-indexed records."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        existing_record = _make_record(id="rec1", record_name="OldName.txt")
        existing_record.parent_external_record_id = "p1"
        existing_record.virtual_record_id = "vrid-abc-123"

        record = _make_record(id="rec1", record_name="NewName.txt")
        record.parent_external_record_id = "p1"

        mock_cleanup = AsyncMock()
        mock_cleanup.build_record_path = AsyncMock(
            return_value="records/conn-1/p1/NewName.txt"
        )
        proc._get_storage_cleanup = MagicMock(return_value=mock_cleanup)

        moves = await proc._handle_updated_record(
            record, existing_record, tx_store, old_path="records/conn-1/p1/OldName.txt"
        )

        assert len(moves) == 1
        assert moves[0][3] == ("vrid-abc-123",)


# ===========================================================================
# record_group_id changing alone must trigger a move: a record reassigned to
# a different space/project/drive gets a new records/<connector>/<group>/...
# prefix even when its name and parent folder are unchanged.
# ===========================================================================


class TestGroupChangedTriggersMove:
    @pytest.mark.asyncio
    async def test_reassigned_group_with_no_rename_or_reparent_still_computes_a_move(self):
        proc = _make_processor()
        tx_store = _make_tx_store()

        existing_record = _make_record(id="rec1", record_name="File.txt")
        existing_record.parent_external_record_id = "p1"
        existing_record.record_group_id = "group-old"

        # _handle_record_group already ran by the time _handle_updated_record
        # is called -- record.record_group_id reflects the NEW group.
        record = _make_record(id="rec1", record_name="File.txt")
        record.parent_external_record_id = "p1"
        record.record_group_id = "group-new"

        mock_cleanup = AsyncMock()
        mock_cleanup.build_record_path = AsyncMock(
            return_value="records/conn-1/GroupNew/File.txt"
        )
        proc._get_storage_cleanup = MagicMock(return_value=mock_cleanup)

        moves = await proc._handle_updated_record(
            record, existing_record, tx_store, old_path="records/conn-1/GroupOld/File.txt"
        )

        assert moves == [
            (
                "org-1",
                "records/conn-1/GroupOld/File.txt",
                "records/conn-1/GroupNew/File.txt",
                None,
            )
        ]

    @pytest.mark.asyncio
    async def test_same_group_name_and_parent_unchanged_computes_no_move(self):
        """Sanity counterpart proving the group_changed branch, specifically,
        is what gates the move -- not some other condition."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        existing_record = _make_record(id="rec1", record_name="File.txt")
        existing_record.parent_external_record_id = "p1"
        existing_record.record_group_id = "group-1"

        record = _make_record(id="rec1", record_name="File.txt")
        record.parent_external_record_id = "p1"
        record.record_group_id = "group-1"

        mock_cleanup = AsyncMock()
        proc._get_storage_cleanup = MagicMock(return_value=mock_cleanup)

        moves = await proc._handle_updated_record(
            record, existing_record, tx_store, old_path="records/conn-1/Group/File.txt"
        )

        assert moves == []
        mock_cleanup.build_record_path.assert_not_awaited()


# ===========================================================================
# _process_record: old_path must be captured BEFORE _handle_parent_record
# repoints the PARENT_CHILD edge, or old_path == new_path and move_record_tree
# silently no-ops (see StorageCleanupHelper.move_record_tree's
# `old_path == new_path` short-circuit).
# ===========================================================================


class TestOldPathCaptureTiming:
    @pytest.mark.asyncio
    async def test_old_path_differs_from_new_path_when_parent_changes(self):
        """Guards _process_record: old_path must be captured before
        _handle_parent_record mutates the graph edge. The fake
        build_record_path below returns a path that depends on whether the
        PARENT_CHILD edge has been deleted yet (not on which python object
        was passed in) -- so if a regression captured old_path AFTER the
        edge mutation, both calls would observe the same post-mutation state
        and old_path would wrongly equal new_path.
        """
        proc = _make_processor()
        tx_store = _make_tx_store()

        existing_record = _make_record(id="rec-1", record_name="file.txt")
        existing_record.parent_external_record_id = "p1"

        async def _get_by_external_id(connector_id, external_id):
            if external_id == existing_record.external_record_id:
                return existing_record
            return None

        tx_store.get_record_by_external_id = AsyncMock(side_effect=_get_by_external_id)

        edge_state = {"deleted": False}

        async def _delete_edge(*args, **kwargs) -> None:
            edge_state["deleted"] = True

        tx_store.delete_parent_child_edge_to_record = AsyncMock(side_effect=_delete_edge)

        async def _build_record_path(rec, transaction=None) -> str:
            if edge_state["deleted"]:
                return "records/conn-1/p2/file.txt"
            return "records/conn-1/p1/file.txt"

        mock_cleanup = AsyncMock()
        mock_cleanup.build_record_path = AsyncMock(side_effect=_build_record_path)
        proc._get_storage_cleanup = MagicMock(return_value=mock_cleanup)

        record = _make_record(id="rec-1", record_name="file.txt")
        record.parent_external_record_id = "p2"

        _, moves = await proc._process_record(record, [], tx_store)

        assert len(moves) == 1
        _, old_path, new_path, _vrid = moves[0]
        assert old_path == "records/conn-1/p1/file.txt"
        assert new_path == "records/conn-1/p2/file.txt"
        assert old_path != new_path
        assert mock_cleanup.build_record_path.await_count == 2


# ===========================================================================
# delete_user_group_by_id
# ===========================================================================


class TestDeleteUserGroupById:
    @pytest.mark.asyncio
    async def test_deletes_successfully(self):
        """Deletes user group by ID."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        await proc.delete_user_group_by_id("grp-1")

        tx_store.delete_user_group_by_id.assert_awaited_once_with("grp-1")

    @pytest.mark.asyncio
    async def test_exception_logged_and_raised(self):
        """Errors are logged and re-raised."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.delete_user_group_by_id.side_effect = RuntimeError("db fail")
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        with pytest.raises(RuntimeError, match="db fail"):
            await proc.delete_user_group_by_id("grp-1")


# ===========================================================================
# migrate_group_to_user_by_external_id
# ===========================================================================


class TestMigrateGroupToUserByExternalId:
    @pytest.mark.asyncio
    async def test_group_not_found_returns_early(self):
        """Returns early when group not found."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_user_group_by_external_id.return_value = None

        await proc.migrate_group_to_user_by_external_id(
            "ext-grp", "user@test.com", "conn-1"
        )

        proc.logger.debug.assert_called()
        tx_store.delete_user_group_by_id.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_migrates_and_deletes_group(self):
        """Migrates permissions and deletes group."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        mock_group = MagicMock()
        mock_group.id = "grp-1"
        mock_group.name = "Test Group"
        tx_store.get_user_group_by_external_id.return_value = mock_group

        # User for migration
        mock_user = MagicMock()
        mock_user.id = "user-1"
        tx_store.get_user_by_email.return_value = mock_user
        tx_store.get_edges_from_node.return_value = []

        await proc.migrate_group_to_user_by_external_id(
            "ext-grp", "user@test.com", "conn-1"
        )

        tx_store.delete_user_group_by_id.assert_awaited_once_with("grp-1")

    @staticmethod
    def _group_with_grants(user: MagicMock | None, get_edge: AsyncMock | None = None) -> tuple[DataSourceEntitiesProcessor, MagicMock]:
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        group = MagicMock()
        group.id, group.name = "grp-1", "Test Group"
        tx_store.get_user_group_by_external_id.return_value = group
        tx_store.get_user_by_email.return_value = user
        tx_store.get_edges_from_node.return_value = [
            {"_key": "e1", "_to": f"{CollectionNames.RECORDS.value}/rec-1", "role": "READER"},
            {"_key": "e2", "_to": f"{CollectionNames.RECORDS.value}/rec-2", "role": "READER"},
        ]
        tx_store.get_edge.side_effect = get_edge or AsyncMock(return_value=None)
        return proc, tx_store

    @pytest.mark.asyncio
    async def test_a_user_not_found_in_the_org_keeps_the_group_and_its_grants(self) -> None:
        proc, tx_store = self._group_with_grants(None)

        await proc.migrate_group_to_user_by_external_id("ext-grp", "user@test.com", "conn-1")

        tx_store.get_user_by_email.assert_awaited_once_with("user@test.com", org_id="org-1")
        tx_store.delete_user_group_by_id.assert_not_awaited()
        tx_store.batch_create_edges.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_grant_that_could_not_be_moved_keeps_the_group(self) -> None:
        user = MagicMock()
        user.id = "user-1"
        proc, tx_store = self._group_with_grants(user, AsyncMock(side_effect=[RuntimeError("edge error"), None]))

        await proc.migrate_group_to_user_by_external_id("ext-grp", "user@test.com", "conn-1")

        (edge,) = tx_store.batch_create_edges.await_args.args[0]
        assert edge["to_id"] == "rec-2"
        tx_store.delete_user_group_by_id.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_grants_all_moved_delete_the_group(self) -> None:
        user = MagicMock()
        user.id = "user-1"
        proc, tx_store = self._group_with_grants(user)

        await proc.migrate_group_to_user_by_external_id("ext-grp", "user@test.com", "conn-1")

        assert {e["to_id"] for e in tx_store.batch_create_edges.await_args.args[0]} == {"rec-1", "rec-2"}
        tx_store.delete_user_group_by_id.assert_awaited_once_with("grp-1")


# ===========================================================================
# _process_record with TicketRecord (lines 784-793)
# ===========================================================================


class TestProcessRecordTicket:
    @pytest.mark.asyncio
    async def test_ticket_record_calls_related_and_user_edges(self):
        """TicketRecord triggers _handle_related_external_records and the person edges."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        ticket = TicketRecord(
            org_id="org-1",
            external_record_id="ext-ticket-1",
            record_name="TEST-123",
            origin=OriginTypes.CONNECTOR.value,
            connector_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
            record_type=RecordType.TICKET,
            version=1,
            mime_type="text/plain",
            source_created_at=1000,
            source_updated_at=2000,
        )

        result, _ = await proc._process_record(ticket, [], tx_store)

        assert result is not None
        # Should have called delete_edges_by_relationship_types (from _handle_related_external_records)
        tx_store.delete_edges_by_relationship_types.assert_awaited()
        # The person edges are replaced
        tx_store.replace_record_entity_relations.assert_awaited()


# ===========================================================================
# on_new_records with internal record (line 866-868)
# ===========================================================================


class TestOnNewRecordsInternal:
    @pytest.mark.asyncio
    async def test_internal_record_skips_publish(self):
        """Internal records don't get events published."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        record = _make_record()
        record.id = "rec-1"
        record.is_internal = True

        await proc.on_new_records([(record, [])])

        proc.messaging_producer.send_messages.assert_not_awaited()


# ===========================================================================
# reindex_existing_records with internal record (line 936-943)
# ===========================================================================


class TestReindexInternalRecords:
    @pytest.mark.asyncio
    async def test_internal_record_skipped(self):
        """Internal records are skipped during reindex."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        record = _make_record()
        record.id = "rec-1"
        record.is_internal = True

        await proc.reindex_existing_records([record])

        proc.messaging_producer.send_messages.assert_not_awaited()


# ===========================================================================
# _handle_record_group - returns None at end (line 374)
# ===========================================================================


class TestHandleRecordGroupReturnsNone:
    @pytest.mark.asyncio
    async def test_returns_none_when_group_creation_yields_no_group(self):
        """Returns None when new group has no ID after upsert (edge case)."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        record = _make_record()
        record.external_record_group_id = "ext-grp-1"
        record.record_group_type = "DRIVE"

        # Neither existing nor newly created group has an ID
        tx_store.get_record_group_by_external_id.return_value = None

        # Mock upsert to NOT set any id (leaving it as empty/falsy)
        async def mock_upsert(groups):
            for g in groups:
                g.id = None  # Simulate edge case where id is None
        tx_store.batch_upsert_record_groups.side_effect = mock_upsert

        result = await proc._handle_record_group(record, tx_store)

        assert result is None


# ===========================================================================
# get_all_active_users and get_all_app_users
# ===========================================================================


class TestGetUsers:
    @pytest.mark.asyncio
    async def test_get_all_active_users(self):
        """Returns active users."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        mock_users = [User(email="u1@test.com"), User(email="u2@test.com")]
        tx_store.get_users.return_value = mock_users

        result = await proc.get_all_active_users()

        assert result == mock_users
        tx_store.get_users.assert_awaited_once_with("org-1", active=True, raise_on_error=False)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("raise_on_error", [False, True])
    async def test_get_all_users_reads_the_inactive_ones_too(self, raise_on_error: bool) -> None:
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        mock_users = [User(email="on@test.com"), User(email="off@test.com")]
        tx_store.get_users.return_value = mock_users

        result = await proc.get_all_users(raise_on_error=raise_on_error)

        assert result == mock_users
        tx_store.get_users.assert_awaited_once_with("org-1", active=False, raise_on_error=raise_on_error)

    @pytest.mark.asyncio
    async def test_get_all_app_users(self):
        """Returns app users for a connector."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        mock_users = [MagicMock()]
        tx_store.get_app_users.return_value = mock_users

        result = await proc.get_all_app_users("conn-1")

        assert result == mock_users

    @pytest.mark.asyncio
    async def test_get_record_by_external_id(self):
        """Returns record by external ID."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        mock_record = _make_record()
        tx_store.get_record_by_external_id.return_value = mock_record

        result = await proc.get_record_by_external_id("conn-1", "ext-1")

        assert result == mock_record


# ===========================================================================
# on_new_record_groups - group permission with no external_id (line 1101)
# ===========================================================================


class TestOnNewRecordGroupsGroupPermNoExtId:
    @pytest.mark.asyncio
    async def test_group_permission_no_external_id(self):
        """Logs warning when GROUP permission has no external_id."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        rg = RecordGroup(
            external_group_id="ext-g1",
            name="Test Group",
            group_type="DRIVE",
            connector_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
        )

        perm = Permission(
            external_id=None,
            type=PermissionType.READ,
            entity_type=EntityType.GROUP,
        )

        await proc.on_new_record_groups([(rg, [perm])])

        proc.logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_role_permission_no_external_id_in_rg(self):
        """Logs warning when ROLE permission has no external_id in record group."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        rg = RecordGroup(
            external_group_id="ext-g1",
            name="Test Group",
            group_type="DRIVE",
            connector_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
        )

        perm = Permission(
            external_id=None,
            type=PermissionType.READ,
            entity_type=EntityType.ROLE,
        )

        await proc.on_new_record_groups([(rg, [perm])])

        proc.logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_user_permission_no_email_in_rg(self):
        """Logs warning when USER permission has no email in record group."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        rg = RecordGroup(
            external_group_id="ext-g1",
            name="Test Group",
            group_type="DRIVE",
            connector_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
        )

        perm = Permission(
            email=None,
            type=PermissionType.READ,
            entity_type=EntityType.USER,
        )

        await proc.on_new_record_groups([(rg, [perm])])

        proc.logger.warning.assert_called()


# ===========================================================================
# FOREIGN_KEY in LINK_RELATION_TYPES (line 129)
# ===========================================================================


class TestForeignKeyInLinkRelationTypes:
    def test_foreign_key_present(self):
        """Verify FOREIGN_KEY.value is in LINK_RELATION_TYPES."""
        assert RecordRelations.FOREIGN_KEY.value in DataSourceEntitiesProcessor.LINK_RELATION_TYPES


# ===========================================================================
# _create_placeholder_parent_record - SQL_TABLE / SQL_VIEW types (lines 249-254)
# ===========================================================================


class TestCreatePlaceholderSQLTypes:
    def test_sql_table_returns_sql_table_record(self):
        """Creates SQLTableRecord placeholder for SQL_TABLE type."""
        proc = _make_processor()
        record = _make_record()

        result = proc._create_placeholder_parent_record(
            "parent-ext-1", RecordType.SQL_TABLE, record
        )

        assert isinstance(result, SQLTableRecord)
        assert result.external_record_id == "parent-ext-1"
        assert result.record_type == RecordType.SQL_TABLE

    def test_sql_view_returns_sql_view_record(self):
        """Creates SQLViewRecord placeholder for SQL_VIEW type."""
        proc = _make_processor()
        record = _make_record()

        result = proc._create_placeholder_parent_record(
            "parent-ext-1", RecordType.SQL_VIEW, record
        )

        assert isinstance(result, SQLViewRecord)
        assert result.external_record_id == "parent-ext-1"
        assert result.record_type == RecordType.SQL_VIEW

    def test_record_name_param_used(self):
        """Uses record_name param instead of external_id when provided."""
        proc = _make_processor()
        record = _make_record()

        result = proc._create_placeholder_parent_record(
            "parent-ext-1",
            RecordType.SQL_TABLE,
            record,
            record_name="orders_table",
        )

        assert result.record_name == "orders_table"

    def test_record_name_defaults_to_external_id(self):
        """Falls back to external_id when record_name not provided."""
        proc = _make_processor()
        record = _make_record()

        result = proc._create_placeholder_parent_record(
            "parent-ext-1", RecordType.SQL_TABLE, record
        )

        assert result.record_name == "parent-ext-1"

    def test_record_group_type_and_external_group_id_params(self):
        """Passes record_group_type and external_record_group_id through."""
        proc = _make_processor()
        record = _make_record()

        result = proc._create_placeholder_parent_record(
            "parent-ext-1",
            RecordType.SQL_TABLE,
            record,
            record_group_type="SQL_DATABASE",
            external_record_group_id="ext-grp-db",
        )

        assert result.record_group_type == "SQL_DATABASE"
        assert result.external_record_group_id == "ext-grp-db"


# ===========================================================================
# _handle_related_external_records - batch upsert (lines 342-394)
# ===========================================================================


class TestHandleRelatedExternalRecordsBatchUpsert:
    @pytest.mark.asyncio
    async def test_batch_upsert_called_with_edge_dicts(self):
        """Batch upsert is called with edge dicts containing column metadata."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        record = _make_record()
        record.id = "rec-1"

        related_mock = MagicMock()
        related_mock.id = "related-id"
        tx_store.get_record_by_external_id.return_value = related_mock
        related_mock.__class__ = Record

        rel_ext = RelatedExternalRecord(
            external_record_id="related-ext",
            record_type=RecordType.SQL_TABLE,
            relation_type=RecordRelations.FOREIGN_KEY,
            record_name="customers",
            source_column="customer_id",
            target_column="id",
        )
        rel_ext.child_table_name = "orders"
        rel_ext.parent_table_name = "customers"
        rel_ext.constraint_name = "fk_orders_customer"

        await proc._handle_related_external_records(record, [rel_ext], tx_store)

        tx_store.batch_upsert_node_relations.assert_awaited_once()
        edges = tx_store.batch_upsert_node_relations.call_args[0][0]
        assert len(edges) == 1
        edge = edges[0]
        assert edge["relationshipType"] == RecordRelations.FOREIGN_KEY.value
        assert edge["sourceColumn"] == "customer_id"
        assert edge["targetColumn"] == "id"
        assert edge["childTableName"] == "orders"
        assert edge["parentTableName"] == "customers"
        assert edge["constraintName"] == "fk_orders_customer"

    @pytest.mark.asyncio
    async def test_record_name_passed_to_placeholder(self):
        """record_name from RelatedExternalRecord is passed to placeholder creation."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.get_record_by_external_id.return_value = None

        record = _make_record()
        record.id = "rec-1"
        record.external_record_group_id = None

        rel_ext = RelatedExternalRecord(
            external_record_id="related-ext",
            record_type=RecordType.SQL_TABLE,
            relation_type=RecordRelations.FOREIGN_KEY,
            record_name="target_table",
        )

        with patch.object(
            proc, "_create_placeholder_parent_record", wraps=proc._create_placeholder_parent_record
        ) as mock_create:
            await proc._handle_related_external_records(record, [rel_ext], tx_store)

            mock_create.assert_called_once()
            call_kwargs = mock_create.call_args
            assert call_kwargs.kwargs.get("record_name") == "target_table"

    @pytest.mark.asyncio
    async def test_fk_relation_with_all_metadata(self):
        """FK relation includes all column metadata fields in the edge."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        record = _make_record()
        record.id = "rec-1"

        target = MagicMock()
        target.id = "target-id"
        target.__class__ = Record
        tx_store.get_record_by_external_id.return_value = target

        rel_ext = RelatedExternalRecord(
            external_record_id="target-ext",
            record_type=RecordType.SQL_TABLE,
            relation_type=RecordRelations.FOREIGN_KEY,
            source_column="dept_id",
            target_column="id",
        )
        rel_ext.child_table_name = "employees"
        rel_ext.parent_table_name = "departments"
        rel_ext.constraint_name = "fk_emp_dept"

        await proc._handle_related_external_records(record, [rel_ext], tx_store)

        tx_store.batch_upsert_node_relations.assert_awaited_once()
        edge = tx_store.batch_upsert_node_relations.call_args[0][0][0]
        assert edge["sourceColumn"] == "dept_id"
        assert edge["targetColumn"] == "id"
        assert edge["childTableName"] == "employees"
        assert edge["parentTableName"] == "departments"
        assert edge["constraintName"] == "fk_emp_dept"
        assert edge["_from"] == f"{CollectionNames.RECORDS.value}/rec-1"
        assert edge["_to"] == f"{CollectionNames.RECORDS.value}/target-id"


# ===========================================================================
# _process_record - SQL types and weburl preservation (lines 808-864)
# ===========================================================================


class TestProcessRecordSQLTypes:
    @pytest.mark.asyncio
    async def test_sql_table_triggers_handle_related_external_records(self):
        """SQLTableRecord triggers _handle_related_external_records."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        sql_table = SQLTableRecord(
            org_id="org-1",
            external_record_id="ext-sql-table-1",
            record_name="orders",
            origin=OriginTypes.CONNECTOR.value,
            connector_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
            record_type=RecordType.SQL_TABLE,
            version=1,
            mime_type="text/plain",
            source_created_at=1000,
            source_updated_at=2000,
        )

        result, _ = await proc._process_record(sql_table, [], tx_store)

        assert result is not None
        tx_store.delete_edges_by_relationship_types.assert_awaited()

    @pytest.mark.asyncio
    async def test_sql_view_triggers_handle_related_external_records(self):
        """SQLViewRecord triggers _handle_related_external_records."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        sql_view = SQLViewRecord(
            org_id="org-1",
            external_record_id="ext-sql-view-1",
            record_name="active_orders_view",
            origin=OriginTypes.CONNECTOR.value,
            connector_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
            record_type=RecordType.SQL_VIEW,
            version=1,
            mime_type="text/plain",
            source_created_at=1000,
            source_updated_at=2000,
        )

        result, _ = await proc._process_record(sql_view, [], tx_store)

        assert result is not None
        tx_store.delete_edges_by_relationship_types.assert_awaited()

    @pytest.mark.asyncio
    async def test_existing_record_weburl_preserved_when_incoming_empty(self):
        """Stored weburl is kept only when the incoming record has no weburl."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        existing = MagicMock()
        existing.id = "existing-id"
        existing.weburl = "https://existing-url.com/page"
        existing.hide_weburl = False
        existing.external_revision_id = "rev-old"
        existing.record_group_id = None
        tx_store.get_record_by_external_id.return_value = existing

        record = _make_record()
        record.weburl = ""
        record.external_revision_id = "rev-new"

        result, _ = await proc._process_record(record, [], tx_store)

        assert result is not None
        assert result.weburl == "https://existing-url.com/page"

    @pytest.mark.asyncio
    async def test_a_stored_link_carried_over_keeps_its_stored_visibility(self) -> None:
        """A record sent without a link takes the stored one, hidden if the stored record hides it."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        existing = MagicMock()
        existing.id = "existing-id"
        existing.weburl = "https://console.example.com/bucket/item.pdf"
        existing.hide_weburl = True
        existing.external_revision_id = "rev-old"
        existing.record_group_id = None
        tx_store.get_record_by_external_id.return_value = existing

        record = _make_record()
        record.weburl = ""
        record.external_revision_id = "rev-new"

        result, _ = await proc._process_record(record, [], tx_store)

        assert result is not None
        assert result.weburl == "https://console.example.com/bucket/item.pdf"
        assert result.hide_weburl is True

    @pytest.mark.asyncio
    async def test_existing_record_weburl_updated_when_incoming_set(self):
        """Connector-supplied weburl replaces the stored value (e.g. after a rename)."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        existing = MagicMock()
        existing.id = "existing-id"
        existing.weburl = "https://existing-url.com/page"
        existing.external_revision_id = "rev-old"
        existing.record_group_id = None
        tx_store.get_record_by_external_id.return_value = existing

        record = _make_record()
        record.external_revision_id = "rev-new"
        # Incoming record has a new weburl: it should replace the stored value.

        result, _ = await proc._process_record(record, [], tx_store)

        assert result is not None
        assert result.weburl == "https://example.com"


# ===========================================================================
# initialize() - lines 114-129
# ===========================================================================


class TestInitialize:
    @pytest.mark.asyncio
    async def test_initialize_sets_org_id(self):
        """initialize() sets org_id from the first organization in DB."""
        proc = _make_processor()
        proc.org_id = ""  # Clear so DB lookup path is exercised
        tx_store = _make_tx_store()
        tx_store.get_all_orgs.return_value = [{"_key": "my-org", "id": "my-org"}]
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        with patch("app.connectors.core.base.data_processor.data_source_entities_processor.MessagingFactory") as mock_mf, \
             patch("app.services.messaging.utils.MessagingUtils.create_producer_config_from_service", new_callable=AsyncMock, return_value={}):
            mock_producer = AsyncMock()
            mock_mf.create_producer.return_value = mock_producer

            await proc.initialize()

        assert proc.org_id == "my-org"

    @pytest.mark.asyncio
    async def test_initialize_no_orgs_warns_and_returns(self):
        """initialize() logs a warning and returns when no organizations found."""
        proc = _make_processor()
        proc.org_id = ""
        tx_store = _make_tx_store()
        tx_store.get_all_orgs.return_value = []
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        with patch("app.connectors.core.base.data_processor.data_source_entities_processor.MessagingFactory") as mock_mf, \
             patch("app.services.messaging.utils.MessagingUtils.create_producer_config_from_service", new_callable=AsyncMock, return_value={}):
            mock_producer = AsyncMock()
            mock_mf.create_producer.return_value = mock_producer

            await proc.initialize()

        assert proc.org_id == ""
        proc.logger.warning.assert_called_once()
        assert "No organizations found" in proc.logger.warning.call_args[0][0]

    @pytest.mark.asyncio
    async def test_initialize_fallback_to_key(self):
        """initialize() falls back to _key when id not present."""
        proc = _make_processor()
        proc.org_id = ""  # Clear so DB lookup path is exercised
        tx_store = _make_tx_store()
        tx_store.get_all_orgs.return_value = [{"_key": "org-fallback"}]
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        with patch("app.connectors.core.base.data_processor.data_source_entities_processor.MessagingFactory") as mock_mf, \
             patch("app.services.messaging.utils.MessagingUtils.create_producer_config_from_service", new_callable=AsyncMock, return_value={}):
            mock_producer = AsyncMock()
            mock_mf.create_producer.return_value = mock_producer

            await proc.initialize()

        assert proc.org_id == "org-fallback"


# ===========================================================================
# _create_placeholder_parent_record - remaining types (lines 176-220)
# ===========================================================================


class TestCreatePlaceholderRemainingTypes:
    def test_file_returns_file_record(self):
        """Creates FileRecord placeholder for FILE type."""
        proc = _make_processor()
        record = _make_record()

        result = proc._create_placeholder_parent_record(
            "parent-ext", RecordType.FILE, record,
            record_group_type="DRIVE",
            external_record_group_id="grp-1",
        )

        assert isinstance(result, FileRecord)
        assert result.is_file is False
        assert result.record_name == "parent-ext"

    def test_webpage_returns_webpage_record(self):
        """Creates WebpageRecord placeholder for WEBPAGE type."""
        from app.models.entities import WebpageRecord

        proc = _make_processor()
        record = _make_record()

        result = proc._create_placeholder_parent_record(
            "parent-ext", RecordType.WEBPAGE, record,
        )

        assert isinstance(result, WebpageRecord)

    def test_confluence_page_returns_webpage_record(self):
        """Creates WebpageRecord placeholder for CONFLUENCE_PAGE type."""
        from app.models.entities import WebpageRecord

        proc = _make_processor()
        record = _make_record()

        result = proc._create_placeholder_parent_record(
            "parent-ext", RecordType.CONFLUENCE_PAGE, record,
        )

        assert isinstance(result, WebpageRecord)

    def test_datasource_returns_webpage_record(self):
        """Creates WebpageRecord placeholder for DATASOURCE type (Notion data sources)."""
        from app.models.entities import WebpageRecord

        proc = _make_processor()
        record = _make_record()

        result = proc._create_placeholder_parent_record(
            "parent-ext", RecordType.DATASOURCE, record,
        )

        assert isinstance(result, WebpageRecord)
        assert result.record_type == RecordType.DATASOURCE

    def test_database_returns_webpage_record(self):
        """Creates WebpageRecord placeholder for DATABASE type (Notion databases)."""
        from app.models.entities import WebpageRecord

        proc = _make_processor()
        record = _make_record()

        result = proc._create_placeholder_parent_record(
            "parent-ext", RecordType.DATABASE, record,
        )

        assert isinstance(result, WebpageRecord)
        assert result.record_type == RecordType.DATABASE

    def test_mail_returns_mail_record(self):
        """Creates MailRecord placeholder for MAIL type."""
        from app.models.entities import MailRecord

        proc = _make_processor()
        record = _make_record()

        result = proc._create_placeholder_parent_record(
            "parent-ext", RecordType.MAIL, record,
        )

        assert isinstance(result, MailRecord)

    def test_group_mail_returns_mail_record(self):
        """Creates MailRecord placeholder for GROUP_MAIL type."""
        from app.models.entities import MailRecord

        proc = _make_processor()
        record = _make_record()

        result = proc._create_placeholder_parent_record(
            "parent-ext", RecordType.GROUP_MAIL, record,
        )

        assert isinstance(result, MailRecord)

    def test_project_returns_project_record(self):
        """Creates ProjectRecord placeholder for PROJECT type."""
        proc = _make_processor()
        record = _make_record()

        result = proc._create_placeholder_parent_record(
            "parent-ext", RecordType.PROJECT, record,
        )

        assert isinstance(result, ProjectRecord)

    def test_comment_returns_comment_record(self):
        """Creates CommentRecord placeholder for COMMENT type."""
        from app.models.entities import CommentRecord

        proc = _make_processor()
        record = _make_record()

        result = proc._create_placeholder_parent_record(
            "parent-ext", RecordType.COMMENT, record,
        )

        assert isinstance(result, CommentRecord)
        assert result.author_source_id == ""

    def test_inline_comment_returns_comment_record(self):
        """Creates CommentRecord placeholder for INLINE_COMMENT type."""
        from app.models.entities import CommentRecord

        proc = _make_processor()
        record = _make_record()

        result = proc._create_placeholder_parent_record(
            "parent-ext", RecordType.INLINE_COMMENT, record,
        )

        assert isinstance(result, CommentRecord)

    def test_link_returns_link_record(self):
        """Creates LinkRecord placeholder for LINK type."""
        from app.models.entities import LinkRecord

        proc = _make_processor()
        record = _make_record()

        result = proc._create_placeholder_parent_record(
            "parent-ext", RecordType.LINK, record,
        )

        assert isinstance(result, LinkRecord)
        assert result.url == "parent-ext"

    def test_unsupported_type_raises_value_error(self):
        """Raises ValueError for unsupported record type."""
        proc = _make_processor()
        record = _make_record()

        with pytest.raises(ValueError, match="Unsupported parent record type"):
            proc._create_placeholder_parent_record(
                "parent-ext", RecordType.DEAL, record,
            )


# ===========================================================================
# _handle_related_external_records - edge cases (lines 309-321)
# ===========================================================================


class TestHandleRelatedEdgeCases:
    @pytest.mark.asyncio
    async def test_skips_non_related_external_record_objects(self):
        """Logs warning when item is not a RelatedExternalRecord instance."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        record = _make_record()
        record.id = "rec-1"

        # Pass a plain dict instead of RelatedExternalRecord
        await proc._handle_related_external_records(record, [{"bad": "data"}], tx_store)

        proc.logger.warning.assert_called()
        tx_store.batch_upsert_node_relations.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_skips_empty_external_record_id(self):
        """Skips RelatedExternalRecord with empty external_record_id."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        record = _make_record()
        record.id = "rec-1"

        rel_ext = RelatedExternalRecord(
            external_record_id="",
            record_type=RecordType.TICKET,
            relation_type=RecordRelations.DEPENDS_ON,
        )

        await proc._handle_related_external_records(record, [rel_ext], tx_store)

        tx_store.batch_upsert_node_relations.assert_not_awaited()


# ===========================================================================
# _link_record_to_group - group change & shared_with_me (lines 400-416)
# ===========================================================================


class TestLinkRecordToGroupEdgeCases:
    @pytest.mark.asyncio
    async def test_group_change_deletes_old_edges(self):
        """Deletes old edges when record moves to a different group."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        record = _make_record()
        record.id = "rec-1"
        record.inherit_permissions = False

        existing = MagicMock()
        existing.id = "rec-1"
        existing.record_group_id = "old-grp"

        await proc._link_record_to_group(record, "new-grp", tx_store, existing)

        # One call: apart, a failure between them left the record out of its old
        # group but still inheriting that group's permissions.
        tx_store.link_record_to_group.assert_awaited_once_with(
            "rec-1", "new-grp", inherit=False, leaving_group_id="old-grp", browse_root=True
        )
        tx_store.delete_edge.assert_not_awaited()
        tx_store.create_record_group_relation.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_leaving_a_group_for_none_still_removes_its_edges(self) -> None:
        """A record left with only shared-with-me groups leaves its old group."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.get_record_group_by_external_id.return_value = None

        record = _make_record()
        record.id = "rec-1"
        record.shared_with_me_record_group_ids = ["shared-ext-grp"]
        record.inherit_permissions = False

        existing = MagicMock()
        existing.id = "rec-1"
        existing.record_group_id = "old-grp"

        moved = await proc._link_record_to_group(record, None, tx_store, existing)

        assert moved is True
        tx_store.link_record_to_group.assert_awaited_once_with(
            "rec-1", None, inherit=False, leaving_group_id="old-grp", browse_root=None
        )

    @pytest.mark.asyncio
    async def test_shared_with_me_record_group_found(self):
        """Creates additional group relation for shared_with_me record group."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        record = _make_record()
        record.id = "rec-1"
        record.shared_with_me_record_group_ids = ["shared-ext-grp"]
        record.inherit_permissions = False

        shared_grp = MagicMock()
        shared_grp.id = "shared-grp-id"
        tx_store.get_record_group_by_external_id.return_value = shared_grp

        await proc._link_record_to_group(record, "main-grp", tx_store)

        tx_store.link_record_to_group.assert_awaited_once_with(
            "rec-1", "main-grp", inherit=None, leaving_group_id=None, browse_root=True
        )
        tx_store.create_record_group_relation.assert_awaited_once_with("rec-1", "shared-grp-id")

    @pytest.mark.asyncio
    async def test_inherit_permissions_true_creates_edge(self):
        """Creates inherit_permissions edge when record.inherit_permissions is True."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        record = _make_record()
        record.id = "rec-1"
        record.inherit_permissions = True

        await proc._link_record_to_group(record, "grp-1", tx_store)

        tx_store.link_record_to_group.assert_awaited_once_with(
            "rec-1", "grp-1", inherit=True, leaving_group_id=None, browse_root=True
        )


# ===========================================================================
# _handle_record_permissions - GROUP, ROLE, ORG (lines 619-686)
# ===========================================================================


async def _source_id_read_that_fails(_source_id: str, _connector_id: str, *, raise_on_error: bool = False) -> None:
    """A graph read that fails, as the store answers it: None unless the caller asks for the error."""
    if raise_on_error:
        raise RuntimeError("graph read timed out")


class TestHandleRecordPermissionsEntityTypes:
    @pytest.mark.asyncio
    async def test_a_user_grant_without_an_email_resolves_by_the_source_user_id(self) -> None:
        """A source that hides emails (Jira Cloud) grants by its own user id;
        that member must still get the edge rather than lose access."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        member = MagicMock()
        member.id = "u-ann"
        tx_store.get_user_by_source_id = AsyncMock(return_value=member)
        record = _make_record()
        record.id = "rec-1"
        record.connector_id = "conn-1"
        perm = Permission(type=PermissionType.READ, entity_type=EntityType.USER.value, external_id="acc-1")

        await proc._handle_record_permissions(record, [perm], tx_store)

        tx_store.get_user_by_source_id.assert_awaited_once_with("acc-1", "conn-1", raise_on_error=True)
        (edges,) = tx_store.batch_create_edges.await_args.args[:1]
        assert [e["from_id"] for e in edges] == ["u-ann"]

    @pytest.mark.asyncio
    async def test_a_failed_source_id_read_keeps_the_records_previous_grants(self) -> None:
        """A replace after a read that failed would have written the record's grants without that user."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        stored = {"rec-1": [{"from_id": "u-ann", "to_id": "rec-1"}]}  # the grant the record already has

        async def replace(to_id: str, _coll: str, edges: list[dict], _edge_coll: str) -> None:
            stored[to_id] = edges

        tx_store.replace_edges_to = AsyncMock(side_effect=replace)
        tx_store.get_user_by_source_id = AsyncMock(side_effect=_source_id_read_that_fails)
        record = _make_record()
        record.id = "rec-1"
        record.connector_id = "conn-1"
        perm = Permission(type=PermissionType.READ, entity_type=EntityType.USER.value, external_id="acc-1")

        with pytest.raises(RuntimeError, match="graph read timed out"):
            await proc._handle_record_permissions(record, [perm], tx_store, replace=True)

        tx_store.replace_edges_to.assert_not_awaited()
        tx_store.batch_create_edges.assert_not_awaited()
        assert stored["rec-1"] == [{"from_id": "u-ann", "to_id": "rec-1"}]

    @pytest.mark.asyncio
    async def test_a_source_id_nobody_has_skips_only_that_user(self) -> None:
        proc = _make_processor()
        tx_store = _make_tx_store()
        bea = MagicMock()
        bea.id = "u-bea"
        tx_store.get_user_by_source_id = AsyncMock(side_effect=lambda sid, *_a, **_k: bea if sid == "acc-bea" else None)
        record = _make_record()
        record.id = "rec-1"
        record.connector_id = "conn-1"
        perms = [Permission(type=PermissionType.READ, entity_type=EntityType.USER.value, external_id=sid)
                 for sid in ("acc-gone", "acc-bea")]

        await proc._handle_record_permissions(record, perms, tx_store, replace=True)

        (_to, _coll, edges, _edge_coll) = tx_store.replace_edges_to.await_args.args
        assert [e["from_id"] for e in edges] == ["u-bea"]

    @pytest.mark.asyncio
    async def test_a_failed_source_id_read_fails_the_records_write_for_the_sync_to_retry(self) -> None:
        """The path: on_new_records rolls its transaction back and raises to its caller (the connector's sync),
        so the record's write is never reported done with a user left out."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_user_by_source_id = AsyncMock(side_effect=_source_id_read_that_fails)
        record = _make_record()
        record.id = "rec-1"
        record.connector_id = "conn-1"
        perm = Permission(type=PermissionType.READ, entity_type=EntityType.USER.value, external_id="acc-1")

        with pytest.raises(RuntimeError, match="graph read timed out"):
            await proc.on_new_records([(record, [perm])])

        proc.messaging_producer.send_messages.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_user_grant_naming_nobody_known_is_reported(self) -> None:
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.get_user_by_source_id = AsyncMock(return_value=None)
        record = _make_record()
        record.id = "rec-1"
        perm = Permission(type=PermissionType.READ, entity_type=EntityType.USER.value, external_id="acc-1")

        await proc._handle_record_permissions(record, [perm], tx_store)

        tx_store.batch_create_edges.assert_not_awaited()
        proc.logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_group_permission_found(self):
        """Creates permission edge for GROUP entity when group found."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        group_mock = MagicMock()
        group_mock.id = "grp-1"
        tx_store.get_user_group_by_external_id.return_value = group_mock

        record = _make_record()
        record.id = "rec-1"

        perm = Permission(
            type=PermissionType.READ,
            entity_type=EntityType.GROUP.value,
            external_id="ext-grp-1",
        )

        await proc._handle_record_permissions(record, [perm], tx_store)

        tx_store.batch_create_edges.assert_awaited()

    @pytest.mark.asyncio
    async def test_group_permission_not_found_warns(self):
        """Logs warning when GROUP entity not found."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.get_user_group_by_external_id.return_value = None

        record = _make_record()
        record.id = "rec-1"

        perm = Permission(
            type=PermissionType.READ,
            entity_type=EntityType.GROUP.value,
            external_id="ext-grp-1",
        )

        await proc._handle_record_permissions(record, [perm], tx_store)

        proc.logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_role_permission_found(self):
        """Creates permission edge for ROLE entity when role found."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        role_mock = MagicMock()
        role_mock.id = "role-1"
        tx_store.get_app_role_by_external_id.return_value = role_mock

        record = _make_record()
        record.id = "rec-1"

        perm = Permission(
            type=PermissionType.READ,
            entity_type=EntityType.ROLE.value,
            external_id="ext-role-1",
        )

        await proc._handle_record_permissions(record, [perm], tx_store)

        tx_store.batch_create_edges.assert_awaited()

    @pytest.mark.asyncio
    async def test_org_permission(self):
        """Creates permission edge for ORG entity type."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        record = _make_record()
        record.id = "rec-1"

        perm = Permission(
            type=PermissionType.READ,
            entity_type=EntityType.ORG.value,
        )

        await proc._handle_record_permissions(record, [perm], tx_store)

        tx_store.batch_create_edges.assert_awaited()

    @pytest.mark.asyncio
    async def test_user_permission_user_found(self):
        """Creates permission edge when user found by email."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        user_mock = MagicMock()
        user_mock.id = "user-1"
        tx_store.get_user_by_email.return_value = user_mock

        record = _make_record()
        record.id = "rec-1"

        perm = Permission(
            type=PermissionType.READ,
            entity_type=EntityType.USER.value,
            email="user@test.com",
        )

        await proc._handle_record_permissions(record, [perm], tx_store)

        tx_store.batch_create_edges.assert_awaited()

    @pytest.mark.asyncio
    async def test_user_permission_unknown_email_creates_person(self):
        """An email belonging to no user is an external collaborator: a Person is
        created and the grant is recorded against it rather than dropped."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.get_user_by_email.return_value = None
        tx_store.get_person_by_email = AsyncMock(return_value=None)
        tx_store.upsert_person_by_email = AsyncMock(return_value="person-1")

        record = _make_record()
        record.id = "rec-1"

        perm = Permission(
            type=PermissionType.READ,
            entity_type=EntityType.USER.value,
            email="external@test.com",
        )

        await proc._handle_record_permissions(record, [perm], tx_store)

        tx_store.upsert_person_by_email.assert_awaited_once()
        edges = tx_store.batch_create_edges.await_args.args[0]
        assert edges[0]["from_id"] == "person-1"
        assert edges[0]["from_collection"] == CollectionNames.PEOPLE.value

    @pytest.mark.asyncio
    async def test_a_failed_principal_lookup_is_raised_and_nothing_is_written(self) -> None:
        """Answered as "no such user", the grant was dropped without an error or a retry."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.get_user_by_email.side_effect = RuntimeError("boom")

        record = _make_record()
        record.id = "rec-1"

        perm = Permission(
            type=PermissionType.READ,
            entity_type=EntityType.USER.value,
            email="user@test.com",
        )

        with pytest.raises(RuntimeError, match="boom"):
            await proc._handle_record_permissions(record, [perm], tx_store)

        tx_store.batch_create_edges.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("entity_type", "lookup"),
        [(EntityType.GROUP, "get_user_group_by_external_id"), (EntityType.ROLE, "get_app_role_by_external_id")],
    )
    async def test_group_and_role_lookups_are_asked_to_raise(self, entity_type: EntityType, lookup: str) -> None:
        proc = _make_processor()
        tx_store = _make_tx_store()
        getattr(tx_store, lookup).side_effect = RuntimeError("read failed")

        record = _make_record()
        record.id = "rec-1"
        perm = Permission(type=PermissionType.READ, entity_type=entity_type.value, external_id="ext-1")

        with pytest.raises(RuntimeError, match="read failed"):
            await proc._handle_record_permissions(record, [perm], tx_store)

        assert getattr(tx_store, lookup).await_args.kwargs["raise_on_error"] is True
        tx_store.batch_create_edges.assert_not_awaited()


# ===========================================================================
# _upsert_external_person (lines 694-710)
# ===========================================================================


class TestResolvePrincipal:
    @pytest.mark.asyncio
    async def test_prefers_existing_user(self):
        """A platform user wins; no Person is created for them."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.get_user_by_email.return_value = MagicMock(id="user-1")
        tx_store.get_person_by_email = AsyncMock(return_value=None)
        tx_store.upsert_person_by_email = AsyncMock()

        assert await proc._resolve_principal("a@corp.com", tx_store) == (
            "user-1", CollectionNames.USERS.value
        )
        tx_store.upsert_person_by_email.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_falls_back_to_existing_person(self):
        """The grant writer takes the person through the upsert (its lock, held to the commit), which finds it and changes nothing."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.get_user_by_email.return_value = None
        tx_store.get_person_by_email = AsyncMock(
            return_value=Person(id="person-9", email="out@x.io")
        )
        tx_store.upsert_person_by_email = AsyncMock(return_value="person-9")

        assert await proc._resolve_principal("out@x.io", tx_store) == (
            "person-9", CollectionNames.PEOPLE.value
        )
        tx_store.upsert_person_by_email.assert_awaited_once()
        assert tx_store.upsert_person_by_email.await_args.args[0].email == "out@x.io"
        tx_store.get_person_by_email.assert_awaited_once_with("out@x.io", proc.org_id, raise_on_error=True)

    @pytest.mark.asyncio
    async def test_an_existing_person_found_without_create_is_only_read(self) -> None:
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.get_user_by_email.return_value = None
        tx_store.get_person_by_email = AsyncMock(return_value=Person(id="person-9", email="out@x.io"))
        tx_store.upsert_person_by_email = AsyncMock()

        assert await proc._resolve_principal("out@x.io", tx_store, create_if_missing=False) == ("person-9", CollectionNames.PEOPLE.value)
        tx_store.upsert_person_by_email.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_returns_surviving_id_not_local_uuid(self):
        """A concurrent sync may have created the node first, so the id the upsert
        reports back is the one edges must point at."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.get_user_by_email.return_value = None
        tx_store.get_person_by_email = AsyncMock(return_value=None)
        tx_store.upsert_person_by_email = AsyncMock(return_value="survivor-id")

        assert await proc._resolve_principal("out@x.io", tx_store) == (
            "survivor-id", CollectionNames.PEOPLE.value
        )
        upserted = tx_store.upsert_person_by_email.await_args.args[0]
        assert upserted.org_id == proc.org_id

    @pytest.mark.asyncio
    async def test_member_costs_a_single_lookup(self):
        """The common case is a workspace member, and it must not have got more
        expensive: one query, exactly as before external users were represented. Only an
        email that misses the user lookup pays for the person branch."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.get_user_by_email.return_value = MagicMock(id="user-1")
        tx_store.get_person_by_email = AsyncMock()
        tx_store.upsert_person_by_email = AsyncMock()

        await proc._resolve_principal("member@corp.com", tx_store)

        assert tx_store.get_user_by_email.await_count == 1
        tx_store.get_person_by_email.assert_not_awaited()
        tx_store.upsert_person_by_email.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failing", ["get_user_by_email", "get_person_by_email", "upsert_person_by_email"])
    async def test_a_failed_lookup_is_raised(self, failing: str) -> None:
        """None means "no such principal", and every caller acts on it: a rewrite
        drops the grant. A lookup that could not be read must not look the same."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.get_user_by_email.return_value = None
        tx_store.get_person_by_email = AsyncMock(return_value=None)
        tx_store.upsert_person_by_email = AsyncMock(return_value="person-1")
        getattr(tx_store, failing).side_effect = RuntimeError("db fail")

        with pytest.raises(RuntimeError, match="db fail"):
            await proc._resolve_principal("out@x.io", tx_store)

        assert getattr(tx_store, failing).await_args.kwargs["raise_on_error"] is True

    @pytest.mark.asyncio
    async def test_an_email_with_no_principal_is_still_none(self) -> None:
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.get_user_by_email.return_value = None
        tx_store.get_person_by_email = AsyncMock(return_value=None)
        tx_store.upsert_person_by_email = AsyncMock()

        assert await proc._resolve_principal("out@x.io", tx_store, create_if_missing=False) is None
        tx_store.upsert_person_by_email.assert_not_awaited()


# ===========================================================================
# _reset_indexing_status_to_queued (lines 836-860)
# ===========================================================================


class TestMarkQueuedAfterPublish:
    @pytest.mark.asyncio
    async def test_swaps_not_started_to_queued(self):
        """Promotes published records NOT_STARTED -> QUEUED in one bulk call."""
        proc = _make_processor()

        await proc._mark_queued_after_publish(["rec-1", "rec-2"])

        proc.data_store_provider.compare_and_set_indexing_status.assert_awaited_once_with(
            ["rec-1", "rec-2"],
            ProgressStatus.NOT_STARTED.value,
            ProgressStatus.QUEUED.value,
        )

    @pytest.mark.asyncio
    async def test_empty_list_is_a_noop(self):
        """No records published means no status write at all."""
        proc = _make_processor()

        await proc._mark_queued_after_publish([])

        proc.data_store_provider.compare_and_set_indexing_status.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_exception_logged_not_raised(self):
        """A failed status write must not fail the publish - the event is already sent."""
        proc = _make_processor()
        proc.data_store_provider.compare_and_set_indexing_status.side_effect = RuntimeError("fail")

        await proc._mark_queued_after_publish(["rec-1"])

        proc.logger.error.assert_called()


# ===========================================================================
# on_new_records (lines 862-899)
# ===========================================================================


class TestOnNewRecords:
    @pytest.mark.asyncio
    async def test_empty_list_warns(self):
        """Warns and returns early on empty list."""
        proc = _make_processor()

        await proc.on_new_records([])

        proc.logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_publishes_record_events(self):
        """Publishes newRecord events for processed records."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        record = _make_record()

        await proc.on_new_records([(record, [])])

        proc.messaging_producer.send_messages.assert_awaited()

    @pytest.mark.asyncio
    async def test_skips_auto_index_off_records(self):
        """Skips publishing for AUTO_INDEX_OFF records."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        record = _make_record()
        record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value

        await proc.on_new_records([(record, [])])

        proc.messaging_producer.send_messages.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_skips_internal_records(self):
        """Skips publishing for internal records."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        record = _make_record()
        record.is_internal = True

        await proc.on_new_records([(record, [])])

        proc.messaging_producer.send_messages.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_transaction_error_raises(self):
        """Raises on transaction failure."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_record_by_external_id.side_effect = RuntimeError("db fail")

        with pytest.raises(RuntimeError):
            await proc.on_new_records([(_make_record(), [])])


class TestOnNewRecordsFlushBeforePublish:
    @pytest.mark.asyncio
    async def test_flush_happens_before_kafka_publish(self):
        """_flush_pending_blob_moves must run before messaging_producer.send_messages
        -- a downstream reindex triggered by the event must never race an
        in-flight storage move (see the newRecord/updateRecord Kafka event ->
        BlobStorage.apply() consistency requirement)."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        call_order = []

        async def track_flush(*args, **kwargs):
            call_order.append("flush")

        async def track_publish(*args, **kwargs):
            call_order.append("publish")
            return [True]

        record = _make_record()

        with patch.object(proc, "_flush_pending_blob_moves", side_effect=track_flush):
            proc.messaging_producer.send_messages = AsyncMock(side_effect=track_publish)
            await proc.on_new_records([(record, [])])

        assert call_order == ["flush", "publish"]


class TestSystemFilesAreNotStored:
    """Office lock files and OS files are not content: no record, no index event, on every connector."""

    @staticmethod
    def _proc_and_store() -> tuple[DataSourceEntitiesProcessor, AsyncMock]:
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        return proc, tx_store

    @staticmethod
    def _stored_names(tx_store: AsyncMock) -> list[str]:
        return [r.record_name for c in tx_store.batch_upsert_records.await_args_list for r in c.args[0]]

    @staticmethod
    def _published_ids(proc: DataSourceEntitiesProcessor) -> list[str]:
        return [key for c in proc.messaging_producer.send_messages.await_args_list for key, _ in c.args[1]]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", ["~$Report.docx", "Thumbs.db", "THUMBS.DB", "desktop.ini", ".ds_store"])
    async def test_on_new_records_stores_and_publishes_only_the_real_file(self, name: str) -> None:
        proc, tx_store = self._proc_and_store()
        junk = _make_record(external_record_id="ext-junk", record_name=name)
        real = _make_record(external_record_id="ext-real", record_name="Report.docx")

        await proc.on_new_records([(junk, []), (real, [])])

        assert self._stored_names(tx_store) == ["Report.docx"]
        assert self._published_ids(proc) == [real.id]

    @pytest.mark.asyncio
    async def test_bucket_key_is_judged_by_its_leaf_name(self) -> None:
        """Bucket connectors keep the full key in the external id and the leaf in record_name."""
        proc, tx_store = self._proc_and_store()
        lock = _make_record(external_record_id="bucket/a/b/~$x.docx", record_name="~$x.docx")

        await proc.on_new_records([(lock, [])])

        tx_store.batch_upsert_records.assert_not_awaited()
        proc.messaging_producer.send_messages.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", ["a~$b.docx", "Thumbs.db.bak", "my desktop.ini notes.txt"])
    async def test_names_that_only_contain_a_marker_are_stored(self, name: str) -> None:
        proc, tx_store = self._proc_and_store()

        await proc.on_new_records([(_make_record(record_name=name), [])])

        assert self._stored_names(tx_store) == [name]

    @pytest.mark.asyncio
    async def test_content_update_of_a_lock_file_writes_and_publishes_nothing(self) -> None:
        proc, tx_store = self._proc_and_store()

        await proc.on_record_content_update(_make_record(record_name="~$Report.docx"))

        tx_store.batch_upsert_records.assert_not_awaited()
        proc.messaging_producer.send_message.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_stored_record_renamed_onto_a_lock_name_is_still_updated(self) -> None:
        """Skipping it would leave its old parent and access edges in place."""
        proc, tx_store = self._proc_and_store()
        tx_store.get_record_by_external_id = AsyncMock(return_value=_make_record(record_name="Report.docx"))

        await proc.on_record_metadata_update(_make_record(record_name="~$Report.docx"))

        assert "~$Report.docx" in self._stored_names(tx_store)

    @pytest.mark.asyncio
    async def test_a_folder_with_a_lock_name_is_kept(self) -> None:
        """Folders are FileRecords too; only files are dropped, or a folder's children lose their parent."""
        proc, tx_store = self._proc_and_store()
        folder = _make_record(record_name="~$x")
        folder.is_file = False

        await proc.on_new_records([(folder, [])])

        assert self._stored_names(tx_store) == ["~$x"]

    @pytest.mark.asyncio
    async def test_a_record_that_is_not_a_file_is_kept(self) -> None:
        proc, tx_store = self._proc_and_store()
        ticket = TicketRecord(
            org_id="org-1",
            external_record_id="ext-ticket-1",
            record_name="~$x",
            origin=OriginTypes.CONNECTOR.value,
            connector_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
            record_type=RecordType.TICKET,
            version=1,
            source_created_at=1000,
            source_updated_at=2000,
        )

        await proc.on_new_records([(ticket, [])])

        assert self._stored_names(tx_store) == ["~$x"]

    @pytest.mark.asyncio
    async def test_metadata_update_of_existing_records_only_adds_nothing(self) -> None:
        proc, tx_store = self._proc_and_store()

        await proc.on_record_metadata_update(_make_record(record_name="Report.docx"), existing_only=True)

        tx_store.batch_upsert_records.assert_not_awaited()
        proc.messaging_producer.send_messages.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_metadata_update_of_a_lock_file_writes_nothing(self) -> None:
        proc, tx_store = self._proc_and_store()

        await proc.on_record_metadata_update(_make_record(record_name="~$Report.docx"))

        tx_store.batch_upsert_records.assert_not_awaited()

    @pytest.mark.anyio
    async def test_move_fallback_does_not_store_a_lock_file(self) -> None:
        """A move whose old record is unknown is a plain add, so it goes through the same guard."""
        tx_store = _make_tx_store()
        proc = _setup_proc_for_moved(tx_store, old_record=None)

        await proc.on_records_moved([("old/~$x.docx", _make_record(record_name="~$x.docx"), [])])

        tx_store.batch_upsert_records.assert_not_awaited()
        proc.messaging_producer.send_messages.assert_not_called()


# ===========================================================================
# on_record_content_update (lines 904-919)
# ===========================================================================


class TestOnRecordContentUpdate:
    @pytest.mark.asyncio
    async def test_publishes_update_event(self):
        """Publishes updateRecord event for content update."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        record = _make_record()

        await proc.on_record_content_update(record)

        proc.messaging_producer.send_message.assert_awaited()
        call_args = proc.messaging_producer.send_message.call_args
        assert call_args[0][1]["eventType"] == "updateRecord"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("content_changed", "revision", "published", "counted"), [
        (False, "r1", False, ChangeKind.UNCHANGED), (False, "r2", True, ChangeKind.CHANGED),
        (True, "r1", True, ChangeKind.CHANGED)],
        ids=["said_unchanged_and_unchanged", "said_unchanged_but_new_revision", "callers_that_do_not_say"])
    async def test_a_write_said_to_leave_content_alone_publishes_only_when_the_save_asks_for_indexing(
        self, content_changed: bool, revision: str, published: bool, counted: ChangeKind,
    ) -> None:
        """A write only to keep an indexed record's grants keeps its outcome and sends no event, as on_new_records;
        a new revision re-queues it whatever the caller said. Callers that do not say still publish. The running
        sync counts the record the same way: unchanged only when the caller said so and the revision agrees."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        stored = _make_record(external_revision_id="r1", indexing_status=ProgressStatus.COMPLETED.value)
        tx_store.get_record_by_external_id = AsyncMock(return_value=stored)
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        progress = SyncProgress(connector_id="conn-1", run_id="run-1", full=False)
        token = set_current_sync_progress(progress)
        try:
            await proc.on_record_content_update(_make_record(external_revision_id=revision), content_changed=content_changed)
        finally:
            reset_current_sync_progress(token)

        events = [c.args[1]["eventType"] for c in proc.messaging_producer.send_message.call_args_list]
        assert events == (["updateRecord"] if published else [])
        assert progress.counts()[counted.value] == 1 and progress.counts()["found"] == 1

    @pytest.mark.asyncio
    async def test_skips_auto_index_off(self):
        """Skips content update for AUTO_INDEX_OFF records."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        record = _make_record()
        record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value

        await proc.on_record_content_update(record)

        proc.messaging_producer.send_message.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_marks_queued_after_publish(self):
        """Status is promoted to QUEUED only once the event is on the topic."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        record = _make_record(external_revision_id="r2")
        record.indexing_status = ProgressStatus.COMPLETED.value
        # An indexed record whose content changed (a new revision): the save re-queues it.
        tx_store.get_record_by_external_id = AsyncMock(return_value=_make_record(
            external_revision_id="r1", indexing_status=ProgressStatus.COMPLETED.value))

        with patch.object(proc, "_mark_queued_after_publish", new_callable=AsyncMock) as mock_mark:
            await proc.on_record_content_update(record)

            mock_mark.assert_awaited_once_with([record.id])


# ===========================================================================
# _preserve_indexing_state
# ===========================================================================


class TestPreserveIndexingState:
    def test_keeps_incoming_zero_byte_size(self) -> None:
        """Empty-file size 0 must not be replaced by a stored nonzero size."""
        proc = _make_processor()
        incoming = _make_record()
        incoming.size_in_bytes = 0
        existing = _make_record()
        existing.size_in_bytes = 4096
        proc._preserve_indexing_state(incoming, existing)
        assert incoming.size_in_bytes == 0

    def test_falls_back_when_size_unset(self) -> None:
        proc = _make_processor()
        incoming = _make_record()
        incoming.size_in_bytes = None
        existing = _make_record()
        existing.size_in_bytes = 4096
        proc._preserve_indexing_state(incoming, existing)
        assert incoming.size_in_bytes == 4096


class TestOnRecordContentUpdateFlushBeforePublish:
    @pytest.mark.asyncio
    async def test_flush_happens_before_kafka_publish(self):
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        call_order = []

        async def track_flush(*args, **kwargs):
            call_order.append("flush")

        async def track_publish(*args, **kwargs):
            call_order.append("publish")

        record = _make_record()

        with patch.object(proc, "_flush_pending_blob_moves", side_effect=track_flush):
            proc.messaging_producer.send_message = AsyncMock(side_effect=track_publish)
            await proc.on_record_content_update(record)

        assert call_order == ["flush", "publish"]


# ===========================================================================
# on_record_metadata_update & on_record_deleted (lines 927-937)
# ===========================================================================


class TestOnRecordsDetachedFromParent:
    @pytest.mark.asyncio
    async def test_clears_each_parent_link_in_one_partial_update(self) -> None:
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.batch_update_nodes = AsyncMock(return_value=True)
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        await proc.on_records_detached_from_parent(["a", "b"])

        tx_store.batch_update_nodes.assert_awaited_once_with(
            [{"id": "a", "externalParentId": None}, {"id": "b", "externalParentId": None}],
            CollectionNames.RECORDS.value,
        )

    @pytest.mark.asyncio
    async def test_a_detached_record_is_re_pointed_at_its_group(self) -> None:
        """The parent's hierarchy and inheritance edges go with the parent, so
        the record of a parent that hung off the group hangs off it instead,
        inheriting from it only if it inherited from the parent."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.batch_update_nodes = AsyncMock(return_value=True)
        tx_store.get_record_by_key = AsyncMock(return_value={
            "_key": "a", "connectorId": "conn-1", "externalParentId": "ext-parent", "recordGroupId": "rg-1",
        })
        tx_store.get_record_by_external_id = AsyncMock(
            return_value=MagicMock(id="parent-1", parent_external_record_id=None)
        )
        tx_store.get_edge = AsyncMock(return_value={"_from": "records/a"})
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        await proc.on_records_detached_from_parent(["a"])

        tx_store.delete_edge.assert_awaited_once_with(
            "parent-1", CollectionNames.RECORDS.value, "a", CollectionNames.RECORDS.value,
            CollectionNames.NODE_RELATIONS.value,
        )
        tx_store.delete_inherit_permissions_relation_record.assert_awaited_once_with("a", "parent-1")
        hierarchy = [
            c for c in tx_store.batch_create_edges.await_args_list
            if c.kwargs.get("collection") == CollectionNames.NODE_RELATIONS.value
        ]
        assert [(e["from_id"], e["to_id"]) for c in hierarchy for e in c.args[0]] == [("rg-1", "a")]
        tx_store.create_inherit_permissions_relation_record_group.assert_awaited_once_with("a", "rg-1")

    @pytest.mark.asyncio
    async def test_raises_when_a_record_was_not_updated(self) -> None:
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.batch_update_nodes = AsyncMock(return_value=False)
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        with pytest.raises(RuntimeError):
            await proc.on_records_detached_from_parent(["a"])

    @pytest.mark.asyncio
    async def test_nothing_to_detach_touches_nothing(self) -> None:
        proc = _make_processor()

        await proc.on_records_detached_from_parent([])

        proc.data_store_provider.transaction.assert_not_called()


def _tree_record(key: str, ext: str, parent_ext: str | None, *, deleted: bool = False, group: str = "rg-1") -> MagicMock:
    return MagicMock(
        id=key, external_record_id=ext, parent_external_record_id=parent_ext, record_group_id=group,
        is_deleted=deleted, is_placeholder=False,
    )


class TestDetachLiveChildrenOfTrashed:
    """A live child holds its trashed parent from the purge; detaching re-points it
    the way a hard delete of the parent would."""

    @staticmethod
    def _store(*, parent_doc: dict | None, above: dict[str, MagicMock], live: list[MagicMock]) -> MagicMock:
        tx_store = _make_tx_store()
        tx_store.get_record_by_key = AsyncMock(return_value=parent_doc)
        tx_store.get_record_by_external_id = AsyncMock(
            side_effect=lambda connector_id, external_id: above.get(external_id)
        )
        tx_store.get_records_by_parent = AsyncMock(return_value=live)
        tx_store.batch_update_nodes = AsyncMock(return_value=True)
        # c-1 inherited from the trashed parent.
        tx_store.get_edge = AsyncMock(side_effect=lambda frm, *_, **_k: {"_from": frm} if frm == "c-1" else None)
        tx_store.create_inherit_permissions_relation_record = AsyncMock()
        tx_store.delete_inherit_permissions_relation_record = AsyncMock()
        return tx_store

    @staticmethod
    def _trashed_parent(parent_ext: str | None = "ext-grand") -> dict:
        return {
            "_key": "p-1", "orgId": "org-1", "connectorId": "conn-1", "externalRecordId": "ext-p",
            "externalParentId": parent_ext, "recordGroupId": "rg-1", "isDeleted": True,
        }

    @staticmethod
    def _hierarchy(tx_store) -> list[tuple[str, str]]:
        return [
            (e["from_id"], e["to_id"])
            for c in tx_store.batch_create_edges.await_args_list
            if c.kwargs.get("collection") == CollectionNames.NODE_RELATIONS.value
            for e in c.args[0]
        ]

    @pytest.mark.asyncio
    async def test_live_children_go_under_the_nearest_live_ancestor(self) -> None:
        proc = _make_processor()
        proc.org_id = ""  # the purge runs it org-agnostic: the org comes from the parent
        live = [_tree_record("c-1", "ext-c1", "ext-p"), _tree_record("c-2", "ext-c2", "ext-p")]
        above = {
            "ext-grand": _tree_record("g-1", "ext-grand", "ext-top", deleted=True),
            "ext-top": _tree_record("t-1", "ext-top", None),
        }
        tx_store = self._store(parent_doc=self._trashed_parent(), above=above, live=live)
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        with patch(f"{DataSourceEntitiesProcessor.__module__}.notify_kb_records_changed", AsyncMock()) as notify:
            out = await proc.detach_live_children_of_trashed(["p-1", "p-1"])

        assert out == {"parents": 1, "children": 2}
        tx_store.get_records_by_parent.assert_awaited_once_with(
            "conn-1", "ext-p", visibility=RecordVisibility.LIVE,
        )
        assert [c.args for c in tx_store.delete_edge.await_args_list] == [
            ("p-1", CollectionNames.RECORDS.value, cid, CollectionNames.RECORDS.value, CollectionNames.NODE_RELATIONS.value)
            for cid in ("c-1", "c-2")
        ]
        assert self._hierarchy(tx_store) == [("t-1", "c-1"), ("t-1", "c-2")]
        tx_store.create_inherit_permissions_relation_record.assert_awaited_once_with("c-1", "t-1")
        assert tx_store.batch_update_nodes.await_args_list[-1].args[0] == [
            {"id": "c-1", "externalParentId": "ext-top"}, {"id": "c-2", "externalParentId": "ext-top"},
        ]
        notify.assert_awaited_once_with("conn-1", "org-1")

    @pytest.mark.asyncio
    async def test_with_every_ancestor_trashed_children_fall_back_to_their_group(self) -> None:
        proc = _make_processor()
        above = {"ext-grand": _tree_record("g-1", "ext-grand", None, deleted=True)}
        tx_store = self._store(
            parent_doc=self._trashed_parent(), above=above, live=[_tree_record("c-1", "ext-c1", "ext-p")],
        )
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        with patch(f"{DataSourceEntitiesProcessor.__module__}.notify_kb_records_changed", AsyncMock()):
            assert await proc.detach_live_children_of_trashed(["p-1"]) == {"parents": 1, "children": 1}

        assert self._hierarchy(tx_store) == [("rg-1", "c-1")]
        tx_store.create_inherit_permissions_relation_record_group.assert_awaited_once_with("c-1", "rg-1")
        tx_store.batch_update_nodes.assert_awaited_once_with(
            [{"id": "c-1", "externalParentId": None}], CollectionNames.RECORDS.value,
        )

    @pytest.mark.asyncio
    async def test_a_knowledge_base_item_with_every_folder_above_trashed_goes_to_the_root(self) -> None:
        proc = _make_processor()
        above = {"ext-grand": _tree_record("g-1", "ext-grand", None, deleted=True)}
        child = _tree_record("c-1", "ext-c1", "ext-p", group=None)
        child.origin = OriginTypes.UPLOAD
        tx_store = self._store(parent_doc=self._trashed_parent(), above=above, live=[child])
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        with patch(f"{DataSourceEntitiesProcessor.__module__}.notify_kb_records_changed", AsyncMock()):
            assert await proc.detach_live_children_of_trashed(["p-1"]) == {"parents": 1, "children": 1}

        # Under the knowledge base's app, as its root items are; it inherits from the app already.
        assert self._hierarchy(tx_store) == [("conn-1", "c-1")]
        edge = tx_store.batch_create_edges.await_args.args[0][0]
        assert edge["from_collection"] == CollectionNames.APPS.value
        tx_store.create_inherit_permissions_relation_record.assert_not_awaited()
        tx_store.create_inherit_permissions_relation_record_group.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_child_with_its_own_acl_inherits_nothing_new(self) -> None:
        proc = _make_processor()
        above = {"ext-grand": _tree_record("g-1", "ext-grand", None)}
        tx_store = self._store(
            parent_doc=self._trashed_parent(), above=above, live=[_tree_record("c-2", "ext-c2", "ext-p")],
        )
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        with patch(f"{DataSourceEntitiesProcessor.__module__}.notify_kb_records_changed", AsyncMock()):
            await proc.detach_live_children_of_trashed(["p-1"])

        assert self._hierarchy(tx_store) == [("g-1", "c-2")]
        tx_store.create_inherit_permissions_relation_record.assert_not_awaited()
        tx_store.create_inherit_permissions_relation_record_group.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("parent_doc", [
        None,
        {"_key": "p-1", "connectorId": "conn-1", "externalRecordId": "ext-p", "isDeleted": False},
        {"_key": "p-1", "connectorId": "conn-1", "isDeleted": True},
    ], ids=["gone", "restored", "no-external-id"])
    async def test_a_parent_that_is_not_trashed_is_left_alone(self, parent_doc: dict | None) -> None:
        proc = _make_processor()
        tx_store = self._store(parent_doc=parent_doc, above={}, live=[_tree_record("c-1", "ext-c1", "ext-p")])
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        with patch(f"{DataSourceEntitiesProcessor.__module__}.notify_kb_records_changed", AsyncMock()) as notify:
            assert await proc.detach_live_children_of_trashed(["p-1"]) == {"parents": 0, "children": 0}

        tx_store.get_records_by_parent.assert_not_awaited()
        tx_store.delete_edge.assert_not_awaited()
        tx_store.batch_update_nodes.assert_not_awaited()
        notify.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_parent_link_write_raises(self) -> None:
        proc = _make_processor()
        tx_store = self._store(
            parent_doc=self._trashed_parent(None), above={}, live=[_tree_record("c-1", "ext-c1", "ext-p")],
        )
        tx_store.batch_update_nodes = AsyncMock(return_value=False)
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        with pytest.raises(RuntimeError):
            await proc.detach_live_children_of_trashed(["p-1"])


class TestOnRecordsAttachedToParent:
    @pytest.mark.asyncio
    async def test_moves_each_record_from_its_group_to_the_parent(self) -> None:
        proc = _make_processor()
        tx_store = _make_tx_store()
        docs = {
            "folder": {"recordGroupId": "g1"},
            "a": {"recordGroupId": "g1"},
            "b": {"recordGroupId": "g1"},
        }
        tx_store.get_record_by_key = AsyncMock(side_effect=lambda key, **_: docs.get(key))
        # a inherited from the group after its parent was deleted; b had its own grants.
        tx_store.link_record_to_group = AsyncMock(side_effect=lambda rid, *_a, **_k: 1 if rid == "a" else 0)
        tx_store.create_inherit_permissions_relation_record = AsyncMock()
        proc._create_hierarchy_edge = AsyncMock()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        await proc.on_records_attached_to_parent("folder", ["a", "b"])

        assert [c.args for c in tx_store.link_record_to_group.await_args_list] == [("a", "g1"), ("b", "g1")]
        for call in tx_store.link_record_to_group.await_args_list:
            assert call.kwargs == {"inherit": False, "browse_root": False}
        assert [c.args[1:] for c in proc._create_hierarchy_edge.await_args_list] == [
            ("folder", CollectionNames.RECORDS.value, "a", CollectionNames.RECORDS.value),
            ("folder", CollectionNames.RECORDS.value, "b", CollectionNames.RECORDS.value),
        ]
        tx_store.create_inherit_permissions_relation_record.assert_awaited_once_with("a", "folder")

    @pytest.mark.asyncio
    async def test_a_missing_parent_fails_loudly(self) -> None:
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.get_record_by_key = AsyncMock(return_value=None)
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        with pytest.raises(ValueError):
            await proc.on_records_attached_to_parent("folder", ["a"])

    @pytest.mark.asyncio
    async def test_nothing_to_attach_touches_nothing(self) -> None:
        proc = _make_processor()

        await proc.on_records_attached_to_parent("folder", [])

        proc.data_store_provider.transaction.assert_not_called()


class TestOnRecordMetadataUpdateAndDelete:
    @pytest.mark.asyncio
    async def test_metadata_update_processes_and_updates(self):
        """Processes record and calls _handle_updated_record."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        existing = MagicMock()
        existing.id = "existing-id"
        existing.external_revision_id = "rev-old"
        existing.record_group_id = None
        existing.weburl = "https://example.com"
        tx_store.get_record_by_external_id.return_value = existing

        record = _make_record()

        await proc.on_record_metadata_update(record)

        # Should have been called twice: once in _process_record, once explicitly
        assert tx_store.batch_upsert_records.await_count >= 1

    @pytest.mark.asyncio
    async def test_metadata_update_preserves_indexing_lifecycle(self):
        """A metadata-only write must not disturb stored indexing state.

        _process_record resets a COMPLETED record to NOT_STARTED to request a
        re-index, but this path publishes no event and nothing consumes
        NOT_STARTED — the record would be stranded. The caller's record is also a
        stale snapshot, so letting it through clobbers md5/parse/extraction too.
        """
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        existing = MagicMock()
        existing.id = "existing-id"
        existing.external_revision_id = "rev-1"
        existing.record_group_id = None
        existing.weburl = "https://example.com"
        existing.is_placeholder = False
        existing.indexing_status = ProgressStatus.COMPLETED.value
        existing.parsing_status = ProgressStatus.COMPLETED.value
        existing.extraction_status = ProgressStatus.COMPLETED.value
        existing.processing_started_at = None
        existing.reason = None
        existing.is_vlm_ocr_processed = True
        existing.md5_hash = "live-md5"
        existing.storage_document_id = "live-doc"
        tx_store.get_record_by_external_id.return_value = existing

        # Stale snapshot, exactly what GitLab's timestamp backfill passes in.
        record = _make_record(external_revision_id="rev-1")
        record.indexing_status = ProgressStatus.QUEUED.value
        record.parsing_status = ProgressStatus.NOT_STARTED.value
        record.extraction_status = ProgressStatus.NOT_STARTED.value
        record.md5_hash = None
        record.storage_document_id = None

        await proc.on_record_metadata_update(record)

        written = tx_store.batch_upsert_records.await_args.args[0][0]
        assert written.indexing_status == ProgressStatus.COMPLETED.value
        assert written.parsing_status == ProgressStatus.COMPLETED.value
        assert written.extraction_status == ProgressStatus.COMPLETED.value
        assert written.is_vlm_ocr_processed is True
        # Unset on the caller's copy → fall back to what is stored.
        assert written.md5_hash == "live-md5"
        assert written.storage_document_id == "live-doc"

    @pytest.mark.asyncio
    async def test_metadata_update_with_a_new_revision_stores_it_and_keeps_the_record_indexed(self) -> None:
        """A Google Doc's version moves on a sharing change. Drive writes that through this
        path, so the new revision is stored and the indexed record is not queued again."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        existing = MagicMock()
        existing.id = "existing-id"
        existing.external_revision_id = "7"
        existing.version = 0
        existing.record_group_id = None
        existing.weburl = "https://example.com"
        existing.is_placeholder = False
        existing.indexing_status = ProgressStatus.COMPLETED.value
        existing.parsing_status = ProgressStatus.COMPLETED.value
        existing.extraction_status = ProgressStatus.COMPLETED.value
        existing.processing_started_at = None
        existing.reason = None
        existing.is_vlm_ocr_processed = False
        existing.md5_hash = None
        existing.storage_document_id = "live-doc"
        tx_store.get_record_by_external_id.return_value = existing

        record = _make_record(external_revision_id="8")
        record.indexing_status = ProgressStatus.COMPLETED.value

        await proc.on_record_metadata_update(record)

        written = tx_store.batch_upsert_records.await_args.args[0][0]
        assert written.external_revision_id == "8"
        assert written.indexing_status == ProgressStatus.COMPLETED.value
        assert written.storage_document_id == "live-doc"
        proc.messaging_producer.send_message.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_metadata_update_of_existing_records_only_keeps_the_stored_checksum(self) -> None:
        """The caller's checksum is from before an indexing run stored a new one."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        existing = _make_record(external_revision_id="rev-1")
        existing.md5_hash = "from-indexing"
        existing.size_in_bytes = 200
        existing.indexing_status = ProgressStatus.COMPLETED.value
        tx_store.get_record_by_external_id.return_value = existing

        record = _make_record(external_revision_id="rev-1")
        record.md5_hash = "read-before-indexing"
        record.size_in_bytes = 100

        await proc.on_record_metadata_update(record, existing_only=True)

        written = tx_store.batch_upsert_records.await_args.args[0][0]
        assert (written.md5_hash, written.size_in_bytes) == ("from-indexing", 200)

    @pytest.mark.asyncio
    async def test_metadata_update_keeps_caller_supplied_md5(self):
        """A connector that does report a checksum still wins over the stored one."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        existing = MagicMock()
        existing.id = "existing-id"
        existing.external_revision_id = "rev-1"
        existing.record_group_id = None
        existing.weburl = "https://example.com"
        existing.is_placeholder = False
        existing.indexing_status = ProgressStatus.COMPLETED.value
        existing.parsing_status = ProgressStatus.COMPLETED.value
        existing.extraction_status = ProgressStatus.COMPLETED.value
        existing.processing_started_at = None
        existing.reason = None
        existing.is_vlm_ocr_processed = False
        existing.md5_hash = "live-md5"
        existing.storage_document_id = None
        tx_store.get_record_by_external_id.return_value = existing

        record = _make_record(external_revision_id="rev-1")
        record.md5_hash = "fresh-from-source"

        await proc.on_record_metadata_update(record)

        written = tx_store.batch_upsert_records.await_args.args[0][0]
        assert written.md5_hash == "fresh-from-source"
        assert written.indexing_status == ProgressStatus.COMPLETED.value

    @pytest.mark.asyncio
    async def test_record_deleted(self):
        proc = _make_processor()
        tx_store = _make_tx_store()
        # The stored document, as GraphTransactionStore.get_record_by_key returns it.
        existing = {"_key": "rec-1", "orgId": "org-1", "version": 1,
                    "virtualRecordId": "v1", "connectorId": "conn-1"}
        tx_store.get_record_by_key = AsyncMock(return_value=existing)
        tx_store.delete_single_record = AsyncMock(return_value={
            "success": True,
            "eventData": {"eventType": "deleteRecord", "topic": "record-events", "payloads": [
                {"recordId": "rec-1", "virtualRecordId": "v1", "orgId": "org-1", "connectorId": "conn-1"},
            ]},
        })
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        await proc.on_record_deleted("rec-1")

        # The provider's single-record delete takes every edge and the isOfType
        # type doc. A separate parent-edge delete can commit on its own on Neo4j
        # and leave the record live.
        tx_store.delete_single_record.assert_awaited_once_with("rec-1")
        tx_store.delete_record_by_key.assert_not_awaited()
        tx_store.delete_parent_child_edge_to_record.assert_not_called()
        tx_store.get_record_by_key.assert_awaited_with("rec-1", raise_on_error=True)
        proc.messaging_producer.send_message.assert_awaited_once()
        assert proc.messaging_producer.send_message.await_args[0][1]["eventType"] == "deleteRecord"

    @pytest.mark.asyncio
    async def test_record_deleted_leaves_a_record_in_the_trash_for_the_purge(self) -> None:
        """Also with the trash turned off: that changes new deletes only."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.get_record_by_key = AsyncMock(return_value={
            "_key": "rec-1", "connectorId": "conn-1", "externalRecordId": "ext-1", "isDeleted": True,
        })
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        proc.on_records_deleted_cascade = AsyncMock(return_value={"success": True})

        assert await proc.on_record_deleted("rec-1") is True, "the caller keeps its file"

        proc.on_records_deleted_cascade.assert_not_awaited()
        tx_store.delete_single_record.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_record_deleted_retries_a_deadlock(self) -> None:
        """The provider re-raises inside the caller's transaction, so a Neo4j
        deadlock reaches retry_on_deadlock instead of becoming a failed result."""

        class TransientError(Exception):
            pass

        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.get_record_by_key = AsyncMock(return_value={"id": "rec-1"})
        tx_store.delete_single_record = AsyncMock(side_effect=[
            TransientError("Neo.TransientError.Transaction.DeadlockDetected"),
            {"success": True, "eventData": {"eventType": "deleteRecord", "topic": "record-events",
                                            "payloads": [{"recordId": "rec-1"}]}},
        ])
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        await proc.on_record_deleted("rec-1")

        assert tx_store.delete_single_record.await_count == 2
        proc.messaging_producer.send_message.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method, args, store_call", [
        ("batch_upsert_records", ([],), "batch_upsert_records"),
        ("batch_update_nodes", ([], "records"), "batch_update_nodes"),
        ("delete_records_and_relations", ("rec-1",), "delete_records_and_relations"),
    ])
    async def test_plain_write_entry_points_retry_a_deadlock_only(self, monkeypatch, method, args, store_call) -> None:
        class TransientError(Exception):
            pass

        monkeypatch.setattr("app.connectors.core.base.data_store.graph_data_store.asyncio.sleep", AsyncMock())
        proc = _make_processor()
        tx_store = _make_tx_store()
        setattr(tx_store, store_call, AsyncMock(side_effect=[
            TransientError("Neo.TransientError.Transaction.DeadlockDetected"), None,
        ]))
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        await getattr(proc, method)(*args)
        assert getattr(tx_store, store_call).await_count == 2

        other = AsyncMock(side_effect=ValueError("not transient"))
        setattr(tx_store, store_call, other)
        with pytest.raises(ValueError):
            await getattr(proc, method)(*args)
        assert other.await_count == 1

        always = AsyncMock(side_effect=TransientError("Neo.TransientError.Transaction.DeadlockDetected"))
        setattr(tx_store, store_call, always)
        with pytest.raises(TransientError):
            await getattr(proc, method)(*args)
        assert always.await_count > 1

    @pytest.mark.asyncio
    async def test_record_deleted_no_event_data(self):
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.delete_single_record = AsyncMock(return_value={"success": True})
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        await proc.on_record_deleted("rec-1")

        tx_store.delete_single_record.assert_awaited_once_with("rec-1")
        proc.messaging_producer.send_message.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_record_deleted_publishes_delete_event_when_vrid_present(self):
        proc = _make_processor()
        tx_store = _make_tx_store()
        # The stored document, as GraphTransactionStore.get_record_by_key returns it.
        existing = {"_key": "rec-1", "orgId": "org-1", "version": 3,
                    "virtualRecordId": "vr-1", "connectorId": "conn-1"}
        tx_store.get_record_by_key = AsyncMock(return_value=existing)
        tx_store.delete_single_record = AsyncMock(return_value={
            "success": True,
            "eventData": {"eventType": "deleteRecord", "topic": "record-events", "payloads": [
                {"recordId": "rec-1", "virtualRecordId": "vr-1", "orgId": "org-1", "version": 3,
                 "connectorId": "conn-1"},
            ]},
        })
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        await proc.on_record_deleted("rec-1")

        proc.messaging_producer.send_message.assert_awaited()
        payload = proc.messaging_producer.send_message.await_args.args[1]
        assert payload["eventType"] == "deleteRecord"
        assert payload["payload"]["virtualRecordId"] == "vr-1"
        assert payload["payload"]["connectorId"] == "conn-1"

    @pytest.mark.asyncio
    async def test_record_deleted_reparents_children_after_the_delete(self) -> None:
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.get_record_by_key = AsyncMock(return_value={
            "id": "rec-1", "connectorId": "conn-1", "externalRecordId": "ext-1",
        })
        child = MagicMock()
        child.id = "child-1"
        child.record_group_id = "rg-1"
        tx_store.get_records_by_parent = AsyncMock(return_value=[child])
        tx_store.get_edge = AsyncMock(return_value={"_key": "ip"})
        calls: list[str] = []
        tx_store.delete_single_record = AsyncMock(
            side_effect=lambda *_: calls.append("delete") or {"success": True}
        )
        tx_store.create_inherit_permissions_relation_record_group = AsyncMock(
            side_effect=lambda *_: calls.append("inherit")
        )
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        await proc.on_record_deleted("rec-1")

        assert calls == ["delete", "inherit"]
        tx_store.create_inherit_permissions_relation_record_group.assert_awaited_once_with(
            "child-1", "rg-1"
        )

    @pytest.mark.asyncio
    async def test_record_deleted_failure_raises_and_reparents_nothing(self) -> None:
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.delete_single_record = AsyncMock(return_value={"success": False, "reason": "boom"})
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        with pytest.raises(RuntimeError):
            await proc.on_record_deleted("rec-1")
        tx_store.create_inherit_permissions_relation_record_group.assert_not_awaited()
        proc.messaging_producer.send_message.assert_not_awaited()


# ===========================================================================
# reindex_existing_records (lines 940-986)
# ===========================================================================


class TestReindexExistingRecords:
    @pytest.mark.asyncio
    async def test_empty_list_returns_early(self):
        """Returns early with no records."""
        proc = _make_processor()

        await proc.reindex_existing_records([])

        proc.messaging_producer.send_messages.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_publishes_reindex_events(self):
        """Publishes reindexRecord events for records."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        record = _make_record()
        record.id = "rec-1"
        record.is_internal = False
        record.indexing_status = ProgressStatus.COMPLETED.value

        await proc.reindex_existing_records([record])

        proc.messaging_producer.send_messages.assert_awaited_once()
        _topic, messages = proc.messaging_producer.send_messages.await_args.args
        assert [m["eventType"] for _key, m in messages] == ["reindexRecord"]

    @pytest.mark.asyncio
    async def test_reindex_payload_forces_past_the_already_indexed_guard(self):
        """The consumer skips NEW/REINDEX events for COMPLETED records. An
        explicit reindex has to opt out or it reports success doing nothing."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        record = _make_record()
        record.id = "rec-1"
        record.is_internal = False
        record.indexing_status = ProgressStatus.COMPLETED.value

        await proc.reindex_existing_records([record])

        _topic, messages = proc.messaging_producer.send_messages.await_args.args
        payload = messages[0][1]["payload"]
        assert payload["forceReindex"] is True
        # the rest of the record payload must be untouched
        assert payload["recordName"] == record.to_kafka_record()["recordName"]

    @pytest.mark.asyncio
    async def test_vector_db_only_flag_on_payload(self):
        proc = _make_processor()
        record = _make_record()
        record.id = "rec-1"
        record.is_internal = False
        record.virtual_record_id = "vr-1"

        await proc.reindex_existing_records([record], vector_db_only=True)

        _topic, messages = proc.messaging_producer.send_messages.await_args.args
        payload = messages[0][1]["payload"]
        assert payload["vectorDbOnly"] is True
        assert payload["forceReindex"] is True
        assert payload["virtualRecordId"] == "vr-1"

    @pytest.mark.asyncio
    async def test_vector_db_only_defaults_false(self):
        proc = _make_processor()
        record = _make_record()
        record.id = "rec-1"
        record.is_internal = False

        await proc.reindex_existing_records([record])

        _topic, messages = proc.messaging_producer.send_messages.await_args.args
        payload = messages[0][1]["payload"]
        assert "vectorDbOnly" not in payload

    @pytest.mark.asyncio
    async def test_cas_queues_only_acked_ids(self):
        proc = _make_processor()
        rec1 = _make_record()
        rec1.id = "rec-1"
        rec1.is_internal = False
        rec2 = _make_record()
        rec2.id = "rec-2"
        rec2.is_internal = False
        proc.messaging_producer.send_messages = AsyncMock(return_value=[True, False])

        await proc.reindex_existing_records([rec1, rec2], vector_db_only=True)

        proc.data_store_provider.compare_and_set_indexing_status.assert_awaited_once_with(
            ["rec-1"],
            ProgressStatus.NOT_STARTED.value,
            ProgressStatus.QUEUED.value,
        )

    @pytest.mark.asyncio
    async def test_skips_internal_records(self):
        """Skips internal records during reindex."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        record = _make_record()
        record.id = "rec-1"
        record.is_internal = True

        await proc.reindex_existing_records([record])

        proc.messaging_producer.send_messages.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_exception_raises(self):
        """Raises on failure."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        record = _make_record()
        record.id = "rec-1"
        record.is_internal = False
        record.indexing_status = ProgressStatus.COMPLETED.value
        proc.messaging_producer.send_messages.side_effect = RuntimeError("fail")

        with pytest.raises(RuntimeError):
            await proc.reindex_existing_records([record])


# ===========================================================================
# on_new_record_groups - existing group update (lines 1009-1015)
# ===========================================================================


class TestOnNewRecordGroupsExistingUpdate:
    @pytest.mark.asyncio
    async def test_existing_group_deletes_old_permissions(self):
        """Deletes old permission edges when updating existing record group."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        existing_rg = MagicMock()
        existing_rg.id = "rg-existing"
        tx_store.get_record_group_by_external_id.return_value = existing_rg

        rg = RecordGroup(
            external_group_id="ext-g1",
            name="Test Group",
            group_type="DRIVE",
            connector_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1",
        )

        await proc.on_new_record_groups([(rg, [])])

        tx_store.replace_edges_to.assert_awaited_once_with(
            "rg-existing", CollectionNames.RECORD_GROUPS.value, [], CollectionNames.PERMISSION.value
        )
        tx_store.delete_edges_to.assert_not_awaited()


# ===========================================================================
# on_updated_record_permissions (lines 712-771)
# ===========================================================================


class TestOnUpdatedRecordPermissions:
    @pytest.mark.asyncio
    async def test_restores_graph_edges_when_no_belongs_to(self):
        """Runs _process_record when no BELONGS_TO edges exist."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_edges_from_node.return_value = []

        record = _make_record()
        record.id = "rec-1"

        await proc.on_updated_record_permissions(record, [])

        # _process_record should have been called (batch_upsert_records)
        tx_store.batch_upsert_records.assert_awaited()

    @pytest.mark.asyncio
    async def test_creates_inherit_permissions_edge(self):
        """Creates inherit_permissions edge when record has inherit_permissions=True."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_edges_from_node.return_value = [{"some": "edge"}]

        rg_mock = MagicMock()
        rg_mock.id = "rg-1"
        tx_store.get_record_group_by_external_id.return_value = rg_mock

        record = _make_record()
        record.id = "rec-1"
        record.inherit_permissions = True

        await proc.on_updated_record_permissions(record, [])

        tx_store.replace_record_permissions.assert_awaited_once_with("rec-1", [], "rg-1", inherit=True)

    @pytest.mark.asyncio
    async def test_deletes_inherit_permissions_when_false(self):
        """Deletes inherit_permissions edge when inherit_permissions is False."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_edges_from_node.return_value = [{"some": "edge"}]

        rg_mock = MagicMock()
        rg_mock.id = "rg-1"
        tx_store.get_record_group_by_external_id.return_value = rg_mock

        record = _make_record()
        record.id = "rec-1"
        record.inherit_permissions = False

        await proc.on_updated_record_permissions(record, [])

        tx_store.replace_record_permissions.assert_awaited_once_with("rec-1", [], "rg-1", inherit=False)
        tx_store.delete_edge.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_with_permissions_handles_them(self):
        """Handles provided permissions during update."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_edges_from_node.return_value = [{"some": "edge"}]

        user_mock = MagicMock()
        user_mock.id = "user-1"
        tx_store.get_user_by_email.return_value = user_mock

        record = _make_record()
        record.id = "rec-1"
        record.inherit_permissions = False

        perm = Permission(
            type=PermissionType.READ,
            entity_type=EntityType.USER.value,
            email="user@test.com",
        )

        await proc.on_updated_record_permissions(record, [perm])

        tx_store.replace_record_permissions.assert_awaited_once()
        record_id, edges, group_id = tx_store.replace_record_permissions.await_args.args
        assert (record_id, group_id) == ("rec-1", None)
        assert tx_store.replace_record_permissions.await_args.kwargs == {"inherit": False}
        assert [(e["from_id"], e["to_id"], e["role"]) for e in edges] == [("user-1", "rec-1", "READER")]


# ===========================================================================
# _process_record - revision match skips update (line 792)
# ===========================================================================


class TestProcessRecordRevisionMatch:
    @pytest.mark.asyncio
    async def test_same_revision_and_no_name_or_parent_change_produces_no_move(self):
        """The revision-id gate that used to skip _handle_updated_record
        entirely was removed (Task 6): _handle_updated_record now always
        upserts the record, and computes a move purely from name_changed or
        parent_changed -- never from revision. Same revision with an
        unchanged name/parent still upserts the record but computes no
        pending move."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        existing = _make_record(id="existing-id", record_name="test_file.txt")
        existing.external_revision_id = "same-rev"
        existing.record_group_id = None
        existing.weburl = "https://example.com"
        tx_store.get_record_by_external_id.return_value = existing

        mock_cleanup = AsyncMock()
        mock_cleanup.build_record_path = AsyncMock(
            return_value="records/conn-1/test_file.txt"
        )
        proc._get_storage_cleanup = MagicMock(return_value=mock_cleanup)

        record = _make_record(record_name="test_file.txt")
        record.external_revision_id = "same-rev"

        result, pending_moves = await proc._process_record(record, [], tx_store)

        assert result is not None
        assert pending_moves == []
        # The upsert now always happens for an updated record -- only move
        # computation is gated on name/parent change.
        tx_store.batch_upsert_records.assert_awaited()

    @pytest.mark.asyncio
    async def test_project_record_triggers_lead_edge(self):
        """ProjectRecord triggers the person edges (LEAD_BY)."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        project = ProjectRecord(
            org_id="org-1", external_record_id="p-1", record_name="Project",
            origin=OriginTypes.CONNECTOR.value, connector_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1", record_type=RecordType.PROJECT, version=1,
            mime_type="text/plain", source_created_at=1000, source_updated_at=2000,
        )

        result, _ = await proc._process_record(project, [], tx_store)

        assert result is not None
        # The person edges are replaced
        tx_store.replace_record_entity_relations.assert_awaited()

    @pytest.mark.asyncio
    async def test_mail_record_links_its_sender_and_recipients(self):
        """KG-13: a mail's member sender and recipients become person edges."""
        from types import SimpleNamespace

        from app.models.entities import MailRecord

        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.get_users_by_emails = AsyncMock(
            side_effect=lambda emails, **_: {e: SimpleNamespace(id=f"u-{e.split('@')[0]}") for e in emails},
        )
        tx_store.batch_create_entity_relations = AsyncMock()
        mail = MailRecord(
            org_id="org-1", external_record_id="m-1", record_name="Mail",
            origin=OriginTypes.CONNECTOR.value, connector_name=ConnectorsEnum.GOOGLE_MAIL,
            connector_id="conn-1", record_type=RecordType.MAIL, version=1,
            mime_type="text/plain", source_created_at=1000, source_updated_at=2000,
            from_email="ann@acme.com", to_emails=["bob@acme.com"],
        )

        await proc._process_record(mail, [], tx_store)

        # The mail's account link is replaced last, so read the person call by its collections.
        calls = tx_store.replace_record_entity_relations.await_args_list
        edges = next(c.args[3] for c in calls if "users" in c.args[1])
        assert {(e["_to"], e["edgeType"]) for e in edges} == {
            ("users/u-ann", "AUTHORED_BY"), ("users/u-bob", "ADDRESSED_TO"),
        }

    @pytest.mark.asyncio
    async def test_record_group_links_when_shared(self):
        """Links record to group when shared_with_me_record_group_ids is not empty."""
        proc = _make_processor()
        tx_store = _make_tx_store()

        shared_grp = MagicMock()
        shared_grp.id = "shared-grp-id"
        tx_store.get_record_group_by_external_id.return_value = shared_grp

        record = _make_record()
        record.shared_with_me_record_group_ids = ["shared-grp"]
        record.inherit_permissions = False
        record.record_group_type = "DRIVE"
        record.external_record_group_id = "ext-grp"

        result, _ = await proc._process_record(record, [], tx_store)

        assert result is not None
        tx_store.create_record_group_relation.assert_awaited()


# ===========================================================================
# get_user_by_user_id & get_app_by_id (lines 1407-1433)
# ===========================================================================


class TestGetUserAndAppHelpers:
    @pytest.mark.asyncio
    async def test_get_user_by_user_id_returns_user(self):
        """Returns User when found."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        user_dict = {
            "_key": "u-1", "email": "a@b.com", "orgId": "org-1",
            "isActive": True,
        }
        tx_store.get_user_by_user_id = AsyncMock(return_value=user_dict)

        result = await proc.get_user_by_user_id("u-1")

        assert result is not None
        assert result.email == "a@b.com"

    @pytest.mark.asyncio
    async def test_get_user_by_user_id_returns_none(self):
        """Returns None when user not found."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_user_by_user_id = AsyncMock(return_value=None)

        result = await proc.get_user_by_user_id("u-1")

        assert result is None

    @pytest.mark.asyncio
    async def test_get_app_by_id(self):
        """Returns app metadata."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        app_mock = MagicMock()
        tx_store.get_app_by_id = AsyncMock(return_value=app_mock)

        result = await proc.get_app_by_id("conn-1")

        assert result == app_mock


# ============================================================================
# MessageRecord entity edges — additions from Slack connector diff
# ============================================================================

from app.config.constants.arangodb import Connectors as _EP_Connectors, MimeTypes as _EP_MimeTypes, OriginTypes as _EP_OriginTypes
from app.models.entities import MessageRecord as _MessageRecord

pytestmark = pytest.mark.usefixtures("hard_delete_by_default")  # these cover the hard delete


def _make_message_record_ep(**overrides):
    base = dict(
        id="msg-1",
        org_id="org-1",
        record_name="general_2021-05-03_00-00-00",
        record_type=RecordType.MESSAGE,
        external_record_id="1620000000.000100",
        version=1,
        origin=_EP_OriginTypes.CONNECTOR,
        connector_name=_EP_Connectors.SLACK_WORKSPACE,
        connector_id="conn-123",
        mime_type=_EP_MimeTypes.BLOCKS.value,
    )
    base.update(overrides)
    return _MessageRecord(**base)


def _make_processor_ep():
    proc = DataSourceEntitiesProcessor.__new__(DataSourceEntitiesProcessor)
    proc.logger = MagicMock()
    proc.org_id = "org-1"
    proc.data_store_provider = MagicMock()
    return proc


def _make_tx_ep(**overrides):
    tx = MagicMock()
    tx.delete_edges_to = AsyncMock()
    tx.get_user_by_source_id = AsyncMock(return_value=None)
    tx.get_record_group_by_external_id = AsyncMock(return_value=None)
    tx.batch_create_entity_relations = AsyncMock()
    for k, v in overrides.items():
        setattr(tx, k, v)
    return tx


class TestRecordTypesWithBinaryDataMessage:
    def test_message_included(self):
        assert RecordType.MESSAGE in DataSourceEntitiesProcessor.ATTACHMENT_CONTAINER_TYPES


class TestHandleMessageEntityEdges:
    def setup_method(self):
        self.proc = _make_processor_ep()

    @pytest.mark.asyncio
    async def test_deletes_existing_edges_first(self):
        msg = _make_message_record_ep()
        tx = _make_tx_ep()
        await self.proc._handle_message_entity_edges(msg, tx)
        tx.delete_edges_to.assert_called_once()

    @pytest.mark.asyncio
    async def test_no_edges_when_no_mentions_no_author(self):
        msg = _make_message_record_ep(
            mentioned_user_ids=[], mentioned_group_ids=[],
            author_id=None, involved_user_source_ids=[],
        )
        tx = _make_tx_ep()
        await self.proc._handle_message_entity_edges(msg, tx)
        tx.batch_create_entity_relations.assert_not_called()

    @pytest.mark.asyncio
    async def test_mentioned_user_resolved_creates_edge(self):
        user = MagicMock()
        user.id = "internal-user-1"
        tx = _make_tx_ep(get_user_by_source_id=AsyncMock(return_value=user))
        msg = _make_message_record_ep(
            mentioned_user_ids=["U123"], mentioned_group_ids=[], involved_user_source_ids=[]
        )
        await self.proc._handle_message_entity_edges(msg, tx)
        edges = tx.batch_create_entity_relations.call_args[0][0]
        assert len(edges) == 1
        assert edges[0]["edgeType"] == "MENTIONED_IN"

    @pytest.mark.asyncio
    async def test_mentioned_user_unresolved_no_edge(self):
        tx = _make_tx_ep(get_user_by_source_id=AsyncMock(return_value=None))
        msg = _make_message_record_ep(mentioned_user_ids=["U_UNKNOWN"])
        await self.proc._handle_message_entity_edges(msg, tx)
        tx.batch_create_entity_relations.assert_not_called()

    @pytest.mark.asyncio
    async def test_mentioned_group_resolved_creates_edge(self):
        rg = MagicMock()
        rg.id = "internal-group-1"
        tx = _make_tx_ep(
            get_user_by_source_id=AsyncMock(return_value=None),
            get_record_group_by_external_id=AsyncMock(return_value=rg),
        )
        msg = _make_message_record_ep(
            mentioned_user_ids=[], mentioned_group_ids=["C123"], involved_user_source_ids=[]
        )
        await self.proc._handle_message_entity_edges(msg, tx)
        edges = tx.batch_create_entity_relations.call_args[0][0]
        assert edges[0]["edgeType"] == "MENTIONED_IN"

    @pytest.mark.asyncio
    async def test_involved_user_from_author_id_fallback(self):
        user = MagicMock()
        user.id = "internal-author-1"
        tx = _make_tx_ep(get_user_by_source_id=AsyncMock(return_value=user))
        msg = _make_message_record_ep(
            mentioned_user_ids=[], mentioned_group_ids=[],
            involved_user_source_ids=[], author_id="U_AUTHOR",
        )
        await self.proc._handle_message_entity_edges(msg, tx)
        edges = tx.batch_create_entity_relations.call_args[0][0]
        assert edges[0]["edgeType"] == "INVOLVED_IN"

    @pytest.mark.asyncio
    async def test_duplicate_involved_ids_deduplicated(self):
        call_count = [0]
        user = MagicMock()
        user.id = "internal-1"

        async def side_effect(**kwargs):
            call_count[0] += 1
            return user

        tx = _make_tx_ep(get_user_by_source_id=AsyncMock(side_effect=side_effect))
        msg = _make_message_record_ep(
            mentioned_user_ids=[], mentioned_group_ids=[],
            involved_user_source_ids=["U1", "U1", "U1"],
        )
        await self.proc._handle_message_entity_edges(msg, tx)
        assert call_count[0] == 1

    @pytest.mark.asyncio
    async def test_delete_edges_exception_logged_and_continues(self):
        tx = _make_tx_ep()
        tx.delete_edges_to = AsyncMock(side_effect=RuntimeError("DB error"))
        msg = _make_message_record_ep()
        await self.proc._handle_message_entity_edges(msg, tx)
        self.proc.logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_get_user_exception_logged_and_skipped(self):
        tx = _make_tx_ep(
            get_user_by_source_id=AsyncMock(side_effect=RuntimeError("user lookup failed"))
        )
        msg = _make_message_record_ep(mentioned_user_ids=["U123"])
        await self.proc._handle_message_entity_edges(msg, tx)
        self.proc.logger.warning.assert_called()
        tx.batch_create_entity_relations.assert_not_called()

    @pytest.mark.asyncio
    async def test_empty_source_uid_skipped(self):
        tx = _make_tx_ep()
        msg = _make_message_record_ep(
            mentioned_user_ids=["", ""], involved_user_source_ids=[""],
        )
        await self.proc._handle_message_entity_edges(msg, tx)
        tx.get_user_by_source_id.assert_not_called()
        tx.batch_create_entity_relations.assert_not_called()
# ===========================================================================
# on_records_moved — reindex-event semantics
# ===========================================================================


def _make_code_record(
    *,
    record_id: str = "rec-1",
    connector_id: str = "conn-1",
    external_record_id: str = "/ns/-/blob/HEAD/src/new.py",
    external_revision_id: str = "sha-new",
    indexing_status: str = ProgressStatus.QUEUED.value,
    is_internal: bool = False,
    version: int = 0,
) -> MagicMock:
    """Build a minimal Record mock suitable for on_records_moved tests.

    Uses plain MagicMock (no spec) so that any attribute access not explicitly
    set here returns a valid MagicMock instead of raising AttributeError.  This
    is important for attributes accessed only in log-formatting paths (e.g.
    record.record_name used in the logger.info call inside on_records_moved).
    """
    rec = MagicMock()
    rec.id = record_id
    rec.connector_id = connector_id
    rec.external_record_id = external_record_id
    rec.external_revision_id = external_revision_id
    rec.indexing_status = indexing_status
    rec.is_internal = is_internal
    rec.is_placeholder = False
    rec.version = version
    rec.org_id = "org-1"
    rec.record_name = f"file_{record_id}.py"
    rec.mime_type = "text/x-python"
    rec.virtual_record_id = None
    rec.origin = OriginTypes.CONNECTOR.value
    rec.to_kafka_record = MagicMock(return_value={"id": record_id})
    rec.take_from_stored = lambda name, value: setattr(rec, name, value)
    return rec


def _make_old_record(
    *,
    record_id: str = "old-rec-1",
    external_revision_id: str = "sha-old",
    indexing_status: str = ProgressStatus.NOT_STARTED.value,
    version: int = 1,
) -> MagicMock:
    """Build a minimal existing DB record mock returned by get_record_by_external_id."""
    rec = MagicMock()
    rec.id = record_id
    rec.external_revision_id = external_revision_id
    rec.indexing_status = indexing_status
    rec.is_placeholder = False
    rec.version = version
    rec.record_name = f"file_{record_id}.py"
    rec.mime_type = "text/x-python"
    rec.virtual_record_id = None
    return rec


def _live_lookup(record) -> AsyncMock:
    """An external-id lookup that finds *record* (live) and nothing in the trash."""

    async def lookup(*_args, visibility=RecordVisibility.ALL, **_kwargs) -> Record | None:
        return None if visibility is RecordVisibility.DELETED else record

    return AsyncMock(side_effect=lookup)


def _setup_proc_for_moved(tx_store, *, old_record, new_record_id: str = "old-rec-1"):
    """Wire up a processor for on_records_moved with all internal helpers mocked."""
    proc = _make_processor()
    proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

    tx_store.get_record_by_external_id = _live_lookup(old_record)

    # Mock complex graph-building internals that are tested elsewhere
    proc._handle_record_group = AsyncMock(return_value=None)
    proc._link_record_to_group = AsyncMock()
    proc._handle_parent_record = AsyncMock()
    proc._handle_record_permissions = AsyncMock()

    # These tests only assert on Kafka events, not blob-move side effects
    # (covered separately) -- stub storage_cleanup so on_records_moved's
    # build_record_path calls never fall through to the real
    # StorageCleanupHelper, which would otherwise try real JWT/HTTP calls
    # against plain Mock return values.
    mock_cleanup = AsyncMock()
    mock_cleanup.build_record_path = AsyncMock(return_value=None)
    mock_cleanup.move_record_tree = AsyncMock(return_value={"moved": 1})
    proc._get_storage_cleanup = MagicMock(return_value=mock_cleanup)

    return proc


class TestOnRecordsMovedReindex:
    """Tests for DataSourceEntitiesProcessor.on_records_moved.

    The critical contract under test:
    - A rename/move where the blob SHA changes fires an 'updateRecord' Kafka event
      (i.e. a re-index is triggered for the moved record).
    - A pure rename (same blob SHA, only path changes) fires NO Kafka event at all
      — expensive re-embedding work must be avoided.
    - When the old record is not found in the DB, the move is treated as a fresh
      add and a 'newRecord' event is fired.
    - Records with AUTO_INDEX_OFF indexing status or is_internal=True never
      produce any Kafka event.
    """

    # Run async tests via anyio locally (anyio plugin) and via pytest-asyncio
    # in CI (asyncio_mode=auto in pytest.ini discovers them automatically).
    pytestmark = pytest.mark.anyio

    async def test_content_change_fires_update_record_event(self) -> None:
        """When the blob SHA changes (content changed), 'updateRecord' must be sent.

        Scenario: file renamed from 'src/a.py' → 'dst/a.py' AND its content changed.
        git diff: { "old_path": "src/a.py", "new_path": "dst/a.py",
                    "renamed_file": True }
        The new blob SHA differs from the stored SHA → on_records_moved fires updateRecord.
        """
        tx_store = _make_tx_store()
        old_record = _make_old_record(record_id="rec-abc", external_revision_id="sha-before")
        new_record = _make_code_record(
            record_id="fresh-uuid",
            external_revision_id="sha-after",  # different → content changed
        )
        proc = _setup_proc_for_moved(tx_store, old_record=old_record)

        await proc.on_records_moved([("/ns/-/blob/HEAD/src/a.py", new_record, [])])

        # Must fire an 'updateRecord' event (the reindex trigger)
        event_calls = proc.messaging_producer.send_messages.call_args_list
        event_types = [m["eventType"] for c in event_calls for _key, m in c.args[1]]
        assert "updateRecord" in event_types

    async def test_pure_rename_no_content_change_fires_no_event(self) -> None:
        """Pure rename (same blob SHA) must NOT fire any Kafka event.

        Scenario: 'src/a.py' renamed to 'dst/a.py', content unchanged.
        git diff: { "old_path": "src/a.py", "new_path": "dst/a.py",
                    "renamed_file": True }
        The blob SHA is identical → no re-embedding needed → no Kafka event.
        """
        tx_store = _make_tx_store()
        shared_sha = "sha-identical"
        old_record = _make_old_record(record_id="rec-xyz", external_revision_id=shared_sha)
        new_record = _make_code_record(
            record_id="fresh-uuid",
            external_revision_id=shared_sha,  # same → pure rename
        )
        proc = _setup_proc_for_moved(tx_store, old_record=old_record)

        await proc.on_records_moved([("/ns/-/blob/HEAD/src/a.py", new_record, [])])

        # No Kafka event must be produced at all
        proc.messaging_producer.send_messages.assert_not_called()

    async def test_pure_rename_with_vrid_fires_sync_vector_membership(self) -> None:
        tx_store = _make_tx_store()
        shared_sha = "sha-identical"
        old_record = _make_old_record(record_id="rec-xyz", external_revision_id=shared_sha)
        old_record.virtual_record_id = "vr-move"
        new_record = _make_code_record(
            record_id="fresh-uuid",
            external_revision_id=shared_sha,
        )
        proc = _setup_proc_for_moved(tx_store, old_record=old_record)

        await proc.on_records_moved([("/ns/-/blob/HEAD/src/a.py", new_record, [])])

        event_calls = proc.messaging_producer.send_messages.call_args_list
        event_types = [m["eventType"] for c in event_calls for _key, m in c.args[1]]
        assert event_types == ["syncVectorMembership"]
        payload = event_calls[0].args[1][0][1]["payload"]
        assert payload["virtualRecordId"] == "vr-move"

    async def test_old_record_not_found_treated_as_add_fires_new_record_event(self) -> None:
        """When the old record doesn't exist in the DB, the move is treated as a fresh
        add and a 'newRecord' event is fired.

        This handles:
        - dotfile that was never stored
        - first sync after a force-push that cleared history
        """
        tx_store = _make_tx_store()
        # old record not found
        tx_store.get_record_by_external_id = AsyncMock(return_value=None)

        new_record = _make_code_record(record_id="brand-new")
        # What the save returns for a new record it wants indexed.
        processed_record = _make_code_record(
            record_id="brand-new", is_internal=False, indexing_status=ProgressStatus.NOT_STARTED.value,
        )

        proc = _make_processor()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        proc._handle_record_group = AsyncMock(return_value=None)
        proc._link_record_to_group = AsyncMock()
        proc._handle_parent_record = AsyncMock()
        proc._handle_record_permissions = AsyncMock()
        # _process_record returns (record, pending_blob_moves) to publish
        proc._process_record = AsyncMock(return_value=(processed_record, []))

        await proc.on_records_moved([("/ns/-/blob/HEAD/old.py", new_record, [])])

        event_calls = proc.messaging_producer.send_messages.call_args_list
        event_types = [m["eventType"] for c in event_calls for _key, m in c.args[1]]
        assert "newRecord" in event_types

    async def test_auto_index_off_content_change_no_event(self) -> None:
        """Even when content changes, AUTO_INDEX_OFF suppresses the Kafka event."""
        tx_store = _make_tx_store()
        old_record = _make_old_record(external_revision_id="sha-before")
        new_record = _make_code_record(
            external_revision_id="sha-after",
            indexing_status=ProgressStatus.AUTO_INDEX_OFF.value,
        )
        proc = _setup_proc_for_moved(tx_store, old_record=old_record)

        await proc.on_records_moved([("/ns/-/blob/HEAD/src/a.py", new_record, [])])

        proc.messaging_producer.send_messages.assert_not_called()

    async def test_internal_record_content_change_no_event(self) -> None:
        """Internal records (is_internal=True) never fire Kafka events."""
        tx_store = _make_tx_store()
        old_record = _make_old_record(external_revision_id="sha-before")
        new_record = _make_code_record(
            external_revision_id="sha-after",
            is_internal=True,
        )
        proc = _setup_proc_for_moved(tx_store, old_record=old_record)

        await proc.on_records_moved([("/ns/-/blob/HEAD/src/a.py", new_record, [])])

        proc.messaging_producer.send_messages.assert_not_called()

    async def test_old_record_id_reused(self) -> None:
        """The existing DB record's id must be reused (not replaced) on rename.

        Reusing the id preserves all downstream edges (permissions, belongs-to,
        parent-child edges to other nodes) and avoids a delete-recreate cycle.
        """
        tx_store = _make_tx_store()
        old_record = _make_old_record(record_id="original-id", external_revision_id="sha-x")
        new_record = _make_code_record(
            record_id="fresh-uuid",
            external_revision_id="sha-x",  # same SHA (pure rename)
        )
        proc = _setup_proc_for_moved(tx_store, old_record=old_record)

        await proc.on_records_moved([("/ns/-/blob/HEAD/src/a.py", new_record, [])])

        # After the call, new_record.id must have been set to old_record.id
        assert new_record.id == "original-id"

    async def test_content_change_bumps_version_from_old_record(self) -> None:
        """version=0 + changed SHA → old.version + 1 (same contract as _process_record)."""
        tx_store = _make_tx_store()
        old_record = _make_old_record(
            record_id="rec-v",
            external_revision_id="sha-before",
            version=7,
        )
        new_record = _make_code_record(
            record_id="fresh-uuid",
            external_revision_id="sha-after",
            version=0,
        )
        proc = _setup_proc_for_moved(tx_store, old_record=old_record)

        await proc.on_records_moved([("/ns/-/blob/HEAD/src/a.py", new_record, [])])

        assert new_record.version == 8

    async def test_pure_rename_carries_version_without_bump(self) -> None:
        """version=0 + same SHA → keep old.version (metadata-only move)."""
        tx_store = _make_tx_store()
        shared_sha = "sha-identical"
        old_record = _make_old_record(
            record_id="rec-v",
            external_revision_id=shared_sha,
            version=7,
        )
        new_record = _make_code_record(
            record_id="fresh-uuid",
            external_revision_id=shared_sha,
            version=0,
        )
        proc = _setup_proc_for_moved(tx_store, old_record=old_record)

        await proc.on_records_moved([("/ns/-/blob/HEAD/src/a.py", new_record, [])])

        assert new_record.version == 7

    async def test_pure_rename_preserves_source_timestamps_mode(self) -> None:
        """Null source timestamps on the move payload keep stored Git times."""
        tx_store = _make_tx_store()
        shared_sha = "sha-identical"
        old_record = _make_old_record(
            record_id="rec-ts",
            external_revision_id=shared_sha,
            version=3,
        )
        old_record.source_created_at = 1_700_000_000_000
        old_record.source_updated_at = 1_700_000_100_000
        new_record = _make_code_record(
            record_id="fresh-uuid",
            external_revision_id=shared_sha,
            version=0,
        )
        new_record.source_created_at = None
        new_record.source_updated_at = None
        proc = _setup_proc_for_moved(tx_store, old_record=old_record)

        await proc.on_records_moved([("/ns/-/blob/HEAD/src/a.py", new_record, [])])

        assert new_record.source_created_at == 1_700_000_000_000
        assert new_record.source_updated_at == 1_700_000_100_000

    async def test_a_move_keeps_no_time_the_source_does_not_give(self) -> None:
        tx_store = _make_tx_store()
        old_record = _make_old_record(record_id="rec-ts", external_revision_id="sha-identical", version=3)
        old_record.source_created_at = 1_700_000_000_000
        old_record.source_updated_at = 1_700_000_100_000
        new_record = _make_code_record(record_id="fresh-uuid", external_revision_id="sha-identical", version=0)
        new_record.source_created_at = None
        new_record.source_updated_at = None
        new_record.source_times_not_given = frozenset({"source_created_at"})
        proc = _setup_proc_for_moved(tx_store, old_record=old_record)

        await proc.on_records_moved([("/ns/-/blob/HEAD/src/a.py", new_record, [])])

        assert new_record.source_created_at is None
        assert new_record.source_updated_at == 1_700_000_100_000

    async def test_empty_moves_is_noop(self) -> None:
        """Empty moves list → no DB or Kafka calls."""
        proc = _make_processor()

        await proc.on_records_moved([])

        proc.messaging_producer.send_messages.assert_not_called()

    async def test_multiple_moves_mixed_content_change(self) -> None:
        """Batch of moves: only records with changed SHA fire updateRecord events."""
        tx_store = _make_tx_store()

        # record A: content changed → updateRecord
        old_a = _make_old_record(record_id="id-a", external_revision_id="sha-a-old")
        new_a = _make_code_record(
            record_id="new-a",
            external_record_id="/ns/-/blob/HEAD/a.py",
            external_revision_id="sha-a-new",  # changed
        )

        # record B: pure rename → no event
        old_b = _make_old_record(record_id="id-b", external_revision_id="sha-b")
        new_b = _make_code_record(
            record_id="new-b",
            external_record_id="/ns/-/blob/HEAD/b_new.py",
            external_revision_id="sha-b",  # unchanged
        )

        record_map = {
            "/ns/-/blob/HEAD/old_a.py": old_a,
            "/ns/-/blob/HEAD/old_b.py": old_b,
        }
        # on_records_moved calls tx_store.get_record_by_external_id(connector_id=..., external_id=...)
        tx_store.get_record_by_external_id = AsyncMock(
            side_effect=lambda connector_id, external_id, visibility=RecordVisibility.ALL: record_map.get(external_id)
        )
        queued = MagicMock(indexing_status=ProgressStatus.COMPLETED.value)
        tx_store.get_record_by_key = AsyncMock(return_value=queued)

        proc = _make_processor()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        proc._handle_record_group = AsyncMock(return_value=None)
        proc._handle_parent_record = AsyncMock()
        proc._handle_record_permissions = AsyncMock()

        mock_cleanup = AsyncMock()
        mock_cleanup.build_record_path = AsyncMock(return_value=None)
        proc._get_storage_cleanup = MagicMock(return_value=mock_cleanup)

        moves = [
            ("/ns/-/blob/HEAD/old_a.py", new_a, []),
            ("/ns/-/blob/HEAD/old_b.py", new_b, []),
        ]
        await proc.on_records_moved(moves)

        event_calls = proc.messaging_producer.send_messages.call_args_list
        event_types = [m["eventType"] for c in event_calls for _key, m in c.args[1]]

        # Only the content-changed record fires an event
        assert event_types.count("updateRecord") == 1
        assert "newRecord" not in event_types

    async def test_completed_record_pure_rename_preserves_completed_status(self) -> None:
        """Pure rename of a COMPLETED record keeps indexing_status = COMPLETED.

        When the blob SHA is unchanged the file content did not change, so there
        is no need to re-index.  Resetting the status would incorrectly trigger
        a re-index cycle on the next run.
        """
        tx_store = _make_tx_store()
        shared_sha = "sha-same"
        old_record = _make_old_record(
            record_id="rec-done",
            external_revision_id=shared_sha,
            indexing_status=ProgressStatus.COMPLETED.value,
        )
        new_record = _make_code_record(
            record_id="fresh-uuid",
            external_revision_id=shared_sha,  # same SHA → pure rename
        )
        proc = _setup_proc_for_moved(tx_store, old_record=old_record)

        await proc.on_records_moved([("/ns/-/blob/HEAD/src/a.py", new_record, [])])

        assert new_record.indexing_status == ProgressStatus.COMPLETED.value

    async def test_completed_record_content_change_resets_to_queued(self) -> None:
        """Move of a COMPLETED record whose content changed resets status to QUEUED.

        The new content has not been indexed yet, so the status is set to QUEUED
        inside the main transaction so the indexing pipeline picks it up.
        """
        tx_store = _make_tx_store()
        old_record = _make_old_record(
            record_id="rec-done",
            external_revision_id="sha-before",
            indexing_status=ProgressStatus.COMPLETED.value,
        )
        new_record = _make_code_record(
            record_id="fresh-uuid",
            external_revision_id="sha-after",  # different SHA → content changed
        )
        proc = _setup_proc_for_moved(tx_store, old_record=old_record)

        await proc.on_records_moved([("/ns/-/blob/HEAD/src/a.py", new_record, [])])

        assert new_record.indexing_status == ProgressStatus.QUEUED.value

    async def test_non_completed_record_indexing_status_not_overridden(self) -> None:
        """When the old record is NOT COMPLETED, the indexing_status block is skipped.

        The new record's status is whatever the caller set (e.g. QUEUED, NOT_STARTED).
        The move logic must not forcibly override it in this case.
        """
        tx_store = _make_tx_store()
        old_record = _make_old_record(
            record_id="rec-queued",
            external_revision_id="sha-x",
            indexing_status=ProgressStatus.NOT_STARTED.value,  # not COMPLETED
        )
        new_record = _make_code_record(
            record_id="fresh-uuid",
            external_revision_id="sha-x",  # same SHA
            indexing_status=ProgressStatus.NOT_STARTED.value,
        )
        proc = _setup_proc_for_moved(tx_store, old_record=old_record)

        await proc.on_records_moved([("/ns/-/blob/HEAD/src/a.py", new_record, [])])

        # Status should remain whatever the new_record was initialised with
        assert new_record.indexing_status == ProgressStatus.NOT_STARTED.value


# ===========================================================================
# Knowledge base upload paths
# ===========================================================================


def _make_kb_upload_record(**overrides):
    is_file = overrides.pop("is_file", True)
    defaults = {
        "org_id": "org-request",
        "external_record_id": "ext-file-1",
        "record_name": "upload.pdf",
        "origin": OriginTypes.UPLOAD.value,
        "connector_name": "KB",
        "connector_id": "kb-123",
        "record_type": RecordType.FILE,
        "version": 1,
        "mime_type": "application/pdf",
        "source_created_at": 1000,
        "source_updated_at": 2000,
        "inherit_permissions": True,
        "parent_external_record_id": None,
    }
    defaults.update(overrides)
    return FileRecord(
        is_file=is_file,
        extension="pdf" if is_file else None,
        size_in_bytes=10 if is_file else 0,
        weburl="",
        id="rec-new-1",
        **defaults,
    )


class TestKbProcessorInitialize:
    @pytest.mark.asyncio
    async def test_explicit_org_id_skips_db_lookup(self):
        proc = _make_processor()
        proc.org_id = ""
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        with patch(
            "app.connectors.core.base.data_processor.data_source_entities_processor.MessagingFactory"
        ) as mock_mf, patch(
            "app.services.messaging.utils.MessagingUtils.create_producer_config_from_service",
            new_callable=AsyncMock,
            return_value={},
        ):
            mock_mf.create_producer.return_value = AsyncMock()
            await proc.initialize(org_id="org-from-caller")

        assert proc.org_id == "org-from-caller"
        tx_store.get_all_orgs.assert_not_awaited()


class TestLinkKbRecordToApp:
    @pytest.mark.asyncio
    async def test_belongs_to_edge(self):
        proc = _make_processor()
        tx_store = _make_tx_store()
        record = _make_kb_upload_record(inherit_permissions=False)

        await proc._link_kb_record_to_app(record, tx_store)

        edge = tx_store.batch_create_edges.await_args[0][0][0]
        assert edge["to_id"] == "kb-123"
        assert edge["entityType"] == "KB"

    @pytest.mark.asyncio
    async def test_inherit_permissions_edge(self):
        proc = _make_processor()
        tx_store = _make_tx_store()
        record = _make_kb_upload_record(inherit_permissions=True)

        await proc._link_kb_record_to_app(record, tx_store)

        assert tx_store.batch_create_edges.await_count == 2
        assert tx_store.batch_create_edges.await_args_list[1][1]["collection"] == (
            CollectionNames.INHERIT_PERMISSIONS.value
        )


class TestKbUploadProcessRecord:
    @pytest.mark.asyncio
    async def test_nested_upload_parent_child_edge(self):
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.get_record_by_external_id = AsyncMock(return_value=None)
        record = _make_kb_upload_record(parent_external_record_id="parent-folder-id")

        with patch.object(proc, "_handle_new_record", new_callable=AsyncMock), patch.object(
            proc, "_handle_record_permissions", new_callable=AsyncMock
        ):
            await proc._process_record(record, [], tx_store)

        tx_store.create_record_relation.assert_awaited_once_with(
            "parent-folder-id", record.id, RecordRelations.PARENT_CHILD.value
        )

    @pytest.mark.asyncio
    async def test_root_upload_no_parent_child_edge(self):
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.get_record_by_external_id = AsyncMock(return_value=None)
        record = _make_kb_upload_record(parent_external_record_id=None)

        with patch.object(proc, "_handle_new_record", new_callable=AsyncMock), patch.object(
            proc, "_handle_record_permissions", new_callable=AsyncMock
        ):
            await proc._process_record(record, [], tx_store)

        tx_store.create_record_relation.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_upload_naming_another_org_is_written_to_the_processors_org(self) -> None:
        # The knowledge-base route hands out a processor only for the request's
        # own org, so a different org on the record can only be a mistake.
        proc = _make_processor()
        proc.org_id = "org-default"
        tx_store = _make_tx_store()
        record = _make_kb_upload_record(org_id="org-explicit")

        with patch.object(proc, "_handle_new_record", new_callable=AsyncMock), patch.object(
            proc, "_handle_record_permissions", new_callable=AsyncMock
        ):
            await proc._process_record(record, [], tx_store)

        assert record.org_id == "org-default"

    @pytest.mark.asyncio
    async def test_existing_upload_does_not_requeue_completed(self):
        proc = _make_processor()
        tx_store = _make_tx_store()
        existing = MagicMock(
            id="r1",
            external_revision_id="rev1",
            indexing_status=ProgressStatus.COMPLETED.value,
            weburl="/kb/folder",
            is_placeholder=False,
        )
        tx_store.get_record_by_external_id = AsyncMock(return_value=existing)
        record = _make_kb_upload_record()
        record.external_revision_id = "rev1"

        with patch.object(proc, "_handle_record_permissions", new_callable=AsyncMock):
            result, _ = await proc._process_record(record, [], tx_store)

        assert result.indexing_status != ProgressStatus.NOT_STARTED.value


class TestOnRecordsDeletedCascade:
    @pytest.mark.asyncio
    async def test_empty_list(self):
        proc = _make_processor()
        result = await proc.on_records_deleted_cascade([], "kb-123")
        assert result["success"] is True
        assert result["total_requested"] == 0
        proc.data_store_provider.transaction.assert_not_called()

    @pytest.mark.asyncio
    async def test_publishes_delete_events(self):
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.delete_records_recursive = AsyncMock(
            return_value={
                "success": True,
                "eventData": {"payloads": [{"recordId": "r1", "virtualRecordId": "v1"}]},
            }
        )
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        await proc.on_records_deleted_cascade(["r1"], "kb-123")

        tx_store.delete_records_recursive.assert_awaited_once_with(
            ["r1"], "kb-123", cascade_children=True, within_folder_id=None, include_trashed_roots=False,
        )
        proc.messaging_producer.send_message.assert_awaited_once()
        assert proc.messaging_producer.send_message.await_args[0][1]["eventType"] == "deleteRecord"

    @pytest.mark.asyncio
    async def test_no_event_data(self):
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.delete_records_recursive = AsyncMock(return_value={"success": True})
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        await proc.on_records_deleted_cascade(["r1"], "kb-123")
        proc.messaging_producer.send_message.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_propagates_recursive_delete_failure(self):
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.delete_records_recursive = AsyncMock(return_value={
            "success": False,
            "reason": "txn failed",
        })
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        result = await proc.on_records_deleted_cascade(["r1"], "kb-123")
        assert result["success"] is False
        proc.messaging_producer.send_message.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_delete_rolls_its_transaction_back(self) -> None:
        """The provider answers a failure instead of raising; leaving the block
        normally would commit what ran before it (the survivors' cut edges)."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.delete_records_recursive = AsyncMock(return_value={
            "success": False,
            "reason": "write-write conflict",
            "reparented": [{"record_id": "s1", "record_group_id": "g1", "inherits": True}],
        })
        ctx = _make_ctx(tx_store)
        proc.data_store_provider.transaction.return_value = ctx

        with patch.object(proc, "_reparent_orphans", new_callable=AsyncMock) as reparent:
            result = await proc.on_records_deleted_cascade(["r1"], "conn-1", cascade_children=False)

        assert result["success"] is False
        exc_type = ctx.__aexit__.await_args.args[0]
        assert exc_type is not None, "the transaction was left normally, so it commits"
        reparent.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_publish_failure_after_retries_reports_success_with_cleanup_pending(self):
        """A graph deletion that already committed must not be reported as failed
        just because the vector-cleanup event could not be published (#3008):
        success stays True, and the caller learns cleanup is pending instead of
        the deletion silently vanishing into an orphaned-embeddings + wrong-status
        response."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.delete_records_recursive = AsyncMock(
            return_value={
                "success": True,
                "successfully_deleted": 1,
                "eventData": {"payloads": [{"recordId": "r1", "virtualRecordId": "v1"}]},
            }
        )
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        proc.messaging_producer.send_message = AsyncMock(side_effect=ConnectionError("broker down"))

        with patch("app.utils.retry.asyncio.sleep", new_callable=AsyncMock):
            result = await proc.on_records_deleted_cascade(["r1"], "kb-123")

        assert result["success"] is True
        assert result["vectorCleanupPending"] is True
        assert result["vectorCleanupFailedRecordIds"] == ["r1"]

    @pytest.mark.asyncio
    async def test_transient_publish_failure_recovers_without_orphaning(self):
        """A transient broker hiccup (fails once, then succeeds) must not
        permanently orphan the embedding — the retry should recover it."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.delete_records_recursive = AsyncMock(
            return_value={
                "success": True,
                "successfully_deleted": 1,
                "eventData": {"payloads": [{"recordId": "r1", "virtualRecordId": "v1"}]},
            }
        )
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        proc.messaging_producer.send_message = AsyncMock(
            side_effect=[ConnectionError("broker hiccup"), True]
        )

        with patch("app.utils.retry.asyncio.sleep", new_callable=AsyncMock):
            result = await proc.on_records_deleted_cascade(["r1"], "kb-123")

        assert "vectorCleanupPending" not in result
        assert proc.messaging_producer.send_message.await_count == 2


class TestOnRecordsDeletedCascadeAttachmentOnly:
    """Tests for on_records_deleted_cascade with cascade_children=False."""

    @pytest.mark.asyncio
    async def test_empty_list(self):
        proc = _make_processor()
        result = await proc.on_records_deleted_cascade([], "conn-123", cascade_children=False)
        assert result["success"] is True
        assert result["total_requested"] == 0
        proc.data_store_provider.transaction.assert_not_called()

    @pytest.mark.asyncio
    async def test_publishes_delete_events_attachment_only(self):
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.delete_records_recursive = AsyncMock(
            return_value={
                "success": True,
                "eventData": {"payloads": [{"recordId": "r1", "virtualRecordId": "v1"}]},
            }
        )
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        await proc.on_records_deleted_cascade(["r1"], "conn-123", cascade_children=False)

        tx_store.delete_records_recursive.assert_awaited_once_with(
            ["r1"], "conn-123", cascade_children=False, within_folder_id=None, include_trashed_roots=False,
        )
        proc.messaging_producer.send_message.assert_awaited_once()
        assert proc.messaging_producer.send_message.await_args[0][1]["eventType"] == "deleteRecord"

    @pytest.mark.asyncio
    async def test_no_event_data(self):
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.delete_records_recursive = AsyncMock(return_value={"success": True})
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        await proc.on_records_deleted_cascade(["r1"], "conn-123", cascade_children=False)
        proc.messaging_producer.send_message.assert_not_awaited()


class TestDeleteRecordByExternalId:
    """A connector record gone at the source (Outlook) goes through the cascade:
    attachments with it, children re-pointed, vectors cleaned."""

    @pytest.mark.asyncio
    async def test_the_record_goes_through_the_cascade_without_its_children(self) -> None:
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.get_record_by_external_id = AsyncMock(return_value=_make_record(id="mail-1"))
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        proc.on_records_deleted_cascade = AsyncMock(return_value={"success": True})

        await proc.delete_record_by_external_id("conn-1", "msg-1", "user-1")

        tx_store.get_record_by_external_id.assert_awaited_once_with("conn-1", "msg-1")
        proc.on_records_deleted_cascade.assert_awaited_once_with(
            ["mail-1"], "conn-1", cascade_children=False, include_trashed_roots=True,
        )

    @pytest.mark.asyncio
    async def test_a_delete_the_cascade_reports_failed_raises(self) -> None:
        """The cascade answers a failure instead of raising; a sync that went on
        would never come back to the record."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.get_record_by_external_id = AsyncMock(return_value=_make_record(id="mail-1"))
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        proc.on_records_deleted_cascade = AsyncMock(return_value={"success": False, "reason": "edge sweep failed"})

        with pytest.raises(RuntimeError, match="Deletion failed: edge sweep failed"):
            await proc.delete_record_by_external_id("conn-1", "msg-1", "user-1")

    @pytest.mark.asyncio
    async def test_an_unknown_record_is_a_no_op(self) -> None:
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        proc.on_records_deleted_cascade = AsyncMock()

        await proc.delete_record_by_external_id("conn-1", "gone", None)

        proc.on_records_deleted_cascade.assert_not_called()


class TestOnNewRecordsKbUpload:
    @pytest.mark.asyncio
    async def test_skips_folder_records(self):
        proc = _make_processor()
        folder = _make_kb_upload_record(is_file=False, record_name="Docs")
        with patch.object(proc, "_process_record", new_callable=AsyncMock, return_value=(folder, [])):
            proc.data_store_provider.transaction.return_value = _make_ctx(_make_tx_store())
            await proc.on_new_records([(folder, [])])
        proc.messaging_producer.send_messages.assert_not_awaited()


def _stored_share_record(**overrides) -> Record:
    """What get_record_by_external_id returns: a plain Record, never a FileRecord."""
    fields = {
        "id": "stored-1",
        "record_name": "notes.txt",
        "record_type": RecordType.FILE,
        "external_record_id": "share/old/notes.txt",
        "external_revision_id": "share:44:10:2024-06-01T00:00:00+00:00",
        "version": 2,
        "origin": OriginTypes.CONNECTOR.value,
        "connector_name": ConnectorsEnum.SMB,
        "connector_id": "smb-1",
        "mime_type": "text/plain",
        "md5_hash": "b64c8be9d906c63822ca97dc5d5f7875",
        "indexing_status": ProgressStatus.COMPLETED.value,
        "parsing_status": ProgressStatus.COMPLETED.value,
        "extraction_status": ProgressStatus.COMPLETED.value,
        "created_at": 1000,
        "virtual_record_id": "vr-1",
    }
    fields.update(overrides)
    return Record(**fields)


def _renamed_share_file(name: str, mime_type: str) -> FileRecord:
    return FileRecord(
        id="fresh-uuid",
        record_name=name,
        record_type=RecordType.FILE,
        external_record_group_id="share",
        external_record_id=f"share/new/{name}",
        external_revision_id="share:44:10:2024-06-01T00:00:00+00:00",
        version=2,
        origin=OriginTypes.CONNECTOR.value,
        connector_name=ConnectorsEnum.SMB,
        connector_id="smb-1",
        mime_type=mime_type,
        indexing_status=ProgressStatus.QUEUED.value,
        is_file=True,
        extension=name.rsplit(".", 1)[-1],
        size_in_bytes=10,
    )


class TestOnRecordsMovedRefreshesPeople:
    """A move can carry a new revision, whose people (author, last editor)
    may differ, so the moved record's person edges are rewritten like any
    other update's."""

    pytestmark = pytest.mark.anyio

    async def test_the_moved_record_gets_its_people_rewritten(self) -> None:
        tx_store = _make_tx_store()
        old_record = _make_old_record(record_id="rec-abc", external_revision_id="sha-before")
        new_record = _make_code_record(record_id="fresh-uuid", external_revision_id="sha-after")
        proc = _setup_proc_for_moved(tx_store, old_record=old_record)
        proc._handle_record_people = AsyncMock()

        await proc.on_records_moved([("/ns/-/blob/HEAD/src/a.py", new_record, [])])

        proc._handle_record_people.assert_awaited_once_with(new_record, tx_store)


class TestOnRecordsMovedKeepsStoredState:
    pytestmark = pytest.mark.anyio

    async def test_pure_rename_keeps_checksum_parse_state_and_created_at(self) -> None:
        tx_store = _make_tx_store()
        old_record = _stored_share_record()
        new_record = _renamed_share_file("notes.txt", "text/plain")
        proc = _setup_proc_for_moved(tx_store, old_record=old_record)

        await proc.on_records_moved([(old_record.external_record_id, new_record, [])])

        (written,) = tx_store.batch_upsert_records.await_args.args[0]
        assert written.id == old_record.id
        assert written.md5_hash == old_record.md5_hash
        assert written.parsing_status == ProgressStatus.COMPLETED.value
        assert written.extraction_status == ProgressStatus.COMPLETED.value
        assert written.indexing_status == ProgressStatus.COMPLETED.value
        assert written.created_at == 1000
        event_types = [
            m["eventType"]
            for c in proc.messaging_producer.send_messages.call_args_list
            for _key, m in c.args[1]
        ]
        assert "updateRecord" not in event_types

    async def test_rename_to_another_file_type_reindexes_unchanged_bytes(self) -> None:
        tx_store = _make_tx_store()
        old_record = _stored_share_record()
        new_record = _renamed_share_file("notes.md", "text/markdown")
        proc = _setup_proc_for_moved(tx_store, old_record=old_record)

        await proc.on_records_moved([(old_record.external_record_id, new_record, [])])

        event_types = [
            m["eventType"]
            for c in proc.messaging_producer.send_messages.call_args_list
            for _key, m in c.args[1]
        ]
        assert "updateRecord" in event_types
        (written,) = tx_store.batch_upsert_records.await_args.args[0]
        assert written.version == old_record.version
        assert written.created_at == 1000


class TestOnRecordsMovedKbUpload:
    @staticmethod
    def _moving(parent_external_record_id: str | None) -> tuple:
        proc = _make_processor()
        tx_store = _make_tx_store()
        old = MagicMock(
            id="r1",
            external_revision_id="rev1",
            indexing_status=ProgressStatus.COMPLETED.value,
            mime_type="application/pdf",
            record_name="upload.pdf",
        )
        tx_store.get_record_by_external_id = _live_lookup(old)
        new_record = _make_kb_upload_record(parent_external_record_id=parent_external_record_id)
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        return proc, tx_store, new_record

    @pytest.mark.asyncio
    async def test_a_move_under_a_folder_is_one_write(self) -> None:
        proc, tx_store, new_record = self._moving("parent-folder")

        await proc.on_records_moved([("old-ext", new_record, [])])

        tx_store.upsert_record_under_parent.assert_awaited_once_with(new_record, "parent-folder")
        assert new_record.id == "r1"
        # Not the three writes it replaces: on Neo4j each commits on its own.
        tx_store.delete_parent_child_edge_to_record.assert_not_awaited()
        tx_store.batch_upsert_records.assert_not_awaited()
        tx_store.create_record_relation.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_move_to_the_root_leaves_no_parent(self) -> None:
        proc, tx_store, new_record = self._moving(None)

        await proc.on_records_moved([("old-ext", new_record, [])])

        tx_store.upsert_record_under_parent.assert_awaited_once_with(new_record, None)
        tx_store.create_record_relation.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_move_is_the_last_write(self) -> None:
        """A write that failed after it would report a failed move for an item that had moved."""
        proc, tx_store, new_record = self._moving("parent-folder")
        writes: list[str] = []
        tx_store.batch_create_edges = AsyncMock(side_effect=lambda _edges, collection: writes.append(collection))
        tx_store.upsert_record_under_parent = AsyncMock(side_effect=lambda *_: writes.append("move"))

        await proc.on_records_moved([("old-ext", new_record, [])])

        assert writes == [CollectionNames.BELONGS_TO.value, CollectionNames.INHERIT_PERMISSIONS.value, "move"]

    @pytest.mark.asyncio
    async def test_a_failed_move_is_raised_before_any_stored_file_moves(self) -> None:
        proc, tx_store, new_record = self._moving("parent-folder")
        tx_store.upsert_record_under_parent = AsyncMock(side_effect=RuntimeError("lock timeout"))
        proc._flush_pending_blob_moves = AsyncMock()

        with pytest.raises(RuntimeError, match="lock timeout"):
            await proc.on_records_moved([("old-ext", new_record, [])])

        proc._flush_pending_blob_moves.assert_not_awaited()
        proc.messaging_producer.send_messages.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_connector_move_keeps_its_own_writes(self) -> None:
        """Its parent is looked up by external id after the record is written, so it stays as it was."""
        proc, tx_store, _ = self._moving(None)
        new_record = _make_record(id="new-id", external_record_id="new-ext", parent_external_record_id=None)
        writes: list[str] = []
        tx_store.delete_parent_child_edge_to_record = AsyncMock(side_effect=lambda *_: writes.append("delete edge"))
        tx_store.batch_upsert_records = AsyncMock(side_effect=lambda *_, **__: writes.append("upsert"))

        await proc.on_records_moved([("old-ext", new_record, [])])

        assert writes == ["delete edge", "upsert"]
        tx_store.delete_parent_child_edge_to_record.assert_awaited_once_with("r1")
        tx_store.upsert_record_under_parent.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_missing_old_record_treated_as_add(self):
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.get_record_by_external_id = AsyncMock(return_value=None)
        new_record = _make_kb_upload_record()
        new_record.indexing_status = ProgressStatus.NOT_STARTED.value  # as the save leaves a new record
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        with patch.object(proc, "_process_record", new_callable=AsyncMock, return_value=(new_record, [])):
            await proc.on_records_moved([("missing-ext", new_record, [])])

        proc.messaging_producer.send_messages.assert_awaited_once()
        _topic, messages = proc.messaging_producer.send_messages.await_args.args
        assert messages[0][1]["eventType"] == "newRecord"

    @pytest.mark.asyncio
    async def test_content_change_emits_update(self):
        proc = _make_processor()
        tx_store = _make_tx_store()
        old = MagicMock(
            id="r1",
            external_revision_id="old-rev",
            indexing_status=ProgressStatus.COMPLETED.value,
            mime_type="application/pdf",
            record_name="upload.pdf",
        )
        tx_store.get_record_by_external_id = _live_lookup(old)
        new_record = _make_kb_upload_record()
        new_record.external_revision_id = "new-rev"
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        await proc.on_records_moved([("old-ext", new_record, [])])
        proc.messaging_producer.send_messages.assert_awaited_once()
        _topic, messages = proc.messaging_producer.send_messages.await_args.args
        assert messages[0][1]["eventType"] == "updateRecord"

    @pytest.mark.asyncio
    async def test_rename_only_no_reindex_event(self):
        proc = _make_processor()
        tx_store = _make_tx_store()
        old = MagicMock(
            id="r1",
            external_revision_id="same",
            indexing_status=ProgressStatus.COMPLETED.value,
            mime_type="application/pdf",
            record_name="upload.pdf",
        )
        tx_store.get_record_by_external_id = _live_lookup(old)
        new_record = _make_kb_upload_record()
        new_record.external_revision_id = "same"
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        await proc.on_records_moved([("old-ext", new_record, [])])
        proc.messaging_producer.send_messages.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_auto_index_off_move_with_changed_content_still_refreshes(self):
        """A record can change content *and* move at once.

        Changed content routes it to the reindex batch, but AUTO_INDEX_OFF is
        filtered out of the publish — so without this nothing emits
        ``updateRecord`` and nothing emits ``syncVectorMembership`` either, and
        the chunks keep pointing at the group the record just left.
        """
        proc = _make_processor()
        tx_store = _make_tx_store()
        old = MagicMock(
            id="r1",
            external_revision_id="old-rev",
            indexing_status=ProgressStatus.COMPLETED.value,
            virtual_record_id="vr-1",
        )
        tx_store.get_record_by_external_id = _live_lookup(old)
        new_record = _make_kb_upload_record()
        new_record.external_revision_id = "new-rev"
        new_record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        await proc.on_records_moved([("old-ext", new_record, [])])

        events = _membership_events(proc)
        assert [e["payload"]["virtualRecordId"] for e in events] == ["vr-1"]
        assert events[0]["payload"]["connectorId"] == new_record.connector_id
        # The reindex publish really is suppressed — otherwise the refresh
        # above would be redundant rather than the only thing that runs.
        published = [
            message["eventType"]
            for call in proc.messaging_producer.send_messages.await_args_list
            for _key, message in (call.args[1] or [])
        ]
        assert "updateRecord" not in published

    @pytest.mark.asyncio
    async def test_a_reindexed_move_does_not_also_refresh_membership(self):
        """Reindexing recomputes membership on its own; a second event would
        be pure duplication on the common path."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        old = MagicMock(
            id="r1",
            external_revision_id="old-rev",
            indexing_status=ProgressStatus.COMPLETED.value,
            virtual_record_id="vr-1",
        )
        tx_store.get_record_by_external_id = _live_lookup(old)
        new_record = _make_kb_upload_record()
        new_record.external_revision_id = "new-rev"
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        await proc.on_records_moved([("old-ext", new_record, [])])

        assert _membership_events(proc) == []
        published = [
            message["eventType"]
            for call in proc.messaging_producer.send_messages.await_args_list
            for _key, message in (call.args[1] or [])
        ]
        assert "updateRecord" in published


class TestPublishDeleteEvents:
    @pytest.mark.asyncio
    async def test_multiple_payloads(self):
        proc = _make_processor()
        await proc._publish_delete_events({"payloads": [{"recordId": "r1"}, {"recordId": "r2"}]})
        assert proc.messaging_producer.send_message.await_count == 2

    @pytest.mark.asyncio
    async def test_malformed_payload_does_not_raise(self):
        """A malformed payload (not a dict, or missing recordId) must not turn
        an already-committed deletion into an unhandled exception — it should
        be counted as unpublished and the rest of the batch still processed."""
        proc = _make_processor()
        unpublished = await proc._publish_delete_events({
            "payloads": ["not-a-dict", {"virtualRecordId": "v1"}, {"recordId": "r3"}],
        })
        assert len(unpublished) == 2
        assert "r3" not in unpublished
        proc.messaging_producer.send_message.assert_awaited_once()


    @pytest.mark.asyncio
    async def test_an_event_the_broker_refuses_is_unpublished(self) -> None:
        """send_message answers False without raising when the broker refuses an event."""
        proc = _make_processor()
        proc.messaging_producer.send_message = AsyncMock(return_value=False)
        with patch("app.utils.retry.asyncio.sleep", new_callable=AsyncMock):
            unpublished = await proc._publish_delete_events({"payloads": [{"recordId": "r1"}]})
        assert unpublished == ["r1"]

class TestProcessRecordOrgId:
    @pytest.mark.asyncio
    async def test_sets_org_id_when_missing(self):
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.get_record_by_external_id = AsyncMock(return_value=None)
        record = _make_kb_upload_record()
        record.org_id = None
        proc.org_id = "default-org"
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        with patch.object(proc, "_handle_new_record", new_callable=AsyncMock), patch.object(
            proc, "_link_kb_record_to_app", new_callable=AsyncMock
        ):
            await proc._process_record(record, [], tx_store)

        assert record.org_id == "default-org"


class TestOnNewRecordGroupsEmpty:
    @pytest.mark.asyncio
    async def test_empty_list_logs_warning(self):
        proc = _make_processor()
        await proc.on_new_record_groups([])
        proc.logger.warning.assert_called()


class TestOnRecordsMovedOrgId:
    @pytest.mark.asyncio
    async def test_sets_org_id_on_move(self):
        proc = _make_processor()
        tx_store = _make_tx_store()
        old = MagicMock(
            id="r1",
            external_revision_id="same",
            indexing_status=ProgressStatus.COMPLETED.value,
            mime_type="application/pdf",
            record_name="upload.pdf",
        )
        tx_store.get_record_by_external_id = _live_lookup(old)
        tx_store.delete_parent_child_edge_to_record = AsyncMock()
        tx_store.batch_upsert_records = AsyncMock()
        new_record = _make_kb_upload_record()
        new_record.org_id = None
        proc.org_id = "org-from-proc"
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        await proc.on_records_moved([("old-ext", new_record, [])])
        assert new_record.org_id == "org-from-proc"


class TestProcessRecordCompletedReindex:
    @staticmethod
    def _completed_existing_and_incoming(incoming_revision: str) -> tuple:
        proc = _make_processor()
        tx_store = _make_tx_store()
        existing = MagicMock(
            id="r1",
            indexing_status=ProgressStatus.COMPLETED.value,
            weburl="http://old",
            external_revision_id="rev-1",
            is_placeholder=False,
            record_name="doc",
            mime_type="text/plain",
            file_path=None,
            md5_hash=None,
        )
        tx_store.get_record_by_external_id = AsyncMock(return_value=existing)
        record = MagicMock()
        record.md5_hash = None
        record.take_from_stored = lambda name, value: setattr(record, name, value)
        # Same type and path as the stored row: only the revision decides here.
        record.mime_type = "text/plain"
        record.file_path = None
        record.org_id = "org1"
        record.connector_id = "conn-1"
        record.external_record_id = "ext-1"
        record.origin = "CONNECTOR"
        record.external_revision_id = incoming_revision
        record.indexing_status = ProgressStatus.NOT_STARTED.value
        record.weburl = ""
        record.id = None
        record.is_shared_with_me = False
        record.record_name = "doc"
        record.is_placeholder = False
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        return proc, tx_store, record

    @pytest.mark.asyncio
    async def test_completed_record_with_changed_revision_requeued(self):
        proc, tx_store, record = self._completed_existing_and_incoming("rev-2")

        with patch.object(proc, "_handle_record_group", new_callable=AsyncMock, return_value="rg1"), patch.object(
            proc, "_link_record_to_group", new_callable=AsyncMock
        ), patch.object(proc, "_handle_parent_record", new_callable=AsyncMock), patch.object(
            proc, "_handle_updated_record", new_callable=AsyncMock
        ):
            await proc._process_record(record, [], tx_store)

        assert record.indexing_status == ProgressStatus.NOT_STARTED.value

    @pytest.mark.asyncio
    async def test_completed_record_with_same_revision_stays_completed(self):
        """Unchanged content must NOT be reset for re-indexing — the old
        unconditional reset re-embedded the whole repo on every full re-sync."""
        proc, tx_store, record = self._completed_existing_and_incoming("rev-1")

        with patch.object(proc, "_handle_record_group", new_callable=AsyncMock, return_value="rg1"), patch.object(
            proc, "_link_record_to_group", new_callable=AsyncMock
        ), patch.object(proc, "_handle_parent_record", new_callable=AsyncMock):
            await proc._process_record(record, [], tx_store)

        assert record.indexing_status == ProgressStatus.COMPLETED.value


# ===========================================================================
# is_placeholder flag lifecycle (create / reconcile) + get_placeholder_records
# ===========================================================================


class TestPlaceholderFlag:
    def test_create_placeholder_sets_flag(self):
        """Stub parents are flagged is_placeholder across record subtypes."""
        proc = _make_processor()
        record = _make_record()

        file_stub = proc._create_placeholder_parent_record(
            "parent-file", RecordType.FILE, record
        )
        page_stub = proc._create_placeholder_parent_record(
            "parent-page", RecordType.CONFLUENCE_PAGE, record
        )

        assert file_stub.is_placeholder is True
        assert page_stub.is_placeholder is True

    @pytest.mark.asyncio
    async def test_process_record_promotes_stub(self):
        """A real record replacing a stub clears is_placeholder; first genuine version is 0."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        existing = _make_record(
            external_revision_id=None, version=0, is_placeholder=True,
        )
        existing.id = "rec-1"
        existing.indexing_status = ProgressStatus.NOT_STARTED.value
        tx_store.get_record_by_external_id.return_value = existing

        # Isolate the flag logic from the heavier graph/permission helpers.
        proc._handle_record_group = AsyncMock(return_value=None)
        proc._handle_new_record = AsyncMock()
        proc._handle_updated_record = AsyncMock()
        proc._link_record_to_group = AsyncMock()
        proc._handle_parent_record = AsyncMock()
        proc._handle_record_permissions = AsyncMock()

        incoming = _make_record(external_revision_id="v1", version=0)
        await proc._process_record(incoming, [], tx_store)

        assert incoming.is_placeholder is False
        assert incoming.version == 0

    @pytest.mark.asyncio
    async def test_process_record_keeps_stub_for_sweep_backfill(self):
        """The sweep re-submits a stub with is_placeholder=True; it must stay a stub
        so out-of-scope ancestors are never promoted to indexed records."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        existing = _make_record(
            external_revision_id=None, version=0, is_placeholder=True,
        )
        existing.id = "rec-1"
        existing.indexing_status = ProgressStatus.NOT_STARTED.value
        tx_store.get_record_by_external_id.return_value = existing

        proc._handle_record_group = AsyncMock(return_value=None)
        proc._handle_new_record = AsyncMock()
        proc._handle_updated_record = AsyncMock()
        proc._link_record_to_group = AsyncMock()
        proc._handle_parent_record = AsyncMock()
        proc._handle_record_permissions = AsyncMock()

        incoming = _make_record(
            external_revision_id="placeholder:123", version=0, is_placeholder=True,
        )
        await proc._process_record(incoming, [], tx_store)

        assert incoming.is_placeholder is True
        assert incoming.version == 0

    @staticmethod
    def _sync_with(existing: Record) -> tuple[DataSourceEntitiesProcessor, AsyncMock]:
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.get_record_by_external_id.return_value = existing
        tx_store.restore_records = AsyncMock(return_value=[existing.id])
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        for name in ("_handle_record_group", "_handle_new_record", "_handle_updated_record",
                     "_link_record_to_group", "_handle_parent_record", "_handle_record_permissions"):
            setattr(proc, name, AsyncMock(return_value=None))
        proc._handle_updated_record.return_value = []
        proc._handle_parent_record.return_value = MagicMock(permissions_from_group=False, parent_outside_group=False)
        return proc, tx_store

    @pytest.mark.asyncio
    async def test_sweep_backfill_of_a_stuck_stub_turns_auto_index_off(self) -> None:
        """A stub re-sent at the model's QUEUED default is never published, so it
        must not be stored QUEUED: it would show as queued forever."""
        existing = _make_record(external_revision_id="placeholder:1", version=0, is_placeholder=True)
        existing.id = "rec-1"
        existing.indexing_status = ProgressStatus.QUEUED.value
        proc, _ = self._sync_with(existing)
        incoming = _make_record(external_revision_id="placeholder:2", version=0, is_placeholder=True)
        assert incoming.indexing_status == ProgressStatus.QUEUED.value

        await proc.on_new_records([(incoming, [])])

        assert incoming.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value
        assert incoming.queued_at is None
        proc.messaging_producer.send_messages.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_metadata_update_of_a_queued_stub_stores_auto_index_off(self) -> None:
        """The metadata path copies the stored lifecycle back, which must not
        restore a stub's stale QUEUED."""
        existing = _make_record(external_revision_id="placeholder:1", version=0, is_placeholder=True)
        existing.id = "rec-1"
        existing.indexing_status = ProgressStatus.QUEUED.value
        proc, tx_store = self._sync_with(existing)
        incoming = _make_record(external_revision_id="placeholder:1", version=0, is_placeholder=True)

        await proc.on_record_metadata_update(incoming)

        ((upserted,), _) = tx_store.batch_upsert_records.await_args
        assert [r.indexing_status for r in upserted] == [ProgressStatus.AUTO_INDEX_OFF.value]
        assert upserted[0].queued_at is None

    @pytest.mark.asyncio
    async def test_metadata_update_of_a_real_record_keeps_its_stored_status(self) -> None:
        existing = _make_record(external_revision_id="v1", version=1)
        existing.id = "rec-1"
        existing.indexing_status = ProgressStatus.COMPLETED.value
        proc, tx_store = self._sync_with(existing)

        await proc.on_record_metadata_update(_make_record(external_revision_id="v1", version=1))

        ((upserted,), _) = tx_store.batch_upsert_records.await_args
        assert [r.indexing_status for r in upserted] == [ProgressStatus.COMPLETED.value]

    @pytest.mark.asyncio
    async def test_new_stub_at_the_default_is_stored_auto_index_off(self) -> None:
        proc = _make_processor()
        tx_store = _make_tx_store()
        incoming = _make_record(external_revision_id="placeholder:1", version=0, is_placeholder=True)

        await proc._process_record(incoming, [], tx_store)

        assert incoming.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value
        assert incoming.queued_at is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("stored_revision", "stored_placeholder", "stored_status"),
        [
            ("placeholder:1", True, ProgressStatus.QUEUED.value),
            # A real, indexed record trashed and later sent back as a stub.
            ("v1", False, ProgressStatus.COMPLETED.value),
        ],
    )
    async def test_stub_restored_from_the_trash_is_not_queued(
        self, stored_revision: str, stored_placeholder: bool, stored_status: str
    ) -> None:
        existing = _make_record(
            external_revision_id=stored_revision, version=0, is_placeholder=stored_placeholder,
            is_deleted=True, delete_source=DeleteSource.CONNECTOR, delete_batch_id="b-1",
        )
        existing.id = "rec-1"
        existing.indexing_status = stored_status
        proc, tx_store = self._sync_with(existing)
        incoming = _make_record(external_revision_id="placeholder:1", version=0, is_placeholder=True)

        processed, _ = await proc._process_record(incoming, [], tx_store)

        tx_store.restore_records.assert_awaited_once_with([{"id": "rec-1"}], "b-1")
        proc.messaging_producer.send_messages.assert_not_awaited()
        assert processed.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value
        assert processed.queued_at is None

    @pytest.mark.asyncio
    async def test_real_record_replacing_an_auto_index_off_stub_is_queued(self) -> None:
        existing = _make_record(external_revision_id="placeholder:1", version=0, is_placeholder=True)
        existing.id = "rec-1"
        existing.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
        proc, _ = self._sync_with(existing)
        incoming = _make_record(external_revision_id="v1", version=0)

        await proc.on_new_records([(incoming, [])])

        assert incoming.is_placeholder is False
        assert incoming.indexing_status in (ProgressStatus.QUEUED.value, ProgressStatus.NOT_STARTED.value)
        assert incoming.queued_at is not None
        ((_, messages), _) = proc.messaging_producer.send_messages.await_args
        assert len(messages) == 1

    @pytest.mark.asyncio
    async def test_a_real_record_resent_as_a_stub_is_demoted_and_not_published(self) -> None:
        """A narrowed date filter turns an issue it now leaves out back into a stub."""
        existing = _make_record(external_revision_id="v1", version=3)
        existing.id = "rec-1"
        existing.indexing_status = ProgressStatus.COMPLETED.value
        proc, _ = self._sync_with(existing)
        incoming = _make_record(external_revision_id="placeholder:1", version=0, is_placeholder=True)

        await proc.on_new_records([(incoming, [])])

        assert incoming.is_placeholder is True
        assert incoming.indexing_status != ProgressStatus.QUEUED.value
        assert incoming.queued_at is None
        proc.messaging_producer.send_messages.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_real_record_keeps_the_connectors_auto_index_off(self) -> None:
        existing = _make_record(external_revision_id="v1", version=1)
        existing.id = "rec-1"
        existing.indexing_status = ProgressStatus.NOT_STARTED.value
        proc, tx_store = self._sync_with(existing)
        incoming = _make_record(external_revision_id="v2", version=0)
        incoming.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value

        await proc._process_record(incoming, [], tx_store)

        assert incoming.is_placeholder is False
        assert incoming.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value

    @pytest.mark.asyncio
    async def test_stub_that_knows_its_restriction_overrides_the_stored_rule(self) -> None:
        """A stub written OPEN by an earlier sync is corrected when the sweep learns its level."""
        for knows, expected in ((True, AccessRule.RESTRICTED), (False, AccessRule.OPEN)):
            proc = _make_processor()
            tx_store = _make_tx_store()
            existing = _make_record(external_revision_id="placeholder:1", version=0, is_placeholder=True)
            existing.id = "rec-1"
            existing.access_rule = AccessRule.OPEN
            existing.indexing_status = ProgressStatus.NOT_STARTED.value
            tx_store.get_record_by_external_id.return_value = existing
            for name in ("_handle_record_group", "_handle_new_record", "_handle_updated_record",
                         "_link_record_to_group", "_handle_parent_record", "_handle_record_permissions"):
                setattr(proc, name, AsyncMock(return_value=MagicMock(permissions_from_group=False, parent_outside_group=False)))
            incoming = _make_record(external_revision_id="placeholder:1", version=0, is_placeholder=True)
            incoming.access_rule = AccessRule.RESTRICTED if knows else AccessRule.STRICT
            incoming.rewrite_permissions = knows
            await proc._process_record(incoming, [], tx_store)
            assert incoming.access_rule == expected

    @pytest.mark.asyncio
    async def test_process_record_bumps_version_on_real_revision_change(self):
        """Non-placeholder updates still bump version when revision changes."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        existing = _make_record(
            external_revision_id="v0", version=0, is_placeholder=False,
        )
        existing.id = "rec-1"
        existing.indexing_status = ProgressStatus.NOT_STARTED.value
        tx_store.get_record_by_external_id.return_value = existing

        proc._handle_record_group = AsyncMock(return_value=None)
        proc._handle_new_record = AsyncMock()
        proc._handle_updated_record = AsyncMock()
        proc._link_record_to_group = AsyncMock()
        proc._handle_parent_record = AsyncMock()
        proc._handle_record_permissions = AsyncMock()

        incoming = _make_record(external_revision_id="v1", version=0)
        await proc._process_record(incoming, [], tx_store)

        assert incoming.is_placeholder is False
        assert incoming.version == 1

    @pytest.mark.asyncio
    async def test_get_placeholder_records_queries_by_flag(self):
        """get_placeholder_records scopes by connector + optional group with the flag set."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        sentinel = _make_record()
        tx_store.get_records_by_status = AsyncMock(return_value=[sentinel])

        result = await proc.get_placeholder_records("conn-1", record_group_id="rg-1")

        assert result == [sentinel]
        kwargs = tx_store.get_records_by_status.call_args.kwargs
        assert kwargs["connector_id"] == "conn-1"
        assert kwargs["record_group_id"] == "rg-1"
        assert kwargs["is_placeholder"] is True
        assert kwargs["status_filters"] is None


class TestOnRecordsMovedPromotesOnlyAckedRecords:
    """on_records_moved discarded the publish result, so it could never mark a
    record QUEUED -- and with new records now stored NOT_STARTED (see
    TestNewRecordsAreStoredNotStarted in test_data_processor.py) that would
    leave them NOT_STARTED even after a successful publish. It must mirror
    on_new_records: CAS to QUEUED exactly the records whose event was acked.
    """

    pytestmark = pytest.mark.anyio

    async def test_acked_new_records_are_swapped_to_queued(self) -> None:
        tx_store = _make_tx_store()
        proc = _setup_proc_for_moved(tx_store, old_record=None)
        proc.messaging_producer.send_messages = AsyncMock(
            side_effect=lambda topic, messages: [True, False]
        )
        moved = [
            ("/old/a.py", _make_code_record(record_id="a", external_record_id="/new/a.py"), []),
            ("/old/b.py", _make_code_record(record_id="b", external_record_id="/new/b.py"), []),
        ]

        await proc.on_records_moved(moved)

        proc.messaging_producer.send_messages.assert_awaited_once()
        # Only "a" was acked; "b" stays NOT_STARTED for the stranded-record
        # sweep to re-publish rather than being marked QUEUED with no event.
        proc.data_store_provider.compare_and_set_indexing_status.assert_awaited_once_with(
            ["a"],
            ProgressStatus.NOT_STARTED.value,
            ProgressStatus.QUEUED.value,
        )

    async def test_a_wholly_failed_publish_swaps_nothing(self) -> None:
        tx_store = _make_tx_store()
        proc = _setup_proc_for_moved(tx_store, old_record=None)
        proc.messaging_producer.send_messages = AsyncMock(
            side_effect=lambda topic, messages: [False] * len(messages)
        )

        await proc.on_records_moved([("/old/a.py", _make_code_record(record_id="a"), [])])

        cas = proc.data_store_provider.compare_and_set_indexing_status
        assert all(call.args[0] == [] for call in cas.await_args_list)


class TestOnRecordsMovedDuplicateGuard:
    """A move must never leave two vertices holding one external_record_id.

    Records upsert by vertex id, so a CREATED for the destination path applied
    before the move mints a second vertex that the move then collides with. Both
    would survive, and every lookup by external id would resolve to an arbitrary
    one of the pair.
    """

    pytestmark = pytest.mark.anyio

    @staticmethod
    def _setup(tx_store, old_record, interloper):
        proc = _setup_proc_for_moved(tx_store, old_record=old_record)

        async def by_external_id(*, connector_id, external_id, visibility=RecordVisibility.ALL):  # noqa: ARG001
            found = old_record if external_id == "/ns/-/blob/HEAD/src/old.py" else interloper
            return None if visibility is RecordVisibility.DELETED else found

        tx_store.get_record_by_external_id = AsyncMock(side_effect=by_external_id)
        tx_store.delete_parent_child_edge_to_record = AsyncMock()
        tx_store.delete_record_by_key = AsyncMock()
        return proc

    async def test_vertex_already_holding_the_destination_id_is_retired(self) -> None:
        tx_store = _make_tx_store()
        old_record = _make_old_record(record_id="rec-original")
        interloper = _make_old_record(record_id="rec-duplicate")
        new_record = _make_code_record(record_id="fresh-uuid")
        proc = self._setup(tx_store, old_record, interloper)

        await proc.on_records_moved([("/ns/-/blob/HEAD/src/old.py", new_record, [])])

        tx_store.delete_record_by_key.assert_awaited_once_with("rec-duplicate")
        # One statement: the delete takes the duplicate's parent edge with it. A
        # separate edge delete could commit on its own (Neo4j) and leave the
        # duplicate live but in no folder.
        edge_deletes = [c.args for c in tx_store.delete_parent_child_edge_to_record.await_args_list]
        assert ("rec-duplicate",) not in edge_deletes
        # The move still reuses the original vertex, so its edges survive.
        assert new_record.id == "rec-original"

    async def test_nothing_is_retired_when_the_destination_id_is_free(self) -> None:
        tx_store = _make_tx_store()
        old_record = _make_old_record(record_id="rec-original")
        new_record = _make_code_record(record_id="fresh-uuid")
        proc = self._setup(tx_store, old_record, None)

        await proc.on_records_moved([("/ns/-/blob/HEAD/src/old.py", new_record, [])])

        tx_store.delete_record_by_key.assert_not_awaited()

    async def test_the_moving_record_is_never_mistaken_for_a_duplicate(self) -> None:
        """A connector that re-sends a move it already applied resolves both
        lookups to the same vertex — which must not delete the record."""
        tx_store = _make_tx_store()
        old_record = _make_old_record(record_id="rec-original")
        new_record = _make_code_record(record_id="fresh-uuid")
        proc = self._setup(tx_store, old_record, old_record)

        await proc.on_records_moved([("/ns/-/blob/HEAD/src/old.py", new_record, [])])

        tx_store.delete_record_by_key.assert_not_awaited()

    async def test_duplicate_children_are_reparented_onto_the_surviving_record(self) -> None:
        """The duplicate can have picked up real children within the same batch
        (e.g. an ancestor placeholder minted for a not-yet-moved folder, which
        files landing in it then parented themselves under). Those PARENT_CHILD
        edges must be re-pointed at the surviving vertex before the duplicate
        is DETACH DELETEd, or the children are silently dropped from the tree.
        """
        tx_store = _make_tx_store()
        old_record = _make_old_record(record_id="rec-original")
        interloper = _make_old_record(record_id="rec-duplicate")
        new_record = _make_code_record(record_id="fresh-uuid")
        proc = self._setup(tx_store, old_record, interloper)

        tx_store.get_edges_from_node = AsyncMock(return_value=[
            {
                "_from": f"{CollectionNames.RECORDS.value}/rec-duplicate",
                "_to": f"{CollectionNames.RECORDS.value}/child-1",
                "relationshipType": RecordRelations.PARENT_CHILD.value,
            },
            {
                "_from": f"{CollectionNames.RECORDS.value}/rec-duplicate",
                "_to": f"{CollectionNames.RECORDS.value}/child-2",
                "relationshipType": RecordRelations.PARENT_CHILD.value,
            },
        ])

        await proc.on_records_moved([("/ns/-/blob/HEAD/src/old.py", new_record, [])])

        tx_store.get_edges_from_node.assert_awaited_once_with(
            f"{CollectionNames.RECORDS.value}/rec-duplicate",
            CollectionNames.NODE_RELATIONS.value,
            raise_on_error=True,
        )
        tx_store.create_record_relation.assert_any_await(
            "rec-original", "child-1", RecordRelations.PARENT_CHILD.value
        )
        tx_store.create_record_relation.assert_any_await(
            "rec-original", "child-2", RecordRelations.PARENT_CHILD.value
        )
        # The duplicate must still be retired, same as before.
        tx_store.delete_record_by_key.assert_awaited_once_with("rec-duplicate")

    async def test_a_failed_read_of_the_duplicates_children_retires_nothing(self) -> None:
        """Read as empty, the failure would delete the duplicate and the edges to its children with it."""
        tx_store = _make_tx_store()
        old_record = _make_old_record(record_id="rec-original")
        interloper = _make_old_record(record_id="rec-duplicate")
        new_record = _make_code_record(record_id="fresh-uuid")
        proc = self._setup(tx_store, old_record, interloper)

        async def edges_from(node_id, collection, *, raise_on_error=False) -> list[dict]:
            if raise_on_error:
                raise RuntimeError("read failed")
            return []

        tx_store.get_edges_from_node = AsyncMock(side_effect=edges_from)

        with pytest.raises(RuntimeError, match="read failed"):
            await proc.on_records_moved([("/ns/-/blob/HEAD/src/old.py", new_record, [])])

        tx_store.delete_record_by_key.assert_not_awaited()

    async def test_a_failed_read_of_the_duplicates_inheritors_writes_no_edge(self) -> None:
        """Both edge sets are read before any edge is written: a failed second read leaves no
        child attached to the moving record whose move then does not happen."""
        tx_store = _make_tx_store()
        old_record = _make_old_record(record_id="rec-original")
        interloper = _make_old_record(record_id="rec-duplicate")
        new_record = _make_code_record(record_id="fresh-uuid")
        proc = self._setup(tx_store, old_record, interloper)
        tx_store.get_edges_from_node = AsyncMock(return_value=[{
            "relationshipType": RecordRelations.PARENT_CHILD.value,
            "_to": f"{CollectionNames.RECORDS.value}/child-1",
        }])

        async def edges_to(node_id, collection, *, raise_on_error=False) -> list[dict]:
            if raise_on_error:
                raise RuntimeError("read failed")
            return []

        tx_store.get_edges_to_node = AsyncMock(side_effect=edges_to)

        with pytest.raises(RuntimeError, match="read failed"):
            await proc.on_records_moved([("/ns/-/blob/HEAD/src/old.py", new_record, [])])

        assert not any(c.args[:2] == ("rec-original", "child-1") for c in tx_store.create_record_relation.await_args_list)
        tx_store.delete_record_by_key.assert_not_awaited()

    async def test_records_inheriting_from_the_duplicate_inherit_from_the_survivor(self) -> None:
        """Search reaches a record by walking INHERIT_PERMISSIONS up to its group.
        Children that inherited from the retired duplicate (a placeholder folder
        minted before the real folder's move landed) must inherit from the
        surviving vertex, or nobody can find them any more."""
        tx_store = _make_tx_store()
        old_record = _make_old_record(record_id="rec-original")
        interloper = _make_old_record(record_id="rec-duplicate")
        new_record = _make_code_record(record_id="fresh-uuid")
        proc = self._setup(tx_store, old_record, interloper)

        async def edges_to(node_id, collection, **_kwargs) -> list[dict[str, str]]:
            if collection == CollectionNames.INHERIT_PERMISSIONS.value and node_id.endswith("/rec-duplicate"):
                return [
                    # ArangoDB's shape: its own edge documents.
                    {"_from": f"{CollectionNames.RECORDS.value}/child-1",
                     "_to": f"{CollectionNames.RECORDS.value}/rec-duplicate"},
                    {"_from": f"{CollectionNames.RECORD_GROUPS.value}/not-a-record",
                     "_to": f"{CollectionNames.RECORDS.value}/rec-duplicate"},
                    # Neo4j's shape: the generic from_id / from_collection.
                    {"from_id": "child-2", "from_collection": CollectionNames.RECORDS.value,
                     "to_id": "rec-duplicate", "to_collection": CollectionNames.RECORDS.value},
                    {"from_id": "group-x", "from_collection": CollectionNames.RECORD_GROUPS.value,
                     "to_id": "rec-duplicate", "to_collection": CollectionNames.RECORDS.value},
                ]
            return []

        tx_store.get_edges_to_node = AsyncMock(side_effect=edges_to)
        tx_store.create_inherit_permissions_relation_record = AsyncMock()

        await proc.on_records_moved([("/ns/-/blob/HEAD/src/old.py", new_record, [])])

        tx_store.create_inherit_permissions_relation_record.assert_any_await("child-1", "rec-original")
        tx_store.create_inherit_permissions_relation_record.assert_any_await("child-2", "rec-original")
        assert all(
            call.args[0] not in ("not-a-record", "group-x")
            for call in tx_store.create_inherit_permissions_relation_record.await_args_list
        )
        tx_store.delete_record_by_key.assert_awaited_once_with("rec-duplicate")

    async def test_duplicate_non_parent_child_edges_are_not_reparented(self) -> None:
        """Only PARENT_CHILD edges are migrated off a retired duplicate — an
        ATTACHMENT edge (e.g. an email attachment) must not be copied onto the
        surviving record."""
        tx_store = _make_tx_store()
        old_record = _make_old_record(record_id="rec-original")
        interloper = _make_old_record(record_id="rec-duplicate")
        new_record = _make_code_record(record_id="fresh-uuid")
        proc = self._setup(tx_store, old_record, interloper)

        tx_store.get_edges_from_node = AsyncMock(return_value=[
            {
                "_from": f"{CollectionNames.RECORDS.value}/rec-duplicate",
                "_to": f"{CollectionNames.RECORDS.value}/attachment-1",
                "relationshipType": RecordRelations.ATTACHMENT.value,
            },
        ])

        await proc.on_records_moved([("/ns/-/blob/HEAD/src/old.py", new_record, [])])

        tx_store.create_record_relation.assert_not_awaited()
        tx_store.delete_record_by_key.assert_awaited_once_with("rec-duplicate")

    async def test_no_reparenting_when_duplicate_has_no_children(self) -> None:
        """The common case (duplicate is a bare interloper, no children ever
        attached to it): nothing is migrated, and retirement proceeds exactly
        as before this fix."""
        tx_store = _make_tx_store()
        old_record = _make_old_record(record_id="rec-original")
        interloper = _make_old_record(record_id="rec-duplicate")
        new_record = _make_code_record(record_id="fresh-uuid")
        proc = self._setup(tx_store, old_record, interloper)

        await proc.on_records_moved([("/ns/-/blob/HEAD/src/old.py", new_record, [])])

        tx_store.create_record_relation.assert_not_awaited()
        tx_store.delete_record_by_key.assert_awaited_once_with("rec-duplicate")


# ===========================================================================
# Record-group moves must reach the vector chunks
# ===========================================================================


def _membership_events(proc):
    """Every syncVectorMembership message the processor published."""
    from app.config.constants.arangodb import EventTypes

    events = []
    for call in proc.messaging_producer.send_messages.await_args_list:
        topic = call.args[0] if call.args else call.kwargs.get("topic")
        messages = call.args[1] if len(call.args) > 1 else call.kwargs.get("messages")
        if topic != "record-events":
            continue
        for _key, message in messages or []:
            if message.get("eventType") == EventTypes.SYNC_VECTOR_MEMBERSHIP.value:
                events.append(message)
    return events


def _stored(record_group_id, virtual_record_id="vr-1", revision="rev-1"):
    """A record already in the graph, sitting in ``record_group_id``."""
    stored = _make_record(record_group_id=record_group_id)
    stored.id = "rec-1"
    stored.virtual_record_id = virtual_record_id
    stored.external_revision_id = revision
    stored.indexing_status = ProgressStatus.COMPLETED.value
    return stored


class TestRecordGroupMoveRefreshesVectorMembership:
    """A record that changes record group must have its chunks re-stamped.

    The chunks carry ``recordGroupIds``, and until this hook existed the
    ordinary re-sync path re-pointed the graph's belongsTo edge and published
    nothing, so the arrays stayed pointing at the old group indefinitely.
    """

    def _proc_for_move(self, stored, new_group_id="rg-new"):
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_record_by_external_id = AsyncMock(return_value=stored)
        group = MagicMock()
        group.id = new_group_id
        tx_store.get_record_group_by_external_id = AsyncMock(return_value=group)
        return proc, tx_store

    @pytest.mark.asyncio
    async def test_completed_unchanged_record_that_moved_still_refreshes(self):
        """The headline case. on_new_records skips the *indexing* publish for a
        COMPLETED, unchanged record — which is exactly a move with no content
        change, so the membership refresh must not sit behind that filter."""
        stored = _stored("rg-old")
        proc, _ = self._proc_for_move(stored)

        incoming = _make_record(external_record_group_id="ext-rg-new")
        incoming.external_revision_id = "rev-1"
        incoming.indexing_status = ProgressStatus.COMPLETED.value

        await proc.on_new_records([(incoming, [])])

        events = _membership_events(proc)
        assert [e["payload"]["virtualRecordId"] for e in events] == ["vr-1"]

    @pytest.mark.asyncio
    async def test_the_event_carries_the_connector_id(self):
        """Fair scheduling lanes on connectorId.

        Without it the producer drops every membership refresh into the shared
        default lane, so one connector re-syncing a large corpus queues ahead of
        and behind every other connector's records -- the exact contention the
        lane split exists to prevent.
        """
        stored = _stored("rg-old")
        proc, _ = self._proc_for_move(stored)

        incoming = _make_record(external_record_group_id="ext-rg-new")
        incoming.external_revision_id = "rev-1"
        incoming.indexing_status = ProgressStatus.COMPLETED.value

        await proc.on_new_records([(incoming, [])])

        events = _membership_events(proc)
        assert len(events) == 1
        assert events[0]["payload"]["connectorId"] == incoming.connector_id
        assert events[0]["payload"]["orgId"] == proc.org_id

    @pytest.mark.asyncio
    async def test_a_resync_that_moved_nothing_publishes_nothing(self):
        """Storm guard: the publish is driven by the same predicate as the edge
        rewrite, so a re-sync where the group is unchanged is silent."""
        stored = _stored("rg-same")
        proc, _ = self._proc_for_move(stored, new_group_id="rg-same")

        incoming = _make_record(external_record_group_id="ext-rg-same")
        incoming.external_revision_id = "rev-1"
        incoming.indexing_status = ProgressStatus.COMPLETED.value

        await proc.on_new_records([(incoming, [])])

        assert _membership_events(proc) == []

    @pytest.mark.asyncio
    async def test_a_move_refreshes_even_when_the_content_also_changed(self):
        """Gating this on "revision unchanged" looked like a way to skip work a
        reindex would redo, but the paths that drop the indexing publish
        (AUTO_INDEX_OFF, metadata-only) also change the revision — so the guard
        removed the refresh exactly where nothing else recomputes membership.
        A duplicate refresh is idempotent; a missing one is silent."""
        stored = _stored("rg-old", revision="rev-1")
        proc, _ = self._proc_for_move(stored)

        incoming = _make_record(external_record_group_id="ext-rg-new")
        incoming.external_revision_id = "rev-2"

        await proc.on_new_records([(incoming, [])])

        assert [e["payload"]["virtualRecordId"] for e in _membership_events(proc)] == ["vr-1"]

    @pytest.mark.asyncio
    async def test_auto_index_off_content_update_still_refreshes_after_commit(self):
        """This branch returns without publishing updateRecord, so it is the
        one path where a missed membership refresh is never repaired. The
        publish must also land *outside* the transaction."""
        stored = _stored("rg-old", revision="rev-1")
        stored.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
        proc, tx_store = self._proc_for_move(stored)

        incoming = _make_record(external_record_group_id="ext-rg-new")
        incoming.external_revision_id = "rev-2"
        incoming.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value

        await proc.on_record_content_update(incoming)

        events = _membership_events(proc)
        assert [e["payload"]["virtualRecordId"] for e in events] == ["vr-1"]
        # No updateRecord: the AUTO_INDEX_OFF branch still returns early.
        sent = [c.args[1] for c in proc.messaging_producer.send_message.await_args_list]
        assert not any(m.get("eventType") == "updateRecord" for m in sent)

    @pytest.mark.asyncio
    async def test_a_brand_new_record_publishes_nothing(self):
        """No existing record means no points to refresh."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        group = MagicMock()
        group.id = "rg-new"
        tx_store.get_record_group_by_external_id = AsyncMock(return_value=group)

        await proc.on_new_records([(_make_record(external_record_group_id="ext-rg"), [])])

        assert _membership_events(proc) == []

    @pytest.mark.asyncio
    async def test_a_moved_record_with_no_vrid_publishes_nothing(self):
        """Membership is written per VRID; without one there is nothing to key."""
        stored = _stored("rg-old", virtual_record_id=None)
        proc, _ = self._proc_for_move(stored)

        incoming = _make_record(external_record_group_id="ext-rg-new")
        incoming.external_revision_id = "rev-1"
        incoming.indexing_status = ProgressStatus.COMPLETED.value

        await proc.on_new_records([(incoming, [])])

        assert _membership_events(proc) == []

    @pytest.mark.asyncio
    async def test_metadata_update_that_moved_the_group_refreshes(self):
        """This path preserves the indexing lifecycle and publishes no indexing
        event, so nothing downstream would ever recompute membership for it."""
        stored = _stored("rg-old")
        proc, _ = self._proc_for_move(stored)

        incoming = _make_record(external_record_group_id="ext-rg-new")
        incoming.external_revision_id = "rev-1"

        await proc.on_record_metadata_update(incoming)

        events = _membership_events(proc)
        assert [e["payload"]["virtualRecordId"] for e in events] == ["vr-1"]

    @pytest.mark.asyncio
    async def test_an_indexed_standalone_record_joining_a_group_refreshes(self) -> None:
        """A Drive item a grantee stored with no group, later filed under its shared
        drive: its chunks were written without the drive, so they need it now."""
        stored = _stored(None)
        proc, _ = self._proc_for_move(stored, new_group_id="rg-drive")

        incoming = _make_record(external_record_group_id="sd-1")
        incoming.external_revision_id = "rev-1"

        await proc.on_record_metadata_update(incoming)

        assert [e["payload"]["virtualRecordId"] for e in _membership_events(proc)] == ["vr-1"]

    @pytest.mark.asyncio
    async def test_a_standalone_record_not_indexed_yet_publishes_nothing(self) -> None:
        stored = _stored(None, virtual_record_id=None)
        proc, _ = self._proc_for_move(stored, new_group_id="rg-drive")

        incoming = _make_record(external_record_group_id="sd-1")
        incoming.external_revision_id = "rev-1"

        await proc.on_record_metadata_update(incoming)

        assert _membership_events(proc) == []

    @pytest.mark.asyncio
    async def test_joining_from_no_group_leaves_no_old_group(self) -> None:
        proc, tx_store = _make_processor(), _make_tx_store()
        record = _make_record()
        record.id = "rec-1"

        moved = await proc._link_record_to_group(record, "rg-drive", tx_store, _stored(None))

        assert moved is True
        assert tx_store.link_record_to_group.await_args.kwargs["leaving_group_id"] is None

    @pytest.mark.asyncio
    async def test_a_first_link_with_no_stored_record_is_not_a_move(self) -> None:
        proc, tx_store = _make_processor(), _make_tx_store()
        record = _make_record()
        record.id = "rec-1"

        assert await proc._link_record_to_group(record, "rg-new", tx_store, None) is False

    @pytest.mark.asyncio
    async def test_nothing_is_published_when_the_transaction_fails(self):
        """An event published for a rolled-back move would recompute the *old*
        membership and write it back, which looks like a successful refresh."""
        stored = _stored("rg-old")
        proc, tx_store = self._proc_for_move(stored)
        tx_store.batch_upsert_records = AsyncMock(side_effect=RuntimeError("boom"))

        with pytest.raises(RuntimeError):
            await proc.on_new_records([(_make_record(external_record_group_id="ext-rg-new"), [])])

        assert _membership_events(proc) == []


class TestOrphansKeepTheirOwnAcl:
    """A deleted record's children are re-pointed at their record group.
    Only a child that inherited from the deleted parent may inherit from
    the group: one with its own ACL would gain the group's readers."""

    @staticmethod
    def _child(child_id: str) -> MagicMock:
        child = MagicMock()
        child.id = child_id
        child.record_group_id = "rg-1"
        return child

    @pytest.mark.asyncio
    async def test_collect_reports_which_children_inherited(self) -> None:
        proc, tx_store = _make_processor(), _make_tx_store()
        tx_store.get_records_by_parent = AsyncMock(
            return_value=[self._child("inheriting"), self._child("own-acl")],
        )
        tx_store.get_edge = AsyncMock(
            side_effect=lambda from_id, *_a, **_k: {"_from": from_id} if from_id == "inheriting" else None,
        )
        tx_store.batch_update_nodes = AsyncMock()
        tx_store.delete_inherit_permissions_relation_record = AsyncMock()

        orphans = await proc._collect_orphans(
            tx_store, {"connectorId": "conn-1", "externalRecordId": "ext-parent"}, "parent-1",
        )

        assert {o["record_id"]: o["inherits"] for o in orphans} == {"inheriting": True, "own-acl": False}

    @pytest.mark.asyncio
    async def test_only_an_inheriting_orphan_inherits_from_the_group(self) -> None:
        proc, tx_store = _make_processor(), _make_tx_store()

        await proc._reparent_orphans(tx_store, [
            {"record_id": "inheriting", "record_group_id": "rg-1", "inherits": True},
            {"record_id": "own-acl", "record_group_id": "rg-1", "inherits": False},
        ], "conn-1")

        tx_store.create_inherit_permissions_relation_record_group.assert_awaited_once_with("inheriting", "rg-1")

    @pytest.mark.asyncio
    async def test_no_orphan_inherits_while_the_connector_may_not_copy_access(self) -> None:
        """No other write gives a record an inherit edge then: it is re-filed, and gains no readers."""
        proc, tx_store = _make_processor(), _make_tx_store()
        proc._unlicensed = AsyncMock(return_value=True)

        await proc._reparent_orphans(
            tx_store, [{"record_id": "inheriting", "record_group_id": "rg-1", "inherits": True}], "conn-1",
        )

        proc._unlicensed.assert_awaited_once_with("conn-1", tx_store=tx_store)
        tx_store.create_inherit_permissions_relation_record_group.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("parent", "parent_inherits", "kept"), [
        ({}, True, True),                               # whoever reads the group read the parent, and so the child
        ({}, False, False),                             # the parent had its own readers only
        ({"accessRule": "RESTRICTED"}, True, False),    # the group's readers did not all read the parent
        ({"accessRule": "UNKNOWN"}, True, False),
        ({"isPlaceholder": True}, True, False),
        ({"recordGroupId": "rg-2"}, True, False),       # filed in another group than the child
    ])
    @pytest.mark.parametrize("path", ["single", "cascade", "detached"])
    async def test_a_child_keeps_inheriting_while_unlicensed_only_where_nobody_gains(
        self, path: str, parent: dict, parent_inherits: bool, kept: bool,
    ) -> None:
        proc, tx_store = _make_processor(), _make_tx_store()
        proc._unlicensed = AsyncMock(return_value=True)
        doc = {"id": "parent-1", "connectorId": "conn-1", "externalRecordId": "ext-parent", "recordGroupId": "rg-1", **parent}
        child_doc = {"connectorId": "conn-1", "externalParentId": "ext-parent", "recordGroupId": "rg-1"}
        tx_store.get_record_by_key = AsyncMock(side_effect=lambda key, **_k: doc if key == "parent-1" else child_doc)
        tx_store.get_records_by_parent = AsyncMock(return_value=[self._child("child-1")])
        stored = MagicMock(parent_external_record_id=None, record_group_id=doc["recordGroupId"], is_placeholder=False)
        stored.id = "parent-1"
        tx_store.get_record_by_external_id = AsyncMock(return_value=stored)
        tx_store.batch_update_nodes = AsyncMock(return_value=True)
        tx_store.delete_inherit_permissions_relation_record = AsyncMock()
        edges = {("child-1", "parent-1")} | ({("parent-1", doc["recordGroupId"])} if parent_inherits else set())
        tx_store.get_edge = AsyncMock(side_effect=lambda f, _fc, t, *_a, **_k: {"_from": f} if (f, t) in edges else None)

        if path == "single":
            orphans = await proc._collect_orphans(tx_store, doc, "parent-1")
            await proc._reparent_orphans(tx_store, orphans, "conn-1")
        elif path == "cascade":
            root_of_child, above_root = {"child-1": "parent-1"}, {"parent-1": None}
            from_above = await proc._roots_with_access_from_above(tx_store, "conn-1", above_root)
            await proc._reparent_orphans(tx_store, proc._with_surviving_parents(
                [{"record_id": "child-1", "record_group_id": "rg-1", "inherits": True}], root_of_child, above_root, {"parent-1"}, from_above,
            ), "conn-1")
        else:
            proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
            await proc.on_records_detached_from_parent(["child-1"])

        inherits = tx_store.create_inherit_permissions_relation_record_group
        assert [c.args for c in inherits.await_args_list] == ([("child-1", "rg-1")] if kept else [])

    @pytest.mark.asyncio
    @pytest.mark.parametrize("unread", ["child edge", "parent edge", "parent"])
    @pytest.mark.parametrize("path", ["single", "cascade", "detached"])
    async def test_a_read_that_fails_stops_the_delete_before_the_child_is_filed_without_its_readers(
        self, path: str, unread: str,
    ) -> None:
        """As the stores answer a failed read: it raises when asked to, and otherwise reads as nothing there."""
        proc, tx_store = _make_processor(), _make_tx_store()
        proc._unlicensed = AsyncMock(return_value=True)
        docs = {
            "parent-1": {"id": "parent-1", "connectorId": "conn-1", "externalRecordId": "ext-parent", "recordGroupId": "rg-1"},
            "child-1": {"connectorId": "conn-1", "externalParentId": "ext-parent", "recordGroupId": "rg-1"},
        }

        def failed(raise_on_error: bool) -> None:
            if raise_on_error:
                raise ConnectionError("the graph did not answer")

        def edge(from_id: str, *_a: object, raise_on_error: bool = False) -> dict | None:
            if {"child-1": "child edge", "parent-1": "parent edge"}[from_id] == unread:
                return failed(raise_on_error)
            return {"_from": from_id}

        def document(key: str, *, raise_on_error: bool = False) -> dict | None:
            return failed(raise_on_error) if key == "parent-1" and unread == "parent" else docs[key]

        tx_store.get_edge = AsyncMock(side_effect=edge)
        tx_store.get_record_by_key = AsyncMock(side_effect=document)
        tx_store.get_records_by_parent = AsyncMock(return_value=[self._child("child-1")])
        stored = MagicMock(parent_external_record_id=None, record_group_id="rg-1", is_placeholder=False)
        stored.id = "parent-1"
        tx_store.get_record_by_external_id = AsyncMock(return_value=stored)
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        async def run() -> None:
            if path == "single":
                await proc._collect_orphans(tx_store, docs["parent-1"], "parent-1")
            elif path == "cascade":
                _, above_root = await proc._records_above_survivors(tx_store, ["parent-1"], "conn-1")
                await proc._roots_with_access_from_above(tx_store, "conn-1", above_root)
            else:
                await proc.on_records_detached_from_parent(["child-1"])

        # The single delete is given the parent's document, and a cascade cuts no child itself.
        if (path, unread) in {("single", "parent"), ("cascade", "child edge")}:
            await run()
            return
        with pytest.raises(ConnectionError):
            await run()
        tx_store.create_inherit_permissions_relation_record_group.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", ["single", "cascade", "reparent", "detached", "attached"])
    async def test_whether_access_is_copied_is_read_on_the_open_transaction(self, path: str) -> None:
        """A read beside it would hold a second connection while the first waits."""
        proc, tx_store = _make_processor(), _make_tx_store()
        proc._reads_licence = True
        proc.config_service.get_config = AsyncMock(return_value={"allowed": False})
        beside = proc.data_store_provider.graph_provider.get_document = AsyncMock()
        apps = {"conn-1": {"id": "conn-1", "scope": "team", "type": "SLACK WORKSPACE"}}
        tx_store.get_nodes_by_field_in = AsyncMock(side_effect=lambda _c, _f, keys, **_k: [apps[k] for k in keys])
        doc = {"id": "parent-1", "connectorId": "conn-1", "externalRecordId": "ext-parent", "recordGroupId": "rg-1",
               "externalParentId": "ext-parent"}
        tx_store.get_record_by_key = AsyncMock(return_value=doc)
        tx_store.get_records_by_parent = AsyncMock(return_value=[self._child("child-1")])
        stored = MagicMock(parent_external_record_id=None, record_group_id="rg-1", is_placeholder=False)
        stored.id = "parent-1"
        tx_store.get_record_by_external_id = AsyncMock(return_value=stored)
        tx_store.link_record_to_group = AsyncMock(return_value=1)
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        if path == "single":
            await proc._collect_orphans(tx_store, doc, "parent-1")
        elif path == "cascade":
            await proc._roots_with_access_from_above(tx_store, "conn-1", {"parent-1": None})
        elif path == "reparent":
            await proc._reparent_orphans(
                tx_store, [{"record_id": "child-1", "record_group_id": "rg-1", "inherits": True}], "conn-1")
        elif path == "detached":
            await proc.on_records_detached_from_parent(["child-1"])
        else:
            await proc.on_records_attached_to_parent("parent-1", ["child-1"])

        tx_store.get_nodes_by_field_in.assert_awaited_once_with(
            CollectionNames.APPS.value, "_key", ["conn-1"], raise_on_error=True)
        beside.assert_not_awaited()

    def test_a_child_inherits_past_several_deleted_parents_only_when_each_added_nothing(self) -> None:
        above = MagicMock()
        above.id = "b"
        orphan = {"record_id": "c", "record_group_id": "rg-1", "inherits": True}
        for from_above, passed in (({"a": "rg-1", "b": "rg-1"}, True), ({"a": "rg-1"}, False), ({"b": "rg-1"}, False), ({}, False)):
            placed = DataSourceEntitiesProcessor._with_surviving_parents(
                [orphan], {"c": "a"}, {"a": above, "b": None}, {"a", "b"}, from_above)
            assert placed[0]["access_from_above"] is passed, from_above


class TestCascadeDeleteWriteConflict:
    """An Arango write-write conflict (the indexing update right after an upload)
    runs the rolled-back delete again; any other error is a failed result, never an
    exception, so a connector sync goes on."""

    CONFLICT = 'Query failed (status=409): {"errorMessage":"AQL: write-write conflict","errorNum":1200}'

    @pytest.mark.asyncio
    async def test_a_conflict_is_run_again(self) -> None:
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.delete_records_recursive = AsyncMock(side_effect=[
            RuntimeError(self.CONFLICT),
            {"success": True, "successfully_deleted": 1, "reparented": [], "eventData": None},
        ])
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        result = await proc.on_records_deleted_cascade(["r1"], "kb-1")

        assert result["success"] is True
        assert tx_store.delete_records_recursive.await_count == 2

    @pytest.mark.asyncio
    async def test_another_error_is_a_failed_result(self) -> None:
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.delete_records_recursive = AsyncMock(side_effect=RuntimeError("disk full"))
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        result = await proc.on_records_deleted_cascade(["r1"], "kb-1")

        assert result["success"] is False and "disk full" in result["reason"]
        assert tx_store.delete_records_recursive.await_count == 1


# ===========================================================================
# A batch asks once for a group or user it meets again
# ===========================================================================


class TestBatchLookups:
    @pytest.mark.asyncio
    async def test_a_repeated_lookup_is_answered_from_the_first(self) -> None:
        from app.connectors.core.base.data_processor.data_source_entities_processor import (
            _BatchLookups,
        )

        store = _make_tx_store()
        group = MagicMock(id="rg-1")
        store.get_record_group_by_external_id = AsyncMock(return_value=group)
        store.get_user_by_email = AsyncMock(side_effect=lambda email: MagicMock(id=f"id-of-{email}"))
        lookups = _BatchLookups(store)

        for _ in range(5):
            assert await lookups.get_record_group_by_external_id(connector_id="c", external_id="P1") is group
        assert (await lookups.get_user_by_email("a@x.com")).id == "id-of-a@x.com"
        assert (await lookups.get_user_by_email("a@x.com")).id == "id-of-a@x.com"
        assert (await lookups.get_user_by_email("b@x.com")).id == "id-of-b@x.com"

        assert store.get_record_group_by_external_id.await_count == 1
        assert store.get_user_by_email.await_count == 2

    @pytest.mark.asyncio
    async def test_a_miss_is_asked_again(self) -> None:
        # A missing record group is created as a stub right after the miss; the
        # next record of the batch has to find it.
        from app.connectors.core.base.data_processor.data_source_entities_processor import (
            _BatchLookups,
        )

        store = _make_tx_store()
        created = MagicMock(id="rg-stub")
        store.get_record_group_by_external_id = AsyncMock(side_effect=[None, created, AssertionError("kept")])
        lookups = _BatchLookups(store)

        assert await lookups.get_record_group_by_external_id(connector_id="c", external_id="P1") is None
        assert await lookups.get_record_group_by_external_id(connector_id="c", external_id="P1") is created
        assert await lookups.get_record_group_by_external_id(connector_id="c", external_id="P1") is created

    @pytest.mark.asyncio
    async def test_a_member_looked_up_by_source_id_is_asked_once_found_or_not(self) -> None:
        # No user is written inside on_new_records, so a miss stays a miss for the batch.
        from app.connectors.core.base.data_processor.data_source_entities_processor import (
            _BatchLookups,
        )

        store = _make_tx_store()
        member = MagicMock(id="u-1")
        store.get_user_by_source_id = AsyncMock(side_effect=lambda source_id, *_a, **_k: member if source_id == "s-1" else None)
        lookups = _BatchLookups(store)

        for _ in range(3):
            assert await lookups.get_user_by_source_id("s-1", "c", raise_on_error=True) is member
            assert await lookups.get_user_by_source_id("s-2", "c", raise_on_error=True) is None

        assert store.get_user_by_source_id.await_count == 2

    @pytest.mark.asyncio
    async def test_a_person_is_kept_once_found_and_asked_again_while_missing(self) -> None:
        # A missing person is created right after the miss; the next record has to find it.
        from app.connectors.core.base.data_processor.data_source_entities_processor import (
            _BatchLookups,
        )

        store = _make_tx_store()
        person = MagicMock(id="p-1")
        store.get_person_by_source_key = AsyncMock(side_effect=[None, person, AssertionError("kept")])
        store.get_person_by_email = AsyncMock(side_effect=[person, AssertionError("kept")])
        lookups = _BatchLookups(store)

        assert await lookups.get_person_by_source_key("c:s-1", "org") is None
        assert await lookups.get_person_by_source_key("c:s-1", "org") is person
        assert await lookups.get_person_by_source_key("c:s-1", "org") is person
        assert await lookups.get_person_by_email("a@x.com", "org", raise_on_error=True) is person
        assert await lookups.get_person_by_email("a@x.com", "org", raise_on_error=True) is person

    @staticmethod
    def _prefetched(stored_external: dict, stored_keys: list[str]):  # noqa: ANN205
        from app.connectors.core.base.data_processor.data_source_entities_processor import (
            _BatchLookups,
        )

        store = _make_tx_store()
        store.get_records_by_external_ids = AsyncMock(return_value=stored_external)
        store.get_nodes_by_field_in = AsyncMock(return_value=[{"_key": k} for k in stored_keys])
        store.get_record_by_external_id = AsyncMock(return_value=MagicMock(id="from-store"))
        store.get_record_by_key = AsyncMock(return_value={"_key": "from-store"})
        return store, _BatchLookups(store)

    @staticmethod
    def _rec(key: str, external_id: str) -> MagicMock:
        return MagicMock(id=key, connector_id="c", external_record_id=external_id)

    @pytest.mark.asyncio
    async def test_a_record_the_batch_read_as_missing_is_not_looked_up_again(self) -> None:
        store, lookups = self._prefetched({"x1": MagicMock(id="k1")}, ["k1"])
        await lookups.prefetch_records([self._rec("k1", "x1"), self._rec("k2", "x2")])

        store.get_records_by_external_ids.assert_awaited_once_with("c", ["x1", "x2"])
        assert await lookups.get_record_by_external_id(connector_id="c", external_id="x2") is None
        assert await lookups.get_record_by_key("k2", raise_on_error=True) is None
        # A stored one is still read from the store, at the visibility the caller asks.
        assert (await lookups.get_record_by_external_id(connector_id="c", external_id="x1")).id == "from-store"
        assert await lookups.get_record_by_key("k1", raise_on_error=True) == {"_key": "from-store"}
        assert store.get_record_by_external_id.await_count == 1
        assert store.get_record_by_key.await_count == 1

    @pytest.mark.asyncio
    async def test_upserting_a_missing_record_makes_it_looked_up_again(self) -> None:
        store, lookups = self._prefetched({}, [])
        await lookups.prefetch_records([self._rec("k1", "x1"), self._rec("k2", "x2")])

        await lookups.batch_upsert_records([self._rec("k1", "x1")])

        assert (await lookups.get_record_by_external_id("c", "x1")).id == "from-store"
        assert await lookups.get_record_by_key("k1") == {"_key": "from-store"}
        assert await lookups.get_record_by_external_id("c", "x2") is None   # still missing

    @pytest.mark.asyncio
    async def test_edge_writes_keep_the_misses_and_any_other_write_forgets_them(self) -> None:
        store, lookups = self._prefetched({}, [])
        await lookups.prefetch_records([self._rec("k1", "x1")])

        await lookups.batch_create_edges([], collection="permission")
        assert await lookups.get_record_by_external_id("c", "x1") is None

        # A write that may store records without naming them (here a generic node upsert).
        await lookups.batch_upsert_nodes([{"id": "k1", "externalRecordId": "x1"}], "records")
        assert (await lookups.get_record_by_external_id("c", "x1")).id == "from-store"
        assert await lookups.get_record_by_key("k1") == {"_key": "from-store"}

    @pytest.mark.asyncio
    async def test_record_lookups_and_writes_go_to_the_store_every_time(self) -> None:
        from app.connectors.core.base.data_processor.data_source_entities_processor import (
            _BatchLookups,
        )

        store = _make_tx_store()
        store.get_record_by_external_id = AsyncMock(return_value=MagicMock(id="r"))
        lookups = _BatchLookups(store)

        await lookups.get_record_by_external_id(connector_id="c", external_id="1")
        await lookups.get_record_by_external_id(connector_id="c", external_id="1")
        await lookups.batch_upsert_records(["r"])

        assert store.get_record_by_external_id.await_count == 2
        store.batch_upsert_records.assert_awaited_once_with(["r"])

    @pytest.mark.asyncio
    async def test_on_new_records_asks_once_for_the_group_its_records_share(self) -> None:
        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        tx_store.get_record_by_external_id = AsyncMock(return_value=None)
        tx_store.get_record_group_by_external_id = AsyncMock(return_value=MagicMock(id="rg-1"))

        batch = []
        for i in range(4):
            record = _make_record()
            record.id = f"rec-{i}"
            record.external_record_id = f"ext-{i}"
            record.external_record_group_id = "P1"
            record.is_internal = True
            batch.append((record, []))
        await proc.on_new_records(batch)

        assert tx_store.get_record_group_by_external_id.await_count == 1
        assert tx_store.link_record_to_group.await_count == 4


class TestHeldEntityRelationWrites:
    """Where a failed write fails the transaction, a slice's entity-relations replaces go to the store as one."""

    @staticmethod
    def _lookups(defers: bool = True):  # noqa: ANN205
        from app.connectors.core.base.data_processor.data_source_entities_processor import (
            _BatchLookups,
        )

        store = _make_tx_store()
        store.graph_provider = MagicMock(defers_writes=defers)
        store.replace_record_entity_relations = AsyncMock()
        store.replace_records_entity_relations = AsyncMock()
        store.get_person_by_source_key = AsyncMock(return_value=None)
        store.get_record_people = AsyncMock(return_value=[])
        return store, _BatchLookups(store)

    @pytest.mark.asyncio
    async def test_replaces_of_one_shape_are_sent_together_at_the_flush(self) -> None:
        store, lookups = self._lookups()
        await lookups.replace_record_entity_relations("r1", ["users", "person"], "INFERRED", [{"e": 1}], keep_edge_types=["X"])
        await lookups.get_person_by_source_key("c:s", "org")       # cannot see the held edges: nothing is sent
        await lookups.replace_record_entity_relations("r2", ["users", "person"], "INFERRED", [], keep_edge_types=["X"])
        store.replace_records_entity_relations.assert_not_awaited()

        await lookups.flush()
        await lookups.flush()

        store.replace_records_entity_relations.assert_awaited_once_with(
            {"r1": [{"e": 1}], "r2": []}, ["users", "person"], "INFERRED", keep_edge_types=frozenset({"X"}),
        )
        store.replace_record_entity_relations.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_call_that_may_see_them_sends_the_held_writes_first(self) -> None:
        store, lookups = self._lookups()
        order: list[str] = []
        store.replace_records_entity_relations.side_effect = lambda *a, **k: order.append("flush")
        store.get_record_people.side_effect = lambda *a, **k: order.append("read")
        await lookups.replace_record_entity_relations("r1", ["users"], "INFERRED", [])

        await lookups.get_record_people("r1", "org")

        assert order == ["flush", "read"]

    @pytest.mark.asyncio
    async def test_a_second_replace_of_a_record_or_another_shape_sends_the_first(self) -> None:
        store, lookups = self._lookups()
        await lookups.replace_record_entity_relations("r1", ["users"], "INFERRED", [{"e": 1}])
        await lookups.replace_record_entity_relations("r1", ["users"], "INFERRED", [{"e": 2}])
        await lookups.replace_record_entity_relations("r2", ["users"], "EXTRACTED", [])
        await lookups.flush()

        sent = [c.args[0] for c in store.replace_records_entity_relations.await_args_list]
        assert sent == [{"r1": [{"e": 1}]}, {"r1": [{"e": 2}]}, {"r2": []}]

    @pytest.mark.asyncio
    async def test_a_store_that_retries_one_record_gets_each_replace_at_once(self) -> None:
        store, lookups = self._lookups(defers=False)
        await lookups.replace_record_entity_relations("r1", ["users"], "INFERRED", [], keep_edge_types=["X"])

        store.replace_record_entity_relations.assert_awaited_once_with("r1", ["users"], "INFERRED", [], keep_edge_types=["X"])
        await lookups.flush()
        store.replace_records_entity_relations.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_record_to_record_edges_are_sent_per_collection_at_the_flush(self) -> None:
        store, lookups = self._lookups()
        store.batch_create_edges = AsyncMock(return_value=True)
        await lookups.create_record_relation("p1", "c1", "PARENT_CHILD")
        await lookups.create_inherit_permissions_relation_record("c1", "p1")
        await lookups.link_record_to_group("c1", "g1", inherit=False)      # touches no held edge: nothing is sent
        await lookups.create_record_relation("p1", "c2", "ATTACHMENT")
        store.batch_create_edges.assert_not_awaited()

        await lookups.flush()

        sent = {c.kwargs["collection"]: c.args[0] for c in store.batch_create_edges.await_args_list}
        assert [(e["from_id"], e["to_id"], e["relationshipType"]) for e in sent["nodeRelations"]] == [
            ("p1", "c1", "PARENT_CHILD"), ("p1", "c2", "ATTACHMENT")]
        assert [(e["from_id"], e["to_id"]) for e in sent["inheritPermissions"]] == [("c1", "p1")]
        store.create_record_relation.assert_not_awaited()
        store.create_inherit_permissions_relation_record.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_removing_an_inherit_edge_sends_the_held_one_first(self) -> None:
        store, lookups = self._lookups()
        order: list[str] = []
        store.batch_create_edges = AsyncMock(side_effect=lambda *a, **k: order.append("create"))
        store.delete_inherit_permissions_relation_record = AsyncMock(side_effect=lambda *a, **k: order.append("delete"))
        await lookups.create_inherit_permissions_relation_record("c1", "p1")

        await lookups.delete_inherit_permissions_relation_record("c1", "p1")

        assert order == ["create", "delete"]

    @pytest.mark.asyncio
    async def test_a_store_that_retries_one_record_gets_each_edge_at_once(self) -> None:
        store, lookups = self._lookups(defers=False)
        await lookups.create_record_relation("p1", "c1", "PARENT_CHILD")
        await lookups.create_inherit_permissions_relation_record("c1", "p1")
        store.create_record_relation.assert_awaited_once_with("p1", "c1", "PARENT_CHILD")
        store.create_inherit_permissions_relation_record.assert_awaited_once_with("c1", "p1")

    @pytest.mark.asyncio
    async def test_a_moved_record_path_is_built_after_its_held_parent_edge(self) -> None:
        """The new storage path walks the stored parent edges: the edge to the new parent goes to the store first."""
        store, lookups = self._lookups()
        order: list[str] = []
        store.batch_create_edges = AsyncMock(side_effect=lambda *a, **k: order.append("edges"))
        await lookups.create_record_relation("new-parent", "rec1", "PARENT_CHILD")
        proc = _make_processor()
        cleanup = AsyncMock()
        cleanup.build_record_path = AsyncMock(side_effect=lambda *a, **k: order.append("path") or "records/c/new-parent/a.txt")
        proc._get_storage_cleanup = MagicMock(return_value=cleanup)
        existing = _make_record(id="rec1", record_name="a.txt")
        existing.parent_external_record_id = "old-parent"
        record = _make_record(id="rec1", record_name="a.txt")
        record.parent_external_record_id = "new-parent"

        await proc._handle_updated_record(record, existing, lookups, old_path="records/c/old-parent/a.txt")

        assert order[:2] == ["edges", "path"]

    @pytest.mark.asyncio
    async def test_a_held_replace_still_refuses_what_the_store_refuses(self) -> None:
        _store, lookups = self._lookups()
        with pytest.raises(ValueError):
            await lookups.replace_record_entity_relations("r1", [], "INFERRED", [])


class TestStaleGroupEdgesOfARecordWithANewExternalId:
    @pytest.mark.asyncio
    async def test_a_record_not_found_by_external_id_still_gets_the_removals(self) -> None:
        """S3, GCS, Azure Blob and Files and network shares keep a record's id
        across a move and give it a new external id: the record is stored and
        can hold the edges of where it was."""
        proc = _make_processor()
        tx_store = _make_tx_store()
        tx_store.get_record_by_external_id = AsyncMock(return_value=None)
        tx_store.get_record_group_by_external_id = AsyncMock(return_value=MagicMock(id="rg-1"))
        record = _make_record(
            external_record_id="bucket/folder/moved.txt", external_record_group_id="bucket",
            parent_external_record_id="bucket/folder", inherit_permissions=False,
        )
        record.id = "rec-1"
        tx_store.get_record_by_key = AsyncMock(return_value=record.model_copy())
        _expand_group_writes(tx_store)

        await proc._process_record(record, [], tx_store)

        tx_store.delete_inherit_permissions_relation_record_group.assert_awaited_once_with("rec-1", "rg-1")
        tx_store.delete_edge.assert_awaited_once_with(
            "rg-1", CollectionNames.RECORD_GROUPS.value, "rec-1", CollectionNames.RECORDS.value,
            CollectionNames.NODE_RELATIONS.value,
        )


class TestRecordBatchTransactions:
    @pytest.mark.asyncio
    async def test_records_are_written_in_real_transactions_of_bounded_size(self) -> None:
        from app.connectors.core.base.data_processor import (
            data_source_entities_processor as module,
        )

        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        seen: list[str] = []

        async def process(record, permissions, store, moved, **kwargs) -> tuple:
            seen.append(record.external_record_id)
            return None, []

        proc._process_record = process
        batch = []
        for i in range(2 * module._RECORDS_PER_TRANSACTION + 5):
            record = _make_record()
            record.external_record_id = f"ext-{i}"
            batch.append((record, []))

        await proc.on_new_records(batch)

        calls = proc.data_store_provider.transaction.call_args_list
        assert len(calls) == 3
        assert all(c.kwargs == {"explicit": True} for c in calls)
        assert seen == [f"ext-{i}" for i in range(len(batch))]

    @pytest.mark.asyncio
    async def test_blobs_of_committed_slices_move_when_a_later_slice_fails(self) -> None:
        """A re-run finds the committed records already renamed and computes no
        move for them, so their blobs have to follow them now. The failed
        slice rolled back and moves nothing."""
        from app.connectors.core.base.data_processor import (
            data_source_entities_processor as module,
        )

        proc = _make_processor()
        tx_store = _make_tx_store()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        proc._snapshot_old_paths = AsyncMock(return_value={})
        proc._flush_pending_blob_moves = AsyncMock()
        size = module._RECORDS_PER_TRANSACTION

        async def process(record, permissions, store, moved, **kwargs) -> tuple:
            index = int(record.external_record_id)
            if index == size + 1:
                raise RuntimeError("boom")
            return None, [("org-1", f"old/{index}", f"new/{index}", None)]

        proc._process_record = process
        batch = []
        for i in range(size + 5):
            record = _make_record()
            record.external_record_id = str(i)
            batch.append((record, []))

        with pytest.raises(RuntimeError):
            await proc.on_new_records(batch)

        proc._flush_pending_blob_moves.assert_awaited_once()
        flushed = proc._flush_pending_blob_moves.await_args.args[0]
        assert [move[1] for move in flushed] == [f"old/{i}" for i in range(size)]

    @staticmethod
    def _two_slices(process) -> tuple:
        """A processor whose batch is one full slice and five records of a second."""
        from app.connectors.core.base.data_processor import (
            data_source_entities_processor as module,
        )

        proc = _make_processor()
        proc.data_store_provider.transaction.return_value = _make_ctx(_make_tx_store())
        proc._snapshot_old_paths = AsyncMock(return_value={})
        proc._flush_pending_blob_moves = AsyncMock()
        size = module._RECORDS_PER_TRANSACTION

        async def process_record(record, permissions, store, moved, **kwargs) -> tuple:
            index = int(record.external_record_id)
            record.id = f"rec-{index}"
            record.indexing_status = ProgressStatus.NOT_STARTED.value  # a save that asks for indexing
            return await process(record, index, size, moved)

        proc._process_record = process_record
        batch = []
        for i in range(size + 5):
            record = _make_record()
            record.external_record_id = str(i)
            batch.append((record, []))
        return proc, batch, size

    @pytest.mark.asyncio
    async def test_events_and_refreshes_of_committed_slices_are_sent_when_a_later_slice_fails(self) -> None:
        """A re-run finds the committed records unchanged and sends no membership
        refresh for them. The failed slice rolled back and publishes nothing."""
        async def process(record, index, size, moved) -> tuple:
            if index == size + 1:
                raise RuntimeError("boom")
            moved.append((f"vr-{index}", "conn-1"))
            return record, []

        proc, batch, size = self._two_slices(process)

        with pytest.raises(RuntimeError):
            await proc.on_new_records(batch)

        new_records = [
            key
            for call in proc.messaging_producer.send_messages.await_args_list
            for key, message in call.args[1]
            if message["eventType"] == "newRecord"
        ]
        assert new_records == [f"rec-{i}" for i in range(size)]
        assert [e["payload"]["virtualRecordId"] for e in _membership_events(proc)] == [
            f"vr-{i}" for i in range(size)
        ]

    @pytest.mark.asyncio
    async def test_blobs_of_committed_slices_move_when_a_later_slice_is_cancelled(self) -> None:
        """asyncio.CancelledError is not an Exception: the record-processing
        timeout must not leave the committed records' blobs behind."""
        import asyncio

        async def process(record, index, size, moved) -> tuple:
            if index == size + 1:
                raise asyncio.CancelledError
            return None, [("org-1", f"old/{index}", f"new/{index}", None)]

        proc, batch, size = self._two_slices(process)

        with pytest.raises(asyncio.CancelledError):
            await proc.on_new_records(batch)

        proc._flush_pending_blob_moves.assert_awaited_once()
        flushed = proc._flush_pending_blob_moves.await_args.args[0]
        assert [move[1] for move in flushed] == [f"old/{i}" for i in range(size)]

    @pytest.mark.asyncio
    async def test_a_slice_reads_its_old_paths_after_the_slice_before_moved_its_blobs(self) -> None:
        """Read for the whole batch up front, the old path of a record in a
        folder that an earlier slice renamed would name where its blob no
        longer is."""
        async def process(record, index, size, moved) -> tuple:
            return None, [("org-1", f"old/{index}", f"new/{index}", None)]

        proc, batch, size = self._two_slices(process)
        order: list[tuple[str, int]] = []
        proc._snapshot_old_paths = AsyncMock(
            side_effect=lambda records, store: order.append(("old paths", len(records))) or {}
        )
        proc._flush_pending_blob_moves = AsyncMock(
            side_effect=lambda moves: order.append(("blobs moved", len(moves)))
        )

        await proc.on_new_records(batch)

        assert order == [("old paths", size), ("blobs moved", size), ("old paths", 5), ("blobs moved", 5)]


# ===========================================================================
# on_records_moved's post-transaction pending-move computation must also
# trigger on record_group_id changing alone (a record reassigned to a
# different space/project/drive), mirroring _handle_updated_record's
# group_changed branch -- this was the one trigger site not covered by
# TestGroupChangedTriggersMove, which only exercises _handle_updated_record.
# ===========================================================================


class TestOnRecordsMovedGroupChanged:
    pytestmark = pytest.mark.anyio

    async def test_group_change_alone_triggers_a_move(self) -> None:
        old_record = _make_old_record(record_id="rec-1", external_revision_id="sha-1")
        old_record.record_name = "same.txt"
        old_record.parent_external_record_id = "p1"
        old_record.record_group_id = "group-old"

        new_record = _make_code_record(record_id="fresh-uuid", external_revision_id="sha-1")
        new_record.record_name = "same.txt"
        new_record.parent_external_record_id = "p1"
        new_record.record_group_id = "group-new"

        tx_store = _make_tx_store()
        proc = _setup_proc_for_moved(tx_store, old_record=old_record)

        mock_cleanup = proc._get_storage_cleanup()
        mock_cleanup.build_record_path = AsyncMock(side_effect=[
            "records/conn-1/GroupOld/same.txt",  # old_path, captured pre-mutation
            "records/conn-1/GroupNew/same.txt",  # new_path, computed post-transaction
        ])

        await proc.on_records_moved([("/ns/-/blob/HEAD/same.txt", new_record, [])])

        mock_cleanup.move_record_tree.assert_awaited_once_with(
            "org-1", "records/conn-1/GroupOld/same.txt", "records/conn-1/GroupNew/same.txt"
        )

    async def test_a_move_to_a_group_that_is_not_stored_leaves_the_old_group(self) -> None:
        """No group to join (_handle_record_group returns None for an unstored,
        untyped group), but the old group's membership and access must go."""
        old_record = _make_old_record(record_id="rec-1", external_revision_id="sha-1")
        old_record.record_group_id = "group-old"
        new_record = _make_code_record(record_id="fresh-uuid", external_revision_id="sha-1")
        new_record.external_record_group_id = "ext-unstored"
        new_record.shared_with_me_record_group_ids = []

        tx_store = _make_tx_store()
        proc = _setup_proc_for_moved(tx_store, old_record=old_record)

        await proc.on_records_moved([("/ns/-/blob/HEAD/same.txt", new_record, [])])

        proc._link_record_to_group.assert_awaited_once()
        args = proc._link_record_to_group.await_args.args
        assert args[1] is None and args[3] is old_record

    async def test_same_group_name_and_parent_unchanged_computes_no_move(self) -> None:
        """Sanity counterpart: name, parent, and group all unchanged -> no
        move-tree call at all."""
        old_record = _make_old_record(record_id="rec-1", external_revision_id="sha-1")
        old_record.record_name = "same.txt"
        old_record.parent_external_record_id = "p1"
        old_record.record_group_id = "group-1"

        new_record = _make_code_record(record_id="fresh-uuid", external_revision_id="sha-1")
        new_record.record_name = "same.txt"
        new_record.parent_external_record_id = "p1"
        new_record.record_group_id = "group-1"

        tx_store = _make_tx_store()
        proc = _setup_proc_for_moved(tx_store, old_record=old_record)

        await proc.on_records_moved([("/ns/-/blob/HEAD/same.txt", new_record, [])])

        proc._get_storage_cleanup().move_record_tree.assert_not_awaited()


class TestOnRecordsMovedFlushBeforePublish:
    """_flush_pending_blob_moves must run before either Kafka publish loop in
    on_records_moved -- a downstream consumer reindexing off an updateRecord
    event must never see graph=new location while storage/Mongo still says
    old location."""

    pytestmark = pytest.mark.anyio

    async def test_flush_happens_before_kafka_publish(self) -> None:
        tx_store = _make_tx_store()
        old_record = _make_old_record(record_id="rec-abc", external_revision_id="sha-before")
        new_record = _make_code_record(
            record_id="fresh-uuid",
            external_revision_id="sha-after",  # different -> content changed -> fires updateRecord
        )
        proc = _setup_proc_for_moved(tx_store, old_record=old_record)

        call_order = []

        async def track_flush(*args, **kwargs):
            call_order.append("flush")

        async def track_publish(*args, **kwargs):
            call_order.append("publish")

        with patch.object(proc, "_flush_pending_blob_moves", side_effect=track_flush):
            proc.messaging_producer.send_messages = AsyncMock(side_effect=track_publish)
            await proc.on_records_moved([("/ns/-/blob/HEAD/src/a.py", new_record, [])])

        assert call_order[0] == "flush"
        assert "publish" in call_order


def _hierarchy_edges(tx_store) -> list[tuple[str, str]]:
    """(parent, child) of every hierarchy edge written through batch_create_edges."""
    return [
        (edge["from_id"], edge["to_id"])
        for call in tx_store.batch_create_edges.await_args_list
        if call.kwargs.get("collection") == CollectionNames.NODE_RELATIONS.value
        for edge in call.args[0]
    ]


def _group_to_record_edge(group_id: str, record_id: str) -> tuple:
    return (
        group_id, CollectionNames.RECORD_GROUPS.value,
        record_id, CollectionNames.RECORDS.value,
        CollectionNames.NODE_RELATIONS.value,
    )


def _expand_group_writes(tx_store) -> None:
    """Spell link_record_to_group and replace_record_permissions as the edge writes they stand for."""

    async def link(record_id, group_id, *, inherit, leaving_group_id=None, browse_root=None) -> None:
        if leaving_group_id:
            await tx_store.delete_inherit_permissions_relation_record_group(record_id, leaving_group_id)
            await tx_store.delete_edge(*_group_to_record_edge(leaving_group_id, record_id))
        if group_id:
            await tx_store.create_record_group_relation(record_id, group_id)
            if inherit is True:
                await tx_store.create_inherit_permissions_relation_record_group(record_id, group_id)
            elif inherit is False:
                await tx_store.delete_inherit_permissions_relation_record_group(record_id, group_id)
            if browse_root:
                await tx_store.batch_create_edges(
                    [{"from_id": group_id, "to_id": record_id}],
                    collection=CollectionNames.NODE_RELATIONS.value,
                )
            elif browse_root is False:
                await tx_store.delete_edge(*_group_to_record_edge(group_id, record_id))

    async def replace(record_id, edges, group_id, *, inherit) -> None:
        if group_id and inherit:
            await tx_store.create_inherit_permissions_relation_record_group(record_id, group_id)
        elif group_id:
            await tx_store.delete_inherit_permissions_relation_record_group(record_id, group_id)

    tx_store.link_record_to_group = AsyncMock(side_effect=link)
    tx_store.replace_record_permissions = AsyncMock(side_effect=replace)


class TestParentRecordInAnotherGroup:
    """A Jira story of project B under an epic of project A is read by B's
    members: it inherits from its own group, and the epic only lists it."""

    @staticmethod
    def _epic(**overrides) -> Record:
        epic = _make_record(external_record_id="ext-epic", **overrides)
        epic.id = "epic-1"
        return epic

    @staticmethod
    def _story(**overrides) -> Record:
        story = _make_record(
            external_record_id="ext-story", external_record_group_id="ext-b",
            parent_external_record_id="ext-epic", parent_record_type=RecordType.FILE, **overrides,
        )
        story.id = "story-1"
        return story

    @staticmethod
    def _store(records: dict, group_id: str = "rg-b") -> AsyncMock:
        tx_store = _make_tx_store()
        tx_store.create_inherit_permissions_relation_record = AsyncMock()
        tx_store.delete_inherit_permissions_relation_record = AsyncMock()
        tx_store.get_records_by_parent = AsyncMock(return_value=[])
        tx_store.get_record_group_by_external_id = AsyncMock(return_value=MagicMock(id=group_id))
        tx_store.get_record_by_external_id = AsyncMock(
            side_effect=lambda connector_id, external_id, **_: records.get(external_id)
        )
        _expand_group_writes(tx_store)
        return tx_store

    @pytest.mark.asyncio
    async def test_a_record_stored_nowhere_has_no_group_inheritance_to_remove(self) -> None:
        proc = _make_processor()
        tx_store = self._store({"ext-epic": self._epic(record_group_id="rg-b")})

        await proc._process_record(self._story(), [], tx_store)

        tx_store.create_inherit_permissions_relation_record_group.assert_not_awaited()
        tx_store.delete_inherit_permissions_relation_record_group.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_parent_of_the_same_group_is_the_only_parent(self) -> None:
        proc = _make_processor()
        tx_store = self._store({"ext-epic": self._epic(record_group_id="rg-b")})
        tx_store.get_record_by_key = AsyncMock(return_value=self._story())

        await proc._process_record(self._story(), [], tx_store)

        tx_store.create_record_relation.assert_awaited_once_with(
            "epic-1", "story-1", RecordRelations.PARENT_CHILD.value
        )
        tx_store.create_inherit_permissions_relation_record.assert_awaited_once_with("story-1", "epic-1")
        tx_store.delete_inherit_permissions_relation_record.assert_not_awaited()
        tx_store.create_inherit_permissions_relation_record_group.assert_not_awaited()
        tx_store.delete_inherit_permissions_relation_record_group.assert_awaited_once_with("story-1", "rg-b")
        assert _hierarchy_edges(tx_store) == []
        tx_store.delete_edge.assert_awaited_once_with(*_group_to_record_edge("rg-b", "story-1"))

    @pytest.mark.asyncio
    async def test_a_parent_of_another_group_lists_the_record_and_lends_no_audience(self) -> None:
        proc = _make_processor()
        tx_store = self._store({"ext-epic": self._epic(record_group_id="rg-a")})

        await proc._process_record(self._story(), [], tx_store)

        tx_store.create_record_relation.assert_awaited_once_with(
            "epic-1", "story-1", RecordRelations.PARENT_CHILD.value
        )
        tx_store.create_inherit_permissions_relation_record.assert_not_awaited()
        tx_store.delete_inherit_permissions_relation_record.assert_awaited_once_with("story-1", "epic-1")
        tx_store.create_inherit_permissions_relation_record_group.assert_awaited_once_with("story-1", "rg-b")
        tx_store.delete_inherit_permissions_relation_record_group.assert_not_awaited()
        assert _hierarchy_edges(tx_store) == [("rg-b", "story-1")]
        tx_store.delete_edge.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_record_with_its_own_acl_under_another_group_inherits_from_neither(self) -> None:
        proc = _make_processor()
        tx_store = self._store({"ext-epic": self._epic(record_group_id="rg-a")})
        tx_store.get_record_by_key = AsyncMock(return_value=self._story())

        await proc._process_record(self._story(inherit_permissions=False), [], tx_store)

        tx_store.create_inherit_permissions_relation_record.assert_not_awaited()
        tx_store.create_inherit_permissions_relation_record_group.assert_not_awaited()
        tx_store.delete_inherit_permissions_relation_record.assert_awaited_once_with("story-1", "epic-1")
        tx_store.delete_inherit_permissions_relation_record_group.assert_awaited_once_with("story-1", "rg-b")
        assert _hierarchy_edges(tx_store) == [("rg-b", "story-1")]

    @pytest.mark.asyncio
    async def test_a_placeholder_parent_keeps_the_record_hidden_behind_it(self) -> None:
        """The parent has not synced: the stub is RESTRICTED and the record
        inherits from it alone, whatever group the stub was put in."""
        proc = _make_processor()
        tx_store = self._store({})

        await proc._process_record(self._story(), [], tx_store)

        stub = next(
            r for call in tx_store.batch_upsert_records.await_args_list for r in call.args[0]
            if r.external_record_id == "ext-epic"
        )
        assert stub.is_placeholder
        tx_store.create_record_relation.assert_awaited_once_with(
            stub.id, "story-1", RecordRelations.PARENT_CHILD.value
        )
        tx_store.create_inherit_permissions_relation_record.assert_awaited_once_with("story-1", stub.id)
        tx_store.create_inherit_permissions_relation_record_group.assert_awaited_once_with(stub.id, "rg-b")
        assert _hierarchy_edges(tx_store) == [("rg-b", stub.id)]
        tx_store.delete_edge.assert_awaited_once_with(*_group_to_record_edge("rg-b", "story-1"))

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("epic_group", "inherits"), [("ext-a", False), ("ext-b", True)])
    async def test_a_record_whose_group_is_not_stored_inherits_only_from_a_parent_of_its_source_group(
        self, epic_group: str, inherits: bool
    ) -> None:
        """The story's project is not stored and the story names no group type, so
        it is in no group: an epic of another project still lends it no audience."""
        proc = _make_processor()
        epic = self._epic(record_group_id="rg-a" if epic_group == "ext-a" else None, external_record_group_id=epic_group)
        tx_store = self._store({"ext-epic": epic})
        tx_store.get_record_group_by_external_id = AsyncMock(return_value=None)

        await proc._process_record(self._story(record_group_type=None), [], tx_store)

        tx_store.batch_upsert_record_groups.assert_not_awaited()
        tx_store.create_record_relation.assert_awaited_once_with(
            "epic-1", "story-1", RecordRelations.PARENT_CHILD.value
        )
        if inherits:
            tx_store.create_inherit_permissions_relation_record.assert_awaited_once_with("story-1", "epic-1")
        else:
            tx_store.create_inherit_permissions_relation_record.assert_not_awaited()
            tx_store.delete_inherit_permissions_relation_record.assert_awaited_once_with("story-1", "epic-1")
        tx_store.create_inherit_permissions_relation_record_group.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_record_moved_to_a_group_that_is_not_stored_leaves_its_old_group(self) -> None:
        """Stored in project A, the story now names project B, which is not stored
        and has no type to store it with: it leaves A now, not on its next write."""
        proc = _make_processor()
        stored = self._story(record_group_id="rg-a")
        stored.external_record_group_id = "ext-a"
        stored.parent_external_record_id = None
        tx_store = self._store({"ext-story": stored})
        tx_store.get_record_group_by_external_id = AsyncMock(return_value=None)
        incoming = self._story(record_group_type=None, record_group_id="rg-a")
        incoming.parent_external_record_id = None

        await proc._process_record(incoming, [], tx_store)

        tx_store.link_record_to_group.assert_awaited_once()
        args, kwargs = tx_store.link_record_to_group.await_args
        assert args[1] is None and kwargs["leaving_group_id"] == "rg-a"
        tx_store.delete_inherit_permissions_relation_record_group.assert_awaited_once_with("story-1", "rg-a")
        tx_store.delete_edge.assert_awaited_once_with(*_group_to_record_edge("rg-a", "story-1"))
        written = [r for call in tx_store.batch_upsert_records.await_args_list for r in call.args[0]]
        assert written and all(r.record_group_id is None for r in written)

    @pytest.mark.asyncio
    async def test_a_link_stub_without_a_group_joins_its_childs_group(self) -> None:
        """A Jira issue first seen as a link target is a stub with no project; named
        as a parent later, it takes the child's, or the ancestor backfill skips it."""
        proc = _make_processor()
        stub = self._epic(is_placeholder=True, external_record_group_id=None, record_group_id=None)
        tx_store = self._store({"ext-epic": stub})

        await proc._process_record(self._story(), [], tx_store)

        assert stub.external_record_group_id == "ext-b"
        tx_store.batch_update_nodes.assert_any_await(
            [{"id": "epic-1", "externalGroupId": "ext-b", "recordGroupId": "rg-b"}], CollectionNames.RECORDS.value
        )

    @pytest.mark.asyncio
    async def test_a_stored_placeholder_of_another_group_still_hides_the_record(self) -> None:
        proc = _make_processor()
        tx_store = self._store({"ext-epic": self._epic(record_group_id="rg-a", is_placeholder=True)})

        await proc._process_record(self._story(), [], tx_store)

        tx_store.create_inherit_permissions_relation_record.assert_awaited_once_with("story-1", "epic-1")
        tx_store.create_inherit_permissions_relation_record_group.assert_not_awaited()
        assert _hierarchy_edges(tx_store) == []

    @pytest.mark.asyncio
    async def test_a_promoted_placeholder_hands_children_of_other_groups_back_to_their_group(self) -> None:
        """The stub sat in the child's group. Synced for real in another one, it
        must not lend that group's audience to the children it already has."""
        from app.services.graph_db.common.record_visibility import RecordVisibility

        proc = _make_processor()
        stub = self._epic(record_group_id="rg-b", is_placeholder=True)
        tx_store = self._store({"ext-epic": stub}, group_id="rg-a")
        story = MagicMock(id="story-1", record_group_id="rg-b")
        sibling = MagicMock(id="sibling-1", record_group_id="rg-a")
        tx_store.get_records_by_parent = AsyncMock(return_value=[story, sibling])
        tx_store.get_edge = AsyncMock(return_value={"_key": "inherits"})

        await proc._process_record(self._epic(external_record_group_id="ext-a"), [], tx_store)

        tx_store.get_records_by_parent.assert_awaited_once_with(
            "conn-1", "ext-epic", visibility=RecordVisibility.ALL
        )
        tx_store.delete_inherit_permissions_relation_record.assert_awaited_once_with("story-1", "epic-1")
        assert [c.args for c in tx_store.create_inherit_permissions_relation_record_group.await_args_list] == [
            ("epic-1", "rg-a"), ("story-1", "rg-b"),
        ]
        assert _hierarchy_edges(tx_store) == [("rg-a", "epic-1"), ("rg-b", "story-1")]
        parent_to_child = (
            "epic-1", CollectionNames.RECORDS.value, "story-1", CollectionNames.RECORDS.value,
            CollectionNames.NODE_RELATIONS.value,
        )
        assert parent_to_child not in [c.args for c in tx_store.delete_edge.await_args_list]

    @pytest.mark.asyncio
    async def test_a_promoted_child_with_its_own_acl_gains_no_group_audience(self) -> None:
        proc = _make_processor()
        stub = self._epic(record_group_id="rg-b", is_placeholder=True)
        tx_store = self._store({"ext-epic": stub}, group_id="rg-a")
        tx_store.get_records_by_parent = AsyncMock(
            return_value=[MagicMock(id="story-1", record_group_id="rg-b")]
        )
        tx_store.get_edge = AsyncMock(return_value=None)

        await proc._process_record(self._epic(external_record_group_id="ext-a"), [], tx_store)

        assert [c.args for c in tx_store.create_inherit_permissions_relation_record_group.await_args_list] == [
            ("epic-1", "rg-a"),
        ]
        assert _hierarchy_edges(tx_store) == [("rg-a", "epic-1"), ("rg-b", "story-1")]

    @pytest.mark.asyncio
    async def test_a_permission_update_keeps_the_record_on_its_own_group(self) -> None:
        proc = _make_processor()
        tx_store = self._store({"ext-epic": self._epic(record_group_id="rg-a")})
        tx_store.get_edges_from_node.return_value = [{"_to": "recordGroups/rg-b"}]
        tx_store.batch_update_nodes = AsyncMock()
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        await proc.on_updated_record_permissions(self._story(), [])

        tx_store.create_inherit_permissions_relation_record_group.assert_awaited_once_with("story-1", "rg-b")
        tx_store.create_inherit_permissions_relation_record.assert_not_awaited()
        tx_store.delete_inherit_permissions_relation_record.assert_awaited_once_with("story-1", "epic-1")

    @pytest.mark.asyncio
    async def test_a_record_linked_to_no_group_keeps_inheriting_from_its_parent(self) -> None:
        """With no group of its own to fall back on, losing the parent's audience
        would leave it with none."""
        proc = _make_processor()
        tx_store = self._store({"ext-epic": self._epic(record_group_id="rg-a")})
        story = self._story(record_group_id="rg-b")
        story.external_record_group_id = None

        await proc._process_record(story, [], tx_store)

        tx_store.create_inherit_permissions_relation_record.assert_awaited_once_with("story-1", "epic-1")
        tx_store.create_record_group_relation.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_moved_record_is_placed_the_same_way(self) -> None:
        proc = _make_processor()
        proc._get_storage_cleanup = MagicMock(return_value=None)
        stored = _make_record(external_record_id="ext-story-old", record_group_id="rg-b")
        stored.id = "story-1"
        tx_store = self._store({"ext-epic": self._epic(record_group_id="rg-a"), "ext-story-old": stored})
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        await proc.on_records_moved([("ext-story-old", self._story(), [])])

        tx_store.create_inherit_permissions_relation_record.assert_not_awaited()
        tx_store.create_inherit_permissions_relation_record_group.assert_awaited_once_with("story-1", "rg-b")
        assert _hierarchy_edges(tx_store) == [("rg-b", "story-1")]


class TestSurvivorsFollowTheDeletedRecordsParent:
    """Confluence: A (restricted) > B > C. With B deleted, C moves under A at
    the source. Re-pointed at the space instead, C would be read by everyone in
    it until its next sync."""

    @staticmethod
    def _store(parent_group_id: str = "rg-1", *, inherits: bool = True) -> AsyncMock:
        above = _make_record(external_record_id="ext-a", record_group_id=parent_group_id)
        above.id = "a-1"
        deleted = _make_record(external_record_id="ext-b", parent_external_record_id="ext-a")
        deleted.id = "b-1"
        tx_store = _make_tx_store()
        tx_store.batch_update_nodes = AsyncMock(return_value=True)
        tx_store.create_inherit_permissions_relation_record = AsyncMock()
        tx_store.delete_inherit_permissions_relation_record = AsyncMock()
        tx_store.get_record_by_external_id = AsyncMock(
            side_effect=lambda connector_id, external_id: {"ext-a": above, "ext-b": deleted}.get(external_id)
        )
        tx_store.get_records_by_parent = AsyncMock(
            side_effect=lambda connector_id, external_id, **_: (
                [MagicMock(id="c-1", record_group_id="rg-1")] if external_id == "ext-b" else []
            )
        )
        tx_store.get_edge = AsyncMock(return_value={"_key": "inherits"} if inherits else None)
        return tx_store

    @staticmethod
    def _deleted_doc(**overrides) -> dict:
        return {
            "id": "b-1", "connectorId": "conn-1", "externalRecordId": "ext-b",
            "externalParentId": "ext-a", **overrides,
        }

    @staticmethod
    def _assert_under_the_parent_record(tx_store) -> None:
        assert _hierarchy_edges(tx_store) == [("a-1", "c-1")]
        tx_store.create_inherit_permissions_relation_record.assert_awaited_once_with("c-1", "a-1")
        tx_store.create_inherit_permissions_relation_record_group.assert_not_awaited()
        assert tx_store.batch_update_nodes.await_args_list[-1].args == (
            [{"id": "c-1", "externalParentId": "ext-a"}], CollectionNames.RECORDS.value,
        )

    @pytest.mark.asyncio
    async def test_a_deleted_records_child_goes_under_the_record_above_it(self) -> None:
        proc, tx_store = _make_processor(), self._store()
        tx_store.get_record_by_key = AsyncMock(return_value=self._deleted_doc())
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        await proc.on_record_deleted("b-1")

        self._assert_under_the_parent_record(tx_store)

    @pytest.mark.asyncio
    async def test_a_child_with_its_own_acl_inherits_from_nothing(self) -> None:
        proc, tx_store = _make_processor(), self._store(inherits=False)
        tx_store.get_record_by_key = AsyncMock(return_value=self._deleted_doc())
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        await proc.on_record_deleted("b-1")

        assert _hierarchy_edges(tx_store) == [("a-1", "c-1")]
        tx_store.create_inherit_permissions_relation_record.assert_not_awaited()
        tx_store.create_inherit_permissions_relation_record_group.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_child_of_a_record_directly_under_the_group_goes_to_the_group(self) -> None:
        proc, tx_store = _make_processor(), self._store()
        tx_store.get_record_by_key = AsyncMock(return_value=self._deleted_doc(externalParentId=None))
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        await proc.on_record_deleted("b-1")

        assert _hierarchy_edges(tx_store) == [("rg-1", "c-1")]
        tx_store.create_inherit_permissions_relation_record_group.assert_awaited_once_with("c-1", "rg-1")
        tx_store.create_inherit_permissions_relation_record.assert_not_awaited()
        tx_store.batch_update_nodes.assert_awaited_once_with(
            [{"id": "c-1", "externalParentId": None}], CollectionNames.RECORDS.value,
        )

    @pytest.mark.asyncio
    async def test_a_record_above_in_another_group_lists_the_child_and_lends_no_audience(self) -> None:
        proc, tx_store = _make_processor(), self._store(parent_group_id="rg-other")
        tx_store.get_record_by_key = AsyncMock(return_value=self._deleted_doc())
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        await proc.on_record_deleted("b-1")

        assert _hierarchy_edges(tx_store) == [("a-1", "c-1"), ("rg-1", "c-1")]
        tx_store.create_inherit_permissions_relation_record.assert_not_awaited()
        tx_store.create_inherit_permissions_relation_record_group.assert_awaited_once_with("c-1", "rg-1")

    @pytest.mark.asyncio
    async def test_a_detached_record_goes_under_the_record_above_its_parent(self) -> None:
        proc, tx_store = _make_processor(), self._store()
        tx_store.get_record_by_key = AsyncMock(return_value={
            "_key": "c-1", "connectorId": "conn-1", "externalParentId": "ext-b", "recordGroupId": "rg-1",
        })
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        await proc.on_records_detached_from_parent(["c-1"])

        tx_store.delete_edge.assert_awaited_once_with(
            "b-1", CollectionNames.RECORDS.value, "c-1", CollectionNames.RECORDS.value,
            CollectionNames.NODE_RELATIONS.value,
        )
        tx_store.delete_inherit_permissions_relation_record.assert_awaited_once_with("c-1", "b-1")
        self._assert_under_the_parent_record(tx_store)

    @pytest.mark.asyncio
    async def test_a_delete_without_cascade_puts_the_survivor_under_the_record_above(self) -> None:
        proc, tx_store = _make_processor(), self._store()
        tx_store.get_record_by_key = AsyncMock(return_value=self._deleted_doc())
        tx_store.delete_records_recursive = AsyncMock(return_value={
            "success": True, "deleted_records": [{"record_id": "b-1"}],
            "reparented": [{"record_id": "c-1", "record_group_id": "rg-1", "inherits": True}],
            "eventData": None,
        })
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        result = await proc.on_records_deleted_cascade(["b-1"], "conn-1", cascade_children=False)

        self._assert_under_the_parent_record(tx_store)
        assert result["reparented"] == [{"record_id": "c-1", "record_group_id": "rg-1", "inherits": True}]

    @pytest.mark.asyncio
    async def test_a_record_above_that_is_deleted_too_is_passed_over(self) -> None:
        proc, tx_store = _make_processor(), self._store()
        docs = {
            "a-1": {"id": "a-1", "connectorId": "conn-1", "externalRecordId": "ext-a"},
            "b-1": self._deleted_doc(),
        }
        tx_store.get_record_by_key = AsyncMock(side_effect=lambda key, **_k: docs.get(key))
        tx_store.delete_records_recursive = AsyncMock(return_value={
            "success": True, "deleted_records": [{"record_id": "a-1"}, {"record_id": "b-1"}],
            "reparented": [{"record_id": "c-1", "record_group_id": "rg-1", "inherits": True}],
            "eventData": None,
        })
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)

        await proc.on_records_deleted_cascade(["a-1", "b-1"], "conn-1", cascade_children=False)

        assert _hierarchy_edges(tx_store) == [("rg-1", "c-1")]
        tx_store.create_inherit_permissions_relation_record.assert_not_awaited()
        tx_store.create_inherit_permissions_relation_record_group.assert_awaited_once_with("c-1", "rg-1")


class TestDeletesThatRepointSurvivorsAreOneTransaction:
    """Neo4j commits each statement on its own unless asked otherwise. A failure
    between cutting the survivors loose and re-pointing them would leave them
    with no parent and no inheritance, where the retry cannot find them."""

    @staticmethod
    def _proc() -> DataSourceEntitiesProcessor:
        proc, tx_store = _make_processor(), _make_tx_store()
        tx_store.batch_update_nodes = AsyncMock(return_value=True)
        tx_store.delete_records_recursive = AsyncMock(return_value={"success": True})
        proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
        return proc

    @pytest.mark.asyncio
    async def test_on_record_deleted(self) -> None:
        proc = self._proc()
        await proc.on_record_deleted("rec-1")
        proc.data_store_provider.transaction.assert_called_once_with(explicit=True)

    @pytest.mark.asyncio
    async def test_on_records_detached_from_parent(self) -> None:
        proc = self._proc()
        await proc.on_records_detached_from_parent(["rec-1"])
        proc.data_store_provider.transaction.assert_called_once_with(explicit=True)

    @pytest.mark.asyncio
    async def test_on_records_deleted_cascade(self) -> None:
        proc = self._proc()
        await proc.on_records_deleted_cascade(["rec-1"], "conn-1", cascade_children=False)
        proc.data_store_provider.transaction.assert_called_once_with(explicit=True)


class TransientError(Exception):
    """Named as retry_on_deadlock recognises a Neo4j deadlock, without the driver."""


_DEADLOCK_MESSAGE = "{code: Neo.TransientError.Transaction.DeadlockDetected} can't acquire ExclusiveLock"
_WRITE_CONFLICT_MESSAGE = 'Query failed (status=409): {"errorMessage":"AQL: write-write conflict","errorNum":1200}'


def _user_permission(email: str = "a@x.com") -> Permission:
    return Permission(email=email, type=PermissionType.READ, entity_type=EntityType.USER)


class TestAConflictInsideARecordSliceIsNotSwallowed:
    """A statement that fails inside the slice's transaction ends it. Logged and
    passed over, a deadlock surfaced as a generic error on the next statement,
    which retry_on_deadlock did not run again, and the batch failed."""

    @pytest.fixture(autouse=True)
    def _no_backoff(self, monkeypatch) -> None:
        monkeypatch.setattr(
            "app.connectors.core.base.data_store.graph_data_store.asyncio.sleep", AsyncMock()
        )

    @staticmethod
    def _record() -> Record:
        record = _make_record()
        record.id = "rec-1"
        return record

    @pytest.mark.asyncio
    async def test_a_deadlock_writing_permission_edges_runs_the_batch_again(self) -> None:
        proc, tx_store = _make_processor(), _make_tx_store()
        tx_store.get_user_by_email = AsyncMock(return_value=MagicMock(id="user-1"))
        permission_writes: list[int] = []

        async def create_edges(edges, collection) -> None:
            if collection == CollectionNames.PERMISSION.value:
                permission_writes.append(len(edges))
                if len(permission_writes) == 1:
                    raise TransientError(_DEADLOCK_MESSAGE)

        tx_store.batch_create_edges = AsyncMock(side_effect=create_edges)
        ctx = _make_ctx(tx_store)
        proc.data_store_provider.transaction.return_value = ctx

        await proc.on_new_records([(self._record(), [_user_permission()])])

        assert permission_writes == [1, 1]
        first_exit, second_exit = ctx.__aexit__.await_args_list
        assert first_exit.args[0] is TransientError, "the failed attempt must leave its transaction by the error"
        assert second_exit.args[0] is None
        proc.messaging_producer.send_messages.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_deadlock_resolving_a_principal_reaches_the_caller(self) -> None:
        proc, tx_store = _make_processor(), _make_tx_store()
        tx_store.get_user_by_email = AsyncMock(side_effect=TransientError(_DEADLOCK_MESSAGE))

        with pytest.raises(TransientError):
            await proc._resolve_principal("a@x.com", tx_store)
        with pytest.raises(TransientError):
            await proc._handle_record_permissions(self._record(), [_user_permission()], tx_store)

    @pytest.mark.asyncio
    async def test_an_arango_write_conflict_reaches_the_caller(self) -> None:
        proc, tx_store = _make_processor(), _make_tx_store()
        tx_store.get_user_by_email = AsyncMock(return_value=MagicMock(id="user-1"))
        tx_store.batch_create_edges = AsyncMock(side_effect=RuntimeError(_WRITE_CONFLICT_MESSAGE))

        with pytest.raises(RuntimeError, match="write-write conflict"):
            await proc._handle_record_permissions(self._record(), [_user_permission()], tx_store)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failing_call", [
        "delete_edges_by_relationship_types", "replace_record_entity_relations", "delete_edges_to", "get_users_by_emails",
    ])
    async def test_a_deadlock_in_an_optional_edge_write_reaches_the_caller(self, failing_call: str) -> None:
        proc, tx_store = _make_processor(), _make_tx_store()
        setattr(tx_store, failing_call, AsyncMock(side_effect=TransientError(_DEADLOCK_MESSAGE)))
        record = MagicMock(
            id="rec-1", connector_id="conn-1", assignee_email="a@x.com", lead_email="a@x.com",
            mentioned_user_ids=[], mentioned_group_ids=[], involved_user_source_ids=[], author_id=None,
        )
        record_fields = {
            "id": "rec-1", "org_id": "org-1", "external_record_id": "ext-1", "record_name": "r",
            "origin": OriginTypes.CONNECTOR.value, "connector_name": ConnectorsEnum.GOOGLE_MAIL,
            "connector_id": "conn-1", "version": 1, "source_created_at": 1000, "source_updated_at": 2000,
        }
        project = ProjectRecord(record_type=RecordType.PROJECT, lead_email="a@x.com", **record_fields)
        ticket = TicketRecord(record_type=RecordType.TICKET, assignee_email="a@x.com", **record_fields)
        handlers = {
            "delete_edges_by_relationship_types": lambda: proc._handle_related_external_records(record, [], tx_store),
            "replace_record_entity_relations": lambda: proc._handle_record_people(project, tx_store),
            "delete_edges_to": lambda: proc._handle_message_entity_edges(record, tx_store),
            "get_users_by_emails": lambda: proc._handle_record_people(ticket, tx_store),
        }

        with pytest.raises(TransientError):
            await handlers[failing_call]()

    @pytest.mark.asyncio
    async def test_a_failure_that_ended_an_explicit_transaction_reaches_the_caller(self) -> None:
        neo4j_exceptions = pytest.importorskip("neo4j.exceptions")
        proc, tx_store = _make_processor(), _make_tx_store()
        tx_store.explicit = True
        tx_store.get_user_by_email = AsyncMock(return_value=MagicMock(id="user-1"))
        tx_store.batch_create_edges = AsyncMock(side_effect=neo4j_exceptions.ClientError("constraint"))

        with pytest.raises(neo4j_exceptions.ClientError):
            await proc._handle_record_permissions(self._record(), [_user_permission()], tx_store)

    @pytest.mark.asyncio
    async def test_the_same_failure_with_a_commit_per_statement_reaches_the_caller(self) -> None:
        neo4j_exceptions = pytest.importorskip("neo4j.exceptions")
        proc, tx_store = _make_processor(), _make_tx_store()
        tx_store.explicit = False
        tx_store.get_user_by_email = AsyncMock(return_value=MagicMock(id="user-1"))
        tx_store.batch_create_edges = AsyncMock(side_effect=neo4j_exceptions.ClientError("constraint"))

        with pytest.raises(neo4j_exceptions.ClientError):
            await proc._handle_record_permissions(self._record(), [_user_permission()], tx_store)

    @pytest.mark.asyncio
    async def test_a_failure_that_left_the_transaction_open_reaches_the_caller(self) -> None:
        proc, tx_store = _make_processor(), _make_tx_store()
        tx_store.explicit = True
        tx_store.get_user_by_email = AsyncMock(return_value=MagicMock(id="user-1"))
        tx_store.batch_create_edges = AsyncMock(side_effect=ValueError("edge failed validation"))

        with pytest.raises(ValueError):
            await proc._handle_record_permissions(self._record(), [_user_permission()], tx_store)


class TestMovesAgainstTheTransactionCache:
    """on_records_moved retires whatever already holds a destination path. With
    the transaction store caching lookups, a path vacated earlier in the same
    batch must not still answer with the record that left it, or the guard
    deletes a record that was only just moved.
    """

    @staticmethod
    def _graph(rows: dict[str, str]):
        from types import SimpleNamespace

        graph = AsyncMock()
        graph.rows = {
            rid: SimpleNamespace(
                id=rid, connector_id="conn-1", external_record_id=ext,
                external_revision_id="rev", indexing_status=ProgressStatus.COMPLETED.value,
                is_placeholder=False, version=1, virtual_record_id=f"vr-{rid}",
                source_created_at=1, source_updated_at=1, org_id="org-1",
                # A move carries the stored lifecycle onto the rewritten vertex.
                created_at=1, parsing_status=None, extraction_status=None,
                processing_started_at=None, reason=None, is_vlm_ocr_processed=False,
                md5_hash=None, size_in_bytes=None, storage_document_id=None,
                parent_external_record_id=None, record_group_id=None,
                link_keys_digest=None, link_refs_digest=None,
            )
            for rid, ext in rows.items()
        }
        graph.replace_record_refs = AsyncMock(return_value=[])
        graph.attach_link_keys = AsyncMock(return_value={"keys": [], "holders": []})

        async def get_record_by_external_id(connector_id, external_id, transaction=None, visibility=None):
            for row in graph.rows.values():
                if row.connector_id == connector_id and row.external_record_id == external_id:
                    return row
            return None

        async def get_records_by_connector_external_ids(connector_id, external_ids, transaction=None, visibility=None) -> dict:
            found = {e: await get_record_by_external_id(connector_id, e) for e in external_ids}
            return {e: row for e, row in found.items() if row is not None}

        async def batch_upsert_records(records, transaction=None, release_trashed_external_ids=False):
            for r in records:
                row = graph.rows.get(r.id) or SimpleNamespace(id=r.id, connector_id=r.connector_id)
                row.external_record_id = r.external_record_id
                graph.rows[r.id] = row

        async def delete_nodes(keys, collection, transaction=None):
            for key in keys:
                graph.rows.pop(key, None)

        graph.get_record_by_external_id = get_record_by_external_id
        graph.get_records_by_connector_external_ids = get_records_by_connector_external_ids
        graph.batch_upsert_records = batch_upsert_records
        graph.delete_nodes = delete_nodes
        graph.get_edges_from_node = AsyncMock(return_value=[])
        return graph

    @pytest.mark.asyncio
    async def test_a_rotation_batch_keeps_every_moved_record(self) -> None:
        """log.1 -> log.2 then log -> log.1, the shape a rotated log produces."""
        from app.connectors.core.base.data_store.graph_data_store import (
            GraphTransactionStore,
        )

        graph = self._graph({"X": "log.1", "Y": "log"})
        tx_store = GraphTransactionStore(graph, "txn-1")
        proc = _setup_proc_for_moved(tx_store, old_record=None)
        # _setup_proc_for_moved stubs the lookup; this test needs the real one.
        del tx_store.get_record_by_external_id

        await proc.on_records_moved([
            ("log.1", _make_code_record(record_id="fresh-1", external_record_id="log.2"), []),
            ("log", _make_code_record(record_id="fresh-2", external_record_id="log.1"), []),
        ])

        survivors = {rid: row.external_record_id for rid, row in graph.rows.items()}
        assert survivors == {"X": "log.2", "Y": "log.1"}


def _store(*, transient: bool, tx_store: object) -> MagicMock:
    """A data store that reports its failures as transient (a lost race) or not, as the decorator and the boundary read them."""
    from app.connectors.core.base.data_store.data_store import DataStoreProvider
    store = MagicMock(spec=DataStoreProvider)
    store.is_transient_error = MagicMock(return_value=transient)
    store.transaction = MagicMock(return_value=_make_ctx(tx_store))
    return store


class TestReapExternalAppUsersBoundary:
    """The reaper is cleanup: a race lost to concurrent writers on its last attempt reaps nothing, returns 0 and logs one warning (no driver text, no
    error record), so the sync that called it carries on. Any other failure still raises and logs as before."""

    @staticmethod
    def _proc(error: Exception, *, transient: bool) -> tuple[DataSourceEntitiesProcessor, AsyncMock]:
        proc = _make_processor()
        proc.logger = logging.getLogger("reap-boundary-test")
        tx_store = _make_tx_store()
        tx_store.reap_stale_external_app_relations = AsyncMock(side_effect=error)
        proc.data_store_provider = _store(transient=transient, tx_store=tx_store)
        return proc, tx_store.reap_stale_external_app_relations

    @pytest.mark.asyncio
    async def test_a_conflict_that_outlasts_the_retries_reaps_nothing_with_one_warning(self, monkeypatch, caplog) -> None:
        from app.connectors.core.base.data_store import graph_data_store
        monkeypatch.setattr(graph_data_store, "_retry_delay", lambda _attempt: 0)
        proc, reap = self._proc(RuntimeError("Query failed: [1200] write-write conflict on key secret-key"), transient=True)
        with caplog.at_level(logging.WARNING):
            assert await proc.reap_external_app_users("conn-1") == 0
        assert reap.await_count > 1      # retried first
        ours = [r for r in caplog.records if r.name == "reap-boundary-test"]
        assert [r.levelno for r in caplog.records if r.levelno >= logging.ERROR] == []
        assert [r.levelno for r in ours] == [logging.WARNING] * reap.await_count      # one per attempt: the retries' warnings, then the skip
        assert "secret-key" not in ours[-1].getMessage() and "not reaped" in ours[-1].getMessage()

    @pytest.mark.asyncio
    async def test_any_other_failure_still_raises_and_logs_an_error(self, monkeypatch, caplog) -> None:
        from app.connectors.core.base.data_store import graph_data_store
        monkeypatch.setattr(graph_data_store, "_retry_delay", lambda _attempt: 0)
        proc, reap = self._proc(RuntimeError("db down"), transient=False)
        with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError, match="db down"):
            await proc.reap_external_app_users("conn-1")
        assert reap.await_count == 1
        assert [r.levelno for r in caplog.records if r.name == "reap-boundary-test"] == [logging.ERROR]
