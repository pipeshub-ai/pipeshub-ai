"""The licence gate, design B: an unlicensed company-wide connector is limited to its creator and copies no access.

- Sync start (``apply_licence_gate``) and startup (the registry sweep) write ``accessLimit: CREATOR`` and leave the
  connector's permission model; a failure raises and the sync does not start.
- While unlicensed, every permission write in the processor leaves what is stored alone; content is still written.
- Licensed again, writes resume, the connector owes a full sync, and only a finished full sync lifts the limit.
- With no licence config (no key yet), nothing changes. Open types and personal connectors are never limited.
"""

from __future__ import annotations

import contextlib
import json
import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import (
    AccessLimit,
    AccessRule,
    AppStatus,
    CollectionNames,
    Connectors,
    PermissionModel,
)
from app.connectors.core.base.connector.source_user_listing import Presence
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    AuthenticatorLink,
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_processor.permission_sync_gate import (
    LICENCE_MAX_AGE_SECONDS,
    OPEN_CONNECTOR_TYPES,
    PERMISSION_SYNC_LICENCE_KEY,
    LicenceNotCheckedError,
    gated,
    permission_sync_licensed,
)
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.registry.connector_registry import ConnectorRegistry
from app.connectors.core.sync import sync_runner
from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage
from app.connectors.core.sync.run_context import (
    permission_skip_scope,
    reset_run_sync_id,
    set_run_sync_id,
)
from app.connectors.core.sync.sync_coordinator import SyncLease
from app.connectors.core.sync.sync_runner import run_sync_task
from app.core.org_context import for_org
from app.exceptions.graph_db_exceptions import GraphWriteError
from app.models.entities import AppRole, AppUser, AppUserGroup, RecordGroup
from app.models.permission import EntityType, Permission, PermissionType
from tests.unit.connectors.core.test_data_source_entities_processor import (
    _make_ctx,
    _make_processor,
    _make_record,
    _make_tx_store,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

_LOG = logging.getLogger("test.licence_gate")
CONNECTOR = "conn-1"
UNLICENSED = {"allowed": False}
LICENSED = {"allowed": True}
GROUPS = CollectionNames.GROUPS.value
ROLES = CollectionNames.ROLES.value
RECORDS = CollectionNames.RECORDS.value
APPS = CollectionNames.APPS.value


def _app(type_: str = "JIRA", scope: str = "team", limit: str | None = None, model: str | None = None) -> dict:
    return {"_key": CONNECTOR, "type": type_, "scope": scope, "createdBy": "u-creator", "accessLimit": limit,
            "permissionModel": model or (PermissionModel.APP_LEVEL.value if limit == AccessLimit.ORG.value else PermissionModel.RECORD_LEVEL.value)}


_NOTIFY = "app.connectors.core.base.data_processor.data_source_entities_processor.notify_connector_permissions_changed"


def _real_write(proc: DataSourceEntitiesProcessor, monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Use the real set_access_limit: the transaction (where the store bumps the generation) and the two refreshes
    are recorded. Returns the search-cache drop."""
    del proc.set_access_limit
    proc.data_store_provider.execute_in_transaction = AsyncMock()
    proc.data_store_provider.graph_provider.kh_scope_mark_changed = AsyncMock()
    drop = AsyncMock()
    monkeypatch.setattr(_NOTIFY, drop)
    return drop


def _config(value: object) -> MagicMock:
    config = MagicMock()
    config.get_config = AsyncMock(return_value=value)
    # the processor keeps a connector's source-account state in the store by compare-and-set
    config.compare_and_set_config = AsyncMock(return_value=True)
    config.set_config = AsyncMock(return_value=True)
    return config


@contextlib.contextmanager
def _in_run(run_id: str = "run-1") -> Iterator[None]:
    """Inside a sync run: only a run's own skips are noted for its end (``skips_permission_writes``)."""
    token = set_run_sync_id(run_id)
    try:
        yield
    finally:
        reset_run_sync_id(token)


def _gate_processor(
    licence: object, app: dict | None = None, *, initialized: bool = True,
) -> tuple[DataSourceEntitiesProcessor, AsyncMock]:
    """The shared processor test double, with a licence and the connector's app document."""
    proc, tx_store = _make_processor(), _make_tx_store()
    proc.data_store_provider.transaction.return_value = _make_ctx(tx_store)
    proc.config_service = _config(licence)
    graph = proc.data_store_provider.graph_provider
    graph.get_document = AsyncMock(return_value=_app() if app is None else app)
    graph.update_node = AsyncMock(return_value=True)
    if initialized:
        proc._reads_licence = True
    proc.set_access_limit = AsyncMock()
    proc.clear_access_limit = AsyncMock()
    return proc, tx_store


def _no_writes(tx_store: AsyncMock) -> list[str]:
    """The write calls the store saw (reads are allowed)."""
    return [c[0] for c in tx_store.method_calls if not c[0].startswith("get_")]


# ---- the licence and the connector rule ----

@pytest.mark.asyncio
@pytest.mark.parametrize(("value", "licensed"), [
    (LICENSED, True),
    (UNLICENSED, False),
    ({}, False),
    # Exactly what the Node licence check writes (license.service.ts): ``allowed`` decides, unless ``until`` has passed.
    ({"allowed": True, "until": "2999-12-23T12:00:00.000Z", "status": "active"}, True),
    ({"allowed": True, "until": "2999-12-23T12:00:00.000Z", "status": "grace"}, True),
    ({"allowed": True, "until": "2999-12-23T12:00:00.000Z", "status": "expiring"}, True),
    ({"allowed": True, "until": None, "status": "active"}, True),  # no end given
    ({"allowed": False, "until": None, "status": "expired"}, False),
    ({"allowed": False, "until": None, "status": "active"}, False),  # a licence without the feature
    ({"allowed": False, "until": None, "status": "none"}, False),  # files installed, none verifying here
    # The backstop: an answer whose ``until`` has passed is stale (Node stopped checking), so it is not licensed.
    ({"allowed": True, "until": "2000-01-01T00:00:00.000Z", "status": "active"}, False),
    ({"allowed": True, "until": "2000-01-01T00:00:00+05:30", "status": "grace"}, False),
    ({"allowed": True, "until": "2000-01-01T00:00:00.000Z", "status": "expiring"}, False),
    # An ``until`` that is not an ISO time with a zone is malformed: not licensed.
    ({"allowed": True, "until": "soon", "status": "active"}, False),
    ({"allowed": True, "until": 4102444800, "status": "active"}, False),
    ({"allowed": True, "until": "2999-12-23T12:00:00", "status": "active"}, False),
])
async def test_the_licence_is_read_from_the_config_store(value: object, licensed: bool) -> None:
    config = _config(value)
    assert await permission_sync_licensed(config) is licensed
    assert config.get_config.await_args.args[0] == PERMISSION_SYNC_LICENCE_KEY
    assert config.get_config.await_args.kwargs["raise_on_error"] is True
    assert config.get_config.await_args.kwargs["max_age_seconds"] == LICENCE_MAX_AGE_SECONDS


@pytest.mark.asyncio
async def test_a_failed_licence_read_raises_and_is_not_remembered() -> None:
    config = MagicMock()
    config.get_config = AsyncMock(side_effect=[ConnectionError("store down"), UNLICENSED])
    with pytest.raises(ConnectionError):
        await permission_sync_licensed(config)
    assert await permission_sync_licensed(config) is False, "the next call reads the store again"
    assert config.get_config.await_count == 2


@pytest.mark.asyncio
async def test_a_licence_not_checked_yet_raises_and_writes_nothing() -> None:
    """The first moments of a first start: neither copying access without a key nor limiting a licensed install."""
    with pytest.raises(LicenceNotCheckedError):
        await permission_sync_licensed(_config(None))
    proc, tx_store = _gate_processor(None)
    record = _make_record(external_record_id="ext-1")
    with pytest.raises(LicenceNotCheckedError):
        await proc.on_new_records([(record, [Permission(type=PermissionType.READ, entity_type=EntityType.ORG)])])
    tx_store.batch_upsert_records.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_build_that_includes_permission_sync_reads_no_licence(monkeypatch: pytest.MonkeyPatch) -> None:
    """No answer is ever stored where the licence check does not run: the sync must start and copy access all the same."""
    monkeypatch.setattr("app.edition_services.permission_sync_included", lambda: True)
    proc, _ = _gate_processor(None)
    assert await permission_sync_licensed(proc.config_service) is True
    assert await proc.apply_licence_gate(CONNECTOR, full_sync=False) is False
    assert await proc.skips_permission_writes(CONNECTOR) is False
    proc.set_access_limit.assert_not_awaited()
    proc.config_service.get_config.assert_not_awaited()


def test_the_open_types_are_storage_database_web_and_collections() -> None:
    assert OPEN_CONNECTOR_TYPES == {
        "S3", "MINIO", "CLOUDFLARE R2", "GCS", "AZURE BLOB", "AZURE FILES", "SMB", "CIFS", "POSTGRESQL", "MARIADB", "SNOWFLAKE", "WEB",
        "RSS", "KB", "CUSTOM SOURCE",
    }


@pytest.mark.parametrize("type_", ["S3", "MinIO", "Cloudflare R2", "GCS", "Azure Blob", "Azure Files", "SMB", "CIFS", "PostgreSQL",
                                   "MariaDB", "Snowflake", "Web", "RSS", "KB", "Custom Source"])
def test_open_types_are_never_gated(type_: str) -> None:
    assert gated(_app(type_)) is False


@pytest.mark.parametrize(("type_", "scope", "expected"), [
    ("JIRA", "team", True),
    ("Confluence", "TEAM", True),
    ("Drive Workspace", "team", True),
    ("SharePoint Online", "team", True),
    ("Jira", "personal", False),
    ("Drive", "personal", False),
])
def test_only_company_wide_connectors_that_read_source_access_are_gated(type_: str, scope: str, expected: bool) -> None:
    assert gated(_app(type_, scope)) is expected


def test_a_missing_app_is_not_gated() -> None:
    assert gated(None) is False


# ---- who is unlicensed ----

@pytest.mark.asyncio
async def test_a_processor_not_yet_initialized_changes_nothing() -> None:
    proc, _ = _gate_processor(UNLICENSED, initialized=False)
    assert await proc.skips_permission_writes(CONNECTOR) is False
    assert await proc.apply_licence_gate(CONNECTOR, full_sync=False) is False
    proc.config_service.get_config.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_subclass_that_replaces_initialize_still_reads_the_licence() -> None:
    """A subclass whose own ``initialize`` never calls this one must not switch the gate off."""
    ran = []

    class OwnSetup(DataSourceEntitiesProcessor):
        async def initialize(self, org_id=None, **kwargs) -> None:
            ran.append(org_id)

    proc, _ = _gate_processor(UNLICENSED, initialized=False)
    proc.__class__ = OwnSetup
    assert await proc.skips_permission_writes(CONNECTOR) is False  # not initialized yet
    await proc.initialize("org-1")
    assert ran == ["org-1"]
    assert await proc.skips_permission_writes(CONNECTOR) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("app", [_app("S3"), _app("JIRA", "personal")])
async def test_an_exempt_connector_writes_without_reading_the_licence(app: dict) -> None:
    # A licence store outage must not stop a connector the gate never limits.
    proc, _ = _gate_processor(UNLICENSED, app)
    proc.config_service.get_config = AsyncMock(side_effect=ConnectionError("config store down"))
    assert await proc.skips_permission_writes(CONNECTOR) is False
    proc.config_service.get_config.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_connector_is_read_once_and_a_failed_read_raises() -> None:
    proc, _ = _gate_processor(UNLICENSED)
    assert await proc.skips_permission_writes(CONNECTOR) is True
    assert await proc.skips_permission_writes(CONNECTOR) is True
    proc.data_store_provider.graph_provider.get_document.assert_awaited_once_with(CONNECTOR, APPS, raise_on_error=True)

    failing, _ = _gate_processor(UNLICENSED)
    failing.data_store_provider.graph_provider.get_document = AsyncMock(side_effect=ConnectionError("down"))
    with pytest.raises(ConnectionError):
        await failing.skips_permission_writes(CONNECTOR)


@pytest.mark.asyncio
@pytest.mark.parametrize("app", [_app("S3"), _app("Web"), _app("JIRA", "personal")])
async def test_open_and_personal_connectors_write_as_before(app: dict) -> None:
    proc, tx_store = _gate_processor(UNLICENSED, app)
    record = _make_record()
    record.id = "rec-1"
    grant = Permission(type=PermissionType.READ, entity_type=EntityType.ORG)

    await proc._handle_record_permissions(record, [grant], tx_store)

    assert tx_store.batch_create_edges.await_count == 1
    assert await proc.apply_licence_gate(CONNECTOR, full_sync=True) is False
    proc.set_access_limit.assert_not_awaited()


# ---- sync start: the limit ----

@pytest.mark.asyncio
@pytest.mark.parametrize(("stored", "model"), [
    (None, None),
    (AccessLimit.ORG.value, PermissionModel.RECORD_LEVEL.value),  # ORG without the model it needs: written again
])
async def test_an_unlicensed_start_writes_the_limit_unless_it_is_stored_whole(
    stored: str | None, model: str | None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    proc, _ = _gate_processor(UNLICENSED, _app(limit=stored, model=model))
    drop = _real_write(proc, monkeypatch)

    assert await proc.apply_licence_gate(CONNECTOR, full_sync=False) is False

    proc.data_store_provider.execute_in_transaction.assert_awaited_once()
    proc.data_store_provider.graph_provider.kh_scope_mark_changed.assert_awaited_once_with(CONNECTOR)
    drop.assert_awaited_once()


@pytest.mark.asyncio
async def test_an_already_limited_connector_is_not_written_again_but_is_refreshed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The generation bump committed with the stored limit; writing again would bump it, and re-stamp the whole
    connector, on every sync. Only the refreshes after the commit, which a crash can leave undone, run again."""
    proc, _ = _gate_processor(UNLICENSED, _app(limit=AccessLimit.CREATOR.value))
    drop = _real_write(proc, monkeypatch)

    await proc.apply_licence_gate(CONNECTOR, full_sync=False)

    proc.data_store_provider.execute_in_transaction.assert_not_awaited()
    proc.data_store_provider.graph_provider.kh_scope_mark_changed.assert_awaited_once_with(CONNECTOR)
    drop.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_stored_org_limit_is_kept_not_narrowed() -> None:
    proc, _ = _gate_processor(UNLICENSED, _app(limit=AccessLimit.ORG.value, model=PermissionModel.RECORD_LEVEL.value))
    await proc.apply_licence_gate(CONNECTOR, full_sync=False)
    proc.set_access_limit.assert_awaited_once_with(CONNECTOR, AccessLimit.ORG)


@pytest.mark.asyncio
async def test_a_licensed_install_changes_nothing_at_start() -> None:
    proc, _ = _gate_processor(LICENSED)
    assert await proc.apply_licence_gate(CONNECTOR, full_sync=True) is False
    proc.set_access_limit.assert_not_awaited()
    proc.data_store_provider.graph_provider.update_node.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("app", [
    _app(),
    _app(limit=AccessLimit.CREATOR.value),
    _app(limit=AccessLimit.CREATOR.value, model=PermissionModel.APP_LEVEL.value),
], ids=["open", "limited", "limited-app-level"])
async def test_a_licence_not_checked_yet_neither_limits_nor_lifts(app: dict) -> None:
    proc, _ = _gate_processor(None, app)
    proc.set_model_under_limit = AsyncMock(return_value=True)

    with pytest.raises(LicenceNotCheckedError):
        await proc.apply_licence_gate(CONNECTOR, full_sync=True)
    with pytest.raises(LicenceNotCheckedError):
        await proc.lift_access_limit(CONNECTOR, PermissionModel.RECORD_LEVEL)

    proc.set_access_limit.assert_not_awaited()
    proc.clear_access_limit.assert_not_awaited()
    proc.set_model_under_limit.assert_not_awaited()
    proc.data_store_provider.graph_provider.update_node.assert_not_awaited()


@pytest.mark.asyncio
async def test_licensed_and_limited_an_incremental_start_owes_a_full_sync() -> None:
    proc, _ = _gate_processor(LICENSED, _app(limit=AccessLimit.CREATOR.value))
    assert await proc.apply_licence_gate(CONNECTOR, full_sync=False) is False
    proc.data_store_provider.graph_provider.update_node.assert_awaited_once_with(
        CONNECTOR, APPS, {ConnectorStateKeys.PENDING_FULL_SYNC: True}
    )
    proc.set_access_limit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("full_sync", [False, True])
async def test_licensed_and_limited_a_start_that_cannot_lift_owes_nothing(full_sync: bool) -> None:
    proc, _ = _gate_processor(LICENSED, _app(limit=AccessLimit.CREATOR.value))
    assert await proc.apply_licence_gate(CONNECTOR, full_sync=full_sync, can_lift=False) is False
    proc.data_store_provider.graph_provider.update_node.assert_not_awaited()
    proc.set_access_limit.assert_not_awaited()


@pytest.mark.asyncio
async def test_licensed_and_limited_a_full_start_is_the_one_that_may_lift() -> None:
    proc, _ = _gate_processor(LICENSED, _app(limit=AccessLimit.CREATOR.value))
    assert await proc.apply_licence_gate(CONNECTOR, full_sync=True) is True
    proc.data_store_provider.graph_provider.update_node.assert_not_awaited()


# ---- a refresh that failed after the commit: retried at the next start, and the sync does not start ----

@pytest.mark.asyncio
async def test_a_refresh_that_failed_after_the_commit_is_run_again_at_the_next_start(monkeypatch: pytest.MonkeyPatch) -> None:
    proc, _ = _gate_processor(UNLICENSED)
    drop = _real_write(proc, monkeypatch)
    graph = proc.data_store_provider.graph_provider
    graph.kh_scope_mark_changed = AsyncMock(side_effect=[ConnectionError("stamps down"), None])

    with pytest.raises(ConnectionError):
        await proc.apply_licence_gate(CONNECTOR, full_sync=False)

    # The write landed: the stored app now carries the limit, so the next start runs the refreshes alone.
    graph.get_document = AsyncMock(return_value=_app(limit=AccessLimit.CREATOR.value))
    await proc.apply_licence_gate(CONNECTOR, full_sync=False)

    assert proc.data_store_provider.execute_in_transaction.await_count == 1
    assert graph.kh_scope_mark_changed.await_count == 2
    assert drop.await_count == 2, "the cache is dropped even when the mark failed"


@pytest.mark.asyncio
async def test_a_failed_refresh_of_a_stored_limit_stops_the_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app(limit=AccessLimit.CREATOR.value)
    proc, _ = _gate_processor(UNLICENSED, app)
    _real_write(proc, monkeypatch)
    proc.data_store_provider.graph_provider.kh_scope_mark_changed = AsyncMock(side_effect=ConnectionError("stamps down"))
    gp = _runner_graph(app)
    _wire(proc, gp)
    connector = _connector(proc)
    connector.run_sync = AsyncMock()

    with pytest.raises(ConnectionError):
        await run_sync_task(connector, CONNECTOR, gp, _LOG, start_status=AppStatus.SYNCING.value)

    connector.run_sync.assert_not_awaited()
    proc.data_store_provider.execute_in_transaction.assert_not_awaited()


# ---- while unlicensed: permission writes are skipped, content is not ----

@pytest.mark.asyncio
async def test_record_grants_are_skipped_but_the_record_is_written() -> None:
    proc, tx_store = _gate_processor(UNLICENSED)
    tx_store.replace_edges_to = AsyncMock()
    record = _make_record()
    record.id = "rec-1"
    grant = Permission(type=PermissionType.READ, entity_type=EntityType.USER, email="a@x.com")

    await proc.on_new_records([(record, [grant])])

    tx_store.batch_upsert_records.assert_awaited()
    tx_store.replace_edges_to.assert_not_awaited()
    assert not [c for c in tx_store.batch_create_edges.await_args_list
                if c.kwargs.get("collection") == CollectionNames.PERMISSION.value]
    tx_store.get_user_by_email.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_record_group_keeps_its_stored_grants_and_is_written() -> None:
    proc, tx_store = _gate_processor(UNLICENSED)
    tx_store.replace_edges_to = AsyncMock()
    group = RecordGroup(external_group_id="g1", name="Space", group_type="CONFLUENCE_SPACES",
                        connector_name=Connectors.CONFLUENCE, connector_id=CONNECTOR)

    await proc.on_new_record_groups([(group, [])])  # [] would mean "the source has none" and clear them

    tx_store.batch_upsert_record_groups.assert_awaited()
    tx_store.replace_edges_to.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("inherits", [True, False])
async def test_a_record_group_keeps_its_stored_inherit_edges(inherits: bool) -> None:
    """Neither an edge to its App (top level) nor to its parent group is written or removed while unlicensed."""
    proc, tx_store = _gate_processor(UNLICENSED)
    tx_store.get_record_group_by_external_id = AsyncMock(
        side_effect=lambda **k: RecordGroup(id="rg-parent", external_group_id="parent", name="P", group_type="CONFLUENCE_SPACES",
                                            connector_name=Connectors.CONFLUENCE, connector_id=CONNECTOR)
        if k.get("external_id") == "parent" else None)
    top = RecordGroup(external_group_id="g1", name="Space", group_type="CONFLUENCE_SPACES",
                      connector_name=Connectors.CONFLUENCE, connector_id=CONNECTOR, inherit_permissions=inherits)
    child = RecordGroup(external_group_id="g2", name="Sub", group_type="CONFLUENCE_SPACES", parent_external_group_id="parent",
                        connector_name=Connectors.CONFLUENCE, connector_id=CONNECTOR, inherit_permissions=inherits)

    await proc.on_new_record_groups([(top, None), (child, None)])

    inherit = CollectionNames.INHERIT_PERMISSIONS.value
    assert not [c for c in tx_store.batch_create_edges.await_args_list if c.kwargs.get("collection") == inherit]
    assert not [c for c in tx_store.delete_edge.await_args_list
                if inherit in (*c.args, *c.kwargs.values()) and CollectionNames.APPS.value not in (*c.args, *c.kwargs.values())]
    assert not [c for c in tx_store.delete_edge.await_args_list
                if c.kwargs.get("collection") == inherit]
    assert [c for c in tx_store.batch_create_edges.await_args_list
            if c.kwargs.get("collection") == CollectionNames.BELONGS_TO.value], "placement is still written"


@pytest.mark.asyncio
async def test_a_stored_record_group_keeps_its_access_rule() -> None:
    proc, tx_store = _gate_processor(UNLICENSED)
    tx_store.replace_edges_to = AsyncMock()
    stored = RecordGroup(id="rg-1", external_group_id="g1", name="Space", group_type="CONFLUENCE_SPACES",
                         connector_name=Connectors.CONFLUENCE, connector_id=CONNECTOR, access_rule=AccessRule.RESTRICTED)
    tx_store.get_record_group_by_external_id = AsyncMock(return_value=stored)
    group = RecordGroup(external_group_id="g1", name="Space", group_type="CONFLUENCE_SPACES",
                        connector_name=Connectors.CONFLUENCE, connector_id=CONNECTOR)   # OPEN by default

    await proc.on_new_record_groups([(group, [])])

    written = tx_store.batch_upsert_record_groups.await_args.args[0][0]
    assert written.access_rule is AccessRule.RESTRICTED, "an unlicensed sync does not open a restricted group"


@pytest.mark.asyncio
async def test_a_permission_update_leaves_the_records_access() -> None:
    proc, tx_store = _gate_processor(UNLICENSED)
    tx_store.get_edges_from_node.return_value = [{"_to": "recordGroups/g1"}]
    tx_store.replace_record_permissions = AsyncMock()
    record = _make_record()
    record.id = "rec-1"

    await proc.on_updated_record_permissions(record, [Permission(type=PermissionType.READ, entity_type=EntityType.ORG)])

    tx_store.replace_record_permissions.assert_not_awaited()
    tx_store.batch_update_nodes.assert_not_awaited()  # the access rule


@pytest.mark.asyncio
async def test_a_slack_file_keeps_its_share_edges_on_a_permission_update() -> None:
    """A Slack file lists every channel it is shared to (``shared_groups_complete``): licensed, a channel it left loses
    its edges. Unlicensed, no share or group edge is written or removed."""
    proc, tx_store = _gate_processor(UNLICENSED, _app("SLACK WORKSPACE"))
    tx_store.get_edges_from_node.return_value = [{"_to": "recordGroups/c-old"}]
    tx_store.get_record_group_by_external_id.return_value = MagicMock(id="c-new")
    tx_store.replace_record_permissions = AsyncMock()
    proc._drop_shared_groups = AsyncMock()
    record = _make_record(connector_name=Connectors.SLACK_WORKSPACE, external_record_group_id="c-new")
    record.id = "rec-1"
    record.shared_with_me_record_group_ids = ["c-new"]
    record.shared_groups_complete = True

    await proc.on_updated_record_permissions(record, [])

    proc._drop_shared_groups.assert_not_awaited()
    tx_store.create_record_group_relation.assert_not_awaited()
    tx_store.create_inherit_permissions_relation_record_group.assert_not_awaited()
    tx_store.replace_record_permissions.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_record_write_leaves_its_inherit_and_share_edges_as_stored() -> None:
    proc, tx_store = _gate_processor(UNLICENSED, _app("SLACK WORKSPACE"))
    tx_store.link_record_to_group = AsyncMock(return_value=0)
    proc._drop_shared_groups = AsyncMock()
    stored = _make_record(connector_name=Connectors.SLACK_WORKSPACE)
    stored.id = "rec-1"
    stored.record_group_id = "c-old"
    record = _make_record(connector_name=Connectors.SLACK_WORKSPACE)
    record.id = "rec-1"
    record.shared_with_me_record_group_ids = ["c-new"]
    record.shared_groups_complete = True

    await proc._link_record_to_group(record, "c-old", tx_store, stored)

    assert tx_store.link_record_to_group.await_args.kwargs["inherit"] is None, "the inherit edge is left alone"
    proc._drop_shared_groups.assert_not_awaited()
    tx_store.create_record_group_relation.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_issue_keeps_its_stored_access_group_and_rule() -> None:
    """The payload's rule and access group are not applied: the stored group is kept (and counted as seen by
    ``_keep_access_group``), the stored rule is written back, and no access-group edge is touched."""
    from app.config.constants.arangodb import AccessRule
    from app.models.entities import TicketRecord

    proc, tx_store = _gate_processor(UNLICENSED)
    stored = _make_record(access_rule=AccessRule.RESTRICTED)
    stored.id = "rec-1"
    tx_store.get_record_by_external_id = AsyncMock(return_value=stored)
    proc._keep_access_group = AsyncMock()
    proc._apply_access_group = AsyncMock()
    written: list[AccessRule] = []

    async def body(record: object, *_a: object, **_k: object) -> tuple:
        written.append(record.access_rule)
        return record, []

    proc._process_record_body = body
    issue = TicketRecord(
        org_id="org-1", external_record_id="ext-1", record_name="JIRA-1", origin="CONNECTOR",
        connector_name=Connectors.JIRA, connector_id=CONNECTOR, record_type="TICKET", version=1,
        mime_type="text/plain", access_rule=AccessRule.OPEN, access_group_external_id="level-new",
    )

    await proc._process_record(issue, [], tx_store)

    proc._keep_access_group.assert_awaited_once()
    proc._apply_access_group.assert_not_awaited()
    assert written == [AccessRule.RESTRICTED]


@pytest.mark.asyncio
async def test_a_record_that_moves_while_unlicensed_stops_inheriting_its_old_parent() -> None:
    """A later licensed sync sees the new parent as stored and would never remove the edge to the old one; no edge
    to the new parent is written while unlicensed."""
    proc, tx_store = _gate_processor(UNLICENSED)
    old_parent, new_parent = _make_record(external_record_id="p-old"), _make_record(external_record_id="p-new")
    old_parent.id, new_parent.id = "rec-old", "rec-new"
    tx_store.get_record_by_external_id = AsyncMock(
        side_effect=lambda connector_id, external_id: {"p-old": old_parent, "p-new": new_parent}[external_id])
    existing = _make_record(parent_external_record_id="p-old")
    existing.id = "rec-1"
    record = _make_record(parent_external_record_id="p-new")
    record.id = "rec-1"

    await proc._handle_parent_record(record, tx_store, existing)

    tx_store.delete_inherit_permissions_relation_record.assert_awaited_once_with("rec-1", "rec-old")
    tx_store.create_inherit_permissions_relation_record.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("skipped", [True, False])
async def test_a_child_of_a_deleted_record_follows_the_skip_its_run_holds(skipped: bool) -> None:
    """A run that skipped a write skips to its end, so with the licence back it still gives no child a new parent's readers."""
    proc, tx_store = _gate_processor(UNLICENSED if skipped else LICENSED, _app(limit=AccessLimit.CREATOR.value))
    tx_store.get_nodes_by_field_in = AsyncMock(return_value=[_app()])
    with _in_run(), permission_skip_scope():
        assert await proc.skips_permission_writes(CONNECTOR) is skipped
        proc.config_service = _config(LICENSED)
        await proc._reparent_orphans(
            tx_store, [{"record_id": "child-1", "record_group_id": "rg-1", "inherits": True}], CONNECTOR)

    inherits = tx_store.create_inherit_permissions_relation_record_group
    assert [c.args for c in inherits.await_args_list] == ([] if skipped else [("child-1", "rg-1")])


@pytest.mark.asyncio
async def test_an_issue_moved_while_unlicensed_keeps_its_held_level_seen() -> None:
    """Filed in another project now, it names no level, and the level group it still inherits counts as seen, so the
    unlink after a full sync does not drop that level's grants."""
    from app.models.entities import TicketRecord

    proc, tx_store = _gate_processor(UNLICENSED)
    with _in_run():
        assert await proc.skips_permission_writes(CONNECTOR) is True
    stored = _make_record()
    stored.id, stored.record_group_id = "rec-1", "project-old"
    tx_store.get_record_by_external_id = AsyncMock(return_value=stored)
    tx_store.get_edges_from_node = AsyncMock(return_value=[{"_to": "recordGroups/level-1"}, {"_to": "recordGroups/project-old"}])
    tx_store.get_record_group_by_external_id = AsyncMock(return_value=MagicMock(id="project-new"))
    proc._note_full_sync_seen = MagicMock()
    issue = TicketRecord(
        org_id="org-1", external_record_id="ext-1", record_name="JIRA-1", origin="CONNECTOR",
        connector_name=Connectors.JIRA, connector_id=CONNECTOR, record_type="TICKET", version=1,
        mime_type="text/plain", external_record_group_id="PROJ-NEW",
    )

    await proc._keep_access_group(issue, tx_store)

    assert issue.access_group_external_id == ""
    proc._note_full_sync_seen.assert_called_once_with(CONNECTOR, CollectionNames.RECORD_GROUPS.value, "level-1")


@pytest.mark.asyncio
async def test_memberships_are_not_replaced_after_a_run_that_skipped_one() -> None:
    """Licensed again before the full sync ended: a membership skipped earlier in the run is missing from the list,
    so the stored members stay."""
    proc, tx_store = _gate_processor(LICENSED)
    proc._permissions_skipped = {CONNECTOR}
    run = MagicMock(group_memberships={"g1": {"u1": ("s1", "a@x.com")}}, groups_members_unsure=set(),
                    groups_written_without_members=set())

    await proc.finish_full_sync_memberships(CONNECTOR, run)

    tx_store.replace_edges_to.assert_not_awaited()
    tx_store.get_nodes_by_filters.assert_not_awaited()


@pytest.mark.asyncio
async def test_groups_roles_and_links_are_skipped() -> None:
    proc, tx_store = _gate_processor(UNLICENSED)
    user = AppUser(app_name=Connectors.JIRA, connector_id=CONNECTOR, source_user_id="s1", email="a@x.com", full_name="A")
    group = AppUserGroup(app_name=Connectors.JIRA, connector_id=CONNECTOR, source_user_group_id="g1", name="G")
    role = AppRole(app_name=Connectors.JIRA, connector_id=CONNECTOR, source_role_id="r1", name="R")

    await proc.on_new_app_users([user])
    await proc.on_new_user_groups([(group, [user])])
    await proc.on_new_app_roles([(role, [user])])
    await proc.batch_upsert_user_groups([group])
    await proc.on_external_app_users(["x@y.com"], CONNECTOR)
    await proc.withdraw_app_user_access(CONNECTOR, [user], drop_grants=True)
    linked = await proc.link_authenticator_to_source_user(
        CONNECTOR, "u-creator", "src@x.com", "s9", Connectors.JIRA, presence=Presence.UNKNOWN,
    )
    assert linked.outcome is AuthenticatorLink.UNCHANGED
    await proc.unlink_authenticator(CONNECTOR)
    assert await proc.reap_external_app_users(CONNECTOR) == 0
    await proc.ensure_team_app_edge(CONNECTOR)
    await proc.withdraw_team_app_edge(CONNECTOR)
    assert await proc.on_user_group_member_added("g1", "a@x.com", PermissionType.READ, CONNECTOR) is False
    assert await proc.on_user_group_member_removed("g1", "a@x.com", CONNECTOR) is False
    assert await proc.create_user_group_membership("s1", "g1", CONNECTOR) is False
    assert await proc.on_user_group_deleted("g1", CONNECTOR) is False
    assert await proc.on_app_role_deleted("r1", CONNECTOR) is False
    assert await proc.update_user_group_name("g1", "New", CONNECTOR) is False
    assert await proc.migrate_group_permissions_to_user("g1", "a@x.com", CONNECTOR) is False
    await proc.migrate_group_to_user_by_external_id("g1", "a@x.com", CONNECTOR)
    await proc.finish_full_sync_memberships(CONNECTOR, MagicMock())
    await proc.delete_edges_between_collections("u1", "users", "permission", "roles", connector_id=CONNECTOR)

    assert _no_writes(tx_store) == []
    proc.data_store_provider.transaction.assert_not_called()


@pytest.mark.asyncio
async def test_grant_edits_and_withdrawals_are_skipped() -> None:
    proc, tx_store = _gate_processor(UNLICENSED)
    record = _make_record()
    record.id = "rec-1"
    grant = Permission(type=PermissionType.READ, entity_type=EntityType.USER, email="a@x.com")

    await proc.add_permission_to_record(record, [grant])
    assert await proc.upsert_permission_edge("u1", "users", "rec-1", RECORDS, grant, connector_id=CONNECTOR) is None
    await proc.delete_permission_from_record("rec-1", "a@x.com", CONNECTOR)
    await proc.delete_group_permission_from_record("rec-1", "g1", CONNECTOR)
    await proc.delete_principal_permission_from_record("rec-1", "a@x.com", CONNECTOR)
    assert await proc.remove_user_grants_from_records(["rec-1"], {"a@x.com"}, CONNECTOR) == 0
    await proc.stop_inheriting_permissions("rec-1", CONNECTOR)
    assert await proc.forget_record_place(MagicMock(connector_id=CONNECTOR)) is False
    await proc.resume_inheriting_permissions("rec-1", CONNECTOR, parent_record_id="rec-0")
    assert await proc.remove_user_access_to_connector(CONNECTOR, "a@x.com") == 0
    await proc.remove_user_grants(CONNECTOR, "u1", ["rec-1"])
    assert await proc.withdraw_user_from_connector(CONNECTOR, "u1") == 0
    await proc.remove_user_access_to_record(CONNECTOR, "ext-1", "u1")

    assert _no_writes(tx_store) == []


@pytest.mark.asyncio
async def test_announced_revocations_and_ungranted_records_keep_their_grants() -> None:
    """Box's event revocations, ungranted-record and owner sweeps, and "Shared with me" links change access too: skipped
    while unlicensed. A full sync rewrites all of them."""
    proc, tx_store = _gate_processor(UNLICENSED)

    assert await proc.remove_principal_grant(CONNECTOR, "ext-1", "USER", "u-1") == 0
    assert await proc.remove_grants_from_records(["rec-1"], CONNECTOR) == 0
    assert await proc.remove_grants_on_records_owned_by(CONNECTOR, ["a@x.com"], ["drive-1"]) == 0
    assert await proc.link_shared_records(CONNECTOR, "swm-1", ["ext-1"]) == 0
    await proc.remove_open_access_from_record_group(CONNECTOR, "group-1", readers_too=True)

    assert _no_writes(tx_store) == []
    tx_store.get_record_by_external_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_shared_with_me_unlink_still_runs_while_unlicensed() -> None:
    """It only narrows, and the full sync that lifts the limit does not prune these edges: skipped, a share taken away
    while unlicensed would still be a membership after the limit lifts."""
    proc, tx_store = _gate_processor(UNLICENSED)
    tx_store.get_record_group_by_external_id = AsyncMock(return_value=None)

    assert await proc.unlink_shared_records_except(CONNECTOR, "swm-1", []) == 0

    tx_store.get_record_group_by_external_id.assert_awaited_once()


@pytest.mark.asyncio
async def test_licensed_again_writes_resume_while_the_limit_is_still_set() -> None:
    proc, tx_store = _gate_processor(LICENSED, _app(limit=AccessLimit.CREATOR.value))
    user = AppUser(app_name=Connectors.JIRA, connector_id=CONNECTOR, source_user_id="s1", email="a@x.com", full_name="A")

    await proc.on_new_app_users([user])

    tx_store.batch_upsert_app_users.assert_awaited_once()


# ---- the full sync: the unlink keeps what was skipped; the limit lifts only after a licensed one ----

class _Connector(MagicMock):
    """A connector type that registers its own permission model, which lifting the limit puts back."""

    _connector_metadata = {"config": {"permissionModel": PermissionModel.RECORD_GROUP_LEVEL.value}}


def _connector(proc: DataSourceEntitiesProcessor, *, writes: bool = True, coverage: FullSyncCoverage | None = None,
               skip_during_run: bool = False) -> MagicMock:
    connector = _Connector()
    connector.data_entities_processor = proc
    connector.full_sync_coverage = MagicMock(return_value=coverage or FullSyncCoverage())

    async def run_sync() -> None:
        if writes:
            proc._note_full_sync_seen(CONNECTOR, RECORDS, "r1")
        if skip_during_run:
            proc.config_service = _config(UNLICENSED)
            await proc.on_new_app_users([AppUser(
                app_name=Connectors.JIRA, connector_id=CONNECTOR, source_user_id="s1", email="a@x.com", full_name="A",
            )])
            proc.config_service = _config(LICENSED)

    connector.run_sync = run_sync
    return connector


def _runner_graph(app: dict) -> AsyncMock:
    gp = AsyncMock()
    gp.get_document = AsyncMock(return_value=app)
    gp.unlink_nodes_missed_by_full_sync = AsyncMock(return_value=(0, True))
    gp.update_node = AsyncMock(return_value=True)
    gp.keys_with_edges = AsyncMock(return_value=set())      # nothing seen gives anyone access
    gp.edge_neighbors = AsyncMock(return_value={})
    return gp


def _wire(proc: DataSourceEntitiesProcessor, gp: AsyncMock) -> None:
    proc.data_store_provider.graph_provider.get_document = gp.get_document
    proc.data_store_provider.graph_provider.update_node = gp.update_node


@pytest.mark.asyncio
async def test_the_limit_stays_after_a_licensed_incremental_sync_and_lifts_after_the_licensed_full_sync() -> None:
    app = _app(limit=AccessLimit.CREATOR.value)
    proc, _ = _gate_processor(LICENSED, app)
    gp = _runner_graph(app)
    _wire(proc, gp)

    await run_sync_task(_connector(proc), CONNECTOR, gp, _LOG, start_status=AppStatus.SYNCING.value)
    proc.clear_access_limit.assert_not_awaited()
    assert any(c.args[2].get(ConnectorStateKeys.PENDING_FULL_SYNC) for c in gp.update_node.await_args_list)

    await run_sync_task(_connector(proc), CONNECTOR, gp, _LOG, start_status=AppStatus.FULL_SYNCING.value)
    proc.clear_access_limit.assert_awaited_once_with(CONNECTOR, PermissionModel.RECORD_GROUP_LEVEL)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "skipped_during_run", "incomplete", "shares_unsettled", "partial_listing", "wrote_nothing", "unlicensed_at_end",
        "sync_points_not_reset", "access_kept",
    ],
)
async def test_a_full_sync_that_may_not_have_rewritten_everything_keeps_the_limit(
    case: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app(limit=AccessLimit.CREATOR.value)
    proc, _ = _gate_processor(LICENSED, app)
    gp = _runner_graph(app)
    _wire(proc, gp)
    connector = _connector(
        proc,
        writes=case != "wrote_nothing",
        coverage={
            "incomplete": FullSyncCoverage(complete=False),
            "shares_unsettled": FullSyncCoverage(window_start_ms=1_700_000_000_000),
            # A record the source no longer lists kept grants the run did not rewrite.
            "partial_listing": FullSyncCoverage(lists_everything=False),
        }.get(case),
        skip_during_run=case == "skipped_during_run",
    )
    original = connector.run_sync
    ran: list[bool] = []

    async def run() -> None:
        await original()
        ran.append(True)
        if case == "unlicensed_at_end":
            proc.config_service = _config(UNLICENSED)
        if case == "access_kept":
            connector.kept_unread_access = True   # a user whose access read failed kept their stored grants

    connector.run_sync = run
    # The shares outside the window could not all be confirmed or dropped.
    monkeypatch.setattr(sync_runner, "settle_shares_outside_window", AsyncMock(return_value=case != "shares_unsettled"))
    await run_sync_task(
        connector, CONNECTOR, gp, _LOG, start_status=AppStatus.FULL_SYNCING.value,
        sync_points_reset=case != "sync_points_not_reset",
    )

    assert ran == [True], "the connector's sync ran to its end"
    proc.clear_access_limit.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_partly_listing_limited_connector_is_not_owed_full_syncs_that_cannot_lift_it() -> None:
    """Each would list the same part and keep the limit, so owing one would make every other sync a full one."""
    app = _app(limit=AccessLimit.CREATOR.value)
    proc, _ = _gate_processor(LICENSED, app)
    gp = _runner_graph(app)
    _wire(proc, gp)
    partial = FullSyncCoverage(lists_everything=False)

    await run_sync_task(_connector(proc, coverage=partial), CONNECTOR, gp, _LOG, start_status=AppStatus.SYNCING.value)
    await run_sync_task(_connector(proc, coverage=partial), CONNECTOR, gp, _LOG, start_status=AppStatus.FULL_SYNCING.value)

    assert not any(c.args[2].get(ConnectorStateKeys.PENDING_FULL_SYNC) for c in gp.update_node.await_args_list)
    proc.clear_access_limit.assert_not_awaited()


def _notes_kept(gp: AsyncMock) -> int:
    return sum(c.args[2].get(ConnectorStateKeys.ACCESS_LIMIT_KEPT) is True for c in gp.update_node.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["incomplete", "access_kept", "wrote_nothing"])
async def test_a_licensed_full_sync_that_cannot_lift_the_limit_is_noted_apart_from_the_action_items(
    case: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The grants the source may have withdrawn were not rewritten, so the limit stays and the admin is told: also after
    a run that listed nothing, which leaves every stored link as it is. A run that
    skipped part of the source owes one retry first, which may still lift it."""
    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())
    app = _app(limit=AccessLimit.CREATOR.value)
    proc, _ = _gate_processor(LICENSED, app)
    gp = _runner_graph(app)
    _wire(proc, gp)

    async def run(start_status: AppStatus) -> None:
        connector = _connector(proc, coverage=FullSyncCoverage(complete=case != "incomplete"), writes=case != "wrote_nothing")
        connector.kept_unread_access = case == "access_kept"
        connector.last_action_items = []        # a type that sets its whole list on every run
        await run_sync_task(connector, CONNECTOR, gp, _LOG, start_status=start_status.value)

    if case == "incomplete":
        await run(AppStatus.FULL_SYNCING)
        assert _notes_kept(gp) == 0
        assert any(c.args[2].get(ConnectorStateKeys.PENDING_FULL_SYNC) for c in gp.update_node.await_args_list)
    await run(AppStatus.FULL_SYNCING)
    proc.clear_access_limit.assert_not_awaited()
    assert _notes_kept(gp) == 1

    await run(AppStatus.SYNCING)
    assert not any(c.args[2].get(ConnectorStateKeys.ACCESS_LIMIT_KEPT, True) is not True for c in gp.update_node.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize(("limit", "said"), [(None, {"accessLimitKept": None, "accessLimitHeldBy": None}), (AccessLimit.CREATOR.value, {})])
async def test_only_lifting_the_limit_takes_the_note_away(limit: str | None, said: dict) -> None:
    from app.connectors.core.base.data_store.graph_data_store import (
        GraphTransactionStore,
    )

    graph = AsyncMock()
    graph.get_document = AsyncMock(return_value={})
    graph.update_node_fields_if_match = AsyncMock(return_value=True)
    await GraphTransactionStore(graph, "txn").set_app_access_limit(CONNECTOR, limit, None)
    assert graph.update_node_fields_if_match.await_args.args[2] == {"accessLimit": limit, **said}
    graph.update_node.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_close_keeps_the_note_of_the_limit_and_the_reopening_takes_it_away() -> None:
    from app.connectors.core.base.data_store.graph_data_store import (
        GraphTransactionStore,
    )

    graph = AsyncMock()
    graph.update_node_fields_if_match = AsyncMock(return_value=True)
    store = GraphTransactionStore(graph, "txn")

    graph.get_document = AsyncMock(return_value={"accessLimit": "CREATOR", "accessLimitKept": True})
    assert await store.close_app_until_checked(CONNECTOR)
    assert graph.update_node_fields_if_match.await_args.args[2] == {"accessLimit": "NONE", "accessCheckPending": True}

    graph.get_document = AsyncMock(return_value={"accessLimit": "NONE", "accessCheckPending": True, "accessLimitKept": True})
    store.get_ingest_old_texts = AsyncMock(return_value=[])  # no item waits with an earlier text
    with for_org("org-1", job="test"):
        assert await store.reopen_checked_app(CONNECTOR, "RECORD_LEVEL", only_unshared=False)
    store.get_ingest_old_texts.assert_awaited_once()
    assert graph.update_node_fields_if_match.await_args.args[2] == {
        "accessLimit": None, "permissionModel": "RECORD_LEVEL", "accessCheckPending": None,
        "accessLimitKept": None, "accessLimitHeldBy": None,
    }
    graph.update_node.assert_not_awaited()


@pytest.mark.parametrize(("fields", "codes"), [
    ({"accessLimit": "CREATOR", "accessLimitKept": True}, ["folder_filter_unmatched", "access_limit_kept"]),
    ({"accessLimit": "CREATOR", "accessLimitKept": True, "accessLimitHeldBy": '{"groups": 2}'},
     ["folder_filter_unmatched", "access_limit_held"]),
    ({"accessLimit": "CREATOR", "accessLimitKept": True, "accessLimitHeldBy": "not json"},
     ["folder_filter_unmatched", "access_limit_kept"]),
    ({"accessLimit": "CREATOR"}, ["folder_filter_unmatched"]),
    ({"accessLimit": None, "accessLimitKept": True}, ["folder_filter_unmatched"]),
])
def test_the_card_shows_why_the_limit_stays_beside_the_stored_items(fields: dict, codes: list[str]) -> None:
    from app.connectors.core.registry.connector_registry import _shown_action_items

    stored = json.dumps([{"code": "folder_filter_unmatched", "title": "T", "message": "M"}])
    assert [i["code"] for i in _shown_action_items({"actionItems": stored, **fields})] == codes


def test_the_card_says_how_many_of_each_kind_keep_the_limit_on() -> None:
    from app.connectors.core.base.connector.connector_service import (
        access_limit_kept_item,
    )

    item = access_limit_kept_item(json.dumps({"groups": 2, "roles": 1, "recordGroups": 4, "records": 30}))
    assert item["params"] == {"groups": "3", "places": "4", "items": "30"}
    assert "Groups and roles: 3. Folders, channels and spaces: 4. Files and other items: 30." in item["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [{"records": 2}, None])
async def test_what_kept_the_limit_on_is_stored_for_the_card(held: dict | None) -> None:
    gp = AsyncMock(update_node=AsyncMock(return_value=True))
    await sync_runner._note_access_limit_kept(gp, CONNECTOR, _LOG, held)
    assert gp.update_node.await_args.args[2] == {
        "accessLimitKept": True, "accessLimitHeldBy": json.dumps(held) if held else None}


@pytest.mark.asyncio
@pytest.mark.parametrize("licence", [LICENSED, UNLICENSED])
@pytest.mark.parametrize("written", [True, False])
async def test_a_creator_limit_stored_with_an_app_level_model_is_put_right_before_the_sync(licence: object, written: bool) -> None:
    """The sync does not start when the write is refused."""
    app = _app(limit=AccessLimit.CREATOR.value, model=PermissionModel.APP_LEVEL.value)
    proc, _ = _gate_processor(licence, app)
    proc.set_model_under_limit = AsyncMock(return_value=written)
    with contextlib.nullcontext() if written else pytest.raises(GraphWriteError):
        await proc.apply_licence_gate(CONNECTOR, full_sync=True)
    proc.set_model_under_limit.assert_awaited_once_with(CONNECTOR, AccessLimit.CREATOR.value, PermissionModel.RECORD_LEVEL)
    proc.set_access_limit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("window_start_ms", [1_700_000_000_000, int(30 * 86_400_000)])
async def test_a_date_windowed_full_sync_settles_the_shares_outside_its_window_then_lifts(
    window_start_ms: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Slack always applies a window (30 days without a filter): its full sync must still be able to lift the limit, and
    is owed like any other. The shares of the records it did not read are settled first."""
    app = _app(limit=AccessLimit.CREATOR.value)
    proc, _ = _gate_processor(LICENSED, app)
    gp = _runner_graph(app)
    _wire(proc, gp)
    windowed = FullSyncCoverage(window_start_ms=window_start_ms)
    settle = AsyncMock(return_value=True)
    monkeypatch.setattr(sync_runner, "settle_shares_outside_window", settle)

    await run_sync_task(_connector(proc, coverage=windowed), CONNECTOR, gp, _LOG, start_status=AppStatus.SYNCING.value)
    assert any(c.args[2].get(ConnectorStateKeys.PENDING_FULL_SYNC) for c in gp.update_node.await_args_list)
    proc.clear_access_limit.assert_not_awaited()

    await run_sync_task(_connector(proc, coverage=windowed), CONNECTOR, gp, _LOG, start_status=AppStatus.FULL_SYNCING.value)
    settle.assert_awaited_once()
    assert settle.await_args.args[4] == windowed
    proc.clear_access_limit.assert_awaited_once_with(CONNECTOR, PermissionModel.RECORD_GROUP_LEVEL)


@pytest.mark.asyncio
@pytest.mark.parametrize("signal", ["stop_requested", "lost"])
@pytest.mark.parametrize("during", ["removal", "settling_shares", "settling_shares_unsettled"])
async def test_a_run_stopped_while_it_finishes_does_not_lift_the_limit(
    signal: str, during: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It is recorded as stopped and owes a full sync, so that one lifts the limit; it is not noted as kept either."""
    app = _app(limit=AccessLimit.CREATOR.value)
    proc, _ = _gate_processor(LICENSED, app)
    gp = _runner_graph(app)
    _wire(proc, gp)
    lease = SyncLease(CONNECTOR, "tok", 1)

    async def removal(*_a: object, **_k: object) -> tuple[int, bool]:
        if during == "removal":
            getattr(lease, signal).set()
        return 0, True

    async def settle(*_a: object, **_k: object) -> bool:
        if during != "removal":
            getattr(lease, signal).set()
        return during != "settling_shares_unsettled"

    gp.unlink_nodes_missed_by_full_sync = AsyncMock(side_effect=removal)
    monkeypatch.setattr(sync_runner, "settle_shares_outside_window", settle)

    await run_sync_task(
        _connector(proc), CONNECTOR, gp, _LOG, start_status=AppStatus.FULL_SYNCING.value, lease=lease, coordinator=AsyncMock(),
    )

    gp.unlink_nodes_missed_by_full_sync.assert_awaited_once()
    proc.clear_access_limit.assert_not_awaited()
    assert not any(ConnectorStateKeys.ACCESS_LIMIT_KEPT in c.args[2] for c in gp.update_node.await_args_list)


@pytest.mark.asyncio
async def test_a_failed_licence_read_stops_the_sync_before_the_source_is_read() -> None:
    app = _app()
    proc, _ = _gate_processor(UNLICENSED, app)
    proc.config_service.get_config = AsyncMock(side_effect=ConnectionError("store down"))
    gp = _runner_graph(app)
    _wire(proc, gp)
    connector = _connector(proc)
    connector.run_sync = AsyncMock()

    with pytest.raises(ConnectionError):
        await run_sync_task(connector, CONNECTOR, gp, _LOG, start_status=AppStatus.SYNCING.value)

    connector.run_sync.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failed_limit_write_stops_the_sync() -> None:
    app = _app()
    proc, _ = _gate_processor(UNLICENSED, app)
    proc.set_access_limit = AsyncMock(side_effect=ConnectionError("write refused"))
    gp = _runner_graph(app)
    _wire(proc, gp)
    connector = _connector(proc)
    connector.run_sync = AsyncMock()

    with pytest.raises(ConnectionError):
        await run_sync_task(connector, CONNECTOR, gp, _LOG, start_status=AppStatus.SYNCING.value)

    connector.run_sync.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_unlicensed_full_sync_keeps_the_groups_and_roles_it_did_not_write() -> None:
    app = _app()
    proc, tx_store = _gate_processor(UNLICENSED, app)
    tx_store.get_nodes_by_filters = AsyncMock(side_effect=lambda collection, *_a, **_k: [
        {"_key": f"{collection}-1"}, {"id": f"{collection}-2"},
    ])
    gp = _runner_graph(app)
    _wire(proc, gp)
    connector = _connector(proc)
    original = connector.run_sync

    async def run_sync() -> None:
        await original()
        group = AppUserGroup(app_name=Connectors.JIRA, connector_id=CONNECTOR, source_user_group_id="g1", name="G")
        await proc.on_new_user_groups([(group, [])])

    connector.run_sync = run_sync

    await run_sync_task(connector, CONNECTOR, gp, _LOG, start_status=AppStatus.FULL_SYNCING.value)

    seen = gp.unlink_nodes_missed_by_full_sync.await_args.args[1]
    assert seen[GROUPS] >= {f"{GROUPS}-1", f"{GROUPS}-2"}
    assert seen[ROLES] >= {f"{ROLES}-1", f"{ROLES}-2"}
    assert seen[RECORDS] == {"r1"}


@pytest.mark.asyncio
async def test_a_licensed_full_sync_unlinks_groups_as_before() -> None:
    proc, tx_store = _gate_processor(LICENSED)
    tx_store.get_nodes_by_filters = AsyncMock()
    gp = _runner_graph(_app())
    _wire(proc, gp)

    await run_sync_task(_connector(proc), CONNECTOR, gp, _LOG, start_status=AppStatus.FULL_SYNCING.value)

    tx_store.get_nodes_by_filters.assert_not_awaited()
    assert not gp.unlink_nodes_missed_by_full_sync.await_args.args[1].get(GROUPS)


# ---- the startup sweep ----

def _registry(licence: object, documents: list[dict]) -> tuple[ConnectorRegistry, MagicMock]:
    container = MagicMock()
    container.logger.return_value = _LOG
    container.config_service.return_value = _config(licence)
    data_store = MagicMock()
    data_store.graph_provider.kh_scope_mark_changed = AsyncMock()
    container.data_store = AsyncMock(return_value=data_store)
    registry = ConnectorRegistry(container)
    return registry, container


@pytest.mark.asyncio
async def test_the_startup_sweep_limits_every_unlicensed_company_wide_connector(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=_LOG.name)
    written: list[tuple[str, AccessLimit]] = []

    async def record(self: DataSourceEntitiesProcessor, connector_id: str, limit: AccessLimit) -> None:
        if connector_id == "broken":
            raise ConnectionError("write refused")
        written.append((connector_id, limit))

    monkeypatch.setattr(DataSourceEntitiesProcessor, "set_access_limit", record)
    monkeypatch.setattr(_NOTIFY, AsyncMock())
    docs = [
        {"_key": "done", "type": "JIRA", "scope": "team", "accessLimit": "CREATOR", "permissionModel": "RECORD_LEVEL"},
        {"_key": "jira", "type": "JIRA", "scope": "team"},
        {"_key": "broken", "type": "JIRA", "scope": "team"},
        {"_key": "conf", "type": "CONFLUENCE", "scope": "team", "accessLimit": "CREATOR"},
        {"_key": "s3", "type": "S3", "scope": "team"},
        {"_key": "kb", "type": "KB", "scope": "team"},
        {"_key": "mine", "type": "JIRA", "scope": "personal"},
    ]
    registry, container = _registry(UNLICENSED, docs)

    await registry._limit_unlicensed_connectors("org-1", docs)

    assert written == [("jira", AccessLimit.CREATOR)]
    assert "3 company-wide connector(s) limited (accessLimit), 1 failed" in caplog.text
    graph = (await container.data_store()).graph_provider
    # limited already, whatever model is stored: refreshed, not written
    assert [c.args for c in graph.kh_scope_mark_changed.await_args_list] == [("done",), ("conf",)]


@pytest.mark.asyncio
@pytest.mark.parametrize("licence", [None, LICENSED])
async def test_the_startup_sweep_changes_nothing_when_licensed_or_not_checked_yet(
    licence: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_limit = AsyncMock()
    monkeypatch.setattr(DataSourceEntitiesProcessor, "set_access_limit", set_limit)
    docs = [{"_key": "jira", "type": "JIRA", "scope": "team"}]
    registry, container = _registry(licence, docs)

    await registry._limit_unlicensed_connectors("org-1", docs)

    set_limit.assert_not_awaited()
    container.data_store.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failed_licence_read_at_startup_is_logged_not_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    set_limit = AsyncMock()
    monkeypatch.setattr(DataSourceEntitiesProcessor, "set_access_limit", set_limit)
    docs = [{"_key": "jira", "type": "JIRA", "scope": "team"}]
    registry, container = _registry(None, docs)
    container.config_service.return_value.get_config = AsyncMock(side_effect=ConnectionError("down"))

    await registry._limit_unlicensed_connectors("org-1", docs)

    set_limit.assert_not_awaited()
