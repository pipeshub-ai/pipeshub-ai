"""Fakes for behaviour tests of the Taskade connector.

Taskade is an in-memory set of workspaces, folders, projects, tasks and notes served under the real HTTP client
through ``httpx.MockTransport``, answering as the REST API v1 does (a task without a note answers 404). Our
stores are in-memory stand-ins that keep what the connector writes through the processor.
"""

from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock

import httpx

from app.config.constants.arangodb import ProgressStatus
from app.connectors.sources.taskade.connector import TaskadeConnector

CONNECTOR_ID = "taskade-connector-1"
CREATOR_ID = "user-1"
CREATOR_EMAIL = "creator@example.com"
TOKEN = "tskdp_secret_token_that_must_stay_out_of_logs"
API = "https://www.taskade.com/api/v1/"


@dataclass
class FakeTaskade:
    workspaces: list[dict[str, Any]] = field(default_factory=lambda: [{"id": "ws1", "name": "Team"}])
    folders: dict[str, list[dict[str, Any]]] = field(default_factory=lambda: {
        "ws1": [{"id": "ws1", "name": "Home"}, {"id": "f2", "name": "Marketing"}],
    })
    projects: dict[str, list[dict[str, Any]]] = field(default_factory=lambda: {
        "ws1": [{"id": "p1", "name": "Roadmap", "completed": False}],
        "f2": [{"id": "p2", "name": "Launch plan", "completed": True}],
    })
    tasks: dict[str, list[dict[str, Any]]] = field(default_factory=lambda: {
        "p1": [
            {"id": "r1", "text": "Roadmap", "completed": False},
            {"id": "t1", "text": "Plan Q1", "parentId": "r1", "completed": False},
            {"id": "t2", "text": "Hire 2 engineers", "parentId": "t1", "completed": True},
            {"id": "t3", "text": "Café menu für Montag", "parentId": "t1", "completed": False},
            {"id": "t4", "text": "Ship docs", "parentId": "r1", "completed": False},
        ],
        "p2": [
            {"id": "r2", "text": "Launch plan", "completed": False},
            {"id": "u1", "text": "Write the post", "parentId": "r2", "completed": False},
        ],
    })
    notes: dict[str, str] = field(default_factory=lambda: {
        "p1/t1": "Budget is fixed.\nAsk finance first.",
        "p2/u1": "Draft is in review.",
    })
    # path -> HTTP status answered instead of the resource
    status: dict[str, int] = field(default_factory=dict)
    # path -> body answered with 200 instead of the resource
    bodies: dict[str, Any] = field(default_factory=dict)
    page_size: int = 1000
    requests: list[httpx.Request] = field(default_factory=list)

    def paths(self) -> list[str]:
        return [str(request.url.path).removeprefix("/api/v1/") for request in self.requests]

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = str(request.url.path).removeprefix("/api/v1/")
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return _error(401, "UNAUTHORIZED")
        if path in self.status:
            status = self.status[path]
            return _error(status, "TOO_MANY_REQUESTS" if status == 429 else "ERROR", retry_after="7")
        if path in self.bodies:
            return httpx.Response(200, content=json.dumps(self.bodies[path]).encode())
        parts = path.split("/")
        if path == "workspaces":
            return _ok({"ok": True, "items": self.workspaces})
        if len(parts) == 3 and parts[0] == "workspaces" and parts[2] == "folders":
            return _ok({"ok": True, "items": self.folders.get(parts[1], [])})
        if len(parts) == 3 and parts[0] == "folders" and parts[2] == "projects":
            return _ok({"ok": True, "items": self.projects.get(parts[1], [])})
        if len(parts) == 3 and parts[0] == "projects" and parts[2] == "tasks":
            items = self.tasks.get(parts[1], [])
            after = request.url.params.get("after")
            start = next((i + 1 for i, task in enumerate(items) if task["id"] == after), 0)
            limit = min(int(request.url.params.get("limit", "100")), self.page_size)
            page = items[start:start + limit]
            more = start + limit < len(items)
            return _ok({"ok": True, "items": page, "hasMore": more, "nextCursor": page[-1]["id"] if more else None})
        if len(parts) == 5 and parts[0] == "projects" and parts[4] == "note":
            note = self.notes.get(f"{parts[1]}/{parts[3]}")
            if note is None:
                return _error(404, "NOT_FOUND")
            return _ok({"ok": True, "item": {"type": "text/markdown", "value": note}})
        return _error(404, "NOT_FOUND")


def _ok(body: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, json=body)


def _error(status: int, code: str, retry_after: str | None = None) -> httpx.Response:
    headers = {"Retry-After": retry_after} if retry_after and status in (429, 503) else {}
    return httpx.Response(status, headers=headers, json={
        "ok": False, "code": code, "message": f"{code} from Taskade", "statusMessage": code,
    })


class FakeConfigService:
    def __init__(self, token: str = TOKEN) -> None:
        self.fail = False
        self.config: dict[str, Any] = {
            "auth": {"authType": "API_TOKEN", "apiToken": token},
            "sync": {"include_task_notes": True},
            "filters": {},
        }

    async def get_config(self, path: str, default: object = None, **kwargs: object) -> object:
        if self.fail:
            if kwargs.get("raise_on_error"):
                raise RuntimeError("store unavailable")
            return default
        return self.config if path == f"/services/connectors/{CONNECTOR_ID}/config" else default


@dataclass
class _AppUserRow:
    email: str


class FakeProcessor:
    """The processor surface the connector writes through, keeping what it was given."""

    def __init__(self) -> None:
        self.org_id = "org-1"
        self.groups: dict[str, Any] = {}
        self.group_grants: dict[str, Any] = {}
        self.records: dict[str, Any] = {}
        self.record_grants: dict[str, Any] = {}
        self.record_writes: list[str] = []
        self.app_users: list[Any] = []
        self.withdrawn: list[Any] = []
        self.reindexed: list[Any] = []

    async def on_new_record_groups(self, groups: list[tuple[Any, Any]]) -> None:
        for group, grants in groups:
            self.groups[group.external_group_id] = group
            self.group_grants[group.external_group_id] = grants

    async def on_new_records(self, records: list[tuple[Any, Any]], **kwargs: object) -> list[Any]:
        """Returns what it saved. As the real one does, an unchanged record keeps its stored indexing status and
        a new or changed one is stored NOT_STARTED."""
        for record, grants in records:
            stored = self.records.get(record.external_record_id)
            if stored is not None and stored.external_revision_id == record.external_revision_id:
                record.indexing_status = stored.indexing_status
            elif record.indexing_status == ProgressStatus.QUEUED.value:
                record.indexing_status = ProgressStatus.NOT_STARTED.value
            self.records[record.external_record_id] = record
            self.record_grants[record.external_record_id] = grants
            self.record_writes.append(record.external_record_id)
        return [record for record, _ in records]

    async def on_new_app_users(self, users: list[Any]) -> None:
        self.app_users.extend(users)

    async def get_all_app_users(self, connector_id: str, raise_on_error: bool = False) -> list[Any]:
        return [_AppUserRow(email=user.email) for user in self.app_users] + [_AppUserRow(email="someone@else.com")]

    async def withdraw_app_user_access(self, connector_id: str, users: list[Any]) -> None:
        self.withdrawn.extend(users)

    async def reindex_existing_records(self, records: list[Any]) -> None:
        self.reindexed.extend(records)


class FakeTxStore:
    async def get_user_by_user_id(self, user_id: str, raise_on_error: bool = False,
                                  org_id: str | None = None) -> dict[str, Any] | None:
        return {"email": CREATOR_EMAIL} if user_id == CREATOR_ID and org_id == "org-1" else None


class FakeDataStore:
    @asynccontextmanager
    async def transaction(self):  # noqa: ANN201
        yield FakeTxStore()


def build_connector(processor: FakeProcessor, config: FakeConfigService) -> TaskadeConnector:
    connector = TaskadeConnector(
        logging.getLogger("test.taskade"), processor, FakeDataStore(), config, CONNECTOR_ID, "personal", CREATOR_ID,
    )
    connector.notify = AsyncMock()  # type: ignore[method-assign]
    return connector
