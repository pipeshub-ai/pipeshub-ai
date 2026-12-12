"""A small simulated GitLab project and PipesHub store for the deleted-item check's unit tests.

``World`` is GitLab for one project: items that are visible, deleted or hidden; the REST list, the single-item GET
and the three GraphQL reads of ``GitLabDataSource``, with GitLab's quirks the check relies on (no ``X-Total`` above
a cap, GraphQL times in whole seconds, opaque keyset cursors that survive deletions, iid filters). ``Harness``
joins it to the real ``DeletedWorkItems``, the real ``DeletionStateStore`` over a compare-and-set sync point, a
clock that advances only when something sleeps or a call has a latency, and a stored side that behaves like the
graph (trash, restore, get by key).
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

from app.connectors.core.base.connector.failure_notices import SyncRunState
from app.connectors.sources.gitlab import deleted_work_items as dwi
from app.connectors.sources.gitlab.deleted_work_items import ISSUES, DeletedWorkItems
from app.connectors.sources.gitlab.runtime import _CALL_POLICY
from app.sources.client.gitlab.gitlab import GitLabResponse
from app.sources.external.gitlab.gitlab_data_source import (
    WorkItemCount,
    WorkItemPage,
    WorkItemRow,
)

PROJECT = 42
T0 = 1_800_000_000_000          # "now" of a fresh clock, epoch ms
DAY = 86_400_000
HOUR = 3_600_000
OLD = T0 - 30 * DAY             # a stored item nobody changed lately


class FakeClock(dwi.Clock):
    def __init__(self, now_ms: int = T0) -> None:
        self.t = now_ms / 1000.0
        self.slept: list[float] = []

    def now_ms(self) -> int:
        return int(self.t * 1000)

    def monotonic(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.t += seconds

    def advance(self, seconds: float) -> None:
        self.t += seconds


def iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse(value: Any) -> int:  # noqa: ANN401
    dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return int((dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp() * 1000)


@dataclass
class Item:
    iid: int
    created: int = OLD
    updated: int = OLD
    notes: int = 0
    author_state: str = "active"
    deleted: bool = False
    hidden: bool = False
    visible_from: int = 0        # a lagging replica shows the item only from this time (epoch ms)

    @property
    def visible(self) -> bool:
        return not (self.deleted or self.hidden)


def ok(data: Any = None) -> GitLabResponse:  # noqa: ANN401
    return GitLabResponse(success=True, data=data)


def fail(status: int | None = 500, error: str = "boom", retry_after: float | None = None) -> GitLabResponse:
    return GitLabResponse(success=False, error=error, status_code=status, retry_after=retry_after)


class World:
    """GitLab, for one project. ``faults`` queues a response per method name to return instead of the real answer."""

    def __init__(self, clock: FakeClock, kind: dwi.WorkItemKind = ISSUES) -> None:
        self.clock = clock
        self.kind = kind
        self.items: dict[int, Item] = {}
        self.x_total_cap = 10_000
        self.faults: dict[str, list[Any]] = {}
        self.poison: dict[int, str] = {}        # iid -> "node" | "field"
        self.project_gone = False
        self.latency: dict[str, float] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.get_404_text = "404 Not Found"
        self.fault_when: list[Any] = []         # callables (name, kwargs) -> response | None
        self.count_override: int | None = None  # what the count says, whatever is visible
        self.count_extra = 0                    # items the count includes that no list shows (other types)
        self.times: list[float] = []            # the clock at each call

    # -- building
    def add(self, *iids: int, **fields: Any) -> None:  # noqa: ANN401
        for iid in iids:
            self.items[iid] = Item(iid, **fields)

    def delete(self, *iids: int) -> None:
        for iid in iids:
            self.items[iid].deleted = True

    def hide(self, *iids: int) -> None:
        for iid in iids:
            self.items[iid].hidden = True

    def show(self, *iids: int) -> None:
        for iid in iids:
            self.items[iid].hidden = False

    def _shown(self, item: Item) -> bool:
        return item.visible and self.clock.now_ms() >= item.visible_from

    def visible(self) -> list[Item]:
        return sorted((i for i in self.items.values() if self._shown(i)), key=lambda i: (i.created, i.iid))

    def n_calls(self, name: str) -> int:
        return sum(1 for n, _ in self.calls if n == name)

    # -- plumbing
    def _enter(self, name: str, **kw: Any) -> GitLabResponse | None:  # noqa: ANN401
        self.calls.append((name, kw))
        self.times.append(self.clock.monotonic())
        self.clock.advance(self.latency.get(name, 0.0))
        for rule in self.fault_when:
            hit = rule(name, kw)
            if hit is not None:
                return hit
        queue = self.faults.get(name)
        if queue:
            nxt = queue.pop(0)
            if nxt is not None:
                return nxt
        if self.project_gone and name != "count_work_items":
            return fail(404, "404 Project Not Found")
        return None

    @staticmethod
    def _bounds(items: list[Item], kw: dict[str, Any]) -> list[Item]:
        for key, attr, ge in (("created_after", "created", True), ("created_before", "created", False),
                              ("updated_after", "updated", True), ("updated_before", "updated", False)):
            if kw.get(key) is not None:
                bound = parse(kw[key])
                items = [i for i in items if (getattr(i, attr) >= bound if ge else getattr(i, attr) <= bound)]
        return items

    @staticmethod
    def _obj(item: Item) -> SimpleNamespace:
        return SimpleNamespace(iid=item.iid, id=item.iid, created_at=iso(item.created), updated_at=iso(item.updated),
                               user_notes_count=item.notes, author={"state": item.author_state})

    # -- REST (synchronous, like python-gitlab through the data source)
    def _list(self, name: str, **kw: Any) -> GitLabResponse:  # noqa: ANN401
        fault = self._enter(name, **kw)
        if fault is not None:
            return fault
        items = self.visible() if kw.get("order_by") == "created_at" or kw.get("order_by") is None else sorted(
            self.visible(), key=lambda i: (i.updated, i.iid))
        if kw.get("iids") is not None:
            wanted = set(kw["iids"])
            items = [i for i in items if i.iid in wanted]
        items = self._bounds(items, kw)
        if kw.get("sort") == "desc":
            items = items[::-1]
        if kw.get("iterator"):
            total = len(items) + self.count_extra if len(items) <= self.x_total_cap else None
            if self.count_override is not None and total is not None:
                total = self.count_override
            return ok(SimpleNamespace(total=total, per_page=kw.get("per_page"), next_page=None, items=items))
        return ok([self._obj(i) for i in items[: kw.get("per_page") or 100]])

    def list_issues(self, project_id: int, **kw: Any) -> GitLabResponse:  # noqa: ANN401
        return self._list("list_issues", project_id=project_id, **kw)

    def list_merge_requests(self, project_id: int, **kw: Any) -> GitLabResponse:  # noqa: ANN401
        return self._list("list_merge_requests", project_id=project_id, **kw)

    def _get(self, name: str, project_id: int, iid: int) -> GitLabResponse:
        fault = self._enter(name, project_id=project_id, iid=iid)
        if fault is not None:
            return fault
        item = self.items.get(iid)
        if item is None or not self._shown(item):
            return fail(404, self.get_404_text)
        return ok(self._obj(item))

    def get_issue(self, project_id: int, issue_iid: int) -> GitLabResponse:
        return self._get("get_issue", project_id, issue_iid)

    def get_merge_request(self, project_id: int, mr_iid: int) -> GitLabResponse:
        return self._get("get_merge_request", project_id, mr_iid)

    # -- GraphQL (asynchronous)
    @staticmethod
    def _row(item: Item, minimal: bool = False) -> WorkItemRow:
        return WorkItemRow(
            iid=item.iid, created_ms=item.created // 1000 * 1000, updated_ms=item.updated // 1000 * 1000,
            notes_count=0 if minimal else item.notes, author_state=None if minimal else item.author_state,
            full=not minimal)

    async def work_item_rows(self, project_id: int, kind: str, iids: list[int]) -> GitLabResponse:
        fault = self._enter("work_item_rows", project_id=project_id, iids=list(iids))
        if fault is not None:
            return fault
        wanted = set(iids)
        rows = [self._row(i) for i in sorted(self.visible(), key=lambda i: i.iid) if i.iid in wanted][:100]
        return ok(WorkItemPage(rows=rows, end_cursor=None, has_next=False, remaining=None))

    async def work_item_page(self, project_id: int, kind: str, after: str | None = None, *, first: int = 100,
                             minimal: bool = False, **kw: Any) -> GitLabResponse:  # noqa: ANN401
        fault = self._enter("work_item_page", project_id=project_id, after=after, first=first, minimal=minimal, **kw)
        if fault is not None:
            return fault
        ordered = self._bounds(self.visible(), kw)
        if after:
            last = json.loads(base64.urlsafe_b64decode(after.encode()))
            ordered = [i for i in ordered if (i.created, i.iid) > (last["k"], last["id"])]
        chunk = ordered[:first]
        for item in chunk:
            mode = self.poison.get(item.iid)
            if mode == "node" or (mode == "field" and not minimal):
                return fail(None, "GraphQL errors: internal error")
        end = base64.urlsafe_b64encode(json.dumps({"k": chunk[-1].created, "id": chunk[-1].iid}).encode()).decode() if chunk else None
        return ok(WorkItemPage(rows=[self._row(i, minimal) for i in chunk], end_cursor=end,
                               has_next=len(ordered) > first, remaining=None))

    async def count_work_items(self, project_id: int, kind: str, created_after: Any = None, created_before: Any = None) -> GitLabResponse:  # noqa: ANN401
        fault = self._enter("count_work_items", project_id=project_id)
        if fault is not None:
            return fault
        items = self._bounds(self.visible(), {"created_after": created_after, "created_before": created_before})
        count = len(items) + self.count_extra if self.count_override is None else self.count_override
        return ok(WorkItemCount(count=count, remaining=None))


class FakeSyncPoint:
    """The connector's ``record_sync_point`` with the real compare-and-set semantics."""

    def __init__(self) -> None:
        self.docs: dict[str, dict[str, Any]] = {}
        self.writes = 0
        self.raise_on_if: list[BaseException] = []

    async def read_sync_point(self, key: str) -> dict[str, Any]:
        return dict(self.docs.get(key) or {})

    async def update_sync_point(self, key: str, data: dict[str, Any]) -> None:
        self.writes += 1
        doc = {**self.docs.get(key, {}), **{k: v for k, v in data.items() if v is not None}}
        for k, v in data.items():
            if v is None:
                doc.pop(k, None)
        self.docs[key] = doc

    async def update_sync_point_if(self, key: str, expected: dict[str, Any], data: dict[str, Any]) -> bool:
        if self.raise_on_if:
            raise self.raise_on_if.pop(0)
        if key not in self.docs or any(self.docs[key].get(k) != v for k, v in expected.items()):
            return False
        await self.update_sync_point(key, data)
        return True

    async def delete_sync_point(self, key: str) -> None:
        self.docs.pop(key, None)

    def state(self) -> dict[str, Any]:
        doc = next(iter(self.docs.values()), None)
        return json.loads(doc["s"]) if doc else {}


class Store:
    """What PipesHub stores: rows by iid, as the graph answers them."""

    def __init__(self) -> None:
        self.rows: dict[int, dict[str, Any]] = {}
        self.removed: list[int] = []
        self.fail_reads = 0
        self.reads = 0
        self.soft_delete = True

    def put(self, iid: int, created: int = OLD, modified: int = OLD, **extra: Any) -> None:  # noqa: ANN401
        self.rows[iid] = {"_key": f"rec-{iid}", "externalRecordId": f"ext-{iid}",
                          "webUrl": f"https://gitlab.com/acme/web/-/issues/{iid}", "isDeleted": False,
                          "sourceCreatedAtTimestamp": created, "sourceLastModifiedTimestamp": modified, **extra}

    def live(self) -> set[int]:
        return {i for i, r in self.rows.items() if not r["isDeleted"]}


class Harness:
    def __init__(self, kind: dwi.WorkItemKind = ISSUES, clock: FakeClock | None = None, account: str = "7") -> None:
        if clock is None:
            dwi._PACERS.clear()      # a private clock starts with no pace owed; harnesses sharing one clock share a pace
        self.clock = clock or FakeClock()
        self.world = World(self.clock, kind)
        self.store = Store()
        self.sp = FakeSyncPoint()
        self.problems: list[str] = []
        self.timeouts: list[Any] = []
        self.policies: list[Any] = []               # the call policy each call ran under
        self.rows_seen: list[tuple[str, list[WorkItemRow]]] = []
        self.ingested: list[list[int]] = []
        self.ingest_ok = True
        c = MagicMock()
        c.logger = logging.getLogger("deletion-test")
        c.connector_id = "gitlab-conn-1"
        c._gitlab_base_url = "https://gitlab.example.com"
        c._token_account_id = account
        c.rate = None
        c.run_state = SyncRunState()
        c.data_source = self.world
        c.record_sync_point = self.sp
        c.note_sync_problem = self.problems.append
        c.runtime = SimpleNamespace(ds_call=self._ds_call, ds_call_async=self._ds_call_async)
        c.data_store_provider = SimpleNamespace(transaction=self._transaction)
        c.data_entities_processor = SimpleNamespace(
            on_record_deleted=self._on_record_deleted, get_records_by_parent=self._children)
        self.c = c
        self.items = DeletedWorkItems(c, kind, clock=self.clock)

    # -- runtime
    def _flag(self, res: GitLabResponse, flag: bool) -> GitLabResponse:
        if flag and res.status_code == 429:
            self.c.run_state.rate_limited = True
        return res

    async def _ds_call(self, method: Any, *a: Any, _gitlab_timeout: Any = None, _flag_rate_limit: bool = True, **kw: Any) -> GitLabResponse:  # noqa: ANN401
        self.timeouts.append(_gitlab_timeout)
        self.policies.append(_CALL_POLICY.get())
        return self._flag(method(*a, **kw), _flag_rate_limit)

    async def _ds_call_async(self, method: Any, *a: Any, _gitlab_timeout: Any = None, _flag_rate_limit: bool = True, **kw: Any) -> GitLabResponse:  # noqa: ANN401
        self.timeouts.append(_gitlab_timeout)
        self.policies.append(_CALL_POLICY.get())
        res = method(*a, **kw)
        return self._flag(await res if inspect.isawaitable(res) else res, _flag_rate_limit)

    # -- the stored side
    def _transaction(self) -> Any:  # noqa: ANN401
        outer = self

        class _Tx:
            async def __aenter__(self_inner) -> Any:  # noqa: ANN401
                return outer

            async def __aexit__(self_inner, *exc: object) -> None:
                return None

        return _Tx()

    async def get_nodes_by_filters(self, collection: str, filters: dict[str, Any], return_fields: Any = None, *, raise_on_error: bool = False) -> list[dict[str, Any]]:  # noqa: ANN401
        await asyncio.sleep(0)                   # a real read yields: concurrent checks interleave here
        suffix = filters["externalGroupId"].removeprefix(str(PROJECT))
        if suffix != self.items.kind.group_suffixes[0]:
            return []
        self.store.reads += 1                    # one read of the project's items, whatever its group suffixes
        if self.store.fail_reads:
            self.store.fail_reads -= 1
            raise RuntimeError("graph unavailable")
        return [dict(r) for r in self.store.rows.values()]

    async def get_record_by_key(self, key: str, *, raise_on_error: bool = False) -> dict[str, Any] | None:
        return next((dict(r) for r in self.store.rows.values() if r["_key"] == key), None)

    async def _on_record_deleted(self, record_id: str) -> bool:
        for iid, row in self.store.rows.items():
            if row["_key"] == record_id:
                self.store.removed.append(iid)
                if self.store.soft_delete:
                    row.update(isDeleted=True, deleteSource="CONNECTOR")
                else:
                    del self.store.rows[iid]
                return True
        return False

    async def _children(self, connector_id: str, external_id: str) -> list[Any]:
        return []

    # -- driving
    def sync_all(self, *, now_modified: int | None = None) -> None:
        """What the listing does: every visible item is stored (restoring a trashed one)."""
        for item in self.world.visible():
            row = self.store.rows.get(item.iid)
            if row is not None and row["isDeleted"] and row.get("deleteSource") == "USER":
                continue
            self.store.put(item.iid, item.created // 1000 * 1000, (now_modified or item.updated) // 1000 * 1000)

    async def ingest(self, items: list[Any]) -> bool:
        self.ingested.append([int(i.iid) for i in items])
        if not self.ingest_ok:
            return False
        updates = []
        for i in items:
            row = self.store.rows.get(int(i.iid))
            if row is not None and row["isDeleted"] and row.get("deleteSource") == "USER":
                continue
            self.store.put(int(i.iid), parse(i.created_at) // 1000 * 1000, parse(i.updated_at) // 1000 * 1000)
            updates.append(SimpleNamespace(record=SimpleNamespace(
                record_type=self.items.kind.record_type, weburl=self.store.rows[int(i.iid)]["webUrl"],
                id=self.store.rows[int(i.iid)]["_key"], source_created_at=parse(i.created_at) // 1000 * 1000,
                source_updated_at=parse(i.updated_at) // 1000 * 1000)))
        self.items.note_stored(PROJECT, updates)
        return True

    async def on_rows(self, kind: str, rows: list[WorkItemRow]) -> None:
        self.rows_seen.append((kind, list(rows)))

    async def run(self, *, created: tuple[datetime | None, datetime | None] = (None, None),
                  modified: tuple[datetime | None, datetime | None] = (None, None), listed: Any = ()) -> None:  # noqa: ANN401
        await self.items.reconcile(
            PROJECT, created_after=created[0], created_before=created[1], modified_after=modified[0],
            modified_before=modified[1], ingest=self.ingest, on_rows=self.on_rows, listed=listed)

    async def run_confirmed(self, **kw: Any) -> None:  # noqa: ANN401
        """A run, then another 15 minutes later: an item needs a 404 in each to be removed."""
        await self.run(**kw)
        self.clock.advance(dwi.DELETION_LAG_S)
        await self.run(**kw)

    async def run_hours(self, runs: int, hours: float = 1.0, **kw: Any) -> None:  # noqa: ANN401
        for _ in range(runs):
            await self.run(**kw)
            self.clock.advance(hours * 3600)

    def state(self) -> dict[str, Any]:
        return self.sp.state()

    def edit_state(self, **changes: Any) -> None:  # noqa: ANN401
        """Another run (or an older build) left these fields in the state."""
        key = self.items._key(PROJECT)
        from app.connectors.sources.gitlab.deletion_state import default_state

        s = {**(self.sp.state() or {**default_state(), "v2_at": self.clock.now_ms()}), **changes}
        doc = self.sp.docs.get(key) or {"v": 2, "rev": 1}
        self.sp.docs[key] = {**doc, "s": json.dumps(s, separators=(",", ":"))}
