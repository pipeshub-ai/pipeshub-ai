"""A full sync lifts a licence access limit only when it read all the access it keeps (``access_kept_unread``).

The real ``_lift_access_limit`` and the real processor, driven by the connectors' own keep code over a stand-in store."""

from __future__ import annotations

import ast
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import app
from app.config.constants.arangodb import AccessLimit, CollectionNames, Connectors
from app.connectors.core.sync import sync_runner
from app.connectors.core.sync.access_kept_unread import access_kept_unread
from app.connectors.core.sync.full_sync_coverage import (
    ACCESS_READ,
    RECORDS_KEPT,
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
from app.connectors.sources.zendesk.connector import ZendeskConnector
from app.models.entities import (
    AccessRule,
    AppUserGroup,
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

    def __init__(self, granted: set[str], inheriting: set[str] = frozenset(), rules: dict[str, str] | None = None) -> None:
        self.granted, self.inheriting, self.rules = set(granted), set(inheriting), rules or {}

    async def keys_with_edges(self, collection: str, keys: list[str], *, match: tuple[Any, ...], **_: object) -> set[str]:
        (edge,) = match
        held = self.granted if edge.collection == CollectionNames.PERMISSION.value else self.inheriting
        return {key for key in keys if f"{collection}/{key}" in held}

    async def get_nodes_by_field_in(self, collection: str, field: str, values: list[str], **_: object) -> list[dict]:
        assert (collection, field) == (RECORDS, "_key")
        return [{"_key": v, "accessRule": self.rules.get(v)} for v in values]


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
    connector = MagicMock(data_entities_processor=proc, kept_unread_access=False, **fields)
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
    assert await access_kept_unread(_Graph({f"{collection}/kept", f"{collection}/written"}), seen) == [f"{collection}/kept"]
    assert await access_kept_unread(_Graph({f"{collection}/written"}), seen) == [], "emptied: it gives nobody access"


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
    seen.add(RECORDS, "written")        # a record is written with its grants, or notes itself kept
    seen.add(RECORDS_KEPT, "r")
    node = {f"{RECORDS}/r"}
    graph = _Graph({f"{RECORDS}/written"} | (node if granted else set()), node if inherits else set(), {"r": rule} if rule else {})
    assert await access_kept_unread(graph, seen) == ([f"{RECORDS}/r"] if holds else [])


async def test_every_batch_is_checked() -> None:
    seen = FullSyncSeen()
    for n in range(2500):
        seen.add(RECORDS_KEPT, f"r{n:05}")
    assert await access_kept_unread(_Graph({f"{RECORDS}/r02499"}), seen) == [f"{RECORDS}/r02499"]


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


async def test_what_a_caller_says_it_read_does_not_hold_the_limit() -> None:
    proc, _, seen = _licensed()
    proc.note_kept_records(CONNECTOR, ["r"], access_read=True)
    proc.note_kept_user_groups(CONNECTOR, [SimpleNamespace(id="g1")], access_read=True)
    await proc.note_kept_user_group(CONNECTOR, "g2", access_read=True)
    assert await _lifts(proc, seen, _Graph({f"{RECORDS}/r", f"{GROUPS}/g1", f"{GROUPS}/g2"}))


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

# Where a connector says the access of what it keeps was read, and why. Everything else it keeps holds the limit while it
# gives anyone access. Add a place here only when this sync read who may open what it keeps.
_ACCESS_READ_AT = {
    "connectors/core/work_periods.py": "releases and iterations are read through their container, which the sync writes",
    "connectors/sources/atlassian/jira_cloud/connector.py": "filed under an issue the sync stored closed",
    "connectors/sources/atlassian/jira_data_center/connector.py": "filed under an issue the sync stored closed",
    "connectors/sources/drupal_wiki/connector.py": "an attachment is read through its page",
    "connectors/sources/github_teams/comments.py": "read through the repository, written every sync",
    "connectors/sources/github_teams/git_sync.py": "read through the repository, written every sync",
    "connectors/sources/github_teams/repo_scope.py": "read through the repository, itself noted kept",
    "connectors/sources/gitlab/repos.py": "read through the project's code group, written every sync",
    "connectors/sources/notion/connector.py": "outside per-user mode everything is read through the workspace",
    "connectors/sources/slack/common/bursts.py": "read through the channel, whose members were read",
    "connectors/sources/zammad/connector.py": "a ticket read back in its group, and a ticket's attachment",
    "connectors/sources/zoom/connector.py": "who took part in a meeting that is over does not change",
    "ee/permission_sync/confluence_cloud.py": "a group that stands for one account",
    "ee/permission_sync/confluence_datacenter.py": "a group that stands for one account",
    "ee/permission_sync/gitlab.py": "a group that stands for one account",
    "ee/permission_sync/google_drive_workspace.py": "the members were worked out and are the stored ones",
}


def test_only_the_listed_places_say_the_access_they_keep_was_read() -> None:
    keeps, said = set(), set()
    for folder in ("connectors/sources", "connectors/core", "ee/permission_sync"):
        for path in (_ROOT / folder).rglob("*.py"):
            name = path.relative_to(_ROOT).as_posix()
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _KEEPS:
                    keeps.add(name)
                    if any(k.arg == "access_read" for k in node.keywords):
                        said.add(name)
    assert len(keeps) > 30, "the walk found the connectors"
    assert said == set(_ACCESS_READ_AT)
