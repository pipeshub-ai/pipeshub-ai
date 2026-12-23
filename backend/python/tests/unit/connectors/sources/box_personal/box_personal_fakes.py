"""An in-memory Box account and record store for the Box Personal connector's tests.

``FakeBox`` answers the data source calls the connector makes the way Box does: a folder listing, an item read
with its ``path_collection`` as the signed-in user sees it, a 404 for an item the user no longer sees, the
``changes`` event stream by position, and a 401 for any token it no longer accepts. ``FakeStore`` keeps the records
the connector writes, by external id, and follows the processor's rules for the trash.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock

from app.config.constants.arangodb import DeleteSource, MimeTypes, ProgressStatus
from app.connectors.core.base.connector.failure_notices import SyncRunState
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.registry.filters import (
    DatetimeOperator,
    Filter,
    FilterCollection,
    FilterType,
    ListOperator,
)
from app.connectors.sources.box_personal.connector import BoxPersonalConnector
from app.connectors.sources.box_personal.tokens import BoxTokens
from app.sources.client.box.box import BoxResponse
from tests.support.in_memory_config import InMemoryConfigService

CONNECTOR_ID = "bp-1"
USER_ID = "u-1"
LOGIN = "owner@example.com"
CONFIG_PATH = f"/services/connectors/{CONNECTOR_ID}/config"


class FakeBox:
    """One Box user's All Files. ``items`` by id: type, name, parent ("0" at the top), status and dates."""

    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        # Positions Box refuses (too old, or never issued).
        self.refused_positions: set[str] = set()
        self.accepted_tokens: set[str] = {"access-1"}
        self.token: str | None = None
        # Tokens of a sign-in as another Box account, with that account's (id, login).
        self.other_accounts: dict[str, tuple[str, str]] = {}
        self.calls: list[tuple[str, tuple, dict]] = []
        # Item ids whose read fails with this status (not 404): an outage for that item.
        self.failing_reads: dict[str, int] = {}
        self.failing_listings: dict[str, int] = {}
        # Item ids Box answers 403 for, reading or listing, with Box's error code.
        self.forbidden: dict[str, str] = {}
        # Folder ids the user may see but not list (an Uploader), with the code of Box's 403 to the listing.
        self.unlistable: dict[str, str] = {}
        self.download_status: int | None = None
        # Shared link -> the folder it opens.
        self.shared_links: dict[str, str] = {}

    # ---- building the account ----

    def add(self, item_id: str, item_type: str, name: str, parent: str = "0", **extra: object) -> dict[str, Any]:
        item = {
            "type": item_type, "id": item_id, "name": name, "parent": parent, "item_status": "active",
            "created_at": "2025-01-10T10:00:00Z", "modified_at": "2025-01-10T10:00:00Z",
            "etag": "0", "sha1": f"sha-{item_id}" if item_type == "file" else None, "size": 10,
            "owned_by": {"type": "user", "id": USER_ID, "name": "Owner", "login": LOGIN},
        }
        item.update(extra)
        self.items[item_id] = item
        return item

    def event(self, event_type: str, item_id: str, item_type: str | None = None) -> None:
        kind = item_type or (self.items[item_id]["type"] if item_id in self.items else "file")
        self.events.append({
            "type": "event", "event_id": f"e{len(self.events)}", "event_type": event_type,
            "source": {"type": kind, "id": item_id, "name": "x"},
        })

    def collab_event(self, event_type: str, item_id: str, item_type: str = "folder") -> None:
        self.events.append({
            "type": "event", "event_id": f"e{len(self.events)}", "event_type": event_type,
            "source": {"type": "collaboration", "id": "c1", "item": {"type": item_type, "id": item_id}},
        })

    @property
    def head(self) -> str:
        return str(len(self.events))

    def _path(self, item: dict[str, Any]) -> list[dict[str, Any]]:
        chain: list[dict[str, Any]] = []
        parent = item["parent"]
        while parent != "0":
            folder = self.items[parent]
            chain.append({"type": "folder", "id": folder["id"], "name": folder["name"]})
            parent = folder["parent"]
        chain.append({"type": "folder", "id": "0", "name": "All Files"})
        return list(reversed(chain))

    def view(self, item: dict[str, Any]) -> dict[str, Any]:
        entries = self._path(item)
        shown = {k: v for k, v in item.items() if k != "parent"}
        shown["path_collection"] = {"total_count": len(entries), "entries": entries}
        return shown

    def _visible(self, item_id: str) -> bool:
        """Visible to the user: it and every folder above it exist and are active."""
        while item_id != "0":
            item = self.items.get(item_id)
            if item is None or item.get("item_status") != "active":
                return False
            item_id = item["parent"]
        return True

    # ---- the data source calls ----

    def _refused(self) -> BoxResponse | None:
        if self.token not in self.accepted_tokens:
            return BoxResponse(success=False, error="unauthorized", status=401)
        return None

    def _forbidden(self, item_id: str) -> BoxResponse:
        return BoxResponse(success=False, error="forbidden", status=403, code=self.forbidden[item_id])

    async def folders_get_folder_items(self, folder_id: str, **kwargs: object) -> BoxResponse:
        self.calls.append(("folders_get_folder_items", (folder_id,), kwargs))
        if refused := self._refused():
            return refused
        if folder_id in self.forbidden:
            return self._forbidden(folder_id)
        if folder_id in self.unlistable:
            return BoxResponse(success=False, error="forbidden", status=403, code=self.unlistable[folder_id])
        if folder_id in self.failing_listings:
            return BoxResponse(success=False, error="unavailable", status=self.failing_listings[folder_id])
        if folder_id != "0" and not self._visible(folder_id):
            return BoxResponse(success=False, error="not_found", status=404, code="not_found")
        children = [self.view(i) for i in self.items.values() if i["parent"] == folder_id and i["item_status"] == "active"]
        limit = int(kwargs.get("limit") or 1000)
        if kwargs.get("usemarker"):
            # Marker paging, as Box pages with usemarker=true: no total, and a marker while more remain.
            start = int(kwargs.get("marker") or 0)
            page = children[start:start + limit]
            more = start + limit < len(children)
            return BoxResponse(success=True, data={"entries": page, "next_marker": str(start + limit) if more else None})
        offset = int(kwargs.get("offset") or 0)
        page = children[offset:offset + limit]
        return BoxResponse(success=True, data={"entries": page, "total_count": len(children)})

    async def _read(self, item_id: str, kind: str) -> BoxResponse:
        if refused := self._refused():
            return refused
        if item_id in self.forbidden:
            return self._forbidden(item_id)
        if item_id in self.failing_reads:
            return BoxResponse(success=False, error="unavailable", status=self.failing_reads[item_id])
        if item_id == "0" and kind == "folder":
            return BoxResponse(success=True, data={"type": "folder", "id": "0", "name": "All Files",
                                                   "path_collection": {"total_count": 0, "entries": []}})
        item = self.items.get(item_id)
        if item is None or item["type"] != kind:
            return BoxResponse(success=False, error="not_found", status=404, code="not_found")
        if not self._visible(item["parent"]) and item["parent"] != "0":
            return BoxResponse(success=False, error="not_found", status=404, code="not_found")
        return BoxResponse(success=True, data=self.view(item))

    async def files_get_file_by_id(self, file_id: str, **kwargs: object) -> BoxResponse:
        self.calls.append(("files_get_file_by_id", (file_id,), kwargs))
        return await self._read(file_id, "file")

    async def folders_get_folder_by_id(self, folder_id: str, **kwargs: object) -> BoxResponse:
        self.calls.append(("folders_get_folder_by_id", (folder_id,), kwargs))
        return await self._read(folder_id, "folder")

    async def users_get_user_me(self, **kwargs: object) -> BoxResponse:
        self.calls.append(("users_get_user_me", (), kwargs))
        if refused := self._refused():
            return refused
        user_id, login = self.other_accounts.get(self.token or "", (USER_ID, LOGIN))
        return BoxResponse(success=True, data={"type": "user", "id": user_id, "name": "Owner", "login": login})

    async def events_get_events(self, **kwargs: object) -> BoxResponse:
        self.calls.append(("events_get_events", (), kwargs))
        if refused := self._refused():
            return refused
        position = str(kwargs.get("stream_position"))
        if position == "now":
            return BoxResponse(success=True, data={"entries": [], "next_stream_position": self.head})
        if position in self.refused_positions:
            return BoxResponse(success=False, error="Invalid stream_position value", status=400,
                               code="invalid_stream_position")
        start = int(position)
        limit = int(kwargs.get("limit") or 500)
        page = self.events[start:start + limit]
        return BoxResponse(success=True, data={
            "chunk_size": len(page), "entries": page, "next_stream_position": str(start + len(page)),
        })

    async def shared_links_find_folder(self, shared_link: str, **kwargs: object) -> BoxResponse:
        self.calls.append(("shared_links_find_folder", (shared_link,), kwargs))
        if refused := self._refused():
            return refused
        if shared_link not in self.shared_links:
            return BoxResponse(success=False, error="not_found", status=404, code="not_found")
        return BoxResponse(success=True, data={"type": "folder", "id": self.shared_links[shared_link]})

    async def search_search_for_content(self, query: str, **kwargs: object) -> BoxResponse:
        self.calls.append(("search_search_for_content", (query,), kwargs))
        if refused := self._refused():
            return refused
        found = [self.view(i) for i in self.items.values()
                 if i["type"] == kwargs.get("type", i["type"]) and query.lower() in i["name"].lower()
                 and self._visible(i["id"])]
        return BoxResponse(success=True, data={"entries": found, "total_count": len(found)})

    async def downloads_get_download_file_url(self, *, file_id: str) -> BoxResponse:
        self.calls.append(("downloads_get_download_file_url", (file_id,), {}))
        if self.token not in self.accepted_tokens:
            raise _BoxAPIError(401)
        if self.download_status is not None:
            raise _BoxAPIError(self.download_status)
        return BoxResponse(success=True, data=f"https://dl.example.test/{file_id}")

    def close(self) -> None:
        pass

    def called(self, name: str) -> list[tuple[tuple, dict]]:
        return [(args, kwargs) for n, args, kwargs in self.calls if n == name]


class _ResponseInfo:
    def __init__(self, status: int) -> None:
        self.status_code = status


class _BoxAPIError(Exception):
    """Shaped as box_sdk_gen's BoxAPIError: the status on ``response_info``."""

    def __init__(self, status: int) -> None:
        super().__init__(f"box said {status}")
        self.response_info = _ResponseInfo(status)


class _ClientHolder:
    """Stands in for ``BoxClient``: installing a token gives it to the fake account."""

    def __init__(self, box: FakeBox) -> None:
        self._box = box

    def get_client(self) -> _ClientHolder:
        return self

    def set_access_token(self, token: str) -> None:
        self._box.token = token

    def get_access_token(self) -> str | None:
        return self._box.token


class FakeStore:
    """The records the connector writes, by external id, with the processor calls the connector and the folder scope
    removal make.

    It keeps the processor's rules the connector depends on. A delete moves records to the trash (the default), and
    ``get_record_by_external_id`` still answers a trashed record, while the listings answer live ones only. Writing an
    item the connector trashed brings back that one record and nothing under it; one a user trashed stays there. An item
    written before its folder gets the processor's stand-in for that folder, named by its id, until the folder itself is
    written. A group delete answers False for a group that is not there. The stored indexing status is the processor's
    own choice.
    """

    def __init__(self) -> None:
        self.org_id = "org-1"
        self.records: dict[str, Any] = {}
        self.trash: dict[str, Any] = {}
        self.writes: list[str] = []
        self.deleted: list[str] = []
        self.groups: list[Any] = []
        self.published: list[str] = []
        self.reindexed: list[str] = []
        self.app_users: list[Any] = []
        self.groups_deleted: list[str] = []
        self.on_new_app_users = AsyncMock()
        self.withdraw_app_user_access = AsyncMock()

    async def on_new_records(self, pairs: list[tuple[Any, list]]) -> None:
        for record, _perms in pairs:
            external_id = record.external_record_id
            trashed = self.trash.get(external_id)
            if trashed is not None and trashed.delete_source != DeleteSource.CONNECTOR:
                continue
            existing = self.records.get(external_id) or trashed
            if existing is None:
                record.indexing_status = DataSourceEntitiesProcessor._new_record_status(record.indexing_status)
            else:
                record.id = existing.id
                restored = trashed is not None and DataSourceEntitiesProcessor._reindexes_on_restore(record, existing)
                record.indexing_status = DataSourceEntitiesProcessor._saved_indexing(
                    record, existing, reindex_restored=restored,
                ).final_status
            parent = record.parent_external_record_id
            if parent and parent not in self.records and parent not in self.trash:
                self.records[parent] = DataSourceEntitiesProcessor._create_placeholder_parent_record(
                    self, parent, record.parent_record_type, record, record_group_type=record.record_group_type,
                    external_record_group_id=record.external_record_group_id,
                )
            self.trash.pop(external_id, None)
            self.records[external_id] = record
            self.writes.append(external_id)
            if record.indexing_status == ProgressStatus.NOT_STARTED.value:
                self.published.append(external_id)
                record.indexing_status = ProgressStatus.QUEUED.value

    async def on_new_record_groups(self, groups: list) -> None:
        for group, _perms in groups:
            self.groups = [g for g in self.groups if g.external_group_id != group.external_group_id]
            self.groups.append(group)

    async def get_record_group_by_external_id(self, connector_id: str, external_id: str) -> object:
        return next((g for g in self.groups if g.external_group_id == external_id), None)

    async def get_all_app_users(self, connector_id: str, **_: object) -> list:
        return list(self.app_users)

    async def get_record_by_external_id(self, connector_id: str, external_id: str, **_: object) -> object:
        return self.records.get(external_id) or self.trash.get(external_id)

    def _under(self, external_id: str) -> list[str]:
        """Everything below, through folders in the trash too; stored parents may loop while a move is half read."""
        found, level = [external_id], [external_id]
        while level:
            stored = {**self.trash, **self.records}
            level = [i for i, r in stored.items() if r.parent_external_record_id in level and i not in found]
            found.extend(level)
        return found[1:]

    def _to_trash(self, external_id: str, source: DeleteSource = DeleteSource.CONNECTOR) -> None:
        record = self.records.pop(external_id, None)
        if record is not None:
            self.trash[external_id] = record.model_copy(update={"is_deleted": True, "delete_source": source})
            self.deleted.append(external_id)

    def user_deletes(self, external_id: str) -> None:
        """A person deletes the item in PipesHub, with what is under it."""
        for each in [external_id, *self._under(external_id)]:
            self._to_trash(each, DeleteSource.USER)

    async def on_records_deleted_cascade(self, record_ids: list[str], connector_id: str, **_: object) -> dict:
        by_id = {r.id: r for r in (*self.trash.values(), *self.records.values())}
        for record_id in record_ids:
            root = by_id[record_id].external_record_id
            for external_id in [root, *self._under(root)]:
                self._to_trash(external_id)
        return {"success": True, "failed_count": 0}

    async def on_record_group_deleted(self, external_group_id: str, connector_id: str, **_: object) -> bool:
        if await self.get_record_group_by_external_id(connector_id, external_group_id) is None:
            return False
        for external_id, record in list(self.records.items()):
            if record.external_record_group_id == external_group_id:
                self._to_trash(external_id)
        self.groups = [g for g in self.groups if g.external_group_id != external_group_id]
        self.groups_deleted.append(external_group_id)
        return True

    async def on_record_deleted(self, record_id: str) -> None:
        for external_id, record in list(self.records.items()):
            if record.id == record_id:
                self._to_trash(external_id)

    async def get_records_by_parent(self, connector_id: str, external_id: str, *_: object, **__: object) -> list:
        return [r for r in self.records.values() if r.parent_external_record_id == external_id]

    def _sorted(self, after: str | None) -> list[Any]:
        rows = sorted(self.records.values(), key=lambda r: r.id)
        return [r for r in rows if after is None or r.id > after]

    async def get_records_in_record_group(self, connector_id: str, group: str, limit: int, after: str | None = None,
                                          **_: object) -> list:
        return [r for r in self._sorted(after) if r.external_record_group_id == group][:limit]

    async def get_records_by_status(self, *, connector_id: str, status_filters: Any, limit: int,  # noqa: ANN401
                                    after_key: str | None = None, **_: object) -> list:
        return self._sorted(after_key)[:limit]

    async def reindex_existing_records(self, records: list) -> None:
        self.reindexed.extend(r.external_record_id for r in records)

    def names(self) -> dict[str, str]:
        return {ext: r.record_name for ext, r in self.records.items()}

    def folders(self) -> set[str]:
        return {ext for ext, r in self.records.items() if r.mime_type == MimeTypes.FOLDER.value}


class FakeSyncPoints:
    def __init__(self) -> None:
        self.points: dict[str, dict] = {}

    async def read_sync_point(self, key: str) -> dict:
        return dict(self.points.get(key) or {})

    async def update_sync_point(self, key: str, data: dict) -> None:
        self.points[key] = dict(data)


class FakeRefresher:
    """The platform's ``TokenRefreshService.refresh_now``: one call spends the refresh token and saves a new pair."""

    def __init__(self, config: InMemoryConfigService, box: FakeBox) -> None:
        self._config = config
        self._box = box
        self.calls: list[str] = []
        self.revoked = False
        self.gate: Any = None  # an asyncio.Event a test holds the refresh on

    async def refresh_now(self, connector_id: str, connector_type: str, refresh_token: str) -> object:
        from app.connectors.core.base.token_service.oauth_service import (
            OAuthToken,
            RefreshTokenInvalidError,
        )

        self.calls.append(refresh_token)
        if self.gate is not None:
            await self.gate.wait()
        if self.revoked:
            raise RefreshTokenInvalidError("invalid_grant")
        n = len(self.calls) + 1
        token = OAuthToken(access_token=f"access-{n}", refresh_token=f"refresh-{n}", expires_in=3600)
        self._box.accepted_tokens = {token.access_token}
        config = await self._config.get_config(CONFIG_PATH)
        config["credentials"] = token.to_dict()
        await self._config.set_config(CONFIG_PATH, config)
        return token


def filters(*items: Filter) -> FilterCollection:
    return FilterCollection(filters=list(items))


def folder_filter(ids: list[str], *, exclude: bool = False) -> Filter:
    return Filter(key="folder_ids", type=FilterType.LIST,
                  operator=ListOperator.NOT_IN if exclude else ListOperator.IN, value=ids)


def extension_filter(extensions: list[str], *, exclude: bool = False) -> Filter:
    return Filter(key="file_extensions", type=FilterType.LIST,
                  operator=ListOperator.NOT_IN if exclude else ListOperator.IN, value=extensions)


def modified_after(epoch_ms: int) -> Filter:
    return Filter(key="modified", type=FilterType.DATETIME, operator=DatetimeOperator.IS_AFTER,
                  value={"start": epoch_ms, "end": None})


class World:
    """A connector wired to a fake account, store, sync points, config and token refresher."""

    def __init__(self, monkeypatch: Any) -> None:  # noqa: ANN401
        self.box = FakeBox()
        self.store = FakeStore()
        self.config = InMemoryConfigService()
        self.points = FakeSyncPoints()
        self.refresher = FakeRefresher(self.config, self.box)
        self.sync_filters = FilterCollection()
        self.indexing_filters = FilterCollection()
        self.logger = logging.getLogger("tests.box_personal")
        self.notices = AsyncMock()
        self._monkeypatch = monkeypatch
        module = "app.connectors.sources.box_personal"
        monkeypatch.setattr(f"{module}.tokens._token_service", lambda: self.refresher)
        monkeypatch.setattr(f"{module}.connector.load_connector_filters", self._filters)
        notices = "app.connectors.core.base.connector.failure_notices"
        for name in ("notify_reconnect", "notify_incomplete", "notify_sync_failed"):
            monkeypatch.setattr(f"{notices}.{name}", self.notices)
        monkeypatch.setattr(f"{notices}._switched_off_after_rejection", AsyncMock(return_value=False))
        monkeypatch.setattr(f"{notices}.note_token_accepted", lambda _c: None)
        self.connector = self._connector()

    async def _filters(self, *_: object, **__: object) -> tuple[FilterCollection, FilterCollection]:
        return self.sync_filters, self.indexing_filters

    def _connector(self) -> BoxPersonalConnector:
        connector = BoxPersonalConnector(
            self.logger, self.store, AsyncMock(), self.config, CONNECTOR_ID, "personal", "creator-1",
        )
        connector.sync_point = self.points
        connector.data_source = self.box
        connector.box_client = _ClientHolder(self.box)
        connector.tokens = BoxTokens(CONNECTOR_ID, "BOX PERSONAL", self.config, self.logger, connector._install_token)
        connector.run_state = SyncRunState()
        connector.creator_email = LOGIN
        connector._load_creator_email = AsyncMock()
        connector.ensure_creator_user_app_relation = AsyncMock()
        connector.register_authenticated_source_user = AsyncMock()
        return connector

    async def sign_in(self, access: str = "access-1", refresh: str | None = "refresh-1", *, expired: bool = False) -> None:
        # Box access tokens last an hour from when they were issued.
        issued = "2000-01-01T00:00:00" if expired else datetime.now().isoformat()  # noqa: DTZ005 - OAuthToken reads naive local time
        await self.config.set_config(CONFIG_PATH, {
            "auth": {"oauthConfigId": "app-1"},
            "credentials": {"access_token": access, "refresh_token": refresh, "token_type": "bearer",
                            "expires_in": 3600, "created_at": issued},
        })
        self.box.accepted_tokens = {access}
        self.connector.tokens.access_token = access
        self.box.token = access

    async def sync(self) -> None:
        await self.connector.run_sync()
