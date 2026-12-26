"""Extra fakes for the Atlassian Cloud (OAuth) behaviour tests.

Cloud clients are built during ``init()`` and also make a one-off call to
``api.atlassian.com`` to find the site, so instead of installing the stub on one
client, every ``HTTPClient`` created during the test is pointed at it.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Optional

import httpx
from atlassian_behaviour_fakes import AtlassianApiStub, FakeRecordsDb, json_response

if TYPE_CHECKING:
    import pytest

from app.services.graph_db.common.record_visibility import (
    RecordVisibility,
    matches_visibility,
)
from app.sources.client.http.http_client import HTTPClient

CLOUD_ID = "cloud-123"
SITE = "https://acme.atlassian.net"
RESOURCES_PATH = "/oauth/token/accessible-resources"


def route_every_http_client(monkeypatch: pytest.MonkeyPatch, api: AtlassianApiStub) -> None:
    async def _ensure_client(self: HTTPClient) -> httpx.AsyncClient:
        if self.client is None:
            self.client = httpx.AsyncClient(
                transport=httpx.MockTransport(api), headers=self.headers, follow_redirects=True
            )
        return self.client

    monkeypatch.setattr(HTTPClient, "_ensure_client", _ensure_client)


def one_site(api: AtlassianApiStub) -> None:
    api.on("GET", RESOURCES_PATH, json_response([{"id": CLOUD_ID, "name": "acme", "url": SITE, "scopes": []}]))


def oauth_config(access_token: str = "fake-access-1", base_url: Optional[str] = SITE) -> dict[str, Any]:
    auth: dict[str, Any] = {"authType": "OAUTH"}
    if base_url:
        auth["baseUrl"] = base_url
    return {"auth": auth, "credentials": {"access_token": access_token, "refresh_token": "fake-refresh"}, "filters": {}}


def bearer(request: httpx.Request) -> str:
    return request.headers.get("Authorization", "")


class CloudRecordsDb(FakeRecordsDb):
    """Adds the user/group lookups and bulk calls the Cloud connectors make."""

    def __init__(self, **kwargs: object) -> None:
        super().__init__(**kwargs)
        self.users_by_source_id: dict[str, Any] = {}
        self.groups_by_external_id: dict[str, Any] = {}
        self.placeholders: list[Any] = []
        self.active_users: list[Any] = []
        self.cascade_deleted: list[str] = []
        self.batch_upserted: list[Any] = []
        self.fail_permission_lookup = False
        self.fail_record_scan = False
        self.detached: list[str] = []

    def add_user(self, source_id: str, email: str) -> None:
        self.users_by_source_id[source_id] = type(
            "AppUserRow", (), {"email": email, "source_user_id": source_id, "full_name": None}
        )()

    def add_group(self, external_id: str) -> None:
        self.groups_by_external_id[external_id] = type("GroupRow", (), {"source_user_group_id": external_id})()

    async def get_user_by_source_id(
        self, source_user_id: str, connector_id: str, *, raise_on_error: bool = False
    ) -> object:
        return self.users_by_source_id.get(source_user_id)

    async def get_user_group_by_external_id(self, connector_id: str, external_id: str) -> object:
        return self.groups_by_external_id.get(external_id)

    async def holds_source_account(self, connector_id: str, source_user_id: str) -> bool:
        return False      # the connector's accounts are not kept as SourceAccount nodes here (the setting is off)

    async def get_placeholder_records(self, connector_id: str) -> list[Any]:
        return list(self.placeholders)

    async def get_all_active_users(self, *, raise_on_error: bool = False) -> list[Any]:
        return list(self.active_users)

    async def get_all_app_users(self, connector_id: str, *, raise_on_error: bool = False) -> list[Any]:
        # One row per account, as the store upserts; a withdrawn user is no longer the connector's.
        withdrawn = {u.source_user_id for u in self.withdrawn_users}
        latest = {u.source_user_id: u for u in self.app_users}
        return [u for sid, u in latest.items() if sid not in withdrawn]

    async def on_records_deleted_cascade(
        self, record_ids: list[str], connector_id: str, cascade_children: bool = True, include_trashed_roots: bool = False
    ) -> dict[str, Any]:
        """Deletes each root and what hangs under it, as the store does.

        The store always follows ATTACHMENT edges and follows PARENT_CHILD ones only
        with ``cascade_children``. Which edge a child has is decided the way
        ``DataSourceEntitiesProcessor._handle_parent_record`` decides it when saving.
        """
        from app.connectors.core.base.data_processor.data_source_entities_processor import (
            DataSourceEntitiesProcessor,
        )
        from app.models.entities import RecordType

        def linked_as_attachment(child: Any) -> bool:  # noqa: ANN401
            return (
                child.record_type == RecordType.FILE
                and child.parent_record_type in DataSourceEntitiesProcessor.ATTACHMENT_CONTAINER_TYPES
                and getattr(child, "is_file", True)
            )

        self.cascade_deleted.extend(record_ids)
        by_id = {r.id: r for r in self.records.values()}
        doomed = [by_id[i] for i in record_ids if i in by_id]
        queue = list(doomed)
        while queue:
            parent = queue.pop()
            for child in list(self.records.values()):
                if child.parent_external_record_id != parent.external_record_id or child in doomed:
                    continue
                if cascade_children or linked_as_attachment(child):
                    doomed.append(child)
                    queue.append(child)
        for record in doomed:
            self.records.pop(record.external_record_id, None)
        return {
            "success": True,
            "deleted_records": [r.id for r in doomed],
            "successfully_deleted": len([i for i in record_ids if i in by_id]),
            "failed_count": 0,
        }

    def _stored_by_id(self, after_key: str | None) -> list[Any]:
        """Stored records in id order past ``after_key``, as copies, like a keyset-paged read."""
        rows = sorted(self.records.values(), key=lambda r: r.id)
        return [r.model_copy() for r in rows if after_key is None or r.id > after_key]

    async def get_records_in_record_group(
        self, connector_id: str, external_group_id: str, limit: int, after_key: str | None = None,
        *, visibility: RecordVisibility = RecordVisibility.LIVE,
    ) -> list[Any]:
        if self.fail_record_scan:
            raise RuntimeError("graph unavailable")
        rows = [
            r for r in self._stored_by_id(after_key)
            if r.external_record_group_id == external_group_id and matches_visibility(r, visibility)
        ]
        return rows[:limit]

    async def on_records_detached_from_parent(self, record_ids: list[str]) -> None:
        """Clears the parent link like the store's partial update; raises if a record is missing."""
        by_id = {r.id: r for r in self.records.values()}
        missing = [i for i in record_ids if i not in by_id]
        if missing:
            raise RuntimeError(f"records not found: {missing}")
        for record_id in record_ids:
            by_id[record_id].parent_external_record_id = None
        self.detached.extend(record_ids)

    async def on_record_group_deleted(self, external_group_id: str, connector_id: str) -> bool:
        return self.record_groups.pop(external_group_id, None) is not None

    async def get_record_group_by_external_id(self, connector_id: str, external_id: str) -> Any:  # noqa: ANN401
        return self.record_groups.get(external_id)

    async def get_records_by_status(
        self, connector_id: str, status_filters: list[str] | None, limit: int | None = None,
        after_key: str | None = None, visibility: RecordVisibility = RecordVisibility.LIVE, **_: object,
    ) -> list[Any]:
        if self.fail_record_scan:
            raise RuntimeError("graph unavailable")
        rows = [r for r in self._stored_by_id(after_key) if matches_visibility(r, visibility)]
        return rows if limit is None else rows[:limit]

    async def batch_upsert_records(self, records: list[Any]) -> None:
        self.batch_upserted.extend(records)


class RecordingNotifications:
    """Like NotificationService: returns whether the broker took the notice.

    ``broker_answers`` are served in order (True once they run out); a False
    is a notice the broker refused, so it is not in ``sent``.
    """

    def __init__(self, broker_answers: list[bool] | None = None) -> None:
        self.sent: list[dict[str, Any]] = []
        self.refused: list[dict[str, Any]] = []
        self._answers = list(broker_answers or [])

    async def publish_notification(self, **kwargs: object) -> bool:
        taken = self._answers.pop(0) if self._answers else True
        (self.sent if taken else self.refused).append(kwargs)
        return taken


async def drain_notifications(connector: object) -> None:
    tasks = list(getattr(connector, "_background_tasks", ()))
    if tasks:
        await asyncio.gather(*tasks)
