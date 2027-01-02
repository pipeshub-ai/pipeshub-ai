"""Per-user access for the team Notion connector.

The rules under test: a page reaches a user only through their own credential's listing, never by
inheritance; one user's 404 never deletes for everyone; a refused or stale credential takes the
user's access away; nothing a failed or partial read saw takes anyone else's access away.
"""

import asyncio
import contextlib
import copy
import json
import logging
import random
from collections.abc import Iterator, Sequence
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, call, patch

import pytest
from fastapi import HTTPException

from app.config.constants.arangodb import Connectors, OriginTypes, PermissionModel
from app.connectors.core.base.error.stream_errors import SOURCE_REFUSAL_HEADER
from app.connectors.core.base.user_access import (
    ACCESS_MODE_PER_USER,
    STALE_AFTER_MS,
    STATUS_REVOKED,
    UserConnection,
    access_mode,
    get_connection,
    list_connections,
)
from app.connectors.core.registry.filters import (
    FilterSettingsUnavailableError,
    IndexingFilterKey,
)
from app.connectors.core.sync.run_context import (
    SyncRunStats,
    bind_run_stats,
    note_unread_parts,
    unread_parts,
)
from app.connectors.sources.notion.block_parser import NotionBlockParser
from app.connectors.sources.notion.connector import (
    _READ_REFUSALS,
    NotionConnector,
    _WorkspaceNotCleared,
)
from app.connectors.sources.notion.per_user import (
    NotionAccessError,
    NotionIdentity,
    acting_as,
    active_connection,
    check_token_workspace,
    parse_identity,
    verify_token,
)
from app.connectors.sources.notion.row_properties import ROW_FORMAT
from app.ee.permission_sync.notion_per_user import with_user_grant
from app.models.entities import Record, RecordGroup, RecordType, WebpageRecord
from app.models.permission import EntityType, PermissionType
from app.services.graph_db.common.typed_record import typed_record
from app.services.graph_db.conditions import holds
from app.services.graph_db.interface.graph_db_provider import REVISION_BOUND_FIELDS
from app.utils.encryption.encryption_service import SecretUnavailable
from tests.support.config_double import bridge_cas
from tests.support.log_capture import (
    assert_not_logged,
    assert_not_logged_mock,
    logged_line,
)

_MOD = "app.connectors.sources.notion.connector"


@pytest.fixture(autouse=True)
def _refresh_lock_stays_held(monkeypatch: pytest.MonkeyPatch) -> None:
    """The config mocks here keep no lock key, so the shared refresh lock would read as lost before every save. The lock
    itself is tested in tests/unit/utils/test_cluster_refresh_lock.py and test_refresh_persist_guards.py."""
    from app.utils.cluster_refresh_lock import HeldLock

    async def held(_self: HeldLock) -> bool:
        return True

    monkeypatch.setattr(HeldLock, "held", held)


@pytest.fixture(autouse=True)
def _no_connect_requests() -> Iterator[None]:
    # Revokes ask the user to reconnect (tested in test_notion_connect_invites); no mail or notice here.
    with patch(f"{_MOD}.send_connect_request", new=AsyncMock(return_value=(True, True))),             patch.dict("app.connectors.sources.notion.per_user._REFRESH_LOCKS", clear=True):
        # Each test runs on its own event loop; a lock another test used belongs to that loop.
        yield


def _connection(user_id: str = "u1", email: str = "ann@acme.com", token: str = "tok-1", **kw) -> UserConnection:
    kw.setdefault("connected_at", 1)
    return UserConnection(user_id=user_id, email=email, token=token, source_user_id=f"n-{user_id}",
                          source_email=email, workspace_id=kw.pop("workspace_id", "ws-1"), **kw)


def _record(external_id: str, record_id: str | None = None, record_type=RecordType.WEBPAGE, **kw) -> SimpleNamespace:
    return SimpleNamespace(
        id=record_id or f"r-{external_id}", external_record_id=external_id, record_type=record_type,
        is_placeholder=kw.get("is_placeholder", False), inherit_permissions=True,
        external_revision_id=kw.get("revision", "2026-01-01T10:00:00.000Z"),
        parent_external_record_id=kw.get("parent"), parent_record_type=kw.get("parent_type"), record_group_id=kw.get("group"),
        indexing_status=kw.get("status", "COMPLETED"), reason=kw.get("reason"),
    )


def _connector(scope: str = "team") -> NotionConnector:
    dep = MagicMock()
    dep.org_id = "org-1"
    for name in (
        "get_user_granted_records", "get_records_by_record_type", "add_permission_to_record", "remove_user_grants",
        "withdraw_user_from_connector", "on_new_app_users", "get_all_app_users", "withdraw_app_user_access",
        "get_user_by_user_id", "reindex_existing_records", "on_new_records", "on_record_deleted",
        "get_users_with_permission_to_node", "get_record_by_external_id", "drop_indexed_copies", "queue_waiting_records",
        "unlink_authenticator", "get_placeholder_records", "hide_placeholder",
    ):
        setattr(dep, name, AsyncMock())
    dep.get_all_app_users.return_value = []
    dep.get_placeholder_records.return_value = []
    dep.skips_permission_writes = AsyncMock(return_value=False)  # licensed: the per-user grant is read
    connector = NotionConnector(
        logger=MagicMock(), data_entities_processor=dep, data_store_provider=MagicMock(),
        config_service=AsyncMock(), connector_id="notion-1", scope=scope, created_by="admin",
    )
    connector.notion_client = MagicMock()
    connector.workspace_id = "ws-1"
    return connector


# ---------------------------------------------------------------- who a token belongs to

class TestParseIdentity:
    def test_personal_access_token_is_a_person(self) -> None:
        identity = parse_identity({"type": "person", "id": "p1", "person": {"email": " Ann@Acme.com "}})
        assert identity == NotionIdentity("p1", "Ann@Acme.com", None)

    def test_oauth_token_is_the_owner_of_its_bot(self) -> None:
        identity = parse_identity({"type": "bot", "id": "bot", "bot": {
            "workspace_id": "ws-1", "owner": {"type": "user", "user": {"id": "p1", "person": {"email": "a@x.io"}}}}})
        assert identity == NotionIdentity("p1", "a@x.io", "ws-1")

    def test_integration_secret_is_refused(self) -> None:
        with pytest.raises(NotionAccessError):
            parse_identity({"type": "bot", "id": "bot", "bot": {"workspace_id": "ws-1", "owner": {"type": "workspace"}}})

    def test_unknown_shape_is_refused(self) -> None:
        with pytest.raises(NotionAccessError):
            parse_identity({"object": "error"})


def _bot(workspace_id: str | None) -> dict:
    owner = {"type": "user", "user": {"id": "p1", "person": {"email": "ann@acme.com"}}}
    return {"type": "bot", "id": "bot", "bot": {"owner": owner, **({"workspace_id": workspace_id} if workspace_id else {})}}


class TestCheckTokenWorkspace:
    def test_only_a_bot_of_another_workspace_is_refused(self) -> None:
        logger = MagicMock()

        def check(body: dict) -> None:
            check_token_workspace(body, connector_workspace_id="ws-1", connector_id="notion-1", logger=logger)

        check(_bot("ws-1"))
        # An answer as a person names no workspace: the member check at connect decides.
        check({"type": "person", "id": "p1"})
        logger.warning.assert_not_called()
        with pytest.raises(NotionAccessError, match="different Notion workspace"):
            check(_bot("ws-2"))
        for body in (_bot(None), _bot(""), {"type": "bot", "bot": {}}):
            check(body)
        assert logger.warning.call_count == 3

    def test_a_blank_or_non_text_workspace_id_counts_as_missing(self) -> None:
        for named in (" ", "\t", 123, True, ["ws-1"]):
            logger, body = MagicMock(), _bot("ws-1")
            body["bot"]["workspace_id"] = named
            check_token_workspace(body, connector_workspace_id="ws-1", connector_id="notion-1", logger=logger)
            logger.warning.assert_called_once()
            # No workspace named, so the member check at connect decides.
            assert parse_identity(body).workspace_id is None


class TestVerifyToken:
    async def _verify(  # noqa: ANN202
        self, me: dict, member: AsyncMock | None = None, token: str = "tok", logger: object = None, search_status: int = 200,
    ):
        def answer(body: dict) -> SimpleNamespace:
            return SimpleNamespace(status_code=200, success=True, error=None,
                                   data=SimpleNamespace(json=lambda: body))

        user_client, admin_client = MagicMock(), MagicMock()
        user_client.get_client.return_value.close = admin_client.get_client.return_value.close = AsyncMock()
        sources = {
            user_client: MagicMock(retrieve_bot_user=AsyncMock(return_value=answer(me)),
                                   search=AsyncMock(return_value=SimpleNamespace(status_code=search_status))),
            admin_client: MagicMock(retrieve_bot_user=AsyncMock(return_value=answer(_bot("ws-1"))),
                                    retrieve_user=member or AsyncMock(return_value=answer({"id": "p1"}))),
        }
        module = "app.connectors.sources.notion.per_user"
        client_class = MagicMock(return_value=user_client, build_from_services=AsyncMock(return_value=admin_client))
        with patch(f"{module}.NotionClient", client_class), patch(f"{module}.NotionRESTClientViaToken"), \
                patch(f"{module}.NotionDataSource", side_effect=sources.__getitem__):
            return await verify_token(
                token, connector_id="notion-1", config_service=AsyncMock(), logger=logger or MagicMock(),
            )

    async def test_a_token_made_without_the_notion_api_capability_is_refused(self) -> None:
        with pytest.raises(NotionAccessError, match="Notion API capability"):
            await self._verify(_bot("ws-1"), search_status=403)
        # Any other answer says nothing about the token.
        assert (await self._verify(_bot("ws-1"), search_status=500)).workspace_id == "ws-1"

    async def test_only_a_token_of_the_connectors_workspace_connects(self) -> None:
        assert (await self._verify(_bot("ws-1"))).workspace_id == "ws-1"
        with pytest.raises(NotionAccessError, match="different Notion workspace"):
            await self._verify(_bot("ws-2"))
        # No workspace named: the connector's own integration must know the person.
        for body in (_bot(None), _bot("")):
            member = AsyncMock(return_value=SimpleNamespace(status_code=404, success=False))
            with pytest.raises(NotionAccessError, match="not a member"):
                await self._verify(body, member)
            member.assert_awaited_once_with("p1")
            assert (await self._verify(body)).workspace_id == "ws-1"


# ---------------------------------------------------------------- the grant a pass writes

class TestWithUserGrant:
    def test_page_gets_only_the_users_grant_and_stops_inheriting(self) -> None:
        page = _record("p1")
        record, permissions = with_user_grant(page, [MagicMock()], _connection())
        assert record.inherit_permissions is False
        # One user's view: added to other users' grants, never replacing them (not even on a full sync).
        assert record.adds_permissions is True
        assert [(p.email, p.entity_type, p.type) for p in permissions] == [
            ("ann@acme.com", EntityType.USER, PermissionType.READ)]

    def test_data_source_is_granted_too(self) -> None:
        _, permissions = with_user_grant(_record("d1", record_type=RecordType.DATASOURCE), [], _connection())
        assert len(permissions) == 1

    def test_file_keeps_inheriting_from_its_page(self) -> None:
        file = _record("f1", record_type=RecordType.FILE)
        record, permissions = with_user_grant(file, [], _connection())
        assert record.inherit_permissions is True and permissions == []

    def test_placeholder_is_left_alone(self) -> None:
        stub = _record("p1", is_placeholder=True)
        record, permissions = with_user_grant(stub, [], _connection())
        assert record.inherit_permissions is True and permissions == []


# ---------------------------------------------------------------- the connection store

class TestUserAccessStore:
    @pytest.mark.parametrize("config, expected", [
        (None, "workspace"),
        ({"sync": {}}, "workspace"),
        ({"sync": {"accessMode": "per_user"}}, "per_user"),
        ({"sync": {"customValues": {"accessMode": "per_user"}}}, "per_user"),
    ])
    def test_access_mode(self, config, expected) -> None:
        assert access_mode(config) == expected

    def test_public_view_never_carries_the_token(self) -> None:
        public = _connection().public()
        assert "token" not in public and public["email"] == "ann@acme.com"

    def test_round_trip(self) -> None:
        connection = _connection(last_complete_listing_at=5)
        assert UserConnection.from_dict(connection.to_dict()) == connection

    def test_stale_after_the_limit(self) -> None:
        connection = _connection(last_complete_listing_at=1_000)
        assert not connection.stale(1_000 + STALE_AFTER_MS)
        assert connection.stale(1_001 + STALE_AFTER_MS)

    async def test_failed_listing_raises_rather_than_reading_as_nobody(self) -> None:
        config = AsyncMock()
        config.list_keys_in_directory.side_effect = RuntimeError("etcd down")
        with pytest.raises(RuntimeError):
            await list_connections(config, "c1")

    async def test_missing_connection_is_none(self) -> None:
        config = AsyncMock()
        config.get_config.return_value = None
        assert await get_connection(config, "c1", "u1") is None


# ---------------------------------------------------------------- which token a call uses

class TestTokenIsolation:
    async def test_a_pass_reads_with_its_users_own_client(self) -> None:
        connector = _connector()
        with acting_as(_connection(token="tok-ann")):
            datasource = await connector._get_fresh_datasource()
        assert datasource.http_client.headers["Authorization"] == "Bearer tok-ann"
        assert connector._user_clients["tok-ann"].get_client() is datasource.http_client
        await connector._close_user_clients()

    async def test_a_concurrent_task_never_sees_another_tasks_credential(self) -> None:
        seen: dict[str, object] = {}
        started = asyncio.Event()
        release = asyncio.Event()

        async def in_pass() -> None:
            with acting_as(_connection(token="tok-ann")):
                started.set()
                await release.wait()
                seen["pass"] = active_connection()

        async def beside_it() -> None:
            await started.wait()
            seen["other"] = active_connection()
            release.set()

        await asyncio.gather(in_pass(), beside_it())
        assert seen["pass"].token == "tok-ann"
        assert seen["other"] is None


# ---------------------------------------------------------------- mode

class TestAccessMode:
    async def test_personal_connector_is_never_per_user(self) -> None:
        connector = _connector(scope="personal")
        assert await connector._load_access_mode() is False
        connector.config_service.get_config.assert_not_awaited()

    async def test_team_connector_reads_its_config(self) -> None:
        connector = _connector()
        connector.config_service.get_config.return_value = {"sync": {"accessMode": ACCESS_MODE_PER_USER}}
        assert await connector._load_access_mode() is True
        assert connector._per_user is True


# ---------------------------------------------------------------- records written in a pass

class TestSavingInAPass:
    async def test_pages_saved_in_a_pass_carry_the_users_grant(self) -> None:
        connector = _connector()
        connector.data_entities_processor.get_record_by_external_id.return_value = None
        page, file = _record("p1"), _record("f1", record_type=RecordType.FILE)
        with patch(f"{_MOD}.save_synced_records", new=AsyncMock()) as save, \
                patch(f"{_MOD}.carry_stored_version", return_value=False), patch(f"{_MOD}.synced", side_effect=lambda r, p, e: (r, p)):
            with acting_as(_connection()):
                await connector._save_content_records([(page, []), (file, [])])
        rows = save.await_args.args[1]
        assert rows[0][0].inherit_permissions is False and rows[0][1][0].email == "ann@acme.com"
        assert rows[1][1] == [] and rows[1][0].inherit_permissions is True

    async def test_outside_a_pass_nothing_is_granted(self) -> None:
        connector = _connector()
        connector.data_entities_processor.get_record_by_external_id.return_value = None
        with patch(f"{_MOD}.save_synced_records", new=AsyncMock()) as save, \
                patch(f"{_MOD}.carry_stored_version", return_value=False), patch(f"{_MOD}.synced", side_effect=lambda r, p, e: (r, p)):
            await connector._save_content_records([(_record("p1"), [])])
        assert save.await_args.args[1][0][1] == []


# ---------------------------------------------------------------- reconcile

def _reconcile_setup(listed: dict, stored: list, granted: list, verdicts: dict | None = None) -> NotionConnector:
    connector = _connector()
    connector._list_visible_objects = AsyncMock(side_effect=lambda t: listed.get(t))
    connector.data_entities_processor.get_records_by_record_type.side_effect = (
        lambda _c, rt: [r for r in stored if r.record_type == rt]
    )
    connector.data_entities_processor.get_user_granted_records.return_value = [
        {"id": r.id, "externalRecordId": r.external_record_id, "recordType": r.record_type.value} for r in granted
    ]
    connector._records_for_search_object = AsyncMock(return_value=None)
    connector._save_content_records = AsyncMock()
    connector._recheck_page_comments = AsyncMock()
    verdicts = verdicts or {}

    async def fetch(record) -> bool | None:
        verdict = verdicts.get(record.external_record_id, ("in_scope", {}))
        if isinstance(verdict, BaseException):
            raise verdict
        return verdict

    connector._fetch_placeholder_object = AsyncMock(side_effect=fetch)
    return connector


class TestReconcile:
    async def test_listed_and_stored_without_a_grant_is_granted(self) -> None:
        page = _record("p1")
        connector = _reconcile_setup({"data_source": {}, "page": {"p1": {"id": "p1"}}}, [page], granted=[])
        with acting_as(_connection()):
            assert await connector._reconcile_user_view(_connection(), SimpleNamespace(id="user-node")) is True
        record, permissions = connector.data_entities_processor.add_permission_to_record.await_args.args
        assert record is page and permissions[0].email == "ann@acme.com"

    async def test_a_page_this_user_lost_loses_only_their_grant(self) -> None:
        page = _record("p1")
        connector = _reconcile_setup({"data_source": {}, "page": {}}, [page], granted=[page],
                                     verdicts={"p1": ("gone", None)})
        with acting_as(_connection()):
            assert await connector._reconcile_user_view(_connection(), SimpleNamespace(id="user-node")) is True
        connector.data_entities_processor.remove_user_grants.assert_awaited_once_with("notion-1", "user-node", ["r-p1"])
        connector.data_entities_processor.on_record_deleted.assert_not_awaited()

    @pytest.mark.parametrize("lost_type", ["page", "data_source"])
    async def test_access_the_user_lost_goes_even_when_access_they_gain_cannot_be_given(self, lost_type: str) -> None:
        kind = RecordType.WEBPAGE if lost_type == "page" else RecordType.DATASOURCE
        lost, gained = _record("lost", record_type=kind), _record("gained", record_type=RecordType.DATASOURCE)
        connector = _reconcile_setup({"data_source": {"gained": {"id": "gained"}}, "page": {}}, [lost, gained],
                                     granted=[lost], verdicts={"lost": ("gone", None)})
        dep = connector.data_entities_processor
        dep.get_users_with_permission_to_node.side_effect = ConnectionError("graph")
        with acting_as(_connection()), pytest.raises(ConnectionError):
            await connector._reconcile_user_view(_connection(), SimpleNamespace(id="user-node"))
        dep.remove_user_grants.assert_awaited_once_with("notion-1", "user-node", ["r-lost"])

    async def test_search_lag_keeps_the_grant(self) -> None:
        page = _record("p1")
        connector = _reconcile_setup({"data_source": {}, "page": {}}, [page], granted=[page],
                                     verdicts={"p1": ("in_scope", {})})
        with acting_as(_connection()):
            assert await connector._reconcile_user_view(_connection(), SimpleNamespace(id="user-node")) is True
        connector.data_entities_processor.remove_user_grants.assert_not_awaited()

    @pytest.mark.parametrize("verdict", [("unknown", None), RuntimeError("429")])
    async def test_an_undecided_check_keeps_the_grant_and_is_incomplete(self, verdict) -> None:
        page = _record("p1")
        connector = _reconcile_setup({"data_source": {}, "page": {}}, [page], granted=[page], verdicts={"p1": verdict})
        with acting_as(_connection()):
            assert await connector._reconcile_user_view(_connection(), SimpleNamespace(id="user-node")) is False
        connector.data_entities_processor.remove_user_grants.assert_not_awaited()

    async def test_an_unfinished_listing_removes_nothing(self) -> None:
        page = _record("p1")
        connector = _reconcile_setup({"data_source": {}, "page": None}, [page], granted=[page],
                                     verdicts={"p1": ("gone", None)})
        bind_run_stats(SyncRunStats())
        with acting_as(_connection()):
            assert await connector._reconcile_user_view(_connection(), SimpleNamespace(id="user-node")) is False
        assert unread_parts() == 1
        connector.data_entities_processor.remove_user_grants.assert_not_awaited()
        connector._fetch_placeholder_object.assert_not_awaited()

    async def test_one_page_that_failed_is_not_an_unread_view(self) -> None:
        connector = _reconcile_setup({"data_source": {}, "page": {"p1": {"id": "p1"}}}, [], granted=[])
        connector._records_for_search_object = AsyncMock(return_value=[])  # its attachments could not be read
        bind_run_stats(SyncRunStats())
        with acting_as(_connection()):
            assert await connector._reconcile_user_view(_connection(), SimpleNamespace(id="user-node")) is False
        assert unread_parts() == 0, "it is retried; the view itself was read"

    async def test_another_users_records_are_not_checked(self) -> None:
        mine, theirs = _record("p1"), _record("p2")
        connector = _reconcile_setup({"data_source": {}, "page": {"p1": {"id": "p1"}}}, [mine, theirs], granted=[mine])
        with acting_as(_connection()):
            await connector._reconcile_user_view(_connection(), SimpleNamespace(id="user-node"))
        connector._fetch_placeholder_object.assert_not_awaited()
        connector.data_entities_processor.add_permission_to_record.assert_not_awaited()


def _listed_page(page_id: str, parent: dict) -> dict:
    return {"object": "page", "id": page_id, "parent": parent}


# Left out of search and confirmed by id: already read as it is now, so not read again.
_MIGRATED_TABLE = f"2026-01-01T10:00:00.000Z|view:{ROW_FORMAT}"


class TestReconcileReadsAgain:
    async def _saved_again(self, connector: NotionConnector) -> list[str]:
        with acting_as(_connection()):
            assert await connector._reconcile_user_view(_connection(), SimpleNamespace(id="user-node")) is True
        return [call.args[0]["id"] for call in connector._records_for_search_object.await_args_list]

    async def test_an_unread_page_is_read_again_and_its_reader_keeps_access(self) -> None:
        page = _record("p1", revision="2026-01-01T10:00:00.000Z|unread")
        listed = {"p1": _listed_page("p1", {"type": "workspace"})}
        connector = _reconcile_setup({"data_source": {}, "page": listed}, [page], granted=[])
        connector._records_for_search_object.return_value = []
        assert await self._saved_again(connector) == ["p1"]
        assert connector._sync_incomplete is True
        assert connector.data_entities_processor.add_permission_to_record.await_args.args[0] is page
        assert connector._recheck_page_comments.await_args.args[1] == set()

    async def test_a_new_page_saved_unread_leaves_the_view_decided(self) -> None:
        listed = {"p1": _listed_page("p1", {"type": "workspace"})}
        connector = _reconcile_setup({"data_source": {}, "page": listed}, [], granted=[])
        rows = [(_record("p1", revision="2026-01-01T10:00:00.000Z|unread"), [])]
        connector._records_for_search_object.return_value = rows
        assert await self._saved_again(connector) == ["p1"]
        connector._save_content_records.assert_awaited_once_with(rows)
        assert connector._sync_incomplete is True

    async def test_a_new_page_that_could_not_be_saved_leaves_the_view_undecided(self) -> None:
        listed = {"p1": _listed_page("p1", {"type": "workspace"})}
        connector = _reconcile_setup({"data_source": {}, "page": listed}, [], granted=[])
        connector._records_for_search_object.return_value = []
        with acting_as(_connection()):
            assert await connector._reconcile_user_view(_connection(), SimpleNamespace(id="user-node")) is False

    async def test_a_page_is_saved_again_only_under_a_parent_this_reader_names(self) -> None:
        table = _record("ds", record_type=RecordType.DATASOURCE)
        pages = [_record("home"), _record("moved", parent="old"), _record("row", parent="ds"),
                 _record("rootless", parent="home"), _record("unknown", parent="home")]
        listed = {
            "home": _listed_page("home", {"type": "workspace"}),
            "moved": _listed_page("moved", {"type": "page_id", "page_id": "home"}),
            "row": _listed_page("row", {"type": "database_id", "database_id": "db"}),
            "rootless": _listed_page("rootless", {"type": "workspace"}),
            "unknown": _listed_page("unknown", {"type": "page_id", "page_id": "elsewhere"}),
        }
        connector = _reconcile_setup({"data_source": {}, "page": listed}, [table, *pages], granted=[])
        assert await self._saved_again(connector) == ["moved"]

    async def test_an_unread_row_is_read_once_in_a_pass(self) -> None:
        row = _record("p1", revision="2026-01-01T10:00:00.000Z|unread", parent="ds")
        table = _record("ds", record_type=RecordType.DATASOURCE, revision=_MIGRATED_TABLE)
        listed = {"p1": {**_listed_page("p1", {"type": "data_source_id", "data_source_id": "ds"}),
                         "last_edited_time": "2026-01-01T10:00:00.000Z"}}
        connector = _reconcile_setup({"data_source": {}, "page": listed}, [table, row], granted=[table, row])
        del connector._records_for_search_object  # the real one, which reads the row's blocks
        connector._per_user = True
        connector.data_entities_processor.get_record_by_external_id.return_value = row
        ds = self._one_refused_block()
        connector._get_fresh_datasource = AsyncMock(return_value=ds)
        with acting_as(_connection()):
            assert await connector._reconcile_user_view(_connection(), SimpleNamespace(id="user-node")) is True
        reads = [call.kwargs["block_id"] for call in ds.retrieve_block_children.await_args_list]
        assert reads == ["p1", "b1"]
        connector._save_content_records.assert_not_awaited()

    async def test_an_unread_row_the_walk_just_failed_to_read_waits_for_the_next_sync(self) -> None:
        row = _record("p1", revision="2026-01-01T10:00:00.000Z|unread", parent="ds")
        table = _record("ds", record_type=RecordType.DATASOURCE, revision=_MIGRATED_TABLE)
        listed = {"p1": _listed_page("p1", {"type": "data_source_id", "data_source_id": "ds"})}
        connector = _reconcile_setup({"data_source": {}, "page": listed}, [table, row], granted=[table, row])
        connector._per_user = True
        connector._failed_this_pass = {"p1"}
        assert await self._saved_again(connector) == []
        assert connector._sync_incomplete is True

    @staticmethod
    def _one_refused_block() -> MagicMock:
        ds = MagicMock()
        ds.retrieve_block_children = AsyncMock(side_effect=lambda block_id, **_: SimpleNamespace(
            success=block_id == "p1", status_code=200 if block_id == "p1" else 404, error="refused",
            data=MagicMock(json=lambda: {"results": [{"id": "b1", "type": "toggle", "has_children": True}]}),
        ))
        return ds

    async def test_a_new_page_with_a_refused_block_is_saved_with_the_readers_grant(self) -> None:
        connector = _connector()
        dep = connector.data_entities_processor
        dep.get_record_by_external_id.return_value = None
        ds = self._one_refused_block()
        ds.search = AsyncMock(return_value=SimpleNamespace(success=True, data=MagicMock(json=lambda: {"results": [{
            **_listed_page("p1", {"type": "workspace"}), "last_edited_time": "2026-01-01T10:00:00.000Z",
        }]})))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)
        connector.pages_sync_point = MagicMock(read_sync_point=AsyncMock(return_value=None),
                                               update_sync_point=AsyncMock())
        with acting_as(_connection()):
            await connector._sync_objects_by_type("page", for_user=True)
        [(record, permissions)] = dep.on_new_records.await_args.args[0]
        assert record.external_record_id == "p1" and record.inherit_permissions is False
        assert [p.email for p in permissions] == ["ann@acme.com"]
        key, point = connector.pages_sync_point.update_sync_point.await_args.args
        assert "user_u1" in key and point == {"last_sync_time": "2026-01-01T10:00:00.000Z"}
        assert connector._sync_incomplete is True


# ---------------------------------------------------------------- a pass and the whole run

class TestUserPass:
    async def test_a_refused_token_revokes_the_connection_and_access(self) -> None:
        connector = _connector()
        datasource = MagicMock()
        datasource.retrieve_bot_user = AsyncMock(return_value=SimpleNamespace(status_code=401, success=False))
        connector._get_fresh_datasource = AsyncMock(return_value=datasource)
        connector._sync_objects_by_type = AsyncMock()
        connection = _connection()
        with patch(f"{_MOD}.save_connection", new=AsyncMock()) as save, \
                patch(f"{_MOD}.get_connection", new=AsyncMock(return_value=_connection())):
            assert await connector._run_user_pass(connection, SimpleNamespace(id="user-node")) is False
        assert connection.status == STATUS_REVOKED and save.await_count == 1
        connector.data_entities_processor.withdraw_user_from_connector.assert_awaited_once_with("notion-1", "user-node")
        connector._sync_objects_by_type.assert_not_awaited()

    async def test_a_401_mid_walk_revokes_too(self) -> None:
        connector = _connector()
        datasource = MagicMock()
        datasource.retrieve_bot_user = AsyncMock(return_value=SimpleNamespace(status_code=200, success=True))
        connector._get_fresh_datasource = AsyncMock(return_value=datasource)
        connector._sync_objects_by_type = AsyncMock(side_effect=Exception("HTTP 401: unauthorized"))
        connection = _connection()
        with patch(f"{_MOD}.save_connection", new=AsyncMock()), \
                patch(f"{_MOD}.get_connection", new=AsyncMock(return_value=_connection())):
            assert await connector._run_user_pass(connection, SimpleNamespace(id="user-node")) is False
        assert connection.status == STATUS_REVOKED
        connector.data_entities_processor.withdraw_user_from_connector.assert_awaited_once()

    async def test_a_walk_that_stops_still_takes_back_what_the_user_lost_and_leaves_the_pass_incomplete(self) -> None:
        connector = _connector()
        datasource = MagicMock()
        datasource.retrieve_bot_user = AsyncMock(return_value=SimpleNamespace(status_code=200, success=True))
        connector._get_fresh_datasource = AsyncMock(return_value=datasource)
        connector._sync_objects_by_type = AsyncMock(side_effect=ConnectionError("graph"))
        connector._reconcile_user_view = AsyncMock(return_value=True)
        connector._refresh_touched_data_sources = connector._sweep_placeholder_records = AsyncMock()
        bind_run_stats(SyncRunStats())
        assert await connector._run_user_pass(_connection(), SimpleNamespace(id="user-node")) is False
        assert unread_parts(), "the run is not shown as a success"
        connector._reconcile_user_view.assert_awaited_once()
        assert connector._sync_incomplete is True

    async def test_a_revoke_never_brings_back_a_connection_the_user_removed(self) -> None:
        connector = _connector()
        datasource = MagicMock()
        datasource.retrieve_bot_user = AsyncMock(return_value=SimpleNamespace(status_code=401, success=False))
        connector._get_fresh_datasource = AsyncMock(return_value=datasource)
        with patch(f"{_MOD}.save_connection", new=AsyncMock()) as save, \
                patch(f"{_MOD}.get_connection", new=AsyncMock(return_value=None)):
            await connector._run_user_pass(_connection(), SimpleNamespace(id="user-node"))
        save.assert_not_awaited()
        connector.data_entities_processor.withdraw_user_from_connector.assert_awaited_once()


class TestTokenWorkspaceInAPass:
    """A stored connection is checked each pass: what it was saved with names the connector's workspace, not the token's."""

    async def _pass(
        self, me: object, connection: UserConnection | None = None, logger: object = None, **answer,
    ) -> tuple:
        connector = _connector()
        connector.logger = logger or connector.logger
        datasource = MagicMock()
        response = {"status_code": 200, "success": True, "data": SimpleNamespace(json=lambda: me), **answer}
        datasource.retrieve_bot_user = AsyncMock(return_value=SimpleNamespace(**response))
        connector._get_fresh_datasource = AsyncMock(return_value=datasource)
        connector._sync_objects_by_type = AsyncMock()
        connector._reconcile_user_view = AsyncMock(return_value=True)
        connector._refresh_touched_data_sources = connector._sweep_placeholder_records = AsyncMock()
        connection = connection or _connection()
        bind_run_stats(SyncRunStats())
        with patch(f"{_MOD}.save_connection", new=AsyncMock()), \
                patch(f"{_MOD}.get_connection", new=AsyncMock(return_value=_connection(method=connection.method))):
            complete = await connector._run_user_pass(connection, SimpleNamespace(id="user-node"))
        return connector, connection, complete

    # Ids are compared as Notion writes them; both sides come from the same field.
    @pytest.mark.parametrize("method, workspace_id", [("token", "ws-2"), ("oauth", "ws-2"), ("token", "WS-1")])
    async def test_a_token_of_another_workspace_is_revoked_and_reads_nothing(self, method, workspace_id) -> None:
        connector, connection, complete = await self._pass(_bot(workspace_id), _connection(method=method))
        assert complete is False and connection.status == STATUS_REVOKED
        connector.data_entities_processor.withdraw_user_from_connector.assert_awaited_once_with("notion-1", "user-node")
        connector._sync_objects_by_type.assert_not_awaited()
        connector._reconcile_user_view.assert_not_awaited()
        assert any("is in another workspace" in reason for reason in connector._incomplete_reasons)

    async def test_only_another_workspace_ends_a_connection(self) -> None:
        # The same workspace, an answer as a person or one naming no workspace, an unreadable answer and the
        # connector's own sign-in keep working.
        def _not_json() -> None:
            raise ValueError("not json")

        kept = [
            (_bot("ws-1"), None, {}),
            ({"type": "person", "id": "p1"}, None, {}),
            (_bot("ws-2"), _connection(token="", method="connector"), {}),
            (_bot("ws-2"), None, {"success": False, "status_code": 500}),
            (_bot("ws-2"), None, {"data": None}),
            (None, None, {"data": SimpleNamespace(json=_not_json)}),
            (["not", "an", "object"], None, {}),
            (None, None, {}),
        ]
        for me, stored, answer in kept:
            connector, connection, _ = await self._pass(me, stored, **answer)
            assert connection.active, (me, answer)
            connector.data_entities_processor.withdraw_user_from_connector.assert_not_awaited()
        _, refused, _ = await self._pass(_bot("ws-2"))
        assert not refused.active

    async def test_a_bot_naming_no_workspace_is_kept_with_a_warning(self) -> None:
        for me in (_bot(None), _bot(""), {"type": "bot", "bot": {}}):
            connector, connection, complete = await self._pass(me)
            assert complete is True and connection.active
            connector.data_entities_processor.withdraw_user_from_connector.assert_not_awaited()
            (message, *args), _ = connector.logger.warning.call_args
            assert "did not name the workspace" in message and "notion-1" in args
            assert_not_logged_mock(connector.logger, "tok-1")

    async def test_the_missing_workspace_warning_holds_ids_only(self, caplog) -> None:
        token = "ntn_Zq7Xv2Kp9Lm4Rt8Wc3Yh6"
        me = _bot(None)
        me["name"] = me["bot"]["workspace_name"] = "Acme Payroll"
        logger = logging.getLogger("tests.notion_token_log")
        with caplog.at_level(logging.DEBUG, logger=logger.name):
            await self._pass(me, _connection(token=token), logger=logger)
            await TestVerifyToken()._verify(me, token=token, logger=logger)
        warnings = [r for r in caplog.records if "did not name the workspace" in r.msg]
        assert [r.args for r in warnings] == [("notion-1", "p1")] * 2  # one from the pass, one at connect
        assert_not_logged(caplog.records, token, token[4:12], token[-8:], "ann@acme.com", "Acme Payroll")


class _GrantStore:
    """Stored links and grants, changed by the two writes a withdrawal makes."""

    def __init__(self, links: set[tuple[str, str]], grants: set[tuple[str, str, str]]) -> None:
        self.links, self.grants = links, grants  # (user, connector), (user, connector, record)

    async def __aenter__(self) -> "_GrantStore":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def remove_user_access_to_connector(self, connector_id: str, user_id: str) -> int:
        gone = {g for g in self.grants if g[:2] == (user_id, connector_id)}
        self.grants -= gone
        return len(gone)

    async def delete_edge(self, from_id: str, _from: str, to_id: str, _to: str, _collection: str) -> bool:
        self.links.discard((from_id, to_id))
        return True


class TestLeaverGrants:
    """Through the real ``withdraw_app_user_access``."""

    def _world(self) -> tuple:
        store = _GrantStore(
            links={("gone", "notion-1"), ("stays", "notion-1"), ("gone", "other-1")},
            grants={("gone", "notion-1", "p1"), ("stays", "notion-1", "p1"), ("gone", "other-1", "d1")},
        )
        processor = _processor_class().__new__(_processor_class())
        processor.logger = MagicMock()
        processor.skips_permission_writes = AsyncMock(return_value=False)
        processor.source_accounts = MagicMock(return_value=MagicMock(note_withdrawn=AsyncMock()))
        processor._account_graph = AsyncMock(return_value=None)
        processor._drop_access_after = lambda _ids: contextlib.nullcontext()
        processor.data_store_provider = MagicMock()
        processor.data_store_provider.transaction.return_value = store
        connector = _connector()
        dep = connector.data_entities_processor
        dep.withdraw_app_user_access = processor.withdraw_app_user_access
        dep.get_all_app_users.side_effect = lambda _c: [
            SimpleNamespace(id=user, app_name=None) for user, app in sorted(store.links) if app == "notion-1"]
        stays = (_connection("u2", email="bob@acme.com"),
                 SimpleNamespace(id="stays", email="bob@acme.com", full_name="Bob"))
        return connector, store, [stays]

    async def test_a_removed_user_keeps_no_grant_of_this_connector_and_others_keep_theirs(self) -> None:
        connector, store, connected = self._world()
        await connector._link_connected_users(connected)
        assert store.grants == {("stays", "notion-1", "p1"), ("gone", "other-1", "d1")}
        assert store.links == {("stays", "notion-1"), ("gone", "other-1")}

    async def test_leavers_lose_their_grants_only_after_the_connections_and_users_were_read(self) -> None:
        connector, p1, p2, p3 = _run_setup([_connection("u1")], {}, {})
        connector.data_entities_processor.get_all_app_users.return_value = [SimpleNamespace(id="n9")]
        dep = connector.data_entities_processor
        unreadable = patch(f"{_MOD}.list_connections", new=AsyncMock(side_effect=ConnectionError("kv")))
        dep.get_user_by_user_id.side_effect = ConnectionError("graph")
        for listing in (unreadable, p1):
            with listing, p2, p3, pytest.raises(ConnectionError):
                await connector._run_per_user_sync()
        dep.withdraw_app_user_access.assert_not_awaited()

        with patch(f"{_MOD}.list_connections", new=AsyncMock(return_value=[])), p2, p3:
            dep.get_all_app_users.return_value = []  # what a failed app-user read answers
            await connector._run_per_user_sync()
            dep.withdraw_app_user_access.assert_not_awaited()
            dep.get_all_app_users.return_value = [SimpleNamespace(id="n9")]
            await connector._run_per_user_sync()
        dep.withdraw_app_user_access.assert_awaited_once_with("notion-1", [SimpleNamespace(id="n9")], drop_grants=True)


    async def test_a_user_whose_update_failed_loses_this_connectors_grants_this_run(self) -> None:
        # Fail closed: their next pass writes the grants again.
        connector, p1, p2, p3 = _run_setup(
            [_connection("u1", workspace_id="ws-old")],
            {"u1": SimpleNamespace(id="gone", email="ann@acme.com", full_name="Ann")}, {"u1": True})
        world, store, _ = self._world()
        connector.data_entities_processor.withdraw_app_user_access = (
            world.data_entities_processor.withdraw_app_user_access)
        connector.data_entities_processor.get_all_app_users.return_value = [SimpleNamespace(id="gone", app_name=None)]
        connector._revoke_connection = AsyncMock(side_effect=RuntimeError("kv"))
        with p1, p2, p3:
            await connector._run_per_user_sync()
        assert ("gone", "notion-1", "p1") not in store.grants and ("gone", "other-1", "d1") in store.grants

    async def test_only_unconnected_users_of_this_connector_lose_grants_in_random_worlds(self) -> None:
        rnd = random.Random(4417)
        for _ in range(40):
            connector, store, _ = self._world()
            people = [f"p{i}" for i in range(rnd.randint(1, 8))]
            store.links = {(p, "notion-1") for p in people} | {(p, "other-1") for p in people if rnd.random() < 0.5}
            store.grants = {(p, c, f"r{rnd.randint(0, 3)}") for p, c in sorted(store.links)}
            keep = {p for p in people if rnd.random() < 0.5}
            before = set(store.grants)
            await connector._link_connected_users(
                [(_connection(p), SimpleNamespace(id=p, email=f"{p}@acme.com", full_name=p)) for p in sorted(keep)])
            assert store.grants == {g for g in before if g[1] != "notion-1" or g[0] in keep}


class TestUpdateConnection:
    async def test_a_reconnect_is_not_overwritten(self) -> None:
        connector = _connector()
        with patch(f"{_MOD}.save_connection", new=AsyncMock(return_value=True)) as save, \
                patch(f"{_MOD}.get_connection", new=AsyncMock(return_value=_connection(token="new", connected_at=2))):
            assert await connector._update_connection(_connection(token="old")) is False
        save.assert_not_awaited()

    async def test_a_token_refreshed_meanwhile_is_kept(self) -> None:
        connector = _connector()
        mine = _connection(token="old", last_complete_listing_at=9)
        with patch(f"{_MOD}.save_connection", new=AsyncMock(return_value=True)) as save, \
                patch(f"{_MOD}.get_connection", new=AsyncMock(return_value=_connection(token="refreshed"))):
            assert await connector._update_connection(mine) is True
        saved = save.await_args.args[2]
        assert saved.token == "refreshed" and saved.last_complete_listing_at == 9

    async def test_the_same_connection_is_updated(self) -> None:
        connector = _connector()
        with patch(f"{_MOD}.save_connection", new=AsyncMock(return_value=True)) as save, \
                patch(f"{_MOD}.get_connection", new=AsyncMock(return_value=_connection())):
            assert await connector._update_connection(_connection()) is True
        save.assert_awaited_once()


def _run_setup(connections, users, pass_results) -> tuple:
    connector = _connector()
    datasource = MagicMock()
    connector._get_fresh_datasource = AsyncMock(return_value=datasource)
    connector._assert_required_capabilities = AsyncMock()
    connector._ensure_workspace_from_bot = AsyncMock()
    connector._prepare_per_user_workspace = AsyncMock()
    connector._load_bot_user_ids = AsyncMock()
    connector._delete_records_nobody_sees = AsyncMock()
    connector._connect_through_connector_sign_in = AsyncMock()  # tested in TestConnectorSignIn
    connector._run_user_pass = AsyncMock(side_effect=lambda c, u: pass_results[c.user_id])
    connector._update_connection = AsyncMock(return_value=True)
    for user in users.values():
        if user is not None and not hasattr(user, "is_active"):
            user.is_active = True
    connector.data_entities_processor.get_user_by_user_id.side_effect = lambda uid, **kw: users.get(uid)
    return connector, patch(f"{_MOD}.list_connections", new=AsyncMock(return_value=connections)), \
        patch(f"{_MOD}.save_connection", new=AsyncMock()), patch(f"{_MOD}.load_connector_filters",
                                                                 new=AsyncMock(return_value=(MagicMock(), MagicMock())))


class TestPerUserRun:
    async def test_records_nobody_sees_are_deleted_only_after_every_pass_completed(self) -> None:
        users = {"u1": SimpleNamespace(id="n1", email="ann@acme.com", full_name="Ann"),
                 "u2": SimpleNamespace(id="n2", email="bob@acme.com", full_name="Bob")}
        connections = [_connection("u1"), _connection("u2", email="bob@acme.com", token="tok-2")]
        connector, p1, p2, p3 = _run_setup(connections, users, {"u1": True, "u2": False})
        with p1, p2, p3:
            await connector._run_per_user_sync()
        connector._delete_records_nobody_sees.assert_not_awaited()
        assert connector._sync_incomplete is True

        connector, p1, p2, p3 = _run_setup(connections, users, {"u1": True, "u2": True})
        with p1, p2, p3:
            await connector._run_per_user_sync()
        connector._delete_records_nobody_sees.assert_awaited_once()

    async def test_only_connected_users_pass_the_gate(self) -> None:
        users = {"u1": SimpleNamespace(id="n1", email="ann@acme.com", full_name="Ann")}
        connector, p1, p2, p3 = _run_setup([_connection("u1")], users, {"u1": True})
        member = SimpleNamespace(id="n9")
        connector.data_entities_processor.get_all_app_users.return_value = [member, SimpleNamespace(id="n1")]
        with p1, p2, p3:
            await connector._run_per_user_sync()
        linked = connector.data_entities_processor.on_new_app_users.await_args.args[0]
        assert [u.email for u in linked] == ["ann@acme.com"]
        connector.data_entities_processor.withdraw_app_user_access.assert_awaited_once_with("notion-1", [member], drop_grants=True)

    async def _run_with_members(self, *, active: list[str], linked: list[tuple[str, str]], store_fails: bool = False):  # noqa: ANN202
        """Ann is connected, under another Notion address. Returns the members stored and the links taken away."""
        users = {"u1": SimpleNamespace(id="n1", email="ann@acme.com", full_name="Ann"),
                 "u2": SimpleNamespace(id="n2", email="off@acme.com", full_name="Off", is_active=False)}
        connector, p1, p2, p3 = _run_setup([_connection("u1"), _connection("u2", email="off@acme.com")], users, {"u1": True})
        dep = connector.data_entities_processor
        dep.get_all_active_users = AsyncMock(return_value=[SimpleNamespace(email=e) for e in active])
        dep.get_all_app_users.return_value = [SimpleNamespace(id=i, email=e) for i, e in linked]
        if store_fails:
            dep.on_new_app_users.side_effect = [RuntimeError("graph"), None]
        members = [
            {"sourceUserId": "n-u1", "name": "Ann", "email": "ann@home.com"},
            {"sourceUserId": "n-u2", "name": "Off", "email": "off@acme.com"},
            {"sourceUserId": "n-3", "name": "Bo", "email": "Bo@acme.com"},
            {"sourceUserId": "n-4", "name": None, "email": "new@acme.com"},
        ]
        with p1, p2, p3, patch(f"{_MOD}.get_members", new=AsyncMock(return_value=(members, 1))):
            await connector._run_per_user_sync()
        connector._run_user_pass.assert_awaited_once()
        calls = [c.args[0] for c in dep.on_new_app_users.await_args_list]
        assert [u.email for u in calls[-1]] == ["ann@acme.com"]
        dropped = [u.id for c in dep.withdraw_app_user_access.await_args_list for u in c.args[1]]
        return [(u.source_user_id, u.email, u.full_name, u.is_active) for call in calls[:-1] for u in call], dropped

    async def test_members_without_an_account_are_stored_and_members_who_can_sign_in_stay_outside_the_gate(self) -> None:
        linked = [("n1", "ann@acme.com"), ("n3", "bo@acme.com"), ("n4", "new@acme.com"), ("n9", "left@acme.com")]
        stored, dropped = await self._run_with_members(active=["ann@acme.com", "bo@acme.com"], linked=linked)
        # Not Ann (connected), not Off (deactivated, with a connection of their own), not Bo (has an account, not connected).
        assert stored == [("n-4", "new@acme.com", "new@acme.com", False)]
        # Bo was stored before they joined PipesHub; n9 left the workspace.
        assert dropped == ["n3", "n9"]

    @pytest.mark.parametrize("failing", ["members", "active_users"])
    async def test_a_failed_read_of_the_members_or_the_users_takes_only_stale_access(self, failing: str) -> None:
        users = {"u1": SimpleNamespace(id="n1", email="ann@acme.com", full_name="Ann"),
                 "u2": SimpleNamespace(id="n2", email="bob@acme.com", full_name="Bob")}
        stale = _connection("u1", last_complete_listing_at=1, connected_at=1)
        fresh = _connection("u2", email="bob@acme.com", last_complete_listing_at=10**13)
        connector, p1, p2, p3 = _run_setup([stale, fresh], users, {})
        dep = connector.data_entities_processor
        dep.get_all_app_users.return_value = [SimpleNamespace(id="n4", email="new@acme.com")]
        down = ConnectionError("store")
        dep.get_all_active_users = AsyncMock(side_effect=down if failing == "active_users" else None, return_value=[])
        members = AsyncMock(side_effect=down if failing == "members" else None,
                            return_value=([{"sourceUserId": "n-4", "name": None, "email": "new@acme.com"}], 1))
        with p1, p2, p3, patch(f"{_MOD}.get_members", new=members), pytest.raises(ConnectionError):
            await connector._run_per_user_sync()
        dep.withdraw_app_user_access.assert_not_awaited()
        if failing == "active_users":  # without the flag a failed read answers []
            dep.get_all_active_users.assert_awaited_once_with(raise_on_error=True)
        # A view too old to trust still loses access, and only that one.
        dep.withdraw_user_from_connector.assert_awaited_once_with("notion-1", "n1")

    async def test_members_that_cannot_be_stored_do_not_stop_the_connected_ones(self) -> None:
        _, dropped = await self._run_with_members(active=["ann@acme.com"], linked=[("n3", "bo@acme.com")], store_fails=True)
        assert dropped == []

    async def test_a_user_who_disconnected_during_their_pass_loses_what_it_granted(self) -> None:
        users = {"u1": SimpleNamespace(id="n1", email="ann@acme.com", full_name="Ann")}
        connector, p1, p2, p3 = _run_setup([_connection("u1")], users, {"u1": True})
        connector._update_connection = AsyncMock(return_value=False)
        with p1, p2, p3:
            await connector._run_per_user_sync()
        connector.data_entities_processor.withdraw_user_from_connector.assert_awaited_once_with("notion-1", "n1")
        connector._delete_records_nobody_sees.assert_not_awaited()

    async def test_a_user_who_disconnected_during_an_unfinished_pass_loses_what_it_granted(self) -> None:
        users = {"u1": SimpleNamespace(id="n1", email="ann@acme.com", full_name="Ann")}
        connector, p1, p2, p3 = _run_setup([_connection("u1")], users, {"u1": False})
        with p1, p2, p3, patch(f"{_MOD}.get_connection", new=AsyncMock(return_value=None)):
            await connector._run_per_user_sync()
        connector.data_entities_processor.withdraw_user_from_connector.assert_awaited_once_with("notion-1", "n1")

    async def test_an_unfinished_pass_of_a_user_still_connected_keeps_their_access(self) -> None:
        users = {"u1": SimpleNamespace(id="n1", email="ann@acme.com", full_name="Ann")}
        connection = _connection("u1", last_complete_listing_at=10**13)
        connector, p1, p2, p3 = _run_setup([connection], users, {"u1": False})
        with p1, p2, p3, patch(f"{_MOD}.get_connection", new=AsyncMock(return_value=connection)),                 patch(f"{_MOD}.get_epoch_timestamp_in_ms", return_value=10**13):
            await connector._run_per_user_sync()
        connector.data_entities_processor.withdraw_user_from_connector.assert_not_awaited()

    async def test_a_stale_incomplete_user_loses_access(self) -> None:
        users = {"u1": SimpleNamespace(id="n1", email="ann@acme.com", full_name="Ann")}
        old = _connection("u1", last_complete_listing_at=1, connected_at=1)
        connector, p1, p2, p3 = _run_setup([old], users, {"u1": False})
        with p1, p2, p3:
            await connector._run_per_user_sync()
        connector.data_entities_processor.withdraw_user_from_connector.assert_awaited_once_with("notion-1", "n1")

    async def test_a_revoked_connection_gets_no_pass_and_no_access(self) -> None:
        users = {"u1": SimpleNamespace(id="n1", email="ann@acme.com", full_name="Ann")}
        revoked = _connection("u1", status=STATUS_REVOKED)
        connector, p1, p2, p3 = _run_setup([revoked], users, {"u1": True})
        with p1, p2, p3:
            await connector._run_per_user_sync()
        connector._run_user_pass.assert_not_awaited()
        connector.data_entities_processor.withdraw_user_from_connector.assert_awaited_once_with("notion-1", "n1")

    async def test_a_connection_for_another_workspace_is_revoked(self) -> None:
        users = {"u1": SimpleNamespace(id="n1", email="ann@acme.com", full_name="Ann")}
        foreign = _connection("u1", workspace_id="ws-other")
        connector, p1, p2, p3 = _run_setup([foreign], users, {"u1": True})
        with p1, p2, p3:
            await connector._run_per_user_sync()
        connector._run_user_pass.assert_not_awaited()
        assert foreign.status == STATUS_REVOKED


class TestDeleteRecordsNobodySees:
    async def test_only_unheld_pages_are_deleted(self) -> None:
        connector = _connector()
        held, unheld, stub = _record("p1", "r1"), _record("p2", "r2"), _record("p3", "r3", is_placeholder=True)
        connector.data_entities_processor.get_records_by_record_type.side_effect = (
            lambda _c, rt: [held, unheld, stub] if rt == RecordType.WEBPAGE else []
        )
        connector.data_entities_processor.get_user_granted_records.return_value = [{"id": "r1"}]
        connector._delete_records = AsyncMock(return_value=True)
        await connector._delete_records_nobody_sees([SimpleNamespace(id="n1")])
        connector._delete_records.assert_awaited_once_with([unheld])
        noted = [c.args[1] for c in connector.data_entities_processor.note_records_grants_read.call_args_list]
        assert ["r1", "r2", "r3"] in noted, "every connected user's pass settled the grants of what is stored"

    async def test_unlicensed_deletes_nothing(self) -> None:
        # Without a licence no grant is written, so every newly synced page would look unheld.
        connector = _connector()
        connector.data_entities_processor.skips_permission_writes = AsyncMock(return_value=True)
        connector.data_entities_processor.get_records_by_record_type.side_effect = (
            lambda _c, rt: [_record("p2", "r2")] if rt == RecordType.WEBPAGE else []
        )
        connector.data_entities_processor.get_user_granted_records.return_value = []
        connector._delete_records = AsyncMock(return_value=True)
        await connector._delete_records_nobody_sees([SimpleNamespace(id="n1")])
        connector._delete_records.assert_not_awaited()
        connector.data_entities_processor.note_records_grants_read.assert_not_called()


class TestWorkspaceGroup:
    def _connector(self, existing) -> tuple[NotionConnector, MagicMock]:
        connector = _connector()
        dep = connector.data_entities_processor
        dep.get_record_group_by_external_id = AsyncMock(return_value=existing)
        dep.on_new_record_groups = AsyncMock()
        dep.stop_inheriting_permissions = AsyncMock()
        dep.get_records_by_record_type.side_effect = lambda _c, rt: [_record("p1")] if rt == RecordType.WEBPAGE else []
        return connector, dep

    @staticmethod
    def _group(model) -> RecordGroup:
        from app.models.entities import RecordGroup, RecordGroupType

        return RecordGroup(name="ws", external_group_id="ws-1", connector_name="NOTION", connector_id="notion-1",
                           group_type=RecordGroupType.NOTION_WORKSPACE, permission_model=model, inherit_permissions=True)

    async def test_a_new_per_user_workspace_reaches_nobody_by_itself(self) -> None:
        connector, dep = self._connector(None)
        await connector._prepare_per_user_workspace()
        group, grants = dep.on_new_record_groups.await_args.args[0][0]
        assert group.permission_model == PermissionModel.RECORD_LEVEL
        assert group.inherit_permissions is False and grants == []

    async def test_switching_from_workspace_mode_closes_the_workspace_then_every_parent_then_marks_it(self) -> None:
        connector, dep = self._connector(self._group(PermissionModel.RECORD_GROUP_LEVEL))
        order = []
        dep.on_new_record_groups.side_effect = lambda rows: order.append(("group", rows[0][0].permission_model,
                                                                           rows[0][0].inherit_permissions))
        dep.stop_inheriting_permissions.side_effect = lambda rid, cid: order.append(("strip", rid))
        dep.drop_indexed_copies.side_effect = lambda records, cid: order.append(("unindex", [r.id for r in records]))
        connector._load_filters = AsyncMock(side_effect=lambda: order.append(("filters",)))
        await connector._prepare_per_user_workspace()
        # A database's rows and synced-block text indexed for everyone leave search before anyone is granted.
        assert ("unindex", ["r-p1"]) in order
        assert [o for o in order if o[0] != "unindex"] == [
            ("group", PermissionModel.RECORD_GROUP_LEVEL, False), ("strip", "r-p1"), ("filters",),
            ("group", PermissionModel.RECORD_LEVEL, False)]
        assert order.index(("unindex", ["r-p1"])) < len(order) - 1
        dep.queue_waiting_records.assert_not_awaited()  # nobody could read it yet: its first reader queues it

    async def test_filters_that_cannot_be_read_do_not_keep_the_workspace_open(self) -> None:
        connector, dep = self._connector(self._group(PermissionModel.RECORD_GROUP_LEVEL))
        connector._load_filters = AsyncMock(side_effect=SecretUnavailable("filters", "wrong key"))
        with pytest.raises(SecretUnavailable):
            await connector._prepare_per_user_workspace()
        dep.stop_inheriting_permissions.assert_awaited_once_with("r-p1", "notion-1")
        (closed,) = [call.args[0][0][0] for call in dep.on_new_record_groups.await_args_list]
        assert closed.inherit_permissions is False
        assert closed.permission_model == PermissionModel.RECORD_GROUP_LEVEL  # unmarked: the next run does the rest
        dep.drop_indexed_copies.assert_not_awaited()

    async def test_a_prepared_workspace_is_not_stripped_again(self) -> None:
        connector, dep = self._connector(self._group(PermissionModel.RECORD_LEVEL))
        await connector._prepare_per_user_workspace()
        dep.stop_inheriting_permissions.assert_not_awaited()
        dep.drop_indexed_copies.assert_not_awaited()

    async def test_a_strip_cut_short_is_done_again_next_run(self) -> None:
        connector, dep = self._connector(self._group(PermissionModel.RECORD_GROUP_LEVEL))
        dep.stop_inheriting_permissions.side_effect = RuntimeError("graph down")
        with pytest.raises(RuntimeError):
            await connector._prepare_per_user_workspace()
        # never marked RECORD_LEVEL, so the next run strips again
        assert all(rows.args[0][0][0].permission_model != PermissionModel.RECORD_LEVEL
                   for rows in dep.on_new_record_groups.await_args_list)

    def _back_in_workspace_mode(self, stored: list, listed: dict[str, dict] | None) -> tuple[MagicMock, MagicMock, list]:
        """A connector back from per-user mode whose own sign-in is shown ``listed`` (None: the list was cut short)."""
        connector = _connector()
        existing = self._group(PermissionModel.RECORD_LEVEL)
        existing.id = "g-1"
        tx = MagicMock()
        tx.get_record_group_by_external_id = AsyncMock(return_value=existing)
        tx.__aenter__ = AsyncMock(return_value=tx)
        tx.__aexit__ = AsyncMock(return_value=None)
        connector.data_store_provider.transaction.return_value = tx
        connector._list_visible_objects = AsyncMock(side_effect=lambda kind: listed if kind == "page" or listed is None else {})
        connector._fetch_placeholder_object = AsyncMock(return_value=("gone", None))
        dep, order, stored = connector.data_entities_processor, [], list(stored)

        async def delete(records: list) -> bool:
            order.append(("deleted", [r.id for r in records]))
            stored[:] = [r for r in stored if r not in records]
            return True

        connector._delete_records = AsyncMock(side_effect=delete)
        dep.get_records_by_record_type.side_effect = lambda _c, rt: list(stored) if rt == RecordType.WEBPAGE else []
        dep.get_record_by_external_id = AsyncMock(side_effect=lambda _c, ext: next((r for r in stored if r.external_record_id == ext), None))
        dep.resume_inheriting_permissions = AsyncMock(side_effect=lambda rid, _c, **kw: order.append((rid, kw)))
        dep.on_new_record_groups = AsyncMock(side_effect=lambda rows: order.append(rows[0][0]))
        return connector, dep, order

    async def test_back_in_workspace_mode_every_page_inherits_again_before_the_marker_moves(self) -> None:
        connector, _, order = self._back_in_workspace_mode([_record("p1"), _record("p2", parent="p1")], {"p1": {}, "p2": {}})
        await connector._create_workspace_record_group()
        *opened, group = order
        assert opened == [("r-p1", {"parent_record_id": None, "record_group_id": "g-1"}),
                          ("r-p2", {"parent_record_id": "r-p1", "record_group_id": "g-1"})]
        assert group.permission_model == PermissionModel.RECORD_GROUP_LEVEL and group.inherit_permissions is True

    @pytest.mark.parametrize("listed", [{"shared": {}}, {"shared": {}, "private": {"in_trash": True}}])
    async def test_what_only_a_persons_account_could_open_is_gone_before_the_workspace_opens(self, listed: dict) -> None:
        connector, _, order = self._back_in_workspace_mode([_record("private"), _record("shared", parent="private")], listed)
        await connector._create_workspace_record_group()
        assert order[:2] == [("deleted", ["r-private"]), ("r-shared", {"parent_record_id": None, "record_group_id": "g-1"})]
        assert order[2].permission_model == PermissionModel.RECORD_GROUP_LEVEL

    async def test_a_page_search_does_not_list_yet_is_kept_when_notion_shows_it(self) -> None:
        connector, _, order = self._back_in_workspace_mode([_record("p1")], {})
        connector._fetch_placeholder_object = AsyncMock(return_value=("in_scope", {}))
        await connector._create_workspace_record_group()
        assert [entry[0] for entry in order[:-1]] == ["r-p1"]

    async def test_a_cut_list_vouches_for_nothing_so_each_page_is_asked_for_by_its_id(self) -> None:
        connector, _, order = self._back_in_workspace_mode([_record("private"), _record("shared")], None)
        connector._fetch_placeholder_object = AsyncMock(
            side_effect=lambda r: ("gone", None) if r.external_record_id == "private" else ("in_scope", {}))
        await connector._create_workspace_record_group()
        assert order[0] == ("deleted", ["r-private"])
        assert order[1][0] == "r-shared" and order[2].permission_model == PermissionModel.RECORD_GROUP_LEVEL

    @pytest.mark.parametrize("trouble", ["unclear answer", "no answer", "failed delete"])
    async def test_the_workspace_stays_closed_while_a_private_page_may_still_be_stored(self, trouble: str) -> None:
        connector, dep, order = self._back_in_workspace_mode([_record("private")], {})
        if trouble == "unclear answer":
            connector._fetch_placeholder_object = AsyncMock(return_value=("unknown", None))
        elif trouble == "no answer":
            connector._fetch_placeholder_object = AsyncMock(side_effect=ConnectionError("Notion is down"))
        elif trouble == "failed delete":
            connector._delete_records = AsyncMock(return_value=False)
        connector._load_access_mode = AsyncMock(return_value=False)
        connector._get_fresh_datasource = AsyncMock()
        connector._assert_required_capabilities = AsyncMock()
        connector._ensure_workspace_from_bot = AsyncMock()
        connector._sync_users = AsyncMock()  # opens the workspace group
        connector._sync_objects_by_type = AsyncMock()  # saves pages that inherit from it
        await connector._run_sync_once()
        assert order == []  # nothing deleted on an unclear answer, nothing opened, and the marker stays: the next sync tries again
        dep.on_new_record_groups.assert_not_awaited()
        connector._sync_users.assert_not_awaited()
        connector._sync_objects_by_type.assert_not_awaited()
        assert "cannot see its pages" in connector.last_sync_summary["skipped"]
        assert not connector.full_sync_coverage().complete  # and nothing is unlinked for not being seen

    async def test_the_pages_notion_did_answer_for_go_while_one_keeps_the_workspace_closed(self, caplog) -> None:
        connector, dep, order = self._back_in_workspace_mode([_record("private"), _record("unclear")], {})
        connector._fetch_placeholder_object = AsyncMock(
            side_effect=lambda r: ("gone" if r.external_record_id == "private" else "unknown", None))
        connector.logger = logging.getLogger("notion-workspace-closed")
        with caplog.at_level(logging.WARNING, logger=connector.logger.name), pytest.raises(_WorkspaceNotCleared, match="^1 pages"):
            await connector._create_workspace_record_group()
        assert order == [("deleted", ["r-private"])]
        logged_line(caplog.records, logging.WARNING, "stays closed", "unclear")  # the log names the page that blocks

    @pytest.mark.parametrize("answer", [{"return_value": ("unknown", None)}, {"side_effect": ConnectionError("Notion is down")}])
    async def test_notion_is_not_asked_for_every_page_while_it_is_down(self, answer: dict) -> None:
        connector, _, order = self._back_in_workspace_mode([_record(f"p{n}") for n in range(500)], None)
        connector._fetch_placeholder_object = AsyncMock(**answer)
        with pytest.raises(_WorkspaceNotCleared, match="^500 pages"):
            await connector._create_workspace_record_group()
        assert connector._fetch_placeholder_object.await_count < 15 and order == []

    async def test_a_deleted_rows_table_is_saved_again(self) -> None:
        connector, _, _ = self._back_in_workspace_mode([_record("row", parent="db-1", parent_type=RecordType.DATASOURCE)], {})
        await connector._create_workspace_record_group()
        assert connector._touched_data_sources == {"db-1"}


# ---------------------------------------------------------------- content that differs per viewer

class TestContentThatDiffersPerViewer:
    async def test_synced_block_from_another_page_renders_empty(self) -> None:
        connector = _connector()
        connector._per_user = True
        connector._process_blocks_recursive = AsyncMock()
        assert await connector._process_children_of("block", "original-elsewhere") == []
        connector._process_blocks_recursive.assert_not_awaited()

    async def test_a_blocks_own_children_still_render(self) -> None:
        connector = _connector()
        connector._per_user = True
        connector._process_blocks_recursive = AsyncMock(return_value=["child"])
        assert await connector._process_children_of("block", "block") == ["child"]

    async def test_a_data_source_table_keeps_only_its_columns(self) -> None:
        connector = _connector()
        connector._per_user = True
        datasource = MagicMock()
        datasource.retrieve_data_source_by_id = AsyncMock(return_value=SimpleNamespace(
            success=True, data=SimpleNamespace(json=lambda: {"properties": {}}), status_code=200, error=None))
        datasource.query_data_source_by_id = AsyncMock()
        connector._get_fresh_datasource = AsyncMock(return_value=datasource)
        parser = MagicMock()
        parser.parse_data_source_to_blocks = AsyncMock(return_value=([], []))
        await connector._fetch_data_source_as_blocks("ds-1", parser)
        datasource.query_data_source_by_id.assert_not_awaited()
        assert parser.parse_data_source_to_blocks.await_args.kwargs["data_source_rows"] == []


class TestNeverDeleteOnOneUsersView:
    async def test_reindex_only_queues_records_again(self) -> None:
        connector = _connector()
        connector._load_access_mode = AsyncMock(return_value=True)
        connector._check_and_fetch_updated_record = AsyncMock()
        records = [_record("p1")]
        await connector.reindex_records(records)
        connector.data_entities_processor.reindex_existing_records.assert_awaited_once_with(records)
        connector._check_and_fetch_updated_record.assert_not_awaited()

    async def test_sweep_leaves_a_stub_one_user_cannot_see(self) -> None:
        connector = _connector()
        stub = _record("p1", is_placeholder=True)
        connector.data_entities_processor.get_placeholder_records = AsyncMock(return_value=[stub])
        connector._fetch_placeholder_object = AsyncMock(return_value=("gone", None))
        connector._detach_placeholder_children = AsyncMock()
        with acting_as(_connection()):
            await connector._sweep_placeholder_records()
        connector.data_entities_processor.on_record_deleted.assert_not_awaited()
        connector._detach_placeholder_children.assert_not_awaited()
        assert connector.full_sync_coverage().read_failed is False

    @pytest.mark.parametrize("fetch", [AsyncMock(return_value=("unknown", None)), AsyncMock(side_effect=RuntimeError())])
    async def test_a_stub_notion_could_not_answer_for_is_a_read_failure_but_not_incomplete(self, fetch) -> None:
        connector = _connector()
        stub = _record("p1", is_placeholder=True)
        connector.data_entities_processor.get_placeholder_records = AsyncMock(return_value=[stub])
        connector._fetch_placeholder_object = fetch
        await connector._sweep_placeholder_records()
        coverage = connector.full_sync_coverage()
        assert (coverage.complete, coverage.read_failed) == (True, True)
        assert connector._incomplete_reasons == {
            "Some pages whose parent page was not synced yet could not be checked with Notion.": 1}

    async def test_a_stub_of_a_type_that_cannot_be_looked_up_is_no_failure(self) -> None:
        connector = _connector()
        stub = _record("p1", is_placeholder=True, record_type=RecordType.FILE)
        connector.data_entities_processor.get_placeholder_records = AsyncMock(return_value=[stub])
        connector._fetch_placeholder_object = AsyncMock(return_value=("unknown", None))
        await connector._sweep_placeholder_records()
        assert connector.full_sync_coverage().read_failed is False


class TestReaderForStreaming:
    async def test_a_file_is_read_as_a_connected_user_who_holds_its_page(self) -> None:
        connector = _connector()
        page = _record("p1", "r1")
        file = _record("f1", "rf", record_type=RecordType.FILE, parent="p1")
        connector.data_entities_processor.get_record_by_external_id.return_value = page
        connector.data_entities_processor.get_users_with_permission_to_node.return_value = [
            SimpleNamespace(user_id="u-gone"), SimpleNamespace(user_id="u1")]
        connections = [_connection("u1"), _connection("u2", status=STATUS_REVOKED)]
        with patch(f"{_MOD}.list_connections", new=AsyncMock(return_value=connections)):
            reader = await connector._reader_connection(file)
        assert reader.user_id == "u1"
        connector.data_entities_processor.get_users_with_permission_to_node.assert_awaited_once_with(
            "r1", "records", raise_on_error=True)

    @staticmethod
    def _streaming(readers: object, *, per_user: bool = True, licensed: bool = True) -> NotionConnector:
        connector = _connector()
        connector.config_service.get_config = AsyncMock(
            return_value={"sync": {"accessMode": "per_user" if per_user else "workspace"}})
        dep = connector.data_entities_processor
        dep.skips_permission_writes.return_value = not licensed
        dep.get_record_by_external_id.return_value = _record("p1", "r1")
        if isinstance(readers, Exception):
            dep.get_users_with_permission_to_node.side_effect = readers
        else:
            dep.get_users_with_permission_to_node.return_value = readers
        connector._stream_record_once = AsyncMock(return_value="body")
        connector._get_signed_url_once = AsyncMock(return_value="url")
        return connector

    @pytest.mark.parametrize("record", [
        _record("p1", "r1"), _record("d1", "r2", record_type=RecordType.DATASOURCE),
        _record("f1", "rf", record_type=RecordType.FILE, parent="p1")], ids=["page", "data source", "file"])
    async def test_a_page_nobody_holds_is_refused_before_anything_is_read(self, record: Record) -> None:
        connector = self._streaming([])
        with patch(f"{_MOD}.list_connections", new=AsyncMock(return_value=[_connection("u1")])):
            with pytest.raises(HTTPException) as e:
                await connector.stream_record(record)
        assert e.value.status_code == 403 and "has connected their account yet" in e.value.detail
        connector._stream_record_once.assert_not_awaited()

    async def test_a_failed_lookup_of_the_readers_is_not_nobody(self) -> None:
        connector = self._streaming(ConnectionError("graph"))
        with pytest.raises(ConnectionError):
            await connector.stream_record(_record("p1", "r1"))
        connector._stream_record_once.assert_not_awaited()

    async def test_a_failed_lookup_of_a_files_page_is_not_nobody(self) -> None:
        connector = self._streaming([])
        connector.data_entities_processor.get_record_by_external_id.side_effect = (
            lambda *_a, raise_on_error=False: (_ for _ in ()).throw(ConnectionError("graph")) if raise_on_error else None)
        with pytest.raises(ConnectionError):
            await connector.stream_record(_record("f1", "rf", record_type=RecordType.FILE, parent="p1"))

    @pytest.mark.parametrize(("per_user", "licensed"), [(True, False), (False, True)], ids=["no licence", "workspace mode"])
    async def test_where_no_grant_is_ever_written_a_page_is_still_read(self, per_user: bool, licensed: bool) -> None:
        connector = self._streaming([], per_user=per_user, licensed=licensed)
        with patch(f"{_MOD}.list_connections", new=AsyncMock(return_value=[])):
            assert await connector.stream_record(_record("p1", "r1")) == "body"

    @pytest.mark.parametrize("connections", [[_connection("u2", status=STATUS_REVOKED)], []], ids=["inactive", "removed"])
    async def test_a_page_whose_readers_have_no_live_connection_is_refused_in_its_own_words(self, connections: list) -> None:
        connector = self._streaming([SimpleNamespace(user_id="u2")])
        with patch(f"{_MOD}.list_connections", new=AsyncMock(return_value=connections)):
            for read in (connector.stream_record, connector.get_signed_url):
                with pytest.raises(HTTPException) as e:
                    await read(_record("p1", "r1"))
                assert e.value.status_code == 403 and "needs to reconnect" in e.value.detail
                assert SOURCE_REFUSAL_HEADER in e.value.headers  # so the record's reason is these words
        connector._stream_record_once.assert_not_awaited()
        connector._get_signed_url_once.assert_not_awaited()

    async def test_without_a_licence_a_page_whose_reader_lapsed_is_still_read(self) -> None:
        connector = self._streaming([SimpleNamespace(user_id="u2")], licensed=False)
        with patch(f"{_MOD}.list_connections", new=AsyncMock(return_value=[])):
            assert await connector.stream_record(_record("p1", "r1")) == "body"


# ---------------------------------------------------------------- the connect route

class TestConnectRoute:
    def _request(self, connections=()) -> MagicMock:
        request = MagicMock()
        request.state.user = {"userId": "u1"}
        return request

    async def _connect(self, verify, connections=()) -> tuple:
        from app.connectors.api import user_access_router as routes

        graph = AsyncMock()
        with patch.object(routes, "_per_user_connector", new=AsyncMock(return_value={"type": "Notion", "config": {}})), \
                patch.object(routes, "get_user_or_503", new=AsyncMock(return_value={"id": "n1", "userId": "u1",
                                                                                    "email": "ann@acme.com"})), \
                patch.object(routes, "_config_service", return_value=AsyncMock()), \
                patch.object(routes, "verify_token", new=verify), \
                patch.object(routes, "list_connections", new=AsyncMock(return_value=list(connections))), \
                patch.object(routes, "save_connection", new=AsyncMock()) as save, \
                patch.object(routes, "_request_sync", new=AsyncMock()) as sync:
            result = await routes.connect_my_account("c1", self._request(), token=" tok ", graph_provider=graph)
        return result, save, sync

    async def test_a_refused_credential_is_a_400_and_nothing_is_saved(self) -> None:
        with pytest.raises(HTTPException) as e:
            await self._connect(AsyncMock(side_effect=NotionAccessError("This token belongs to bob@acme.com.")))
        assert e.value.status_code == 400

    async def test_notion_unreachable_is_a_503(self) -> None:
        with pytest.raises(HTTPException) as e:
            await self._connect(AsyncMock(side_effect=RuntimeError("timeout")))
        assert e.value.status_code == 503

    async def test_an_account_another_user_connected_is_a_409(self) -> None:
        other = _connection("u9")
        other.source_user_id = "p1"
        with pytest.raises(HTTPException) as e:
            await self._connect(AsyncMock(return_value=NotionIdentity("p1", "ann@acme.com", "ws-1")), [other])
        assert e.value.status_code == 409

    async def test_an_account_under_another_users_email_is_a_409(self) -> None:
        from app.connectors.api import user_access_router as routes

        graph = AsyncMock()
        graph.get_users_by_emails.return_value = {"bob@acme.com": SimpleNamespace(user_id="u2", is_active=True)}
        with patch.object(routes, "current_org_id", return_value="org-1"), pytest.raises(HTTPException) as e:
            await routes._refuse_another_users_account(graph, "Bob@acme.com", "ann@gmail.com")
        assert e.value.status_code == 409 and "bob@acme.com" in e.value.detail.lower()

    async def test_an_account_under_an_email_nobody_uses_is_accepted(self) -> None:
        from app.connectors.api import user_access_router as routes

        graph = AsyncMock()
        graph.get_users_by_emails.return_value = {}
        with patch.object(routes, "current_org_id", return_value="org-1"):
            await routes._refuse_another_users_account(graph, "ann@acme.com", "ann@gmail.com")
            await routes._refuse_another_users_account(graph, "ANN@gmail.com", "ann@gmail.com")
        graph.get_users_by_emails.assert_awaited_once_with(["ann@acme.com"], raise_on_error=True, org_id="org-1")

    async def test_an_account_whose_email_notion_does_not_share_is_a_400(self) -> None:
        from app.connectors.api import user_access_router as routes

        with pytest.raises(HTTPException) as e:
            await routes._refuse_another_users_account(AsyncMock(), None, "ann@gmail.com")
        assert e.value.status_code == 400

    async def test_a_good_credential_is_saved_and_a_sync_requested_without_echoing_it(self) -> None:
        result, save, sync = await self._connect(AsyncMock(return_value=NotionIdentity("p1", "ann@acme.com", "ws-1")))
        saved: UserConnection = save.await_args.args[2]
        assert saved.token == "tok" and saved.email == "ann@acme.com" and saved.source_user_id == "p1"
        assert result["connected"] is True and "token" not in result["connection"]
        sync.assert_awaited_once()


# ---------------------------------------------------------------- framework pieces

class TestConnectorDeletion:
    async def test_every_users_credential_goes_with_the_connector(self) -> None:
        from app.connectors.services.storage_release import delete_connector_credentials

        keys = {
            "/services/connectors/c1/users/": ["/services/connectors/c1/users/u1", "/services/connectors/c1/users/u2"],
            # A sign-in started and never finished.
            "/services/connectors/c1/sign-in/": ["/services/connectors/c1/sign-in/u3"],
        }
        config = AsyncMock()
        config.list_keys_in_directory.side_effect = lambda prefix: keys.get(prefix, [])
        config.delete_config.return_value = True
        assert await delete_connector_credentials(MagicMock(), config, "c1") is True
        deleted = [call.args[0] for call in config.delete_config.await_args_list]
        assert deleted == ["/services/connectors/c1/users/u1", "/services/connectors/c1/users/u2",
                           "/services/connectors/c1/sign-in/u3", "/services/connectors/c1/workspace",
                           "/services/connectors/c1/members", "/services/connectors/c1/config"]

    async def test_a_credential_left_behind_is_reported(self) -> None:
        from app.connectors.services.storage_release import delete_connector_credentials

        config = AsyncMock()
        config.list_keys_in_directory.return_value = ["/services/connectors/c1/users/u1"]
        config.delete_config.side_effect = lambda key: key.endswith("/config")
        config.get_config.return_value = {"token": "still here"}
        assert await delete_connector_credentials(MagicMock(), config, "c1") is False


class TestRemoveUserGrants:
    async def test_only_that_users_edges_go_and_search_access_is_dropped(self) -> None:
        from app.connectors.core.base.data_processor.data_source_entities_processor import (
            DataSourceEntitiesProcessor,
        )

        processor = DataSourceEntitiesProcessor.__new__(DataSourceEntitiesProcessor)
        tx = MagicMock()
        tx.batch_delete_edges = AsyncMock(return_value=2)
        tx.__aenter__ = AsyncMock(return_value=tx)
        tx.__aexit__ = AsyncMock(return_value=None)
        processor.data_store_provider = MagicMock()
        processor.data_store_provider.transaction.return_value = tx
        processor._access_changed = AsyncMock()
        await processor.remove_user_grants("c1", "n1", ["r1", "r2"])
        edges = tx.batch_delete_edges.await_args.args[0]
        assert {(e["from_id"], e["to_id"]) for e in edges} == {("n1", "r1"), ("n1", "r2")}
        assert all(e["from_collection"] == "users" and e["to_collection"] == "records" for e in edges)
        processor._access_changed.assert_awaited_once_with({"c1"})

    async def test_nothing_to_remove_is_a_no_op(self) -> None:
        from app.connectors.core.base.data_processor.data_source_entities_processor import (
            DataSourceEntitiesProcessor,
        )

        processor = DataSourceEntitiesProcessor.__new__(DataSourceEntitiesProcessor)
        processor.data_store_provider = MagicMock()
        await processor.remove_user_grants("c1", "n1", [])
        processor.data_store_provider.transaction.assert_not_called()


def _stored(record_id: str, record_type: str, **kw) -> dict:
    return {"id": record_id, "_key": record_id, "orgId": "org-1", "recordName": record_id, "externalRecordId": f"x-{record_id}",
            "recordType": record_type, "origin": "CONNECTOR", "connectorName": "NOTION", "connectorId": "c1", "version": 0,
            "createdAtTimestamp": 1, "updatedAtTimestamp": 1, "indexingStatus": "COMPLETED", "lastIndexTimestamp": 1, **kw}


def _plain(tx) -> list:
    """The records as a graph store's read by type returns them: plain ``Record``s."""
    return [Record.from_arango_base_record(doc) for doc in tx.docs.values()]


def _dropping_processor(cls, docs: dict[str, dict]) -> tuple:
    """A processor over ``docs`` whose reindex events are real and end in the returned list."""
    processor = cls.__new__(cls)
    lost: dict[str, set[str]] = {"unreadable": set(), "refused": set()}
    tx = MagicMock(docs=docs, lost=lost)
    tx.batch_update_nodes = AsyncMock()
    tx.get_record_by_key = AsyncMock(side_effect=lambda key, **_: docs.get(key))
    tx.__aenter__ = AsyncMock(return_value=tx)
    tx.__aexit__ = AsyncMock(return_value=None)
    store = MagicMock()
    store.transaction.return_value = tx
    store.get_existing_record_keys = AsyncMock(side_effect=lambda ids: set(ids) & set(docs))
    store.graph_provider.get_nodes_by_field_in = AsyncMock(
        side_effect=lambda _c, field, values, **_: [d for d in docs.values() if d.get(field) in values])

    async def write_if(collection: str, rows: list[tuple[str, dict, dict]], transaction: object = None) -> list[str]:
        applied = [(key, updates) for key, updates, expected in rows
                   if key in docs and all(docs[key].get(name) == value for name, value in expected.items())]
        await tx.batch_update_nodes([{"id": key, **updates} for key, updates in applied], collection)
        return [key for key, _ in applied]

    store.graph_provider.update_nodes_fields_if_match = write_if
    store.graph_provider.get_typed_records_batch = AsyncMock(
        side_effect=lambda ids, **_: {i: typed_record(docs[i], {"_key": i, "id": i, "orgId": "org-1", "name": i})
                                for i in ids if i in docs and i not in lost["unreadable"]})
    processor.data_store_provider, processor.logger, processor.org_id = store, MagicMock(), "org-1"
    processor._access_changed = AsyncMock()
    published: list[dict] = []
    processor.messaging_producer = MagicMock()

    async def send_many(_topic, events) -> list[bool]:
        sent = [key not in lost["refused"] for key, _event in events]
        published.extend(event for (_key, event), ok in zip(events, sent, strict=True) if ok)
        return sent

    processor._mark_queued_after_publish = AsyncMock()
    processor.messaging_producer.send_messages = send_many
    return processor, tx, published


def _processor_class() -> type:
    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )

    return DataSourceEntitiesProcessor


class TestDropIndexedCopies:
    async def test_records_leave_search_and_nothing_is_queued_yet(self) -> None:
        from app.services.graph_db.common.record_visibility import (
            is_readable_record,
            is_searchable_record,
        )

        processor, tx, published = _dropping_processor(
            _processor_class(),
            # Indexed long ago: queuing it starts a new indexing run.
            {"d1": _stored("d1", "DATASOURCE"), "p1": _stored("p1", "WEBPAGE")},
        )
        await processor.drop_indexed_copies(_plain(tx), "c1")
        updates, collection = tx.batch_update_nodes.await_args.args
        assert collection == "records" and [u["id"] for u in updates] == ["d1", "p1"]
        assert not any(is_searchable_record(u) for u in updates)
        assert all(u["indexingAttempts"] == 0 and u["firstQueuedAt"] > 1 for u in updates)
        # What the stranded-record sweep goes by.
        assert all(u["indexingStatus"] == "NOT_STARTED" and u["queuedAtTimestamp"] > 1 for u in updates)
        # Nor readable by id from a parse-now copy stored for the current revision.
        stored = {"parseNowStatus": "STORED", "parseNowRev": "v1", "contentRev": "v1"}
        assert is_readable_record(stored)
        assert not any(is_readable_record({**stored, **u}) for u in updates)
        # Nobody holds a grant yet, so an event sent now would be answered with the connector's own view.
        assert published == []

    @pytest.mark.parametrize("status", ["COMPLETED", "AUTO_INDEX_OFF"])
    async def test_a_replacement_copy_still_being_written_cannot_commit(self, status: str) -> None:
        docs = {"a": _stored("a", "WEBPAGE", indexingStatus=status, virtualRecordId="old", pendingVirtualRecordId="new")}
        processor, tx, _published = _dropping_processor(_processor_class(), docs)
        await processor.drop_indexed_copies(_plain(tx), "c1")
        [update] = tx.batch_update_nodes.await_args.args[0]
        # The commit asks for pendingVirtualRecordId == the copy the run wrote (swap_commit.SwapCommitter.commit).
        assert {**docs["a"], **update}["pendingVirtualRecordId"] is None

    @pytest.mark.parametrize("status", ["COMPLETED", "QUEUED", "AUTO_INDEX_OFF"])
    async def test_a_record_leaves_its_copy_for_one_of_its_own(self, status: str) -> None:
        held = {"indexingStatus": status, "virtualRecordId": "v", "md5Checksum": "m", "indexedRevisionId": "r1", "embedVrid": "v",
                "embedDigest": "d", **dict.fromkeys(REVISION_BOUND_FIELDS, 7)}
        docs = {i: _stored(i, "WEBPAGE", **held) for i in ("a", "b")}
        processor, tx, published = _dropping_processor(_processor_class(), docs)
        await processor.drop_indexed_copies(_plain(tx), "c1")
        a, b = tx.batch_update_nodes.await_args.args[0]
        # Never blank: an event published before would then bring back the id it carries.
        assert a["virtualRecordId"] and b["virtualRecordId"] and len({a["virtualRecordId"], b["virtualRecordId"], "v"}) == 3
        for update in (a, b):
            assert not any({**docs["a"], **update}[f] for f in ("md5Checksum", "indexedRevisionId", "embedVrid", "embedDigest",
                                                                 "contentRev", *REVISION_BOUND_FIELDS))
        assert published == [], "nobody else held the copy"

    async def test_the_other_holder_of_a_copy_is_fenced_and_its_points_updated_after_the_write(self) -> None:
        docs = {"a": _stored("a", "WEBPAGE", virtualRecordId="v")}
        processor, tx, _published = _dropping_processor(_processor_class(), docs)
        docs["twin"] = _stored("twin", "WEBPAGE", virtualRecordId="v", connectorId="c2")
        order: list[object] = []

        @contextlib.asynccontextmanager
        async def fence(_graph, record_keys, vrids, _logger):  # noqa: ANN202
            order.append(("open", record_keys, vrids))
            yield None
            order.append("close")

        tx.batch_update_nodes.side_effect = lambda *_a: order.append("write")
        processor.messaging_producer.send_messages = AsyncMock(
            side_effect=lambda _t, events: order.append([(e["eventType"], e["payload"]["virtualRecordId"]) for _k, e in events]))
        with patch("app.connectors.core.base.data_processor.data_source_entities_processor.leaving_vrids", fence):
            await processor.drop_indexed_copies([Record.from_arango_base_record(docs["a"])], "c1")
        assert order == [("open", {"a"}, ["v"]), "write", "close", [("syncVectorMembership", "v")]]

    async def test_a_record_that_moved_after_the_holders_were_read_is_looked_at_again(self) -> None:
        docs = {"a": _stored("a", "WEBPAGE", virtualRecordId="v"), "twin": _stored("twin", "WEBPAGE", virtualRecordId="v2", connectorId="c2")}
        processor, tx, published = _dropping_processor(_processor_class(), docs)
        read = processor.data_store_provider.graph_provider.get_nodes_by_field_in.side_effect

        def moves_after_the_first_read(*args: object, **kwargs: object) -> list[dict]:
            found = [dict(doc) for doc in read(*args, **kwargs)]
            docs["a"]["virtualRecordId"] = "v2"
            return found

        processor.data_store_provider.graph_provider.get_nodes_by_field_in.side_effect = moves_after_the_first_read
        await_fence = MagicMock(side_effect=lambda *_a: contextlib.nullcontext())
        with patch("app.connectors.core.base.data_processor.data_source_entities_processor.leaving_vrids", await_fence):
            await processor.drop_indexed_copies([Record.from_arango_base_record(docs["a"])], "c1")
        [update] = tx.batch_update_nodes.await_args.args[0]
        assert update["id"] == "a" and [c.args[2] for c in await_fence.call_args_list] == [["v2"]]
        assert [e["payload"]["virtualRecordId"] for e in published] == ["v2"]

    async def test_a_record_that_moves_between_its_read_and_the_write_is_fenced_where_it_is_now(self) -> None:
        docs = {"a": _stored("a", "WEBPAGE", virtualRecordId="v"), "twin": _stored("twin", "WEBPAGE", virtualRecordId="v2", connectorId="c2")}
        processor, tx, published = _dropping_processor(_processor_class(), docs)
        graph = processor.data_store_provider.graph_provider
        write_if, applied = graph.update_nodes_fields_if_match, []

        async def attached_just_before(collection: str, rows: list, transaction: object = None) -> list[str]:
            if not applied:
                docs["a"]["virtualRecordId"] = "v2"
            applied.append(await write_if(collection, rows, transaction))
            return applied[-1]

        graph.update_nodes_fields_if_match = attached_just_before
        fence = MagicMock(side_effect=lambda *_a: contextlib.nullcontext())
        with patch("app.connectors.core.base.data_processor.data_source_entities_processor.leaving_vrids", fence):
            await processor.drop_indexed_copies([Record.from_arango_base_record(docs["a"])], "c1")
        assert applied == [[], ["a"]] and [c.args[2] for c in fence.call_args_list] == [["v2"]]
        assert [e["payload"]["virtualRecordId"] for e in published] == ["v2"]

    async def test_unreadable_holders_leave_the_records_as_they_were(self) -> None:
        processor, tx, _published = _dropping_processor(_processor_class(), {"a": _stored("a", "WEBPAGE", virtualRecordId="v")})
        processor.data_store_provider.graph_provider.get_nodes_by_field_in.side_effect = ConnectionError("graph")
        with pytest.raises(ConnectionError):
            await processor.drop_indexed_copies(_plain(tx), "c1")
        tx.batch_update_nodes.assert_not_awaited()

    async def test_a_record_with_indexing_switched_off_leaves_search_and_stays_off(self) -> None:
        from app.services.graph_db.common.record_visibility import (
            is_readable_record,
            is_searchable_record,
        )

        off = {"indexingStatus": "AUTO_INDEX_OFF", "hasIndexedCopy": True, "parseNowStatus": "STORED",
               "parseNowRev": "v1", "contentRev": "v1"}
        docs = {"off": _stored("off", "WEBPAGE", **off), "on": _stored("on", "WEBPAGE")}
        processor, tx, published = _dropping_processor(_processor_class(), docs)
        assert is_searchable_record(docs["off"]) or is_readable_record(docs["off"])
        await processor.drop_indexed_copies(_plain(tx), "c1")
        for update in tx.batch_update_nodes.await_args.args[0]:
            docs[update["id"]].update(update)
        assert docs["off"]["indexingStatus"] == "AUTO_INDEX_OFF"
        assert not is_searchable_record(docs["off"]) and not is_readable_record(docs["off"])
        await processor.queue_waiting_records(_plain(tx), "c1")
        assert [e["payload"]["recordId"] for e in published] == ["on"]

    async def test_a_type_turned_off_since_ends_switched_off_where_nothing_queues_it(self) -> None:
        docs = {"a": _stored("a", "WEBPAGE", virtualRecordId="v")}
        processor, tx, published = _dropping_processor(_processor_class(), docs)
        await processor.drop_indexed_copies(_plain(tx), "c1", indexing_off=True)
        [update] = tx.batch_update_nodes.await_args.args[0]
        docs["a"].update(update)
        assert docs["a"]["indexingStatus"] == "AUTO_INDEX_OFF" and not docs["a"]["hasIndexedCopy"]
        assert docs["a"]["virtualRecordId"] != "v"
        await processor.queue_waiting_records(_plain(tx), "c1")
        assert published == []

    async def test_a_record_that_was_not_queued_is_queued_by_its_next_save_without_the_sweep(self) -> None:
        from app.connectors.core.base.content_cache.types import StoredRow
        from app.connectors.core.base.data_processor.data_source_entities_processor import (
            save_would_publish,
        )

        processor, tx, _published = _dropping_processor(
            _processor_class(), {"b": _stored("b", "WEBPAGE", externalRevisionId="v1")})
        await processor.drop_indexed_copies(_plain(tx), "c1")
        [update] = tx.batch_update_nodes.await_args.args[0]
        left = Record.from_arango_base_record({**tx.docs["b"], **update})
        # A user's walk saves the page unchanged, with the status every connector sends by default.
        unchanged = left.model_copy(update={"indexing_status": "QUEUED"})
        assert save_would_publish(unchanged, StoredRow.from_record(left, b""))
        # Once its event is out, a save does not index it a second time.
        assert not save_would_publish(unchanged, StoredRow.from_record(unchanged, b""))


def _waiting(record_id: str, **kw) -> dict:
    return _stored(record_id, "WEBPAGE", **{"indexingStatus": "NOT_STARTED", **kw})


class TestQueueWaitingRecords:
    async def test_only_records_without_an_event_are_sent_as_a_forced_reindex(self) -> None:
        docs = {"a": _waiting("a"), "queued": _waiting("queued", indexingStatus="QUEUED"),
                "done": _waiting("done", indexingStatus="COMPLETED"), "stand-in": _waiting("stand-in", isPlaceholder=True)}
        processor, tx, published = _dropping_processor(_processor_class(), docs)
        # Plain records, as a read by type returns them.
        await processor.queue_waiting_records(_plain(tx), "c1")
        assert [(e["eventType"], e["payload"]["recordId"], e["payload"]["forceReindex"], e["payload"]["automatic"])
                for e in published] == [("reindexRecord", "a", True, True)]
        processor._mark_queued_after_publish.assert_awaited_once_with(["a"])

    @pytest.mark.parametrize("lost", ["unreadable", "refused"])
    async def test_a_record_that_cannot_be_sent_holds_up_no_other_and_is_sent_next_time(self, lost: str) -> None:
        processor, tx, published = _dropping_processor(_processor_class(), {"a": _waiting("a"), "b": _waiting("b")})
        tx.lost[lost] = {"b"}
        await processor.queue_waiting_records(_plain(tx), "c1")
        assert [e["payload"]["recordId"] for e in published] == ["a"]
        processor._mark_queued_after_publish.assert_awaited_once_with(["a"])
        tx.docs["a"]["indexingStatus"], tx.lost[lost] = "QUEUED", set()
        await processor.queue_waiting_records(_plain(tx), "c1")
        assert [e["payload"]["recordId"] for e in published] == ["a", "b"]

    @pytest.mark.parametrize("read_as", ["NOT_STARTED", "FAILED"])
    async def test_a_record_indexing_moved_on_since_it_was_read_is_not_sent(self, read_as: str) -> None:
        reason = _READ_REFUSALS[0] if read_as == "FAILED" else None
        processor, tx, published = _dropping_processor(
            _processor_class(), {i: _waiting(i, indexingStatus=read_as, reason=reason) for i in ("moved", "still")})
        records, store = _plain(tx), processor.data_store_provider
        by_field = store.graph_provider.get_nodes_by_field_in.side_effect

        async def read_then_moved(*args: object, **kw: object) -> list[dict]:
            read = [dict(doc) for doc in by_field(*args, **kw)]
            tx.docs["moved"]["indexingStatus"] = "COMPLETED"
            return read

        async def compare_and_set(ids: list[str], expected: str, new: str) -> list[str]:
            changed = [i for i in ids if tx.docs[i]["indexingStatus"] == expected]
            for i in changed:
                tx.docs[i]["indexingStatus"] = new
            return changed

        store.graph_provider.get_nodes_by_field_in.side_effect = read_then_moved
        store.compare_and_set_indexing_status = AsyncMock(side_effect=compare_and_set)
        await processor.queue_waiting_records(records, "c1", refusals=_READ_REFUSALS)
        assert [e["payload"]["recordId"] for e in published] == ["still"]

    async def test_two_passes_that_read_the_same_refused_records_send_each_once(self) -> None:
        docs = {i: _waiting(i, indexingStatus="FAILED", reason=_READ_REFUSALS[0]) for i in ("a", "b")}
        processor, tx, published = _dropping_processor(_processor_class(), docs)
        records, store = _plain(tx), processor.data_store_provider
        by_field, both_read = store.graph_provider.get_nodes_by_field_in.side_effect, asyncio.Barrier(2)

        async def read_together(*args: object, **kw: object) -> list[dict]:
            read = [dict(doc) for doc in by_field(*args, **kw)]
            await both_read.wait()
            return read

        async def compare_and_set(ids: list[str], expected: str, new: str) -> list[str]:
            changed = [i for i in ids if docs[i]["indexingStatus"] == expected]
            for i in changed:
                docs[i]["indexingStatus"] = new
            return changed

        store.graph_provider.get_nodes_by_field_in.side_effect = read_together
        store.compare_and_set_indexing_status = AsyncMock(side_effect=compare_and_set)
        await asyncio.gather(*(processor.queue_waiting_records(records, "c1", refusals=_READ_REFUSALS) for _ in range(2)))
        assert sorted(e["payload"]["recordId"] for e in published) == ["a", "b"]

    @pytest.mark.parametrize("down", ["graph", "broker"])
    async def test_an_outage_fails_nothing_and_marks_nothing_queued(self, down: str) -> None:
        processor, tx, published = _dropping_processor(_processor_class(), {"a": _waiting("a")})
        if down == "graph":
            processor.data_store_provider.graph_provider.get_typed_records_batch.side_effect = ConnectionError("graph")
        else:
            processor.messaging_producer.send_messages = AsyncMock(side_effect=ConnectionError("down"))
        await processor.queue_waiting_records(_plain(tx), "c1")
        assert published == []
        processor._mark_queued_after_publish.assert_not_awaited()


class TestFirstReader:
    """A record nobody held a grant on was read with the connector's own credential, if at all."""

    @staticmethod
    def _ordered(connector: NotionConnector, readers: dict[str, list]) -> list[tuple]:
        order: list[tuple] = []
        dep = connector.data_entities_processor
        dep.get_users_with_permission_to_node.side_effect = lambda rid, _c, **_: readers.get(rid, [])
        dep.drop_indexed_copies.side_effect = lambda records, _c: order.append(("drop", [r.id for r in records]))
        dep.add_permission_to_record.side_effect = lambda record, _p: order.append(("grant", record.id))
        dep.queue_waiting_records.side_effect = lambda records, _c, **_: order.append(("queue", [r.id for r in records]))
        return order

    async def test_a_listed_page_leaves_search_is_granted_then_queued(self) -> None:
        mine, shared = _record("p1"), _record("p2")
        listed = {"data_source": {}, "page": {"p1": {"id": "p1"}, "p2": {"id": "p2"}}}
        connector = _reconcile_setup(listed, [mine, shared], granted=[])
        order = self._ordered(connector, {"r-p2": [SimpleNamespace(user_id="u9")]})
        with acting_as(_connection()):
            assert await connector._reconcile_user_view(_connection(), SimpleNamespace(id="user-node")) is True
        # p2 already has a reader: its copy stays, and only the grant is added.
        assert order == [("drop", ["r-p1"]), ("grant", "r-p1"), ("queue", ["r-p1"]), ("grant", "r-p2")]

    async def test_a_walked_page_is_queued_after_its_grant_and_before_its_save(self) -> None:
        connector = _connector()
        order = self._ordered(connector, {})
        stored = {"p1": _record("p1"), "f1": _record("f1", record_type=RecordType.FILE),
                  "stub": _record("stub", is_placeholder=True)}
        connector.data_entities_processor.get_record_by_external_id.side_effect = lambda _c, ext: stored.get(ext)
        rows = [(_record(e, record_type=stored[e].record_type if e in stored else RecordType.WEBPAGE), [])
                for e in ("p1", "f1", "stub", "new")]
        save = AsyncMock(side_effect=lambda *_: order.append(("save",)))
        with patch(f"{_MOD}.save_synced_records", new=save), patch(f"{_MOD}.carry_stored_version", return_value=False), \
                patch(f"{_MOD}.synced", side_effect=lambda r, p, e: (r, p)), acting_as(_connection()):
            await connector._save_content_records(rows)
        assert order == [("drop", ["r-p1"]), ("grant", "r-p1"), ("queue", ["r-p1"]), ("save",)]

    async def test_a_page_saved_with_a_new_revision_is_sent_by_its_save_alone(self) -> None:
        connector = _connector()
        order = self._ordered(connector, {})
        connector.data_entities_processor.get_record_by_external_id.return_value = _record("p1")
        save = AsyncMock(side_effect=lambda *_: order.append(("save",)))
        with patch(f"{_MOD}.save_synced_records", new=save), patch(f"{_MOD}.carry_stored_version", return_value=True), \
                patch(f"{_MOD}.synced", side_effect=lambda r, p, e: (r, p)), acting_as(_connection()):
            await connector._save_content_records([(_record("p1"), [])])
        assert order == [("drop", ["r-p1"]), ("grant", "r-p1"), ("save",)]

    @pytest.mark.parametrize(("record_type", "key"), [
        (RecordType.WEBPAGE, IndexingFilterKey.PAGES), (RecordType.DATASOURCE, IndexingFilterKey.DATABASES),
        (RecordType.FILE, IndexingFilterKey.FILES)])
    async def test_a_type_whose_indexing_was_turned_off_since_is_switched_off_not_queued(
        self, record_type: RecordType, key: IndexingFilterKey,
    ) -> None:
        connector = _connector()
        connector.indexing_filters = MagicMock(is_enabled=lambda asked: asked != key)
        order = self._ordered(connector, {})
        drop = connector.data_entities_processor.drop_indexed_copies
        drop.side_effect = lambda records, _c, **kw: order.append(("off" if kw.get("indexing_off") else "drop", [r.id for r in records]))
        others = [t for t in (RecordType.WEBPAGE, RecordType.DATASOURCE, RecordType.FILE) if t != record_type]
        records = [_record("off", record_type=record_type), *(_record(f"on{i}", record_type=t) for i, t in enumerate(others))]
        await connector._index_again_for_first_reader(records, MagicMock())
        assert order[:2] == [("off", ["r-off"]), ("drop", ["r-on0", "r-on1"])]
        assert order[-1] == ("queue", ["r-on0", "r-on1"])

    @pytest.mark.parametrize(("kind", "record_type", "key"), [
        ("page", RecordType.WEBPAGE, IndexingFilterKey.PAGES),
        ("data_source", RecordType.DATASOURCE, IndexingFilterKey.DATABASES)])
    async def test_a_waiting_record_whose_indexing_was_turned_off_is_switched_off(
        self, kind: str, record_type: RecordType, key: IndexingFilterKey,
    ) -> None:
        lost = _record("p1", status="NOT_STARTED", record_type=record_type)
        connector = _reconcile_setup({"data_source": {}, "page": {}, kind: {"p1": {"id": "p1"}}}, [lost], granted=[lost])
        connector.indexing_filters = MagicMock(is_enabled=lambda asked: asked != key)
        with acting_as(_connection()):
            await connector._reconcile_user_view(_connection(), SimpleNamespace(id="user-node"))
        dep = connector.data_entities_processor
        dep.queue_waiting_records.assert_awaited_once_with([lost], "notion-1", indexing_off=True, refusals=ANY)
        dep.drop_indexed_copies.assert_not_awaited()

    @pytest.mark.parametrize(("has_copy", "indexed_meanwhile", "status", "sent"), [
        (False, False, "AUTO_INDEX_OFF", []), (True, False, "NOT_STARTED", ["a"]), (False, True, "COMPLETED", [])])
    async def test_only_a_waiting_record_with_no_copy_in_search_is_switched_off(
        self, has_copy: bool, indexed_meanwhile: bool, status: str, sent: list[str],
    ) -> None:
        docs = {"a": _stored("a", "WEBPAGE", indexingStatus="NOT_STARTED", hasIndexedCopy=has_copy)}
        processor, tx, _ = _dropping_processor(_processor_class(), docs)
        records, graph = _plain(tx), processor.data_store_provider.graph_provider

        async def write_if(key: str, _collection: str, updates: dict, conditions: list, *, unset: Sequence[str] = ()) -> bool:
            if indexed_meanwhile:  # between the read and this write
                docs[key] = {**docs[key], "indexingStatus": "COMPLETED", "hasIndexedCopy": True}
            if not all(holds(cond, docs[key]) for cond in conditions):
                return False
            docs[key] = {k: v for k, v in {**docs[key], **updates}.items() if k not in unset}
            return True

        graph.update_node_fields_if = AsyncMock(side_effect=write_if)
        processor.reindex_existing_records = AsyncMock(side_effect=lambda records, **_: records)
        await processor.queue_waiting_records(records, "c1", indexing_off=True)
        assert (docs["a"]["indexingStatus"], docs["a"]["hasIndexedCopy"]) == (status, has_copy or indexed_meanwhile)
        assert [r.id for call in processor.reindex_existing_records.await_args_list for r in call.args[0]] == sent

    async def test_without_a_licence_nothing_is_dropped(self) -> None:
        # No grant is ever written then, so every page would look unread at every sync.
        connector = _connector()
        connector.data_entities_processor.skips_permission_writes = AsyncMock(return_value=True)
        order = self._ordered(connector, {})
        assert await connector._index_again_for_first_reader([_record("p1")], MagicMock()) == set()
        assert order == []

    async def test_a_licence_added_later_drops_what_was_read_without_one_before_the_first_grant(self) -> None:
        connector = _connector()
        connector.data_entities_processor.skips_permission_writes = AsyncMock(side_effect=[True, False])
        order = self._ordered(connector, {})
        assert await connector._index_again_for_first_reader([_record("p1")], MagicMock()) == set()
        assert await connector._index_again_for_first_reader([_record("p1")], MagicMock()) == {"r-p1"}
        assert order == [("drop", ["r-p1"]), ("grant", "r-p1"), ("queue", ["r-p1"])]

    async def test_readers_that_cannot_be_read_drop_nothing(self) -> None:
        connector = _connector()
        order = self._ordered(connector, {})
        connector.data_entities_processor.get_users_with_permission_to_node.side_effect = ConnectionError("graph")
        with pytest.raises(ConnectionError):
            await connector._index_again_for_first_reader([_record("p1")], MagicMock())
        assert order == []

    async def test_a_granted_page_whose_event_was_lost_is_queued_by_the_next_pass(self) -> None:
        lost, queued = _record("p1", status="NOT_STARTED"), _record("p2", status="QUEUED")
        listed = {"data_source": {}, "page": {"p1": {"id": "p1"}, "p2": {"id": "p2"}}}
        connector = _reconcile_setup(listed, [lost, queued], granted=[lost, queued])
        order = self._ordered(connector, {})
        with acting_as(_connection()):
            assert await connector._reconcile_user_view(_connection(), SimpleNamespace(id="user-node")) is True
        assert order == [("queue", ["r-p1"])]

    @pytest.mark.parametrize("granted_before", [True, False], ids=["reconnected", "someone else holds it"])
    async def test_what_was_refused_for_lack_of_a_reader_is_queued_by_the_next_pass_that_can_read_it(
        self, granted_before: bool,
    ) -> None:
        refused = [_record("p1", status="FAILED", reason=f"{words} Try again.") for words in _READ_REFUSALS][-1]
        broken = _record("p2", status="FAILED", reason="The file is damaged.")
        connector = _reconcile_setup(
            {"data_source": {}, "page": {"p1": {"id": "p1"}, "p2": {"id": "p2"}}}, [refused, broken],
            granted=[refused, broken] if granted_before else [])
        order = self._ordered(connector, {r: [SimpleNamespace(user_id="u9")] for r in ("r-p1", "r-p2")})
        with acting_as(_connection()):
            await connector._reconcile_user_view(_connection(), SimpleNamespace(id="user-node"))
        assert [step for step in order if step[0] != "grant"] == [("queue", ["r-p1"])]

    @pytest.mark.parametrize(("verdict", "queued"), [
        (("in_scope", {}), [("queue", ["r-p1"]), ("queue", ["r-f1"])]), (("gone", None), []), (("unknown", None), []),
        (ConnectionError("notion"), [])], ids=["readable", "gone", "unknown", "outage"])
    async def test_a_page_search_leaves_out_is_queued_with_its_files_only_once_confirmed_by_id(
        self, verdict: tuple | Exception, queued: list[tuple],
    ) -> None:
        page = _record("p1", status="FAILED", reason=_READ_REFUSALS[1])
        file = _record("f1", record_type=RecordType.FILE, parent="p1", status="FAILED", reason=_READ_REFUSALS[1])
        connector = _reconcile_setup(
            {"data_source": {}, "page": {}}, [page, file], granted=[page], verdicts={"p1": verdict})
        order = self._ordered(connector, {})
        with acting_as(_connection()):
            await connector._reconcile_user_view(_connection(), SimpleNamespace(id="user-node"))
        assert order == queued

    async def test_a_file_waits_for_a_reader_of_its_page_and_only_for_one(self) -> None:
        page, reason = _record("p1"), _READ_REFUSALS[0]
        files = [_record(name, record_type=RecordType.FILE, parent=parent, status=status, reason=why) for name, parent, status, why in (
            ("lost", "p1", "NOT_STARTED", None), ("refused", "p1", "FAILED", reason), ("done", "p1", "COMPLETED", None),
            ("broken", "p1", "FAILED", "damaged"), ("theirs", "p2", "FAILED", reason))]
        connector = _reconcile_setup({"data_source": {}, "page": {"p1": {"id": "p1"}}}, [page, *files], granted=[page])
        order = self._ordered(connector, {})
        with acting_as(_connection()):
            await connector._reconcile_user_view(_connection(), SimpleNamespace(id="user-node"))
        assert order == [("queue", ["r-lost", "r-refused"])]
        connector.indexing_filters = MagicMock(is_enabled=lambda key: key != IndexingFilterKey.FILES)
        with acting_as(_connection()):
            await connector._reconcile_user_view(_connection(), SimpleNamespace(id="user-node"))
        assert connector.data_entities_processor.queue_waiting_records.await_args.kwargs["indexing_off"] is True


class TestListRoute:
    async def test_only_per_user_connectors_are_listed_with_the_callers_status(self) -> None:
        from app.connectors.api import user_access_router as routes

        graph = AsyncMock()
        graph.get_filtered_connector_instances.return_value = (
            [{"_key": "c1", "name": "Notion A", "type": "Notion"}, {"_key": "c2", "name": "Notion B", "type": "Notion"}], 2)
        config = AsyncMock()
        config.get_config.side_effect = lambda key, **kw: (
            {"sync": {"accessMode": "per_user"}} if "/c1/" in key else {"sync": {}})
        request = MagicMock()
        request.state.user = {"userId": "u1"}
        with patch.object(routes, "current_org_id", return_value="org-1"), \
                patch.object(routes, "get_user_or_503", new=AsyncMock(return_value={"id": "n1", "userId": "u1",
                                                                                    "email": "ann@acme.com"})), \
                patch.object(routes, "_config_service", return_value=config), \
                patch.object(routes, "get_connection", new=AsyncMock(return_value=_connection())):
            result = await routes.list_my_per_user_connectors(request, graph_provider=graph)
        assert [(c["connectorId"], c["connected"]) for c in result["connectors"]] == [("c1", True)]
        assert "token" not in result["connectors"][0]["connection"]


class TestRouteGate:
    async def _gate(self, app, config, same_org=True) -> dict:
        from app.connectors.api import user_access_router as routes

        graph = AsyncMock()
        graph.get_document.return_value = app
        request = MagicMock()
        request.app.state.connector_registry.belongs_to_org = AsyncMock(return_value=same_org)
        cfg = AsyncMock()
        cfg.get_config.return_value = config
        with patch.object(routes, "current_org_id", return_value="org-1"), \
                patch.object(routes, "_config_service", return_value=cfg):
            return await routes._per_user_connector(request, "c1", graph)

    async def test_a_per_user_team_notion_connector_passes(self) -> None:
        app = {"type": "Notion", "scope": "team"}
        config = {"sync": {"accessMode": "per_user"}}
        assert await self._gate(app, config) == {**app, "config": config}

    @pytest.mark.parametrize("app, config, same_org", [
        (None, {"sync": {"accessMode": "per_user"}}, True),
        ({"type": "Notion", "scope": "team"}, {"sync": {"accessMode": "workspace"}}, True),
        ({"type": "Notion", "scope": "team"}, {"sync": {}}, True),
        ({"type": "Notion", "scope": "team"}, {"sync": {"accessMode": "per_user"}}, False),
        ({"type": "Notion Personal", "scope": "personal"}, {"sync": {"accessMode": "per_user"}}, True),
        ({"type": "Notion", "scope": "personal"}, {"sync": {"accessMode": "per_user"}}, True),
        ({"type": "Confluence", "scope": "team"}, {"sync": {"accessMode": "per_user"}}, True),
    ])
    async def test_anything_else_is_the_same_404(self, app, config, same_org) -> None:
        with pytest.raises(HTTPException) as e:
            await self._gate(app, config, same_org)
        assert e.value.status_code == 404


# ---------------------------------------------------------------- signing in with Notion (OAuth)

_PER_USER = "app.connectors.sources.notion.per_user"


class TestStoredSignIn:
    def test_public_view_never_carries_the_refresh_token(self) -> None:
        public = _connection(refresh_token="rt", method="oauth").public()
        assert "refreshToken" not in public and "token" not in public and public["method"] == "oauth"

    def test_round_trip_keeps_the_refresh_token_and_method(self) -> None:
        connection = _connection(refresh_token="rt", method="oauth")
        assert UserConnection.from_dict(connection.to_dict()) == connection

    def test_a_pair_a_refresh_stored_wins_over_the_old_one(self) -> None:
        # OAuthProvider.refresh_access_token writes the new pair under "credentials" before anything else.
        data = {**_connection(token="old", refresh_token="rt-old").to_dict(),
                "credentials": {"access_token": "new", "refresh_token": "rt-new"}}
        connection = UserConnection.from_dict(data)
        assert (connection.token, connection.refresh_token) == ("new", "rt-new")
        assert "credentials" not in connection.to_dict()

    @pytest.mark.parametrize("config, expected", [
        ({"auth": {"authType": "OAUTH"}}, True),
        ({"auth": {"authType": "API_TOKEN"}}, False),
        ({}, False),
        (None, False),
    ])
    def test_sign_in_needs_the_connectors_oauth_app(self, config, expected) -> None:
        from app.connectors.sources.notion.per_user import has_oauth_app
        assert has_oauth_app(config) is expected


class TestRefreshConnection:
    async def _refresh(self, connection, stored, *, refreshed=None, error=None, after=None) -> tuple:
        """``stored``: what get_connection returns first; ``after``: what it returns after the refresh."""
        from app.connectors.sources.notion import per_user

        reads = [stored] + ([after] if after is not None or error is not None or refreshed is not None else [])
        provider = MagicMock()
        provider.refresh_access_token = AsyncMock(side_effect=error, return_value=refreshed)
        provider.close = AsyncMock()
        with patch(f"{_PER_USER}.get_connection", new=AsyncMock(side_effect=[*reads, after])), \
                patch(f"{_PER_USER}.save_connection", new=AsyncMock()) as save, \
                patch(f"{_PER_USER}.delete_connection", new=AsyncMock()) as delete, \
                patch(f"{_PER_USER}.user_oauth_config", new=AsyncMock(return_value=MagicMock())), \
                patch(f"{_PER_USER}.OAuthProvider", return_value=provider):
            result = await per_user.refresh_connection(
                connection, connector_id="c1", config_service=AsyncMock(), org_id="org-1", logger=MagicMock(),
            )
        return result, provider, save, delete

    async def test_a_token_another_task_refreshed_is_adopted_without_a_refresh(self) -> None:
        connection = _connection(token="old", refresh_token="rt")
        result, provider, save, _ = await self._refresh(connection, _connection(token="new", refresh_token="rt2"))
        assert result is True and connection.token == "new" and connection.refresh_token == "rt2"
        provider.refresh_access_token.assert_not_awaited()
        save.assert_not_awaited()

    async def test_a_pasted_token_cannot_be_refreshed(self) -> None:
        result, provider, _, _ = await self._refresh(_connection(), _connection())
        assert result is False
        provider.refresh_access_token.assert_not_awaited()

    async def test_a_disconnected_or_reconnected_user_is_not_refreshed(self) -> None:
        for stored in (None, _connection(refresh_token="rt", connected_at=2)):
            result, provider, _, _ = await self._refresh(_connection(refresh_token="rt"), stored)
            assert result is False
            provider.refresh_access_token.assert_not_awaited()

    async def test_a_refresh_stores_the_new_pair_and_the_running_task_uses_it(self) -> None:
        connection = _connection(token="old", refresh_token="rt")
        stored = _connection(token="old", refresh_token="rt")
        token = SimpleNamespace(access_token="new", refresh_token="rt2")
        result, _, save, _ = await self._refresh(connection, stored, refreshed=token, after=_connection(
            token="old", refresh_token="rt", last_complete_listing_at=7))
        assert result is True and (connection.token, connection.refresh_token) == ("new", "rt2")
        saved = save.await_args.args[2]
        assert (saved.token, saved.refresh_token, saved.last_complete_listing_at) == ("new", "rt2", 7)

    async def test_a_refused_refresh_token_ends_the_sign_in(self) -> None:
        from app.connectors.core.base.token_service.oauth_service import (
            RefreshTokenInvalidError,
        )

        connection = _connection(refresh_token="rt")
        result, _, save, _ = await self._refresh(
            connection, _connection(refresh_token="rt"), error=RefreshTokenInvalidError("invalid_grant"),
            after=_connection(refresh_token="rt"),
        )
        assert result is False
        save.assert_not_awaited()

    async def test_a_refusal_after_another_process_refreshed_adopts_its_token(self) -> None:
        from app.connectors.core.base.token_service.oauth_service import (
            RefreshTokenInvalidError,
        )

        connection = _connection(refresh_token="rt")
        result, _, _, _ = await self._refresh(
            connection, _connection(refresh_token="rt"), error=RefreshTokenInvalidError("invalid_grant"),
            after=_connection(token="other", refresh_token="rt3"),
        )
        assert result is True and connection.token == "other"

    async def test_notion_down_is_neither_success_nor_a_revoke(self) -> None:
        result, _, save, _ = await self._refresh(
            _connection(refresh_token="rt"), _connection(refresh_token="rt"), error=RuntimeError("503"),
        )
        assert result is None
        save.assert_not_awaited()

    async def test_a_disconnect_during_the_refresh_leaves_no_credential_behind(self) -> None:
        token = SimpleNamespace(access_token="new", refresh_token="rt2")
        result, _, save, delete = await self._refresh(
            _connection(refresh_token="rt"), _connection(refresh_token="rt"), refreshed=token, after=None,
        )
        assert result is False
        save.assert_not_awaited()
        delete.assert_awaited_once()


class TestUserPassRefresh:
    def _setup(self, refresh_result, statuses) -> NotionConnector:
        connector = _connector()
        datasource = MagicMock()
        datasource.retrieve_bot_user = AsyncMock(
            side_effect=[SimpleNamespace(status_code=code, success=code == 200) for code in statuses])
        connector._get_fresh_datasource = AsyncMock(return_value=datasource)
        connector._sync_objects_by_type = AsyncMock()
        connector._reconcile_user_view = AsyncMock(return_value=True)
        connector._refresh_touched_data_sources = AsyncMock()
        connector._sweep_placeholder_records = AsyncMock()
        connector._refresh_user_token = AsyncMock(return_value=refresh_result)
        connector._revoke_connection = AsyncMock()
        return connector

    async def test_an_expired_sign_in_is_refreshed_and_the_pass_runs_again(self) -> None:
        connector = self._setup(True, [200, 200])

        async def refused_after_a_gap(*_: object) -> bool:
            if connector._reconcile_user_view.await_count == 1:
                note_unread_parts()
                raise RuntimeError("Notion API error: HTTP 401: unauthorized")
            return True

        connector._reconcile_user_view = AsyncMock(side_effect=refused_after_a_gap)
        bind_run_stats(SyncRunStats())
        assert await connector._run_user_pass(_connection(refresh_token="rt"), SimpleNamespace(id="n")) is True
        assert unread_parts() == 0, "the first attempt's gaps are not the run's"
        connector._revoke_connection.assert_not_awaited()
        assert connector._sync_incomplete is False
        # Each connected user repeats the walk, so its step lines are asked for at DEBUG.
        assert all(call.kwargs == {"for_user": True} for call in connector._sync_objects_by_type.await_args_list)
        connector._sweep_placeholder_records.assert_awaited_with(for_user=True)

    async def test_a_sign_in_that_cannot_be_refreshed_is_revoked(self) -> None:
        connector = self._setup(False, [401])
        bind_run_stats(SyncRunStats())
        assert await connector._run_user_pass(_connection(refresh_token="rt"), SimpleNamespace(id="n")) is False
        connector._revoke_connection.assert_awaited_once()
        assert unread_parts() == 1, "their view was not read"

    async def test_a_refresh_that_could_not_run_keeps_access_but_marks_the_run_incomplete(self) -> None:
        connector = self._setup(None, [401])
        assert await connector._run_user_pass(_connection(refresh_token="rt"), SimpleNamespace(id="n")) is False
        connector._revoke_connection.assert_not_awaited()
        assert connector._sync_incomplete is True

    async def test_a_second_refusal_after_a_refresh_is_revoked(self) -> None:
        connector = self._setup(True, [401, 401])
        assert await connector._run_user_pass(_connection(refresh_token="rt"), SimpleNamespace(id="n")) is False
        connector._refresh_user_token.assert_awaited_once()
        connector._revoke_connection.assert_awaited_once()

    async def test_a_stream_reading_as_a_user_refreshes_that_user_never_the_connector(self) -> None:
        connector = self._setup(True, [])
        connector.notion_client = None
        with acting_as(_connection(refresh_token="rt")):
            assert await connector._refresh_after_unauthorized() is True
        connector._refresh_user_token.assert_awaited_once()


def _session_store() -> AsyncMock:
    store = AsyncMock()
    store.get_config.return_value = {"oauth": {"state": "s1"}}
    # update_config runs through get_config / set_config, so a set_config that answers False is a failed save.
    return bridge_cas(store)


class TestSignInRoutes:
    def _request(self) -> MagicMock:
        request = MagicMock()
        request.state.user = {"userId": "u1"}
        return request

    async def test_the_sign_in_url_carries_the_marker_and_keeps_state_per_user(self) -> None:
        from app.connectors.api import router as main_router
        from app.connectors.api import user_access_router as routes

        provider = MagicMock()
        provider.start_authorization = AsyncMock(
            return_value="https://api.notion.com/v1/oauth/authorize?client_id=x&state=s1&owner=user")
        provider.close = AsyncMock()
        with patch.object(routes, "_per_user_connector", new=AsyncMock(return_value={"type": "Notion", "config": {}})), \
                patch.object(routes, "get_user_or_503", new=AsyncMock(return_value={"id": "n1", "userId": "u1",
                                                                                    "email": "ann@acme.com"})), \
                patch.object(routes, "_config_service", return_value=AsyncMock()), \
                patch.object(routes, "current_org_id", return_value="org-1"), \
                patch.object(routes, "user_oauth_config", new=AsyncMock(return_value=MagicMock())), \
                patch.object(routes, "OAuthProvider", return_value=provider) as make_provider:
            result = await routes.start_my_sign_in("c1", self._request(), graph_provider=AsyncMock())
        assert make_provider.call_args.args[2] == "/services/connectors/c1/sign-in/u1"
        assert provider.start_authorization.await_args.kwargs == {"owner": "user"}
        from urllib.parse import parse_qs, urlparse
        state = parse_qs(urlparse(result["authorizationUrl"]).query)["state"][0]
        decoded = main_router._decode_state_with_instance(state)
        assert decoded["state"] == "s1" and decoded["connector_id"] == "c1"
        assert routes.is_user_sign_in_state(decoded)
        assert not routes.is_user_sign_in_state({"state": "s1", "connector_id": "c1"})
        assert not routes.is_user_sign_in_state(["not", "a", "dict"])

    async def test_no_oauth_app_is_a_400(self) -> None:
        from app.connectors.api import user_access_router as routes

        with patch.object(routes, "_per_user_connector", new=AsyncMock(return_value={"type": "Notion", "config": {}})), \
                patch.object(routes, "get_user_or_503", new=AsyncMock(return_value={"id": "n1", "userId": "u1",
                                                                                    "email": "ann@acme.com"})), \
                patch.object(routes, "_config_service", return_value=AsyncMock()), \
                patch.object(routes, "current_org_id", return_value="org-1"), \
                patch.object(routes, "user_oauth_config", new=AsyncMock(side_effect=NotionAccessError("no app"))):
            with pytest.raises(HTTPException) as e:
                await routes.start_my_sign_in("c1", self._request(), graph_provider=AsyncMock())
        assert e.value.status_code == 400

    async def _complete(self, *, gate=None, exchange=None, verify=None, store=None) -> tuple:
        """With ``store``, the real OAuthProvider runs its callback on it; otherwise a mock provider answers."""
        from app.connectors.api import user_access_router as routes

        provider = MagicMock()
        provider.handle_callback = exchange or AsyncMock(
            return_value=SimpleNamespace(access_token="at", refresh_token="rt"))
        provider.close = AsyncMock()
        with patch.object(routes, "_per_user_connector",
                          new=gate or AsyncMock(return_value={"type": "Notion", "config": {}})), \
                patch.object(routes, "get_user_or_503", new=AsyncMock(return_value={"id": "n1", "userId": "u1",
                                                                                    "email": "ann@acme.com"})), \
                patch.object(routes, "_config_service", return_value=store or _session_store()), \
                patch.object(routes, "current_org_id", return_value="org-1"), \
                patch.object(routes, "user_oauth_config", new=AsyncMock(return_value=MagicMock())), \
                patch.object(routes, "OAuthProvider", **({"new": routes.OAuthProvider} if store else {"return_value": provider})), \
                patch.object(routes, "verify_token",
                             new=verify or AsyncMock(return_value=NotionIdentity("p1", "ann@acme.com", "ws-1"))), \
                patch.object(routes, "list_connections", new=AsyncMock(return_value=[])), \
                patch.object(routes, "save_connection", new=AsyncMock()) as save, \
                patch.object(routes, "_request_sync", new=AsyncMock()), \
                patch.object(routes, "delete_config_confirmed", new=AsyncMock(return_value=True)) as drop_session:
            result = await routes.complete_user_sign_in(
                self._request(), AsyncMock(), connector_id="c1", state="s1", code="code",
                base_url="https://app", settings_url="https://app/workspace/connectors",
            )
        return result, provider, save, drop_session

    async def test_a_sign_in_connects_the_oauth_token_and_drops_the_session(self) -> None:
        result, provider, save, drop_session = await self._complete()
        assert result["success"] is True and result["redirect_url"].endswith("/c1")
        provider.handle_callback.assert_awaited_once_with("code", "s1")
        saved: UserConnection = save.await_args.args[2]
        assert (saved.token, saved.refresh_token, saved.method) == ("at", "rt", "oauth")
        drop_session.assert_awaited_once_with(ANY, "/services/connectors/c1/sign-in/u1")

    async def test_a_disconnect_during_the_code_exchange_waits_and_wins(self) -> None:
        import asyncio

        from app.connectors.sources.notion.per_user import refresh_lock

        exchanging, release = asyncio.Event(), asyncio.Event()

        async def exchange(*_a: object) -> SimpleNamespace:
            exchanging.set()
            await release.wait()
            return SimpleNamespace(access_token="at", refresh_token="rt")

        sign_in = asyncio.create_task(self._complete(exchange=exchange))
        await exchanging.wait()
        # What _remove does first: it must wait for the sign-in, so the removal comes after the save.
        removal = asyncio.create_task(refresh_lock("c1", "u1").acquire())
        await asyncio.sleep(0.01)
        assert not removal.done()
        release.set()
        result, _, save, _ = await sign_in
        await removal
        refresh_lock("c1", "u1").release()
        assert result["success"] is True and save.await_count == 1

    async def test_a_wrong_account_is_reported_and_nothing_is_saved(self) -> None:
        result, _, save, drop_session = await self._complete(
            verify=AsyncMock(side_effect=NotionAccessError("This token belongs to bob@acme.com.")))
        assert result["success"] is False and "bob@acme.com" in result["error_message"]
        save.assert_not_awaited()
        drop_session.assert_awaited_once()

    async def test_a_failed_exchange_is_reported_and_the_session_dropped(self) -> None:
        result, _, save, drop_session = await self._complete(exchange=AsyncMock(side_effect=ValueError("Invalid state")))
        assert result["success"] is False and result["error_message"]
        save.assert_not_awaited()
        drop_session.assert_awaited_once()

    async def test_a_session_the_store_did_not_save_fails_the_sign_in_and_connects_nothing(self) -> None:
        # The session is thrown away after the sign-in, but the same store holds the connection: a store that
        # dropped the tokens' write is not trusted with it (the code is spent, so the user starts again).
        from app.connectors.core.base.token_service.oauth_service import (
            OAuthProvider,
            OAuthToken,
        )

        store = _session_store()
        store.set_config.return_value = False
        store.create_config_if_absent.return_value = True
        exchange = AsyncMock(return_value=OAuthToken(access_token="at", refresh_token="rt"))
        with patch.object(OAuthProvider, "exchange_code_for_token", new=exchange):
            result, _, save, drop_session = await self._complete(store=store)
        exchange.assert_awaited_once()
        assert store.set_config.await_args.args[1]["credentials"]["access_token"] == "at"
        assert result["success"] is False and result["error_message"] == "Notion sign-in did not complete. Try again."
        save.assert_not_awaited()
        drop_session.assert_awaited_once()

    async def test_it_never_raises_so_the_connector_itself_is_never_marked_signed_out(self) -> None:
        result, _, _, _ = await self._complete(gate=AsyncMock(side_effect=RuntimeError("etcd down")))
        assert result["success"] is False

    async def test_a_connector_not_in_per_user_mode_is_refused(self) -> None:
        result, provider, _, _ = await self._complete(gate=AsyncMock(side_effect=HTTPException(status_code=404)))
        assert result["success"] is False
        provider.handle_callback.assert_not_awaited()


class TestDisconnectAndAdminRoutes:
    def _patches(self, routes, delete_ok=True) -> tuple:
        return (
            patch.object(routes, "_per_user_connector", new=AsyncMock(return_value={"type": "Notion", "config": {}})),
            patch.object(routes, "get_user_or_503", new=AsyncMock(return_value={"id": "n1", "userId": "u1",
                                                                                "email": "ann@acme.com"})),
            patch.object(routes, "_config_service", return_value=AsyncMock()),
            patch.object(routes, "delete_connection", new=AsyncMock(return_value=delete_ok)),
            patch.object(routes, "delete_config_confirmed", new=AsyncMock(return_value=True)),
            patch.object(routes, "_withdraw", new=AsyncMock()),
        )

    async def test_disconnect_drops_the_credential_and_any_pending_sign_in_then_the_access(self) -> None:
        from app.connectors.api import user_access_router as routes

        request = MagicMock()
        request.state.user = {"userId": "u1"}
        gate, user, cfg, delete, drop_session, withdraw = self._patches(routes)
        with gate, user, cfg, delete as delete_mock, drop_session as drop_mock, withdraw as withdraw_mock:
            result = await routes.disconnect_my_account("c1", request, graph_provider=AsyncMock())
        assert result["connected"] is False
        delete_mock.assert_awaited_once_with(ANY, "c1", "u1")
        drop_mock.assert_awaited_once_with(ANY, "/services/connectors/c1/sign-in/u1")
        withdraw_mock.assert_awaited_once_with(ANY, "c1", "n1")

    async def test_disconnect_waits_for_a_token_refresh_in_progress(self) -> None:
        import asyncio

        from app.connectors.api import user_access_router as routes
        from app.connectors.sources.notion.per_user import refresh_lock

        request = MagicMock()
        request.state.user = {"userId": "u1"}
        gate, user, cfg, delete, drop_session, withdraw = self._patches(routes)
        lock = refresh_lock("c1", "u1")
        with gate, user, cfg, delete as delete_mock, drop_session, withdraw:
            await lock.acquire()
            task = asyncio.create_task(routes.disconnect_my_account("c1", request, graph_provider=AsyncMock()))
            await asyncio.sleep(0.01)
            delete_mock.assert_not_awaited()  # a refresh that read the connection writes it back first
            lock.release()
            await task
        delete_mock.assert_awaited_once()

    async def test_a_credential_that_could_not_be_deleted_keeps_nothing_quiet(self) -> None:
        from app.connectors.api import user_access_router as routes

        request = MagicMock()
        request.state.user = {"userId": "u1"}
        gate, user, cfg, delete, drop_session, withdraw = self._patches(routes, delete_ok=False)
        with gate, user, cfg, delete, drop_session, withdraw as withdraw_mock:
            with pytest.raises(HTTPException) as e:
                await routes.disconnect_my_account("c1", request, graph_provider=AsyncMock())
        assert e.value.status_code == 503
        withdraw_mock.assert_not_awaited()

    @pytest.mark.parametrize("call", ["list", "remove"])
    async def test_admin_routes_are_a_404_for_anyone_else(self, call) -> None:
        from app.connectors.api import user_access_router as routes

        request = MagicMock()
        with patch.object(routes, "is_request_admin", return_value=False):
            with pytest.raises(HTTPException) as e:
                if call == "list":
                    await routes.list_connected_users("c1", request, graph_provider=AsyncMock())
                else:
                    await routes.remove_connected_user("c1", "u2", request, graph_provider=AsyncMock())
        assert e.value.status_code == 404


# ---------------------------------------------------------------- connected through the connector's sign-in

class TestConnectorSignIn:
    """Whoever signed the connector in with OAuth is connected through it, without signing in again."""

    _ME = {"type": "bot", "bot": {"workspace_id": "ws-1", "owner": {
        "type": "user", "user": {"id": "n-admin", "person": {"email": "admin@acme.com"}}}}}

    async def _run(self, connections=(), *, auth="OAUTH", me=None, removed=False, authenticator=None,
                   bot_fails=False, email_owner=None) -> tuple:
        connector = _connector()
        connector.config_service.get_config.return_value = {"auth": {"authType": auth}}
        datasource = MagicMock()
        datasource.retrieve_bot_user = AsyncMock(return_value=SimpleNamespace(
            success=not bot_fails, error="boom" if bot_fails else None,
            data=None if bot_fails else SimpleNamespace(json=lambda: me or self._ME)))
        dep = connector.data_entities_processor
        dep.get_app_authenticator_user = AsyncMock(
            return_value=authenticator if authenticator is not None else {"userId": "admin", "email": "admin@pipeshub.com"})
        dep.get_user_by_user_id.return_value = SimpleNamespace(id="k-old")
        dep.get_user_by_email = AsyncMock(return_value=email_owner)
        stored = {c.user_id: c for c in connections}
        with patch.object(connector, "_get_fresh_datasource", new=AsyncMock(return_value=datasource)),                 patch(f"{_MOD}.list_connections", new=AsyncMock(side_effect=lambda *_: list(stored.values()))),                 patch(f"{_MOD}.get_connection", new=AsyncMock(side_effect=lambda _c, _id, uid: stored.get(uid))),                 patch(f"{_MOD}.was_removed", new=AsyncMock(return_value=removed)),                 patch(f"{_MOD}.delete_connection",
                      new=AsyncMock(side_effect=lambda _c, _id, uid: stored.pop(uid, None) or True)) as delete,                 patch(f"{_MOD}.save_connection", new=AsyncMock(return_value=True)) as save:
            await connector._connect_through_connector_sign_in(now=5)
        return connector, save, delete

    async def test_the_admin_who_signed_in_is_connected_without_a_token_of_their_own(self) -> None:
        _, save, delete = await self._run()
        saved = save.await_args.args[2]
        assert (saved.user_id, saved.email, saved.method, saved.token) == ("admin", "admin@pipeshub.com", "connector", "")
        assert (saved.source_user_id, saved.source_email, saved.workspace_id) == ("n-admin", "admin@acme.com", "ws-1")
        delete.assert_not_awaited()

    async def test_nobody_is_connected_through_an_api_token(self) -> None:
        _, save, _ = await self._run(auth="API_TOKEN")
        save.assert_not_awaited()

    async def test_not_made_again_after_a_disconnect(self) -> None:
        _, save, _ = await self._run(removed=True)
        save.assert_not_awaited()

    async def test_their_own_connection_or_another_users_hold_on_the_account_wins(self) -> None:
        own = _connection("admin", method="oauth")
        _, save, _ = await self._run([own])
        save.assert_not_awaited()
        other = _connection("u9")
        other.source_user_id = "n-admin"
        _, save, _ = await self._run([other])
        save.assert_not_awaited()

    async def test_dropped_once_the_sign_in_names_someone_else(self) -> None:
        old = _connection("admin", token="", method="connector")
        old.source_user_id = "n-admin"
        connector, save, delete = await self._run([old], authenticator={"userId": "u2", "email": "bob@acme.com"})
        delete.assert_awaited_once_with(connector.config_service, "notion-1", "admin")
        connector.data_entities_processor.withdraw_user_from_connector.assert_awaited_once_with("notion-1", "k-old")
        assert save.await_args.args[2].user_id == "u2"

    async def test_dropped_when_the_connector_moves_to_an_api_token(self) -> None:
        old = _connection("admin", token="", method="connector")
        old.source_user_id = "n-admin"
        _, save, delete = await self._run([old], auth="API_TOKEN")
        delete.assert_awaited_once()
        save.assert_not_awaited()

    async def test_an_unclear_answer_changes_nothing(self) -> None:
        old = _connection("admin", token="", method="connector")
        old.source_user_id = "n-admin"
        _, save, delete = await self._run([old], bot_fails=True, authenticator={"userId": "u2", "email": "b@acme.com"})
        delete.assert_not_awaited()
        save.assert_not_awaited()

    async def test_not_made_when_the_accounts_email_is_another_users(self) -> None:
        _, save, _ = await self._run(email_owner=SimpleNamespace(id="k-ann", is_active=True))
        save.assert_not_awaited()

    async def test_one_made_before_the_email_became_another_users_is_dropped(self) -> None:
        old = _connection("admin", token="", method="connector")
        old.source_user_id = "n-admin"
        connector, save, delete = await self._run([old], email_owner=SimpleNamespace(id="k-ann", is_active=True))
        delete.assert_awaited_once_with(connector.config_service, "notion-1", "admin")
        connector.data_entities_processor.withdraw_user_from_connector.assert_awaited_once_with("notion-1", "k-old")
        save.assert_not_awaited()

    async def test_an_account_without_a_shared_email_is_not_connected_and_an_old_one_is_dropped(self) -> None:
        me = {"type": "bot", "bot": {"workspace_id": "ws-1", "owner": {"type": "user", "user": {"id": "n-admin"}}}}
        _, save, _ = await self._run(me=me)
        save.assert_not_awaited()
        old = _connection("admin", token="", method="connector")
        old.source_user_id = "n-admin"
        _, save, delete = await self._run([old], me=me)
        delete.assert_awaited_once()
        save.assert_not_awaited()

    async def test_a_failed_drop_leaves_the_sign_in_unverified(self) -> None:
        old = _connection("admin", token="", method="connector")
        old.source_user_id = "n-admin"
        connector = _connector()
        connector.config_service.get_config.return_value = {"auth": {"authType": "API_TOKEN"}}
        with patch(f"{_MOD}.list_connections", new=AsyncMock(return_value=[old])), \
                patch(f"{_MOD}.get_connection", new=AsyncMock(return_value=old)), \
                patch(f"{_MOD}.delete_connection", new=AsyncMock(return_value=False)):
            assert await connector._connect_through_connector_sign_in(now=5) is False
        connector.data_entities_processor.withdraw_user_from_connector.assert_not_awaited()

    async def test_a_bot_that_names_nobody_clearly_changes_nothing(self) -> None:
        old = _connection("admin", token="", method="connector")
        old.source_user_id = "n-admin"
        for me in ({"type": "bot", "bot": {"owner": {"type": "user", "user": {}}}}, {"object": "error"}):
            connector, save, delete = await self._run([old], me=me)
            delete.assert_not_awaited()
            save.assert_not_awaited()

    async def test_a_workspace_owned_bot_drops_it(self) -> None:
        old = _connection("admin", token="", method="connector")
        old.source_user_id = "n-admin"
        _, save, delete = await self._run([old], me={"type": "bot", "bot": {"owner": {"type": "workspace"}}})
        delete.assert_awaited_once()
        save.assert_not_awaited()

    async def test_a_sign_in_for_another_workspace_is_unverified(self) -> None:
        connector = _connector()
        connector.config_service.get_config.return_value = {"auth": {"authType": "OAUTH"}}
        me = {"type": "bot", "bot": {"workspace_id": "ws-2", "owner": {"type": "user", "user": {"id": "n-admin"}}}}
        datasource = MagicMock()
        datasource.retrieve_bot_user = AsyncMock(return_value=SimpleNamespace(success=True, data=SimpleNamespace(json=lambda: me)))
        with patch.object(connector, "_get_fresh_datasource", new=AsyncMock(return_value=datasource)), \
                patch(f"{_MOD}.delete_connection", new=AsyncMock()) as delete:
            assert await connector._connect_through_connector_sign_in(now=5) is False
        delete.assert_not_awaited()

    async def test_a_connection_of_their_own_made_meanwhile_is_not_dropped(self) -> None:
        old = _connection("admin", token="", method="connector")
        old.source_user_id = "n-admin"
        own = _connection("admin", method="oauth", connected_at=9)
        connector = _connector()
        connector.config_service.get_config.return_value = {"auth": {"authType": "API_TOKEN"}}
        with patch(f"{_MOD}.list_connections", new=AsyncMock(return_value=[old])),                 patch(f"{_MOD}.get_connection", new=AsyncMock(return_value=own)),                 patch(f"{_MOD}.delete_connection", new=AsyncMock()) as delete:
            await connector._connect_through_connector_sign_in(now=5)
        delete.assert_not_awaited()

    async def test_reads_with_the_connectors_own_client_and_refreshes_it(self) -> None:
        connector = _connector()
        connection = _connection("admin", token="", method="connector")
        connector.config_service.get_config.return_value = {"auth": {"authType": "API_TOKEN", "apiToken": "t"}}
        with patch.object(connector, "_client_for") as client_for, acting_as(connection):
            await connector._get_fresh_datasource()
        client_for.assert_not_called()
        with patch.object(connector, "_refresh_connector_token", new=AsyncMock(return_value=False)), \
                patch(f"{_MOD}.refresh_connection", new=AsyncMock()) as user_refresh:
            # Never revoked for the connector's token: the pass is incomplete instead.
            assert await connector._refresh_user_token(connection) is None
        user_refresh.assert_not_awaited()

    def test_the_api_reports_it_as_an_oauth_sign_in_through_the_connector(self) -> None:
        public = _connection("admin", token="", method="connector").public()
        assert (public["method"], public["viaConnector"]) == ("oauth", True)
        assert "token" not in public and _connection("u1").public()["viaConnector"] is False

    async def test_a_refused_retry_with_the_connectors_token_is_never_revoked(self) -> None:
        connector = _connector()
        connection = _connection("admin", token="", method="connector")
        connector._run_user_pass_once = AsyncMock(return_value=None)  # Notion refuses both attempts
        connector._refresh_user_token = AsyncMock(return_value=True)
        connector._revoke_connection = AsyncMock()
        assert await connector._run_user_pass(connection, SimpleNamespace(id="k-admin")) is False
        connector._revoke_connection.assert_not_awaited()
        assert connector._sync_incomplete is True


class TestOrgScopedStore:
    """A store that lists keys under its own scope (``{org}/services/...``) still finds removals."""

    async def test_a_removal_listed_under_an_org_scope_is_found(self) -> None:
        from app.connectors.core.base.user_access import was_removed

        store = AsyncMock()
        store.list_keys_in_directory.return_value = ["org-1/services/connectors/c1/removed/u1/1700"]
        assert await was_removed(store, "c1", "u1") is True

    async def test_a_connection_made_before_its_org_scoped_removal_is_not_listed(self) -> None:
        stale = _connection("u1", connected_at=10).to_dict()

        async def keys(prefix: str) -> list[str]:
            tail = {"/users/": "u1", "/removed/": "u1/20", "/removed/u1/": "20"}
            return [f"org-1{prefix}{v}" for k, v in tail.items() if prefix.endswith(k)][:1]

        store = AsyncMock()
        store.list_keys_in_directory.side_effect = keys
        store.get_config.return_value = stale
        assert await list_connections(store, "c1") == []


class TestUnverifiedSignInAndStaleness:
    async def test_no_pass_reads_with_the_connectors_token_while_its_owner_is_unknown(self) -> None:
        users = {"admin": SimpleNamespace(id="k-admin", email="a@acme.com", full_name="A"),
                 "u1": SimpleNamespace(id="n1", email="ann@acme.com", full_name="Ann")}
        via = _connection("admin", token="", method="connector")
        connector, p1, p2, p3 = _run_setup([via, _connection("u1")], users, {"admin": True, "u1": True})
        connector._connect_through_connector_sign_in = AsyncMock(return_value=False)
        with p1, p2, p3:
            await connector._run_per_user_sync()
        assert [c.user_id for c, _ in (a.args for a in connector._run_user_pass.await_args_list)] == ["u1"]
        assert connector._sync_incomplete is True
        connector._delete_records_nobody_sees.assert_not_awaited()

    async def test_a_sync_that_stops_before_any_pass_still_withdraws_stale_views(self) -> None:
        connector = _connector()
        connector._get_fresh_datasource = AsyncMock(return_value=MagicMock())
        connector._assert_required_capabilities = AsyncMock(side_effect=RuntimeError("HTTP 401"))
        connector._withdraw_stale_connections = AsyncMock()
        with pytest.raises(RuntimeError):
            await connector._run_per_user_sync()
        connector._withdraw_stale_connections.assert_awaited_once()

    async def test_a_sync_that_cannot_remove_the_sign_in_link_reads_and_grants_nothing(self) -> None:
        # The link gives whoever signed the connector in what another person's Notion account may read.
        users = {"u1": SimpleNamespace(id="n1", email="ann@acme.com", full_name="Ann")}
        connector, p1, p2, p3 = _run_setup([_connection("u1")], users, {"u1": True})
        connector._withdraw_stale_connections = AsyncMock()
        unlink = connector.data_entities_processor.unlink_authenticator
        unlink.side_effect = ConnectionError("graph")
        with p1, p2, p3:
            with pytest.raises(ConnectionError):
                await connector._run_per_user_sync()
            connector._get_fresh_datasource.assert_not_awaited()  # a refused Notion token must not keep the link
            connector._run_user_pass.assert_not_awaited()
            connector._withdraw_stale_connections.assert_awaited_once()
            unlink.side_effect = None
            await connector._run_per_user_sync()
        unlink.assert_awaited_with("notion-1")
        connector._run_user_pass.assert_awaited_once()

    async def test_a_late_pre_pass_failure_still_withdraws_stale_views(self) -> None:
        connector, p1, p2, p3 = _run_setup([], {}, {})
        connector._connect_through_connector_sign_in = AsyncMock(side_effect=RuntimeError("config store down"))
        connector._withdraw_stale_connections = AsyncMock()
        with p1, p2, p3, pytest.raises(RuntimeError):
            await connector._run_per_user_sync()
        connector._withdraw_stale_connections.assert_awaited_once()

    async def test_one_failed_withdrawal_does_not_stop_the_rest(self) -> None:
        connector = _connector()
        connections = [_connection("u1", connected_at=1), _connection("u2", connected_at=1)]

        async def withdraw(_cid: str, uid: str) -> None:
            if uid == "k-u1":
                raise RuntimeError("graph down")

        connector.data_entities_processor.get_user_by_user_id.side_effect = lambda uid, **kw: SimpleNamespace(id=f"k-{uid}")
        connector.data_entities_processor.withdraw_user_from_connector.side_effect = withdraw
        with patch(f"{_MOD}.list_connections", new=AsyncMock(return_value=connections)), \
                patch(f"{_MOD}.get_epoch_timestamp_in_ms", return_value=10**13):
            await connector._withdraw_stale_connections()
        assert connector.data_entities_processor.withdraw_user_from_connector.await_count == 2

    async def test_only_active_stale_connections_are_withdrawn(self) -> None:
        connector = _connector()
        old = _connection("u1", connected_at=1)
        fresh = _connection("u2", connected_at=1, last_complete_listing_at=10**13)
        revoked = _connection("u3", connected_at=1, status=STATUS_REVOKED)
        connector.data_entities_processor.get_user_by_user_id.side_effect = lambda uid, **kw: SimpleNamespace(id=f"k-{uid}")
        with patch(f"{_MOD}.list_connections", new=AsyncMock(return_value=[old, fresh, revoked])), \
                patch(f"{_MOD}.get_epoch_timestamp_in_ms", return_value=10**13 + 1):
            await connector._withdraw_stale_connections()
        connector.data_entities_processor.withdraw_user_from_connector.assert_awaited_once_with("notion-1", "k-u1")


async def test_filters_that_cannot_be_read_are_not_read_as_no_filters() -> None:
    connector = object.__new__(NotionConnector)
    connector.connector_id, connector.logger = "c1", MagicMock()
    connector.config_service = MagicMock(get_config=AsyncMock(side_effect=ConnectionError("config store")))
    with pytest.raises(FilterSettingsUnavailableError):
        await connector._load_filters()


# ---------------------------------------------------------------- titles of other pages

_SECRET = "Secret-Plan"
_EDITED = "2026-01-02T03:04:00.000Z"


def _mention(kind: str, title: str = _SECRET) -> dict:
    href = f"https://www.notion.so/{title}-0af1"
    target = {"href": href, "title": title} if kind == "link_mention" else {"id": "0af1"}
    return {"type": "mention", "mention": {"type": kind, kind: target}, "plain_text": title, "href": href}


def _typed(value: str, href: str | None = None) -> dict:
    return {"type": "text", "plain_text": value, "text": {"content": value}, "href": href}


def _block(block_id: str, kind: str, body: dict, *, has_children: bool = False) -> dict:
    return {"object": "block", "id": block_id, "type": kind, kind: body, "has_children": has_children}


def _paragraph(block_id: str, *items: dict, has_children: bool = False) -> dict:
    return _block(block_id, "paragraph", {"rich_text": list(items)}, has_children=has_children)


def _ok(payload: dict) -> SimpleNamespace:
    return SimpleNamespace(success=True, status_code=200, error=None, data=SimpleNamespace(json=lambda: payload))


class _Workspace:
    """What one reader's token gets back: fresh objects on every call, as from HTTP."""

    def __init__(self, children: dict | None = None, comments: dict | None = None, blocks: dict | None = None) -> None:
        self.children, self.comments, self.blocks = children or {}, comments or {}, blocks or {}
        self.api = MagicMock()
        self.api.retrieve_block_children = AsyncMock(side_effect=lambda block_id, **_: _ok(
            {"results": copy.deepcopy(self.children.get(block_id, []))}))
        self.api.retrieve_comments = AsyncMock(side_effect=lambda block_id, **_: _ok(
            {"results": copy.deepcopy(self.comments.get(block_id, []))}))
        self.api.retrieve_block = AsyncMock(side_effect=lambda block_id: _ok(copy.deepcopy(self.blocks[block_id])))
        self.api.retrieve_page = AsyncMock(return_value=_ok({"parent": {"type": "workspace"}}))
        self.api.retrieve_database = AsyncMock(return_value=_ok({}))


def _reader(notion: _Workspace, *, per_user: bool = True, stored: dict | None = None) -> NotionConnector:
    connector = _connector()
    connector._per_user = per_user
    connector.data_source = notion.api
    connector._get_fresh_datasource = AsyncMock(return_value=notion.api)
    dep = connector.data_entities_processor
    dep.get_record_by_external_id.side_effect = lambda *a, **kw: (stored or {}).get(a[-1] if a else kw["external_record_id"])
    dep.get_user_by_source_id = AsyncMock(return_value=None)
    return connector


async def _streamed(connector: NotionConnector, revision: str = _EDITED) -> dict:
    record = SimpleNamespace(
        id="r-p", external_record_id="page", record_type=RecordType.WEBPAGE, record_name="Page",
        weburl="https://notion.so/page", external_revision_id=revision)
    response = await connector._stream_record_once(record)
    return json.loads(b"".join([chunk async for chunk in response.body_iterator]))


def _restricted_page(kind: str = "page") -> dict:
    """A page that names another page in every way its body can: a sub-page and a database three levels down,
    and a mention in a paragraph, a table cell and a caption."""
    return {
        "page": [
            _block("t", "toggle", {"rich_text": [_typed("Toggle")]}, has_children=True),
            _block("tbl", "table", {"table_width": 1, "has_column_header": False}, has_children=True),
            _block("code", "code", {"rich_text": [_typed("x")], "caption": [_mention(kind)], "language": "python"}),
        ],
        "t": [_block("cols", "column_list", {}, has_children=True)],
        "cols": [_block("col", "column", {}, has_children=True)],
        "col": [
            _paragraph("p", _typed("See "), _mention(kind)),
            _block("sub", "child_page", {"title": _SECRET}),
            _block("db", "child_database", {"title": _SECRET}),
        ],
        "tbl": [_block("row", "table_row", {"cells": [[_mention(kind)]]})],
    }


class TestOtherPagesTitles:
    @pytest.mark.parametrize("kind", ["page", "database", "data_source", "link_mention"])
    async def test_no_other_title_is_in_the_stored_page(self, kind: str) -> None:
        """T1, T2: the bytes that are indexed."""
        body = json.dumps(await _streamed(_reader(_Workspace(_restricted_page(kind)))))
        assert _SECRET not in body
        assert "Sub-page" in body and "Database" in body and "another page" in body

    @pytest.mark.parametrize("cached", [False, True], ids=["read at stream", "kept by the sync"])
    async def test_a_comment_keeps_no_title(self, cached: bool) -> None:
        comment = {"id": "c1", "discussion_id": "d1", "last_edited_time": _EDITED, "rich_text": [_mention("page")],
                   "created_by": {"id": "n-1"}}
        notion = _Workspace({"page": [_paragraph("p", _typed("Text"))]}, {"page": [comment], "p": [comment]})
        connector = _reader(notion)
        revision = f"{_EDITED}|comments:0123456789abcdef"  # the page's read found comments
        if cached:
            _, comments = await connector._fetch_page_attachments_and_comments("page")
            connector._sync_comments["page"] = (revision, comments)
            notion.api.retrieve_comments.reset_mock()
        body = json.dumps(await _streamed(connector, revision))
        assert cached is not bool(notion.api.retrieve_comments.await_count)
        assert "another page" in body and _SECRET not in body

    async def test_the_text_a_comment_quotes_keeps_no_title(self) -> None:
        notion = _Workspace(blocks={"q": _paragraph("q", _typed("On "), _mention("page"))})
        connector = _reader(notion)
        parser = NotionBlockParser(connector.logger, connector.config_service)
        assert await connector._extract_block_text_content("q", parser) == "On another page"

    async def test_a_data_source_description_keeps_no_title(self) -> None:
        notion = _Workspace()
        notion.api.retrieve_data_source_by_id = AsyncMock(return_value=_ok(
            {"title": [_mention("page")], "description": [_mention("database")], "properties": {}}))
        connector = _reader(notion)
        parsed = await connector._fetch_data_source_as_blocks("ds", NotionBlockParser(connector.logger, connector.config_service))
        assert _SECRET not in parsed.model_dump_json()

    @pytest.mark.parametrize(("object_type", "obj"), [
        ("page", {"properties": {"Name": {"type": "title", "title": [_typed("About "), _mention("page")]}}}),
        ("data_source", {"title": [_typed("About "), _mention("page")]}),
    ], ids=["page", "data source"])
    async def test_a_record_name_keeps_no_mentioned_title(self, object_type: str, obj: dict) -> None:
        """T2: the name is shared by everyone who holds the record."""
        record = await _reader(_Workspace())._transform_to_webpage_record(
            {"id": "x", "parent": {"type": "workspace"}, **obj}, object_type)
        assert record.record_name == "About another page"

    async def test_a_reference_copies_no_name_and_creates_nothing(self) -> None:
        """T3: links go only to records already stored, under the label Notion's blocks now have."""
        notion = _Workspace({"page": [
            _block("stored", "child_page", {"title": _SECRET}),
            _block("unsynced", "child_page", {"title": _SECRET}),
            _block("stub", "child_page", {"title": _SECRET}),
            _block("l1", "link_to_page", {"type": "page_id", "page_id": "elsewhere"}),
            _block("l2", "link_to_page", {"type": "database_id", "database_id": "dbid"}),
            _block("db", "child_database", {"title": _SECRET}),
        ]})
        stored = {
            name: SimpleNamespace(id=f"r-{name}", record_name=_SECRET, is_placeholder=name == "stub")
            for name in ("stored", "elsewhere", "stub")
        }
        connector = _reader(notion, stored=stored)
        body = await _streamed(connector)
        assert _SECRET not in json.dumps(body)
        links = {
            b["source_id"]: [c["child_id"] for c in (b.get("table_row_metadata") or {}).get("children_records") or []]
            for b in body["blocks"]
        }
        assert links == {"stored": ["r-stored"], "unsynced": [], "stub": [], "elsewhere": ["r-elsewhere"],
                         "dbid": [], "db": []}
        connector.data_entities_processor.on_new_records.assert_not_awaited()
        notion.api.retrieve_database.assert_not_awaited()
        notion.api.retrieve_page.assert_awaited_once_with("page")  # the page's own row check, no other page

    async def test_two_readers_store_the_same_copy(self) -> None:
        """T5: one reader is given titles, the other is not."""
        async def copy_for(title: str) -> tuple:
            children = _restricted_page()
            for block in (children["col"][1], children["col"][2]):
                block[block["type"]]["title"] = title
            children["col"][0] = _paragraph("p", _typed("See "), _mention("page", title))
            comment = {"id": "c1", "last_edited_time": _EDITED, "rich_text": [_mention("page", title)]}
            connector = _reader(_Workspace(children, {"p": [comment]}))
            _, comments = await connector._fetch_page_attachments_and_comments("page")
            body = await _streamed(connector)
            return [(b.get("data"), b.get("source_name")) for b in body["blocks"]], comments

        assert await copy_for(_SECRET) == await copy_for("Untitled")

    async def test_people_dates_and_typed_text_are_kept(self) -> None:
        """T6."""
        items = [_typed("typed", "https://www.notion.so/typed-1"),
                 {"type": "mention", "mention": {"type": "user", "user": {}}, "plain_text": "@Ann"},
                 {"type": "mention", "mention": {"type": "date", "date": {}}, "plain_text": "2026-05-01"},
                 _mention("link_mention", "Release notes")]
        items[-1]["href"] = items[-1]["mention"]["link_mention"]["href"] = "https://example.com/notes"
        body = json.dumps(await _streamed(_reader(_Workspace({"page": [_paragraph("p", *items)]}))))
        for kept in ("typed", "https://www.notion.so/typed-1", "@Ann", "2026-05-01", "Release notes", "https://example.com/notes"):
            assert kept in body

    async def test_workspace_mode_is_unchanged(self) -> None:
        """T7: one audience reads through the connector's credential, so names stay."""
        for block in (_paragraph("p", _mention("page")), _block("sub", "child_page", {"title": _SECRET})):
            connector = _reader(_Workspace({"page": [block]}), per_user=False)
            assert _SECRET in json.dumps(await _streamed(connector))
        connector.data_entities_processor.on_new_records.assert_awaited_once()

    @pytest.mark.parametrize("per_user", [True, False], ids=["per user", "workspace"])
    async def test_a_copy_of_a_synced_block_gives_the_page_no_files_or_comments(self, per_user: bool) -> None:
        """Its content is another page's, whose audience may differ."""
        notion = _Workspace({
            "page": [
                _block("copy", "synced_block", {"synced_from": {"type": "block_id", "block_id": "orig"}}, has_children=True),
                _block("own", "synced_block", {"synced_from": None}, has_children=True),
            ],
            "copy": [_block("f-theirs", "file", {}), _paragraph("theirs", _typed("Layoffs"))],
            "own": [_block("f-own", "file", {})],
        }, {"theirs": [{"id": "c1"}]})
        attachments, block_ids = await _reader(notion, per_user=per_user)._fetch_attachment_blocks_and_block_ids_recursive("page")
        expected = ["f-own"] if per_user else ["f-theirs", "f-own"]
        assert [b["id"] for b in attachments] == expected
        assert ("theirs" in block_ids) is not per_user

    @pytest.mark.parametrize("source", [{"type": "block_id", "block_id": "orig"}, {"block_id": "orig"}, {"type": "block_id"}])
    async def test_a_copy_of_a_synced_block_gives_the_page_no_text_however_it_names_its_original(self, source: dict) -> None:
        notion = _Workspace({
            "page": [_block("copy", "synced_block", {"synced_from": source}, has_children=True),
                     _block("own", "synced_block", {"synced_from": None}, has_children=True)],
            "copy": [_paragraph("copied", _typed(_SECRET))], "orig": [_paragraph("original", _typed(_SECRET))],
            "own": [_paragraph("mine", _typed("Kept text"))],
        })
        body = json.dumps(await _streamed(_reader(notion)))
        assert _SECRET not in body and "Kept text" in body


class TestPlaceholdersInPerUserMode:
    async def test_each_run_renames_them_and_stops_them_inheriting(self) -> None:
        """T4: one made while streaming carries the title one reader saw and inherits from the linking page."""
        connector, dep = TestWorkspaceGroup()._connector(TestWorkspaceGroup._group(PermissionModel.RECORD_LEVEL))
        stub = SimpleNamespace(id="r-s", external_record_id="0af1c2d3-e4", record_name=_SECRET)
        dep.get_placeholder_records.return_value = [stub]
        await connector._prepare_per_user_workspace()
        dep.hide_placeholder.assert_awaited_once_with(stub, "Page 0af1c2d3")

    async def test_a_stub_that_cannot_be_hidden_fails_the_run(self) -> None:
        connector, dep = TestWorkspaceGroup()._connector(None)
        dep.get_placeholder_records.return_value = [SimpleNamespace(id="r-s", external_record_id="x", record_name="n")]
        dep.hide_placeholder.side_effect = ConnectionError("graph")
        with pytest.raises(ConnectionError):
            await connector._prepare_per_user_workspace()

    @pytest.mark.parametrize("licensed", [True, False])
    async def test_the_processor_writes_the_name_and_drops_the_inherit_edge(self, licensed: bool) -> None:
        processor, tx, _ = _dropping_processor(_processor_class(), {})
        processor.skips_permission_writes = AsyncMock(return_value=not licensed)
        tx.get_edges_from_node = AsyncMock(return_value=[{"_to": "records/parent"}])
        tx.delete_inherit_permissions_relation_record = AsyncMock()
        await processor.hide_placeholder(SimpleNamespace(id="r-s", connector_id="c1", record_name=_SECRET), "Page 1")
        tx.batch_update_nodes.assert_awaited_once_with([{"id": "r-s", "recordName": "Page 1"}], "records")
        assert tx.delete_inherit_permissions_relation_record.await_args_list == (
            [call("r-s", "parent")] if licensed else [])
        assert processor._access_changed.await_count == int(licensed)

    @pytest.mark.parametrize("fails", ["batch_update_nodes", "delete_inherit_permissions_relation_record"])
    async def test_a_write_that_fails_part_way_still_drops_cached_access(self, fails: str) -> None:
        """An edge delete may have committed on its own, and the next run then finds nothing to report."""
        processor, tx, _ = _dropping_processor(_processor_class(), {})
        processor.skips_permission_writes = AsyncMock(return_value=False)
        tx.get_edges_from_node = AsyncMock(return_value=[{"_to": "records/parent"}])
        tx.delete_inherit_permissions_relation_record = AsyncMock()
        getattr(tx, fails).side_effect = ValueError("graph")
        with pytest.raises(ValueError, match="graph"):
            await processor.hide_placeholder(SimpleNamespace(id="r-s", connector_id="c1", record_name=_SECRET), "Page 1")
        processor._access_changed.assert_awaited_once_with(["c1"])

    async def test_a_stub_already_hidden_drops_no_cached_access(self) -> None:
        processor, tx, _ = _dropping_processor(_processor_class(), {})
        processor.skips_permission_writes = AsyncMock(return_value=False)
        tx.get_edges_from_node = AsyncMock(return_value=[])
        await processor.hide_placeholder(SimpleNamespace(id="r-s", connector_id="c1", record_name="Page 1"), "Page 1")
        processor._access_changed.assert_not_awaited()


class TestPagesStoredBeforeAreReplaced:
    @pytest.mark.parametrize("listed", [True, False], ids=["listed", "left out of search"])
    async def test_the_next_listing_reads_a_page_again_and_saves_it_as_changed_content(self, listed: bool) -> None:
        """T8, D-05: the copy holding another page's title is replaced, once, though the page was not edited."""
        obj = {"id": "page", "object": "page", "last_edited_time": _EDITED, "url": "https://notion.so/page",
               "parent": {"type": "workspace"},
               "properties": {"Name": {"type": "title", "title": [_typed("About "), _mention("page")]}}}
        old = WebpageRecord(
            id="r-p", record_name=f"About {_SECRET}", record_type=RecordType.WEBPAGE, external_record_id="page",
            external_revision_id=_EDITED, version=3, origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.NOTION, connector_id="notion-1")
        # The file was stored from a synced copy of another page's block.
        notion = _Workspace({
            "page": [_block("sub", "child_page", {"title": _SECRET}),
                     _block("copy", "synced_block", {"synced_from": {"block_id": "orig"}}, has_children=True)],
            "copy": [_block("f-theirs", "file", {"file": {"url": "https://files/x.pdf"}, "name": "x.pdf"})],
        })
        connector = _reader(notion, stored={"page": old})
        dep = connector.data_entities_processor
        dep.on_record_content_update = AsyncMock()
        dep.get_records_by_parent = AsyncMock(return_value=[
            SimpleNamespace(id="r-file", external_record_id="f-theirs", record_type=RecordType.FILE)])
        dep.full_sync_running = MagicMock(return_value=False)
        dep.get_users_with_permission_to_node.return_value = [SimpleNamespace(user_id="u1")]
        dep.get_user_granted_records.return_value = [{"id": "r-p", "externalRecordId": "page"}]
        connector._list_visible_objects = AsyncMock(
            side_effect=lambda kind: {"page": obj} if listed and kind == "page" else {})
        connector._fetch_placeholder_object = AsyncMock(return_value=("in_scope", obj))
        connector._recheck_page_comments = AsyncMock()
        current = {"page": old}
        dep.get_records_by_record_type.side_effect = lambda _c, kind: (
            list(current.values()) if kind == RecordType.WEBPAGE else [])

        with acting_as(_connection()):
            await connector._reconcile_user_view(_connection(), SimpleNamespace(id="user-node"))
        replaced = dep.on_record_content_update.await_args.args[0]
        assert replaced.record_name == "About another page"
        assert replaced.external_revision_id != old.external_revision_id and replaced.version == 4
        dep.on_record_deleted.assert_awaited_once_with("r-file")  # the blocks were walked again
        assert _SECRET not in json.dumps(await _streamed(connector, replaced.external_revision_id))

        current["page"] = replaced
        dep.get_record_by_external_id.side_effect = lambda *a, **_: current.get(a[-1])
        notion.api.retrieve_block_children.reset_mock()
        dep.on_record_content_update.reset_mock()
        with acting_as(_connection()):
            await connector._reconcile_user_view(_connection(), SimpleNamespace(id="user-node"))
        dep.on_record_content_update.assert_not_awaited()
        notion.api.retrieve_block_children.assert_not_awaited()
