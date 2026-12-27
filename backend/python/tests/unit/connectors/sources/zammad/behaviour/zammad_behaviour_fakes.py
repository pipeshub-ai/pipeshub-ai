"""Fakes for behaviour tests of the Zammad connector.

Two things are faked. Zammad is an in-memory set of groups, roles and tickets behind
the ``ZammadDataSource`` methods the ticket sync calls, with a search index that
can lag behind the tickets, as Zammad's Elasticsearch index does. Our databases
are in-memory stand-ins that hand back what the real stores hand back: a plain
``Record`` for a lookup by external id or by record group, never the
``TicketRecord`` or ``FileRecord`` that was written, and sync points that refuse
values Neo4j cannot hold as a node property.
"""

from __future__ import annotations

import json
import logging
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock
from urllib.parse import urlparse

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.sync import sync_runner
from app.connectors.core.sync.full_sync_coverage import FullSyncSeen
from app.connectors.sources.zammad.connector import ZammadSyncIncompleteError
from app.models.entities import Record, RecordType
from app.services.graph_db.common.record_visibility import (
    RecordVisibility,
    matches_visibility,
)
from app.sources.client.zammad.zammad import ZammadResponse

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from app.sources.client.http.http_request import HTTPRequest

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
AGENT_ROLE_ID = 2


def agent_role(role_id: int = AGENT_ROLE_ID, *, name: str = "Agent", active: bool = True,
               permissions: tuple[str, ...] = ("ticket.agent",),
               group_ids: dict[str, list[str]] | None = None) -> dict[str, Any]:
    """A role as ``GET /roles?expand=true`` lists it: ``permissions`` holds the permission names."""
    return {
        "id": role_id, "name": name, "active": active, "permissions": list(permissions),
        "permission_ids": list(range(1, len(permissions) + 1)), "group_ids": dict(group_ids or {}),
    }


def iso(epoch_ms: int) -> str:
    return datetime.fromtimestamp(epoch_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def epoch_ms(day: int) -> int:
    return int(T0.timestamp() * 1000) + day * 86_400_000


class FakeHttpResponse:
    """What the HTTP client hands ``ZammadDataSource``: a status and a JSON body."""

    def __init__(self, status: int, body: object) -> None:
        self.status = status
        self._body = body

    def text(self) -> str:
        return "" if self._body is None else json.dumps(self._body)  # None: an answer with no body

    def json(self) -> object:
        return self._body


@dataclass
class FakeZammad:
    groups: dict[int, str] = field(default_factory=dict)
    tickets: dict[int, dict[str, Any]] = field(default_factory=dict)
    # Ticket ids the search index has not caught up with.
    unindexed: set[int] = field(default_factory=set)
    fail_search: Callable[[str], bool] = lambda _query: False
    # Elasticsearch's index.max_result_window: a page past it is a 400.
    result_window: int = 10_000
    fail_articles_for: set[int] = field(default_factory=set)
    # ticket id -> the article list Zammad answers for it, instead of the made-up one
    articles: dict[int, object] = field(default_factory=dict)
    fail_search_at_offset: int | None = None
    fail_list_groups: bool = False
    ticket_read_status: dict[int, int] = field(default_factory=dict)
    search_queries: list[str] = field(default_factory=list)
    refused_searches: list[tuple[str, int | None, int | None]] = field(default_factory=list)
    ticket_reads: list[int] = field(default_factory=list)
    # Groups Zammad lists as inactive.
    inactive: set[int] = field(default_factory=set)
    # Zammad before 6.5 ignores only_total_count and answers with a page of tickets.
    supports_count: bool = True
    count_calls: list[tuple[str, list[int]]] = field(default_factory=list)
    # Roles as GET /roles?expand=true lists them.
    roles: list[dict[str, Any]] = field(default_factory=lambda: [agent_role()])
    # HTTP status answered instead of the role list.
    list_roles_status: int | None = None
    role_reads: list[bool | None] = field(default_factory=list)

    def add_ticket(self, ticket_id: int, group_id: int, *, day: int = 0, minute: int = 0,
                   attachments: int = 0) -> None:
        stamp = iso(epoch_ms(day) + minute * 60_000)
        self.tickets[ticket_id] = {
            "id": ticket_id,
            "title": f"ticket {ticket_id}",
            "group_id": group_id,
            "created_at": stamp,
            "updated_at": stamp,
            "attachments": attachments,
        }

    def delete_ticket(self, ticket_id: int) -> None:
        del self.tickets[ticket_id]

    def move_ticket(self, ticket_id: int, group_id: int, *, day: int) -> None:
        self.tickets[ticket_id].update(group_id=group_id, updated_at=iso(epoch_ms(day)))

    # ---- ZammadDataSource surface ----

    async def list_groups(self, page: int | None = None, per_page: int | None = None) -> ZammadResponse:
        if self.fail_list_groups:
            return ZammadResponse(success=False, message="list_groups failed", status_code=502)
        rows = [{"id": gid, "name": name, "active": gid not in self.inactive}
                for gid, name in sorted(self.groups.items())]
        start = ((page or 1) - 1) * (per_page or 100)
        return ZammadResponse(success=True, data=rows[start:start + (per_page or 100)])

    async def list_roles(self, page: int | None = None, per_page: int | None = None,
                         expand: bool | None = None) -> ZammadResponse:
        self.role_reads.append(expand)
        if self.list_roles_status:
            return ZammadResponse(success=False, message="list_roles failed", status_code=self.list_roles_status)
        # Without expand Zammad sends permission_ids only, not the names.
        rows = [r if expand else {k: v for k, v in r.items() if k != "permissions"} for r in self.roles]
        start = ((page or 1) - 1) * (per_page or 100)
        return ZammadResponse(success=True, data=rows[start:start + (per_page or 100)], status_code=200)

    async def search_tickets(self, query: str, limit: int | None = None, offset: int | None = None) -> ZammadResponse:
        # ZammadDataSource.search_tickets turns these into page/per_page and refuses what can't be.
        if not 1 <= (limit or 50) <= 200 or (offset or 0) % (limit or 50):
            self.refused_searches.append((query, limit, offset))
            return ZammadResponse(success=False, message="search_tickets failed: invalid limit or offset")
        self.search_queries.append(query)
        if self.fail_search(query) or (offset or 0) == self.fail_search_at_offset:
            return ZammadResponse(success=False, message="search failed", status_code=500)
        if (offset or 0) + (limit or 50) > self.result_window:
            return ZammadResponse(success=False, message="search failed", status_code=400)
        hits = [self._public(t) for t in self._matching(query)]
        start = offset or 0
        return ZammadResponse(success=True, data=hits[start:start + (limit or 50)])

    async def count_tickets(self, query: str, ids: list[int] | None = None) -> ZammadResponse:
        self.count_calls.append((query, list(ids or [])))
        if self.fail_search(query):
            return ZammadResponse(success=False, message="count failed", status_code=500)
        if not self.supports_count:
            return ZammadResponse(success=True, data=None, status_code=200)
        wanted = None if ids is None else set(ids)
        total = sum(1 for t in self._matching(query) if wanted is None or t["id"] in wanted)
        return ZammadResponse(success=True, data={"total_count": total}, status_code=200)

    def _matching(self, query: str) -> list[dict[str, Any]]:
        """Indexed tickets a search query matches, newest updated_at first, then highest id."""
        group = int(re.search(r"group_id:(\d+)", query).group(1))
        id_range = re.search(r"\bid:\[(\d+) TO (\d+|\*)\]", query)
        # Elasticsearch range syntax: ``[`` and ``]`` are inclusive, ``}`` is exclusive.
        bounds = {
            (field_name, side): (datetime.fromisoformat(value.replace("Z", "+00:00")), bracket == "}")
            for field_name, side, value, bracket in (
                [(m.group(1), "after", m.group(2), "]")
                 for m in re.finditer(r"(\w+)_at:\[(\S+) TO \*\]", query)]
                + [(m.group(1), "before", m.group(2), m.group(3))
                   for m in re.finditer(r"(\w+)_at:\[\* TO ([^\s\]}]+)([\]}])", query)]
            )
        }

        def matches(ticket: dict[str, Any]) -> bool:
            for (field_name, side), (bound, exclusive) in bounds.items():
                value = datetime.fromisoformat(ticket[f"{field_name}_at"].replace("Z", "+00:00"))
                if side == "after" and value < bound:
                    return False
                if side == "before" and (value >= bound if exclusive else value > bound):
                    return False
            return True

        hits = [
            t for tid, t in self.tickets.items()
            if t["group_id"] == group and tid not in self.unindexed and matches(t)
            and (id_range is None or (int(id_range.group(1)) <= tid
                                      and (id_range.group(2) == "*" or tid <= int(id_range.group(2)))))
        ]
        # The sort search_tickets asks for: updated_at desc, id desc.
        return sorted(hits, key=lambda t: (t["updated_at"], t["id"]), reverse=True)

    async def get_ticket(self, id: int, expand: bool | None = None) -> ZammadResponse:  # noqa: A002 - mirrors the real signature
        self.ticket_reads.append(id)
        status = self.ticket_read_status.get(id)
        if status:
            return ZammadResponse(success=False, message="get_ticket failed", status_code=status)
        if id not in self.tickets:
            return ZammadResponse(
                success=False, data={"error": f"Couldn't find Ticket with 'id'={id}"},
                message="get_ticket failed", status_code=404,
            )
        return ZammadResponse(success=True, data=self._public(self.tickets[id]), status_code=200)

    async def list_ticket_articles(self, ticket_id: int) -> ZammadResponse:
        if ticket_id in self.fail_articles_for:
            return ZammadResponse(success=False, message="list_ticket_articles failed", status_code=500)
        if ticket_id in self.articles:
            return ZammadResponse(success=True, data=self.articles[ticket_id], status_code=200)
        count = self.tickets[ticket_id]["attachments"] if ticket_id in self.tickets else 0
        attachments = [
            {"id": n, "filename": f"file-{ticket_id}-{n}.txt", "size": 3,
             "preferences": {"Content-Type": "text/plain"}}
            for n in range(1, count + 1)
        ]
        return ZammadResponse(success=True, data=[{"id": 1, "sender": "Customer", "attachments": attachments}])

    async def list_links(self, link_object: str, link_object_value: int) -> ZammadResponse:
        return ZammadResponse(success=True, data={"links": [], "assets": {}})

    @staticmethod
    def _public(ticket: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in ticket.items() if k != "attachments"}


class FakeRecordsDb:
    """In-memory stand-in for ``DataSourceEntitiesProcessor`` and the graph behind it.

    While ``full_sync_seen`` is set, every node written or noted kept is noted in it,
    as the processor notes them for the full sync in progress, under external ids.
    """

    async def skips_permission_writes(self, connector_id: str | None) -> bool:
        return False  # licensed: the licence gate has its own tests

    def __init__(self, org_id: str = "org-1") -> None:
        self.org_id = org_id
        self.records: dict[str, Any] = {}  # external id -> record as written
        self.record_groups: dict[str, Any] = {}
        self.user_groups: set[str] = set()  # source group ids
        self.full_sync_seen: FullSyncSeen | None = None
        self.deleted: list[str] = []  # external ids, in delete order
        self.deleted_groups: list[str] = []  # external group ids, in delete order
        self.fail_delete_for: set[str] = set()
        self.group_page_reads: list[str] = []

    def external_ids(self) -> set[str]:
        return set(self.records)

    @staticmethod
    def _plain(record: Record) -> Record:
        return Record.model_validate(record.model_dump(include=set(Record.model_fields)))

    async def get_record_by_external_id(
        self, connector_id: str, external_record_id: str, *, raise_on_error: bool = False,
    ) -> Record | None:
        found = self.records.get(external_record_id)
        return None if found is None else self._plain(found)

    async def get_records_in_record_group(
        self, connector_id: str, external_group_id: str, limit: int, after_key: str | None = None,
        *, visibility: RecordVisibility = RecordVisibility.LIVE,
    ) -> list[Record]:
        """Keyset pages ordered by record id, as ``get_records_by_status`` returns them."""
        self.group_page_reads.append(external_group_id)
        if external_group_id not in self.record_groups:
            return []
        members = sorted(
            (
                r for r in self.records.values()
                if r.external_record_group_id == external_group_id and matches_visibility(r, visibility)
            ),
            key=lambda r: r.id,
        )
        if after_key is not None:
            members = [r for r in members if r.id > after_key]
        return [self._plain(r) for r in members[:limit]]

    def _note_seen(self, collection: str, external_id: str) -> None:
        if self.full_sync_seen is not None:
            self.full_sync_seen.add(collection, external_id)

    async def on_new_records(self, records_with_permissions: list[tuple[Any, list[Any]]]) -> None:
        for record, _ in records_with_permissions:
            existing = self.records.get(record.external_record_id)
            if existing is not None:
                record.id = existing.id
            self.records[record.external_record_id] = record.model_copy(deep=True)
            self._note_seen(CollectionNames.RECORDS.value, record.external_record_id)

    def note_kept_records(self, connector_id: str, record_ids: list[str], *, access_read: bool = False) -> None:
        for record in self.records.values():
            if record.id in record_ids:
                self._note_seen(CollectionNames.RECORDS.value, record.external_record_id)

    def note_kept_user_groups(self, connector_id: str, groups: list[Any], *, access_read: bool = False) -> None:
        for group in groups:
            self._note_seen(CollectionNames.GROUPS.value, group.source_user_group_id)

    async def note_kept_user_group(self, connector_id: str, external_group_id: str, *, access_read: bool = False) -> None:
        if external_group_id in self.user_groups:
            self._note_seen(CollectionNames.GROUPS.value, external_group_id)

    async def note_kept_record_group(self, connector_id: str, external_group_id: str) -> None:
        if external_group_id in self.record_groups:
            self._note_seen(CollectionNames.RECORD_GROUPS.value, external_group_id)

    def stored_nodes(self) -> dict[str, dict[str, str]]:
        """collection -> {node id as noted: name in tests} for every node held now."""
        return {
            CollectionNames.RECORDS.value: {ext: f"record:{ext}" for ext in self.records},
            CollectionNames.RECORD_GROUPS.value: {ext: f"recordGroup:{ext}" for ext in self.record_groups},
            CollectionNames.GROUPS.value: {gid: f"userGroup:{gid}" for gid in self.user_groups},
        }

    async def on_record_deleted(self, record_id: str) -> None:
        record = next((r for r in self.records.values() if r.id == record_id), None)
        if record is None:
            return
        if record.external_record_id in self.fail_delete_for:
            raise RuntimeError(f"delete failed for {record.external_record_id}")
        del self.records[record.external_record_id]
        self.deleted.append(record.external_record_id)

    async def get_records_by_record_type(self, connector_id: str, record_type: RecordType | str) -> list[Record]:
        wanted = record_type.value if isinstance(record_type, RecordType) else record_type
        return [self._plain(r) for r in self.records.values() if r.record_type.value == wanted]

    async def get_records_by_parent(
        self, connector_id: str, parent_external_record_id: str, record_type: str | None = None,
        *, visibility: RecordVisibility = RecordVisibility.LIVE,
    ) -> list[Record]:
        return [
            self._plain(r) for r in self.records.values()
            if r.parent_external_record_id == parent_external_record_id and matches_visibility(r, visibility)
            and (record_type is None or r.record_type.value == record_type)
        ]

    async def on_new_record_groups(self, groups: list[tuple[Any, list[Any]]]) -> None:
        for group, _ in groups:
            self.record_groups.setdefault(group.external_group_id, group)
            self._note_seen(CollectionNames.RECORD_GROUPS.value, group.external_group_id)

    async def on_record_group_deleted(
        self, external_group_id: str, connector_id: str, *, trash_live_records: bool = False,
    ) -> bool:
        """The group and every record still in it go, as the processor deletes them."""
        self.record_groups.pop(external_group_id, None)
        for external_id, record in list(self.records.items()):
            if record.external_record_group_id == external_group_id:
                del self.records[external_id]
                self.deleted.append(external_id)
        self.deleted_groups.append(external_group_id)
        return True

    async def on_new_user_groups(self, user_groups: list[Any]) -> None:
        for group, _ in user_groups:
            self.user_groups.add(group.source_user_group_id)
            self._note_seen(CollectionNames.GROUPS.value, group.source_user_group_id)

    async def on_new_app_users(self, users: list[Any]) -> None:
        return None

    async def on_new_app_roles(self, roles: list[Any]) -> None:
        return None


async def run_full_sync(
    connector: Any, db: FakeRecordsDb, clear_sync_points: Callable[[], None],  # noqa: ANN401
) -> tuple[bool, set[str]]:
    """A full sync as ``run_sync_task`` runs one, from the sync points' deletion to the unlink.

    The run fails when ``run_sync`` raises ``ZammadSyncIncompleteError``, and then nothing is unlinked. After a
    run that returned, the runner unlinks every node held that the run did not
    note (``_unlink_what_full_sync_missed``). Returns whether no further full sync
    is owed, and the names of the nodes unlinked.
    """
    clear_sync_points()
    sync_runner._INCOMPLETE_FULL_SYNC_RETRYING.discard(connector.connector_id)
    db.full_sync_seen = seen = FullSyncSeen()
    try:
        await connector.run_sync()
    except ZammadSyncIncompleteError:
        return False, set()
    finally:
        db.full_sync_seen = None
    unlinked: set[str] = set()

    async def unlink(_connector_id: str, seen_by_collection: dict[str, set[str]], **_: object) -> tuple[int, bool]:
        for collection, names in db.stored_nodes().items():
            noted = seen_by_collection.get(collection) or set()
            unlinked.update(name for node_id, name in names.items() if node_id not in noted)
        return len(unlinked), True

    graph = AsyncMock()
    graph.unlink_nodes_missed_by_full_sync = AsyncMock(side_effect=unlink)
    done = await sync_runner._unlink_what_full_sync_missed(
        connector, connector.connector_id, graph, logging.getLogger("test.zammad.full_sync"), seen,
    )
    return done, unlinked


def _neo4j_property(value: object) -> bool:
    primitive = (str, int, float, bool)
    if isinstance(value, list):
        return all(isinstance(v, primitive) for v in value) and len({type(v) for v in value}) <= 1
    return value is None or isinstance(value, primitive)


class FakeStore:
    """Sync points behind ``DataStoreProvider.transaction()``, refusing what Neo4j refuses."""

    def __init__(self) -> None:
        self.sync_points: dict[str, dict[str, Any]] = {}

    async def get_sync_point(self, key: str, raise_on_error: bool = False) -> dict[str, Any] | None:
        return self.sync_points.get(key)

    async def update_sync_point(self, key: str, data: dict[str, Any]) -> None:
        for name, value in data.items():
            if not _neo4j_property(value):
                raise TypeError(f"Neo4j cannot store {name!r} as a property: {value!r}")
        self.sync_points.setdefault(key, {}).update(data)

    def clear(self) -> None:
        """What saving new filters does: ``delete_sync_points_by_connector_id``."""
        self.sync_points.clear()

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[FakeStore]:
        yield self


class FakeConfigService:
    def __init__(self) -> None:
        self.sync_filters: dict[str, Any] = {}

    async def get_config(self, path: str, *args: object, **kwargs: object) -> dict[str, Any]:
        return {
            "auth": {"authType": "API_TOKEN", "baseUrl": "https://zammad.test", "token": "t"},
            "filters": {"sync": {"values": self.sync_filters}, "indexing": {"values": {}}},
        }


class FakeZammadPeople:
    """Users, groups and roles behind Zammad's REST API, with the failures it can answer with.

    A user's ``group_ids`` maps a group id to its access levels, as Zammad sends it,
    and a role carries its permission names under ``expand=true`` only, as Zammad does.
    """

    def __init__(self, groups: dict[int, str]) -> None:
        self.users: dict[int, dict[str, Any]] = {}
        self.groups: dict[int, dict[str, Any]] = {
            gid: {"id": gid, "name": name, "active": True} for gid, name in groups.items()
        }
        self.roles: dict[int, dict[str, Any]] = {AGENT_ROLE_ID: agent_role()}
        # page number -> HTTP status answered instead of that page of users
        self.users_page_status: dict[int, int] = {}
        self.users_page_unanswered: set[int] = set()
        # pages answered 200 with no body
        self.users_page_bodyless: set[int] = set()
        # page number -> HTTP status answered instead of that page of roles
        self.roles_page_status: dict[int, int] = {}
        self.roles_page_unanswered: set[int] = set()
        # path -> HTTP status answered instead of whatever the path has (any page)
        self.path_status: dict[str, int] = {}
        # False: answers /roles as if expand were not asked (permission_ids only), as an old Zammad might.
        self.honours_expand = True
        self.calls: list[tuple[str, dict[str, str]]] = []
        # The token's own user, and whether the token may list everyone (ticket.agent or admin.user)
        # or, per UserPolicy::Scope, only its own record.
        # Not one of the agents a test adds, unless the test says so.
        self.me = 900
        self.lists_everyone = True
        # user id -> HTTP status answered instead of GET /users/{id}
        self.user_read_status: dict[int, int] = {}
        # user ids whose GET /users/{id} is answered 200 with no body
        self.user_read_bodyless: set[int] = set()

    def add_user(self, user_id: int, groups: tuple[int, ...] = (1,), roles: tuple[int, ...] = (AGENT_ROLE_ID,),
                 access: tuple[str, ...] = ("full",), *, active: bool = True) -> None:
        self.users[user_id] = {
            "id": user_id, "email": f"u{user_id}@example.com", "firstname": "User", "lastname": str(user_id),
            "active": active, "role_ids": list(roles),
            "group_ids": {str(group): list(access) for group in groups},
        }

    def remove_user(self, user_id: int) -> None:
        del self.users[user_id]

    def set_access(self, user_id: int, group: int, access: tuple[str, ...]) -> None:
        """The user's own access row to the group; an empty one removes the row."""
        rows = self.users[user_id]["group_ids"]
        if access:
            rows[str(group)] = list(access)
        else:
            rows.pop(str(group), None)

    def members_of(self, group: int) -> set[int]:
        """Users with any direct access row to the group: what ``GET /groups/{id}`` lists as ``user_ids``."""
        return {uid for uid, user in self.users.items() if str(group) in user["group_ids"]}

    async def execute(self, request: HTTPRequest) -> FakeHttpResponse:
        path = urlparse(request.url).path
        params = dict(request.query_params or {})
        self.calls.append((path, params))
        page, per_page = int(params.get("page", 1)), int(params.get("per_page", 100))
        if path in self.path_status:
            return FakeHttpResponse(self.path_status[path], {"error": "not now"})
        if path == "/api/v1/users/me":
            return FakeHttpResponse(200, self.users.get(self.me) or {"id": self.me, "email": "admin@example.com"})
        if path == "/api/v1/users":
            if page in self.users_page_unanswered:
                raise ConnectionError("connection reset by peer")
            if page in self.users_page_status:
                return FakeHttpResponse(self.users_page_status[page], {"error": "not now"})
            if page in self.users_page_bodyless:
                return FakeHttpResponse(200, None)
            rows = [self.users[uid] for uid in sorted(self.users) if self.lists_everyone or uid == self.me]
            return FakeHttpResponse(200, rows[(page - 1) * per_page:page * per_page])
        if user_id := re.fullmatch(r"/api/v1/users/(\d+)", path):
            uid = int(user_id.group(1))
            if uid in self.user_read_status:
                return FakeHttpResponse(self.user_read_status[uid], {"error": "not now"})
            if uid in self.user_read_bodyless:
                return FakeHttpResponse(200, None)
            if uid not in self.users:
                return FakeHttpResponse(404, {"error": f"Couldn't find User with 'id'={uid}"})
            return FakeHttpResponse(200, self.users[uid])
        if path == "/api/v1/groups":
            rows = [dict(self.groups[gid]) for gid in sorted(self.groups)]
            return FakeHttpResponse(200, rows[(page - 1) * per_page:page * per_page])
        if path == "/api/v1/roles":
            if page in self.roles_page_unanswered:
                raise ConnectionError("connection reset by peer")
            if page in self.roles_page_status:
                return FakeHttpResponse(self.roles_page_status[page], {"error": "not now"})
            expand = params.get("expand") == "true" and self.honours_expand
            rows = [
                dict(role) if expand else {k: v for k, v in role.items() if k != "permissions"}
                for _, role in sorted(self.roles.items())
            ]
            return FakeHttpResponse(200, rows[(page - 1) * per_page:page * per_page])
        return FakeHttpResponse(404, {"error": f"no route {path}"})

    def group_detail_reads(self) -> list[str]:
        return [path for path, _ in self.calls if re.fullmatch(r"/api/v1/groups/\d+", path)]


class FakeDirectory:
    """Groups and roles as the processor stores them: each write replaces the members."""

    async def skips_permission_writes(self, connector_id: str | None) -> bool:
        return False  # licensed: the licence gate has its own tests

    def __init__(self) -> None:
        self.org_id = "org-1"
        self.group_members: dict[str, set[str]] = {}
        self.role_members: dict[str, set[str]] = {}
        self.record_groups: dict[str, Any] = {}
        self.group_writes = 0
        self.role_writes = 0
        # source user id -> email: the user-app links a written user gets and a withdrawal removes
        self.links: dict[str, str] = {}
        self.withdrawals: list[tuple[set[str], bool]] = []
        self.fail_link_read = False

    async def on_new_app_users(self, users: list[Any]) -> None:
        for user in users:
            self.links[user.source_user_id] = user.email.lower()

    async def get_app_user_links(self, connector_id: str) -> list[SimpleNamespace]:
        if self.fail_link_read:
            raise RuntimeError("graph unavailable")
        return [SimpleNamespace(id=f"user-{sid}", source_user_id=sid) for sid in sorted(self.links)]

    async def withdraw_app_user_access(self, connector_id: str, users: list[Any], *, drop_grants: bool = False) -> None:
        ids = {u.source_user_id for u in users}
        self.withdrawals.append((ids, drop_grants))
        for sid in ids:
            self.links.pop(sid, None)

    async def on_new_user_groups(self, user_groups: list[tuple[Any, list[Any]]]) -> None:
        self.group_writes += 1
        for group, members in user_groups:
            self.group_members[group.source_user_group_id] = {m.email for m in members}

    async def on_new_app_roles(self, roles: list[tuple[Any, list[Any]]]) -> None:
        self.role_writes += 1
        for role, members in roles:
            self.role_members[role.source_role_id] = {m.email for m in members}

    async def on_new_record_groups(self, record_groups: list[tuple[Any, list[Any]]]) -> None:
        for group, _ in record_groups:
            self.record_groups[group.external_group_id] = group
