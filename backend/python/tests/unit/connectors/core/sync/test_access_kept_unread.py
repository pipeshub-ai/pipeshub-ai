"""A full sync lifts a licence access limit only when it read all the access it keeps (``access_kept_unread``).

The real ``_lift_access_limit`` and the real processor, driven by the connectors' own keep code over a stand-in store."""

from __future__ import annotations

import ast
import logging
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import app
from app.config.constants.arangodb import (
    AccessLimit,
    CollectionNames,
    Connectors,
    OriginTypes,
)
from app.connectors.core.sync import shares_outside_window, sync_runner
from app.connectors.core.sync.access_kept_unread import access_kept_unread
from app.connectors.core.sync.full_sync_coverage import (
    ACCESS_LIMIT_HELD,
    ACCESS_PLACED,
    ACCESS_READ,
    INHERITANCE_KEPT,
    FullSyncCoverage,
    FullSyncSeen,
)
from app.connectors.sources.atlassian.jira_cloud.connector import JiraConnector
from app.connectors.sources.atlassian.jira_data_center.connector import (
    JiraDataCenterConnector,
)
from app.connectors.sources.dropbox.connector import DropboxConnector
from app.connectors.sources.google.drive.team.connector import GoogleDriveTeamConnector
from app.connectors.sources.microsoft.onedrive.connector import OneDriveConnector
from app.connectors.sources.microsoft.sharepoint_online.connector import (
    SharePointConnector,
)
from app.connectors.sources.slack.common.bursts import SlackRegroupMixin
from app.connectors.sources.slack.team.connector import SlackConnector
from app.connectors.sources.zendesk.connector import ZendeskConnector
from app.models.entities import (
    AccessRule,
    AppUserGroup,
    FileRecord,
    RecordGroup,
    RecordGroupType,
    RecordType,
)
from app.models.permission import EntityType, Permission, PermissionType
from tests.unit.connectors.core.test_permission_sync_gate import (
    CONNECTOR,
    LICENSED,
    _app,
    _gate_processor,
)

if TYPE_CHECKING:
    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )

GROUPS = CollectionNames.GROUPS.value
ROLES = CollectionNames.ROLES.value
RECORDS = CollectionNames.RECORDS.value
RECORD_GROUPS = CollectionNames.RECORD_GROUPS.value
_LOG = logging.getLogger("test.access_kept_unread")


class _Graph:
    """Which stored nodes have a grant (or members), and which inherit; the reads ``access_kept_unread`` makes."""

    def __init__(self, granted: set[str], inheriting: set[str] = frozenset(), rules: dict[str, str] | None = None,
                 shared: dict[str, set[str]] | None = None) -> None:
        self.granted, self.rules, self.shared = set(granted), rules or {}, shared or {}
        self.inheriting = set(inheriting) | {f"{RECORDS}/{key}" for key in self.shared}

    async def keys_with_edges(self, collection: str, keys: list[str], *, match: tuple[Any, ...], **_: object) -> set[str]:
        (edge,) = match
        held = self.granted if edge.collection == CollectionNames.PERMISSION.value else self.inheriting
        return {key for key in keys if f"{collection}/{key}" in held}

    async def get_nodes_by_field_in(self, collection: str, field: str, values: list[str], **_: object) -> list[dict]:
        assert collection in (RECORDS, RECORD_GROUPS) and field == "_key"
        return [{"_key": v, "accessRule": self.rules.get(v), "recordGroupId": "home"} for v in values]

    async def edge_neighbors(self, collection: str, keys: list[str], *, match: Any, **_: object) -> dict[str, list[str]]:  # noqa: ANN401
        """Each record that inherits does so from the group it is filed in, and from the groups it is ``shared`` into."""
        assert (collection, match.collection) == (RECORDS, CollectionNames.INHERIT_PERMISSIONS.value)
        return {key: [f"{RECORD_GROUPS}/{g}" for g in {"home"} | self.shared.get(key, set())]
                for key in keys if f"{RECORDS}/{key}" in self.inheriting}


def _user_group(key: str) -> AppUserGroup:
    return AppUserGroup(id=key, app_name=Connectors.ZENDESK, connector_id=CONNECTOR, source_user_group_id=key, name=key, org_id="org-1")


def _record_group(key: str) -> RecordGroup:
    return RecordGroup(id=key, org_id="org-1", external_group_id=key, connector_id=CONNECTOR, connector_name=Connectors.JIRA,
                       name=key, group_type=RecordGroupType.PROJECT)


def _licensed() -> tuple[DataSourceEntitiesProcessor, AsyncMock, FullSyncSeen]:
    """A processor in a licensed full sync of a limited connector; every id asked for is stored under itself."""
    proc, tx = _gate_processor(LICENSED, _app(limit=AccessLimit.CREATOR.value))
    proc.lift_access_limit = AsyncMock(return_value=True)
    tx.get_record_group_by_external_id = AsyncMock(side_effect=lambda connector_id, external_id, **_: _record_group(external_id))
    tx.get_user_group_by_external_id = AsyncMock(side_effect=lambda connector_id, external_id, **_: _user_group(external_id))
    tx.get_nodes_by_filters = AsyncMock(side_effect=lambda _c, f, *a, **k: [{"_key": f["externalGroupId"]}])
    proc.get_records_in_record_group = AsyncMock(side_effect=lambda _c, drive, *a, **k: [SimpleNamespace(
        id=f"{drive}-file", external_record_id=f"{drive}-file", parent_external_record_id=None, record_type=RecordType.FILE,
    )])
    return proc, tx, proc.begin_full_sync_run(CONNECTOR)


async def _lifts(proc: DataSourceEntitiesProcessor, seen: FullSyncSeen, graph: object, **fields: object) -> bool:
    connector = MagicMock(data_entities_processor=proc, kept_unread_access=False, **{"current_shared_groups": None, **fields})
    connector.full_sync_coverage = MagicMock(return_value=FullSyncCoverage())
    lifted = await sync_runner._lift_access_limit(connector, proc, CONNECTOR, graph, seen, _LOG)
    assert proc.lift_access_limit.await_count == (1 if lifted else 0)
    return lifted is True


def _self(proc: DataSourceEntitiesProcessor, cls: type, **fields: object) -> MagicMock:
    """A connector with only the parts its keep code uses."""
    return MagicMock(spec=cls, connector_id=CONNECTOR, data_entities_processor=proc, logger=_LOG, **fields)


# ---- the rule ----

@pytest.mark.parametrize("collection", [GROUPS, ROLES, RECORD_GROUPS])
async def test_a_node_seen_without_its_access_read_holds_the_limit_while_it_gives_any(collection: str) -> None:
    seen = FullSyncSeen()
    seen.add(collection, "kept")
    seen.add(collection, "written")
    seen.add(ACCESS_READ, (collection, "written"))
    assert await access_kept_unread(_Graph({f"{collection}/kept", f"{collection}/written"}), seen) == {collection: ["kept"]}
    assert await access_kept_unread(_Graph({f"{collection}/written"}), seen) == {}, "emptied: it gives nobody access"


@pytest.mark.parametrize(("granted", "inherits", "rule", "holds"), [
    (True, False, None, True),
    (False, True, None, True),
    (False, True, AccessRule.STRICT.value, True),
    (False, True, AccessRule.RESTRICTED.value, False),    # closed: it needs a grant of its own
    (True, True, AccessRule.RESTRICTED.value, True),
    (False, False, None, False),
])
async def test_a_kept_record_holds_the_limit_while_anyone_reads_it(granted: bool, inherits: bool, rule: str | None, holds: bool) -> None:
    seen = FullSyncSeen()
    seen.add(RECORDS, "written")
    seen.add(ACCESS_READ, (RECORDS, "written"))
    seen.add(RECORDS, "r")              # nobody said how: it holds by itself
    node = {f"{RECORDS}/r"}
    graph = _Graph({f"{RECORDS}/written"} | (node if granted else set()), node if inherits else set(), {"r": rule} if rule else {})
    assert await access_kept_unread(graph, seen) == ({RECORDS: ["r"]} if holds else {})


@pytest.mark.parametrize(("placed", "inheritance_kept", "node", "holds"), [
    (True, False, {}, False),                                                   # inherits where it is filed
    (True, False, {"granted": {f"{RECORDS}/r"}}, True),                         # a grant of its own nobody read
    (True, False, {"shared": {"r": {"other"}}}, True),                          # a second group nobody read
    (True, False, {"shared": {"r": {"other"}}, "rules": {"r": AccessRule.RESTRICTED.value}}, False),
    (True, True, {}, True),                                                     # the stored inheritance written back
    (False, True, {}, True),
])
async def test_a_record_written_without_its_grants_is_confirmed_only_where_it_is_filed(
    placed: bool, inheritance_kept: bool, node: dict[str, Any], holds: bool,
) -> None:
    seen = FullSyncSeen()
    seen.add(RECORDS, "r")
    if placed:
        seen.add(ACCESS_PLACED, "r")
    if inheritance_kept:
        seen.add(INHERITANCE_KEPT, "r")
    graph = _Graph(**{"granted": set(), "inheriting": {f"{RECORDS}/r"}, **node})
    assert await access_kept_unread(graph, seen) == ({RECORDS: ["r"]} if holds else {})
    seen.add(ACCESS_READ, (RECORDS, "r"))
    assert await access_kept_unread(graph, seen) == {}, "its whole list was read elsewhere in this sync"


@pytest.mark.parametrize(("marks", "rule", "holds"), [
    ((), None, True),                                       # kept: what it inherits was not read
    ((), AccessRule.RESTRICTED.value, False),               # closed: it needs a grant of its own
    ((ACCESS_PLACED,), None, False),                        # this sync wrote where it inherits from
    ((ACCESS_PLACED, INHERITANCE_KEPT), None, True),        # and wrote back what was stored
])
async def test_a_record_group_that_only_inherits_holds_the_limit_unless_its_place_was_read(
    marks: tuple[str, ...], rule: str | None, holds: bool,
) -> None:
    seen = FullSyncSeen()
    seen.add(RECORD_GROUPS, "lib")
    for mark in marks:
        seen.add(mark, "lib")
    graph = _Graph(set(), {f"{RECORD_GROUPS}/lib"}, {"lib": rule} if rule else {})
    assert await access_kept_unread(graph, seen) == ({RECORD_GROUPS: ["lib"]} if holds else {})


async def test_every_batch_is_checked() -> None:
    seen = FullSyncSeen()
    for n in range(2500):
        seen.add(RECORDS, f"r{n:05}")
    assert await access_kept_unread(_Graph({f"{RECORDS}/r00000", f"{RECORDS}/r02499"}), seen) == {RECORDS: ["r00000", "r02499"]}


async def test_a_check_that_fails_keeps_the_limit() -> None:
    proc, _, seen = _licensed()
    proc.note_kept_records(CONNECTOR, ["r"])
    graph = MagicMock(keys_with_edges=AsyncMock(side_effect=ConnectionError("graph down")))
    assert not await _lifts(proc, seen, graph)


async def test_the_log_names_what_holds_the_limit(caplog: pytest.LogCaptureFixture) -> None:
    proc, _, seen = _licensed()
    proc.note_kept_records(CONNECTOR, ["r1"])
    assert not await _lifts(proc, seen, _Graph({f"{RECORDS}/r1"}))
    assert f"{RECORDS}/r1" in caplog.text
    assert seen.memo[ACCESS_LIMIT_HELD] == {RECORDS: 1}, "for the connector's card"


async def test_what_a_caller_says_it_read_does_not_hold_the_limit() -> None:
    proc, _, seen = _licensed()
    proc.note_kept_records(CONNECTOR, ["r"], access_read=True)
    proc.note_records_grants_read(CONNECTOR, ["r"])
    proc.note_kept_user_groups(CONNECTOR, [SimpleNamespace(id="g1")], access_read=True)
    await proc.note_kept_user_group(CONNECTOR, "g2", access_read=True)
    assert await _lifts(proc, seen, _Graph({f"{RECORDS}/r", f"{GROUPS}/g1", f"{GROUPS}/g2"}))


async def test_a_node_confirmed_in_one_collection_says_nothing_of_the_same_id_in_another() -> None:
    proc, _, seen = _licensed()
    for collection in (RECORDS, RECORD_GROUPS):
        seen.add(collection, "one")
    proc._note_access_read(CONNECTOR, RECORD_GROUPS, "one")
    assert await access_kept_unread(_Graph({f"{RECORDS}/one", f"{RECORD_GROUPS}/one"}), seen) == {RECORDS: ["one"]}


async def test_a_record_read_through_what_it_is_filed_under_still_holds_with_access_of_its_own() -> None:
    proc, _, seen = _licensed()
    proc.note_kept_records(CONNECTOR, ["r"], access_read=True)
    assert not await _lifts(proc, seen, _Graph({f"{RECORDS}/r"}))
    assert not await _lifts(proc, seen, _Graph(set(), shared={"r": {"other"}}))
    assert await _lifts(proc, seen, _Graph(set(), {f"{RECORDS}/r"}))


async def test_settling_a_records_grants_says_nothing_of_what_it_inherits() -> None:
    proc, _, seen = _licensed()
    proc.note_kept_records(CONNECTOR, ["r"])
    proc.note_records_grants_read(CONNECTOR, ["r"])
    assert not await _lifts(proc, seen, _Graph({f"{RECORDS}/r"}, {f"{RECORDS}/r"}))
    assert await _lifts(proc, seen, _Graph({f"{RECORDS}/r"}))


@pytest.mark.parametrize("written_back", [True, False])
async def test_only_an_inheritance_written_back_as_stored_holds_the_limit(written_back: bool) -> None:
    proc, tx, seen = _licensed()
    tx.get_edges_from_node = AsyncMock(return_value=[{"_to": "recordGroups/g"}])
    seen.add(RECORDS, "r")
    seen.add(ACCESS_PLACED, "r")
    assert await proc.inheritance_when_unreadable(RECORDS, "r", written_back=written_back)
    assert await _lifts(proc, seen, _Graph(set(), {f"{RECORDS}/r"})) is not written_back


async def test_settling_a_records_grants_does_not_make_it_seen() -> None:
    """The unlink after the sync still decides about a record the source no longer lists."""
    proc, _, seen = _licensed()
    proc.note_records_grants_read(CONNECTOR, ["r"])
    assert not seen.by_collection[RECORDS]


def _file(**fields: object) -> FileRecord:
    return FileRecord(**{
        "id": "f", "org_id": "org-1", "record_name": "f", "record_type": RecordType.FILE, "external_record_id": "f",
        "external_revision_id": "1", "version": 0, "origin": OriginTypes.CONNECTOR, "connector_name": Connectors.BOX,
        "connector_id": CONNECTOR, "is_file": True, "mime_type": "text/plain",
        "external_record_group_id": "home", **fields})


_READ = [Permission(type=PermissionType.READ, entity_type=EntityType.ORG)]


@pytest.mark.parametrize(("write", "fields", "whole"), [
    (lambda p, r: p.on_new_records([(r, _READ)]), {}, True),
    (lambda p, r: p.on_new_records([(r, [])]), {}, True),
    (lambda p, r: p.on_new_records([(r, _READ)]), {"adds_permissions": True}, False),
    (lambda p, r: p.on_updated_record_permissions(r, _READ), {}, True),
    (lambda p, r: p.on_updated_record_permissions(r, _READ), {"adds_permissions": True}, False),
    (lambda p, r: p.on_record_content_update(r), {}, False),
    (lambda p, r: p.on_record_metadata_update(r), {}, False),
    (lambda p, r: p.on_record_content_update(r, []), {"rewrite_permissions": True}, True),
    # Where a record is shared was not in the answer: a stored share stands unread.
    (lambda p, r: p.on_new_records([(r, _READ)]), {"connector_name": Connectors.SLACK_WORKSPACE}, False),
    (lambda p, r: p.on_new_records([(r, _READ)]),
     {"connector_name": Connectors.SLACK_WORKSPACE, "shared_groups_complete": True}, True),
], ids=["new", "new_no_grants", "new_adds", "permissions", "permissions_adds", "content", "metadata", "content_rewrite",
        "shares_unknown", "shares_known"])
async def test_only_a_write_of_the_whole_list_confirms_a_records_access(write: Any, fields: dict[str, Any], whole: bool) -> None:  # noqa: ANN401
    proc, tx, seen = _licensed()
    stored = _file()
    tx.get_record_by_external_id = AsyncMock(return_value=stored)
    tx.get_record_by_key = AsyncMock(return_value=stored)
    await write(proc, _file(**fields))
    assert seen.by_collection[RECORDS] == {"f"}, "it was written"
    assert ((RECORDS, "f") in seen.access_read) is whole
    assert await _lifts(proc, seen, _Graph({f"{RECORDS}/f"})) is whole


async def test_a_list_that_was_read_but_not_written_holds_the_limit() -> None:
    """One person read the whole list and its write failed; another who cannot read it writes the record after them."""
    proc, tx, seen = _licensed()
    tx.get_record_by_external_id = AsyncMock(return_value=_file())
    tx.get_record_by_key = AsyncMock(return_value=_file())
    tx.replace_record_permissions = AsyncMock(side_effect=RuntimeError("database down"))
    with pytest.raises(RuntimeError, match="database down"):
        await proc.on_updated_record_permissions(_file(), _READ)
    await proc.on_record_metadata_update(_file())
    assert seen.by_collection[RECORDS] == {"f"}, "the second person's write landed"
    assert not await _lifts(proc, seen, _Graph({f"{RECORDS}/f"}))

    tx.replace_record_permissions = AsyncMock()
    await proc.on_updated_record_permissions(_file(), _READ)
    assert await _lifts(proc, seen, _Graph({f"{RECORDS}/f"})), "once the list is written it counts"


async def _new(proc: DataSourceEntitiesProcessor, record: FileRecord, grants: list[Permission]) -> None:
    await proc.on_new_records([(record, grants)])


async def _moved(proc: DataSourceEntitiesProcessor, record: FileRecord, grants: list[Permission]) -> None:
    await proc.on_records_moved([("f", record, grants)], permissions_fetched=True)


@pytest.mark.parametrize("write", [_new, _moved])
async def test_a_whole_list_after_added_grants_still_replaces_the_stored_ones(write: Any) -> None:  # noqa: ANN401
    """Added grants replace nothing, so the first whole list of the sync has to, before the limit may lift."""
    proc, tx, seen = _licensed()
    stored = _file()
    tx.get_record_by_external_id = AsyncMock(return_value=stored)
    tx.get_record_by_key = AsyncMock(return_value=stored)
    replaced: list[bool] = []
    real = proc._write_permission_edges

    async def spy(*args: Any, replace: bool = False, **kwargs: Any) -> None:  # noqa: ANN401
        replaced.append(replace)
        await real(*args, replace=replace, **kwargs)

    proc._write_permission_edges = spy
    await write(proc, _file(adds_permissions=True), _READ)
    assert not await _lifts(proc, seen, _Graph({f"{RECORDS}/f"}))
    await write(proc, _file(), _READ)
    await write(proc, _file(), _READ)
    assert replaced == [False, True, False], "the first whole list replaces, a later one adds"
    assert await _lifts(proc, seen, _Graph({f"{RECORDS}/f"}))


@pytest.mark.parametrize("collection", [RECORDS, RECORD_GROUPS])
async def test_the_stored_inheritance_written_back_holds_the_limit(collection: str) -> None:
    proc, _, seen = _licensed()
    await proc.inheritance_when_unreadable(collection, "r")
    seen.add(collection, "r")
    seen.add(ACCESS_PLACED, "r")        # the write that carries it back
    assert not await _lifts(proc, seen, _Graph(set(), {f"{collection}/r"}))


@pytest.mark.parametrize(("confirms", "left"), [(["C-SECOND"], {"second"}), ([], set())])
async def test_a_second_channel_of_a_kept_slack_file_is_settled_before_the_limit_lifts(
    confirms: list[str], left: set[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Kept with its message, which the sync read through its own channel; the other share is asked about."""
    proc, _, seen = _licensed()
    proc.get_records_by_parent = AsyncMock(return_value=[SimpleNamespace(id="file")])
    await SlackRegroupMixin._note_kept_record(_self(proc, SlackConnector), SimpleNamespace(id="msg", external_record_id="1.2"))
    monkeypatch.setattr(shares_outside_window, "note_structure_change", AsyncMock(return_value=True))
    graph = _Graph(set(), {f"{RECORDS}/msg"}, shared={"file": {"second"}})

    async def fields(collection: str, _field: str, keys: list[str], **_: object) -> list[dict]:
        return [{"_key": k, "recordGroupId": "home", "externalRecordId": "F1", "externalGroupId": f"C-{k.upper()}"} for k in keys]

    async def delete_edge(_from: str, _fc: str, to_id: str, to_collection: str, collection: str) -> bool:
        if collection == CollectionNames.INHERIT_PERMISSIONS.value:
            graph.shared["file"].discard(to_id)
        return True

    graph.get_nodes_by_field_in, graph.delete_edge = fields, delete_edge
    assert not await _lifts(proc, seen, graph), "without a way to ask, it holds"
    asked = AsyncMock(return_value={"F1": confirms})
    assert await _lifts(proc, seen, graph, current_shared_groups=asked)
    asked.assert_awaited_once_with(["F1"])
    assert graph.shared["file"] == left


async def test_a_group_copy_the_membership_step_did_not_rewrite_is_not_confirmed() -> None:
    """It writes only the copies this sync did not write; one written without its whole list still holds."""
    proc, tx, seen = _licensed()
    seen.add(GROUPS, "written")
    tx.get_nodes_by_filters = AsyncMock(return_value=[{"_key": "written"}, {"_key": "copy"}])
    seen.group_memberships["g"] = {}

    async def in_transaction(fn: Any, *args: object) -> object:  # noqa: ANN401
        return await fn(tx, *args)

    proc.data_store_provider.execute_in_transaction = in_transaction
    await proc.finish_full_sync_memberships(CONNECTOR, seen)
    assert seen.by_collection[GROUPS] == {"written", "copy"}
    assert seen.access_read == {(GROUPS, "copy")}


@pytest.mark.parametrize("replaced", [True, False])
async def test_a_group_written_without_its_whole_member_list_holds_the_limit(replaced: bool) -> None:
    proc, _, seen = _licensed()
    await proc.on_new_user_groups([(_user_group("g"), [])], replace_members=replaced)
    assert seen.by_collection[GROUPS], "it was written"
    assert await _lifts(proc, seen, _Graph({f"{GROUPS}/{k}" for k in seen.by_collection[GROUPS]})) is replaced


@pytest.mark.parametrize("permissions", [[], [Permission(type=PermissionType.READ, entity_type=EntityType.ORG)], None])
async def test_a_record_group_written_without_its_grants_holds_the_limit(permissions: list[Permission] | None) -> None:
    proc, _, seen = _licensed()
    await proc.on_new_record_groups([(_record_group("rg"), permissions)])
    assert seen.by_collection[RECORD_GROUPS], "it was written"
    graph = _Graph({f"{RECORD_GROUPS}/{k}" for k in seen.by_collection[RECORD_GROUPS]})
    assert await _lifts(proc, seen, graph) is (permissions is not None)
    proc.lift_access_limit.reset_mock()
    inherits = _Graph(set(), {f"{RECORD_GROUPS}/{k}" for k in seen.by_collection[RECORD_GROUPS]})
    assert await _lifts(proc, seen, inherits), "what it inherits is what this sync wrote"


# ---- connectors ----

def _zendesk(proc: DataSourceEntitiesProcessor, **fields: object) -> MagicMock:
    return _self(proc, ZendeskConnector, _org_id_to_data={}, _org_user_group=lambda org_id: _user_group(f"org_{org_id}"), **fields)


@pytest.mark.parametrize("whole", [True, False])
async def test_zendesk_organization_members_not_read_to_the_end(whole: bool) -> None:
    proc, _, seen = _licensed()
    c = _zendesk(proc, _get_fresh_datasource=AsyncMock(), _fetch_paginated_list_checked=AsyncMock(return_value=([], whole)))
    await ZendeskConnector._sync_shared_org_members(c, [c._org_user_group("7")])
    assert seen.by_collection[GROUPS]
    assert await _lifts(proc, seen, _Graph({f"{GROUPS}/{k}" for k in seen.by_collection[GROUPS]})) is whole


@pytest.mark.parametrize("whole", [True, False])
async def test_zendesk_custom_roles_not_read(whole: bool) -> None:
    proc, _, seen = _licensed()
    c = _zendesk(proc, _roles_complete=whole, _copies_no_source_access=AsyncMock(return_value=False),
                 _fetch_organizations=AsyncMock(return_value=([], True)),
                 _add_organizations_missing_from_export=AsyncMock(return_value=[]))
    c._append_empty_removed_user_groups = AsyncMock(return_value=[(c._org_user_group("7"), [])])
    await ZendeskConnector._sync_organizations(c, users_complete=True)
    assert seen.by_collection[GROUPS]
    assert await _lifts(proc, seen, _Graph({f"{GROUPS}/{k}" for k in seen.by_collection[GROUPS]})) is whole


async def test_zendesk_tickets_it_was_not_answered_for() -> None:
    proc, _, seen = _licensed()
    c = _zendesk(proc, _with_attachment_ids=AsyncMock(side_effect=lambda record: [record.id, f"{record.id}-file"]))
    await ZendeskConnector._keep_tickets(c, [SimpleNamespace(id="t1")])
    assert not await _lifts(proc, seen, _Graph({f"{RECORDS}/t1"}))


async def _onedrive_drive(c: MagicMock) -> None:
    await OneDriveConnector._keep_stored_drive(c, "drive")


async def _onedrive_group(c: MagicMock) -> None:
    await OneDriveConnector._keep_stored_record_group(c, "drive")


async def _onedrive_item(c: MagicMock) -> None:
    c.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=SimpleNamespace(id="drive-file"))
    await OneDriveConnector._keep_stored_item(c, "item")


async def _onedrive_record(c: MagicMock) -> None:
    OneDriveConnector._keep_stored_record(c, "drive-file")


async def _onedrive_user_group(c: MagicMock) -> None:
    await OneDriveConnector._keep_stored_group(c, "people")


async def _dropbox_suspended(c: MagicMock) -> None:
    await DropboxConnector._keep_stored_group(c, "drive")


async def _sharepoint(c: MagicMock) -> None:
    c._lifts_limit, c._removal_unfinished = False, set()
    await SharePointConnector._keep_stored_record_group(c, "drive")


async def _drive(c: MagicMock) -> None:
    c._listed_shared_drive_ids, c._kept_drives_noted = set(), set()
    await GoogleDriveTeamConnector._note_kept_shared_drive(c, "drive")


async def _jira(c: MagicMock) -> None:
    await JiraConnector._keep_stored_records(c, "drive")


async def _jira_dc(c: MagicMock) -> None:
    await JiraDataCenterConnector._keep_stored_records(c, "drive")


@pytest.mark.parametrize(("cls", "keep", "gives"), [
    (OneDriveConnector, _onedrive_drive, f"{RECORD_GROUPS}/drive"),
    (OneDriveConnector, _onedrive_drive, f"{RECORDS}/drive-file"),
    (OneDriveConnector, _onedrive_group, f"{RECORD_GROUPS}/drive"),
    (OneDriveConnector, _onedrive_item, f"{RECORDS}/drive-file"),
    (OneDriveConnector, _onedrive_record, f"{RECORDS}/drive-file"),
    (OneDriveConnector, _onedrive_user_group, f"{GROUPS}/people"),
    (DropboxConnector, _dropbox_suspended, f"{RECORD_GROUPS}/drive"),
    (DropboxConnector, _dropbox_suspended, f"{RECORDS}/drive-file"),
    (SharePointConnector, _sharepoint, f"{RECORD_GROUPS}/drive"),
    (SharePointConnector, _sharepoint, f"{RECORDS}/drive-file"),
    (GoogleDriveTeamConnector, _drive, f"{RECORD_GROUPS}/drive"),
    (JiraConnector, _jira, f"{RECORD_GROUPS}/drive"),
    (JiraConnector, _jira, f"{RECORDS}/drive-file"),
    (JiraDataCenterConnector, _jira_dc, f"{RECORD_GROUPS}/drive"),
    (JiraDataCenterConnector, _jira_dc, f"{RECORDS}/drive-file"),
])
async def test_what_a_connector_keeps_after_a_read_it_could_not_make_holds_the_limit(cls: type, keep: Any, gives: str) -> None:  # noqa: ANN401
    proc, _, seen = _licensed()
    await keep(_self(proc, cls))
    assert await _lifts(proc, seen, _Graph(set())), "what it keeps gives nobody access"
    proc.lift_access_limit.reset_mock()
    assert not await _lifts(proc, seen, _Graph({gives}))
    if not gives.startswith(f"{GROUPS}/"):
        assert not await _lifts(proc, seen, _Graph(set(), {gives})), "what it inherits was not read either"


@pytest.mark.parametrize("cls", [JiraConnector, JiraDataCenterConnector])
async def test_a_jira_project_kept_after_a_partial_read_holds_the_limit(cls: type) -> None:
    proc, _, seen = _licensed()
    stored = _record_group("p")

    async def has_stored(_entity: str, _connector_id: str, external_id: str, *, keep: bool) -> bool:
        assert keep
        await proc.note_kept_record_group(CONNECTOR, external_id)
        return True

    proc.has_stored_permissions = has_stored
    c = _self(proc, cls, _project_access_may_be_partial=lambda _key: True, _app_roles_forbidden=False)
    c._has_stored_access = lambda entity, external_id: cls._has_stored_access(c, entity, external_id)
    if cls is JiraConnector:
        c._left_and_returned = lambda group: cls._left_and_returned(c, group)
    assert await cls._keep_stored_project_access(c, [(stored, [])]) == [], "nothing is written over what is stored"
    assert not await _lifts(proc, seen, _Graph({f"{RECORD_GROUPS}/p"}))


@pytest.mark.parametrize("cls", [JiraConnector, JiraDataCenterConnector])
@pytest.mark.parametrize("emptied", [True, False])
async def test_a_group_jira_refuses_holds_the_limit_only_while_it_is_kept(cls: type, emptied: bool) -> None:
    """Refused for good, the group is written with nobody in it: nothing unread is left to give."""
    proc, _, seen = _licensed()
    proc.get_all_user_groups = AsyncMock(return_value=[_user_group("devs")])
    c = _self(proc, cls, _kept_after_refusal=[("user_groups", "")], kept_unread_access=False)
    c._keep_stored_user_groups = lambda: cls._keep_stored_user_groups(c)
    if emptied:
        await proc.on_new_user_groups([(_user_group("devs"), [])])
    await cls._note_kept_after_refusal(c, [])
    assert c.kept_unread_access is False
    assert await _lifts(proc, seen, _Graph(set() if emptied else {f"{GROUPS}/devs"})) is emptied


@pytest.mark.parametrize("unread", ["group_list", "user_list"])
async def test_a_jira_security_level_group_kept_for_an_unread_holder_holds_the_limit(unread: str) -> None:
    proc, _, seen = _licensed()
    proc.get_record_group_by_external_id = AsyncMock(side_effect=lambda _c, external_id: _record_group(external_id))
    holder = {"type": "group", "parameter": "Devs"} if unread == "group_list" else {
        "type": "user", "parameter": "acc-404", "user": {"accountId": "acc-404"}}
    c = _self(proc, JiraConnector, _groups_complete=unread != "group_list", _user_read_unfinished=unread == "user_list",
              _group_ids_by_name={}, _level_roles_by_id=dict)
    c._by_group_id = lambda holders: JiraConnector._by_group_id(c, holders)
    level = SimpleNamespace(members_by_level={"10": [holder]}, level_names={})
    assert await JiraConnector._level_group_entries(c, "p", "PROJ", level, [("10", None)], {}) == [], "kept as stored"
    (kept,) = seen.by_collection[RECORD_GROUPS]
    assert not await _lifts(proc, seen, _Graph({f"{RECORD_GROUPS}/{kept}"}))


# ---- every connector ----

_ROOT = Path(app.__file__).parent
_KEEPS = {"note_kept_records", "note_kept_user_groups", "note_kept_user_group", "_note_kept"}

# Where a connector says more about what it keeps than "kept", how many times, and why. Everything else holds the limit
# while it gives anyone access. Add a call here only when its reason holds for every node the call names.
# ``access_read=True``: what it keeps is read through a parent or group this sync writes.
_ACCESS_READ_AT = {
    "connectors/core/work_periods.py": (1, "releases and iterations are read through their container, which the sync writes"),
    "connectors/sources/atlassian/jira_cloud/connector.py": (1, "filed under an issue the sync stored closed"),
    "connectors/sources/atlassian/jira_data_center/connector.py": (1, "filed under an issue the sync stored closed"),
    "connectors/sources/drupal_wiki/connector.py": (1, "an attachment is read through its page"),
    "connectors/sources/github_teams/comments.py": (1, "read through the repository, written every sync"),
    "connectors/sources/github_teams/git_sync.py": (1, "read through the repository, written every sync"),
    "connectors/sources/github_teams/repo_scope.py": (1, "read through the repository, itself noted kept"),
    "connectors/sources/gitlab/repos.py": (1, "read through the project's code group, written every sync"),
    "connectors/sources/google/drive/team/connector.py": (
        2, "a file in a drive no synced user is in; one in a drive whose group this sync wrote with nobody in it"),
    "connectors/sources/notion/connector.py": (1, "a page is read through the workspace, a file through its page"),
    "connectors/sources/slack/common/bursts.py": (1, "read through the channel, whose members were read"),
    "connectors/sources/zammad/connector.py": (2, "a ticket read back in its group, and a ticket's attachment"),
    "connectors/sources/zoom/connector.py": (1, "a meeting is read through its host's group"),
    "ee/permission_sync/confluence_cloud.py": (1, "a group that stands for one account"),
    "ee/permission_sync/confluence_datacenter.py": (1, "a group that stands for one account"),
    "ee/permission_sync/gitlab.py": (1, "a group that stands for one account"),
    "ee/permission_sync/google_drive_workspace.py": (1, "the members were worked out and are the stored ones"),
}
# ``note_records_grants_read``: every stored grant was settled, though the list was not written whole.
_GRANTS_SETTLED_AT = {
    "connectors/sources/notion/connector.py": (1, "each connected user's own pass gave and took back their grants"),
    "connectors/sources/zoom/connector.py": (1, "Zoom was asked who took part, or only the host holds the meeting"),
    "connectors/sources/google/drive/team/connector.py": (1, "every holder was asked whether they still open the file"),
    "ee/permission_sync/google_drive_workspace.py": (1, "every holder was asked whether they still open the file"),
    "ee/permission_sync/salesforce.py": (1, "it writes the whole list of grants itself"),
}
# ``_note_access_read`` outside the processor: the connector itself read and wrote the whole list of grants of the node.
_READ_AND_WRITTEN_AT = {
    "ee/permission_sync/salesforce.py": (1, "the grants of an account, once everybody's access was read"),
}
_PROCESSOR = "connectors/core/base/data_processor/data_source_entities_processor.py"


def test_only_the_listed_calls_say_the_access_they_keep_was_read() -> None:
    keeps: set[str] = set()
    said: Counter[str] = Counter()
    settled: Counter[str] = Counter()
    written: Counter[str] = Counter()
    for folder in ("connectors/sources", "connectors/core", "ee/permission_sync"):
        for path in (_ROOT / folder).rglob("*.py"):
            name = path.relative_to(_ROOT).as_posix()
            for node in ast.walk(ast.parse(path.read_text())):
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                    continue
                if node.func.attr in _KEEPS:
                    keeps.add(name)
                    said[name] += any(k.arg == "access_read" for k in node.keywords)
                settled[name] += node.func.attr == "note_records_grants_read"
                written[name] += node.func.attr == "_note_access_read" and name != _PROCESSOR
    assert len(keeps) > 30, "the walk found the connectors"
    assert dict(+said) == {name: count for name, (count, _) in _ACCESS_READ_AT.items()}
    assert dict(+settled) == {name: count for name, (count, _) in _GRANTS_SETTLED_AT.items()}
    assert dict(+written) == {name: count for name, (count, _) in _READ_AND_WRITTEN_AT.items()}
