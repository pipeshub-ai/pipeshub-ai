"""A dashboard answered as the service answers it, over a reference world held in memory: the viewer made from a request,
the limits in a store two instances share, the clock the test's own."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
from functools import partial
from typing import TYPE_CHECKING, Any

from app.config.constants.service import config_node_constants
from app.modules.dashboards import availability
from app.modules.dashboards.contract import Definition, check_draft
from app.modules.dashboards.evaluator import Asked, answer
from app.modules.dashboards.limits import Limits
from app.modules.dashboards.source import RecordsSource
from app.modules.dashboards.viewer import Viewer
from app.modules.demo_data import access as demo
from app.services.distributed.interface import IDistributedLeaseManager
from app.services.graph_db.common.utils import PermittedEntityRows
from app.services.graph_db.interface.graph_db_provider import AccessCheck
from app.utils import clock
from tests.support.in_memory_config import InMemoryConfigService
from tests.support.loop_clock import virtual_loop_time
from tests.unit.modules.dashboards.stand_in import _whose
from tests.unit.modules.retrieval.record_query_reference import tiles as t
from tests.unit.modules.retrieval.record_query_reference import world as w
from tests.unit.modules.retrieval.record_query_reference.memory_store import (
    APP_NAMES,
    GrantsProvider,
    row,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    import pytest

    from app.services.graph_db.common.record_query_rows import RecordCandidates

SETTINGS = "/services/platform/settings"
FOLDERS = {"apps": [], "recordGroups": ["c-team"], "records": []}


def _app_of(container: str) -> str:
    return w.CONTAINER_APPS.get(container, w.RECORD_LEVEL_APP)


class Leases(IDistributedLeaseManager):
    """The shared store of the limits: several ``Limits`` over one of these are several instances of the service."""

    def __init__(self) -> None:
        self.held: dict[str, dict[str, float]] = {}
        self.down = False

    async def initialize(self) -> None: ...
    async def cleanup(self) -> None: ...

    def live(self, pool: str) -> dict[str, float]:
        kept = {o: at for o, at in self.held.get(pool, {}).items() if at > clock.now_ms()}
        self.held[pool] = kept
        return kept

    def places(self, kind: str) -> int:
        return sum(len(self.live(pool)) for pool in list(self.held) if pool.startswith(f"dashboards:{kind}:"))

    async def try_acquire(self, pool: str, owner: str, limit: int, lease_seconds: float) -> bool:
        await asyncio.sleep(0)
        if self.down:
            raise ConnectionError("the shared store is down")
        held = self.live(pool)
        if owner not in held and len(held) >= limit:
            return False
        held[owner] = clock.now_ms() + lease_seconds * 1000
        return True

    async def renew(self, pool: str, owner: str, lease_seconds: float) -> bool:
        return (await self.renew_many([(pool, owner)], lease_seconds))[pool, owner]

    async def renew_many(self, leases: Sequence[tuple[str, str]], lease_seconds: float) -> dict[tuple[str, str], bool]:
        await asyncio.sleep(0)
        out = {}
        for pool, owner in leases:
            held = self.live(pool)
            if out.setdefault((pool, owner), owner in held):
                held[owner] = clock.now_ms() + lease_seconds * 1000
        return out

    async def release(self, pool: str, owner: str) -> None:
        self.held.get(pool, {}).pop(owner, None)


class Store(GrantsProvider):
    """The world's store with what a request reads beside the record query. ``slow`` seconds pass in a scan, and
    ``fail`` names a step that does not answer (``GrantsProvider``)."""

    def __init__(self, records: list[w.Record], *, fail: str | None = None, slow: Callable[[Any], float] | None = None) -> None:
        super().__init__(records, fail=fail)
        self.slow = slow
        self.served = True
        self.pushed: list[Any] = []

    def serves(self, method: str) -> bool:
        return self.served

    async def get_record_query_candidates(self, org_id: str, **kw: Any) -> RecordCandidates:  # noqa: ANN401
        self.pushed.append(kw["pushdown"])
        if self.slow is not None:
            await asyncio.sleep(self.slow(kw["pushdown"]))
        return await super().get_record_query_candidates(org_id, **kw)

    async def get_entity_access_context(self, *args: Any, **kw: Any) -> dict[str, Any]:  # noqa: ANN401
        """As the stores give it: the containers of an app that opens as a whole are not listed among the person's own."""
        found = await super().get_entity_access_context(*args, **kw)
        return {**found, "record_group_ids": [g for g in found["record_group_ids"] if g not in w.CONTAINER_APPS]}

    async def check_access(self, user_key: str, org_id: str, *, node_ids: Any, access: Any, scopes: Any = (), **kw: Any) -> AccessCheck:  # noqa: ANN401
        """Of containers too, which the reference's store is never asked about."""
        ids = list(node_ids)
        found = {*(await super().check_access(user_key, org_id, node_ids=ids, access=access, **kw)).node_ids}
        found |= {i for i in ids if i in w.CONTAINERS and (
            w.CONTAINER_APPS[i] in access["apps"] if i in w.CONTAINER_APPS else self._groups[i] & access["grantees"])}
        inside = frozenset(i for i in found if all(s.admits(self._place(i)) for s in scopes))
        return AccessCheck(node_ids=frozenset(found), node_ids_in_scope=inside)

    def _place(self, node: str) -> dict[str, Any]:
        if (record := self.records.get(node)) is not None:
            return {"id": node, "connectorId": record.app, "groupIds": [record.container]}
        return {"id": node, "connectorId": _app_of(node), "groupIds": []}

    async def get_org_apps(self, org_id: str, *, app_type: str | None = None, **_: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        self._maybe_fail("apps")
        apps = [{"id": i, "_key": i, "name": name, "type": demo.DEMO_CONNECTOR_TYPE if i == w.DEMO_APP else "TRACKER"}
                for i, name in APP_NAMES.items()]
        return [a for a in apps if app_type in (None, a["type"])]

    async def get_records_by_status(self, *_: Any, **__: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        return [{"id": "one"}]

    async def get_nodes_by_field_in(
        self, collection: str, field_name: str, field_values: list[str], **_: Any,  # noqa: ANN401
    ) -> list[dict[str, Any]]:
        self._maybe_fail(collection)
        assert field_name == "id"
        if collection == "apps":
            return [{"id": i, "lastSyncFinishedAtTimestamp": 1_781_000_000_000} for i in field_values if i in APP_NAMES]
        return [{"id": i, "groupName": f"Container {i}", "connectorId": _app_of(i)} for i in field_values if i in w.CONTAINERS]

    async def get_permitted_entity_records(
        self, refs: list[dict[str, Any]], org_id: str, user_key: str, *, window: int, offset: int = 0, **_: Any,  # noqa: ANN401
    ) -> dict[tuple[str, str], PermittedEntityRows]:
        """The records each person holds a role on, not yet checked: the caller decides which of them count."""
        self._maybe_fail("people")
        out = {}
        for ref in refs:
            wanted = {*ref["userIds"], *ref["personIds"]}
            mine = sorted((r for r in self.records.values() if r.app in ref["connectorIds"] and wanted & {p["id"] for p in r.people}
                           and r.id > str(ref.get("after") or "")), key=lambda r: r.id)[offset:offset + window]
            out[ref["type"], ref["id"]] = PermittedEntityRows.from_window(
                ({"pos": n, "row": row(r)} for n, r in enumerate(mine)), limit=window, window_size=len(mine), capped=False)
        return out


def config(*, include_demo: bool | None = None, asker: str = w.ADMIN, **flags: bool) -> InMemoryConfigService:
    service = InMemoryConfigService()
    service.values[SETTINGS] = {"featureFlags": {"ENABLE_DASHBOARDS": True, "KNOWLEDGE_GRAPH_RECORD_QUERY": True, **flags}}
    service.values[config_node_constants.SECRET_KEYS.value] = {"scopedJwtSecret": "a secret of the tests"}
    if include_demo is not None:
        service.values[demo.preference_key(w.ORG, asker)] = {"include": include_demo}
    return service


@contextlib.contextmanager
def serving(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[], float]]:
    """Dashboards are switched on, waiting takes no time, and every clock the answers read is the loop's. Gives the
    seconds since it was entered."""
    virtual_loop_time(monkeypatch)
    loop = asyncio.get_running_loop()
    began, now = loop.time(), int(w.NOW.timestamp() * 1000)
    demo.clear_caches()
    monkeypatch.setattr(availability, "DASHBOARDS_AVAILABLE", True)
    with clock.use_monotonic(loop.time), clock.use_clock(lambda: now + int((loop.time() - began) * 1000)):
        yield lambda: round(loop.time() - began, 6)  # the loop's own time is a large number: the last digits are lost
    demo.clear_caches()


async def viewer(store: Store, request: t.Request, settings: InMemoryConfigService | None = None) -> Viewer:
    limit = FOLDERS if request.limited_to_folders else None
    if request.apps is not None:
        limit = {"apps": sorted(request.apps), "recordGroups": [], "records": []}
    return await Viewer.of_request(
        org_id=w.ORG, user_id=request.asker, connection_limit=limit, graph=store,
        config_service=settings or config(include_demo=request.demo_on, asker=request.asker), zone=request.zone)


async def ask(
    store: Store, asked: Asked, request: t.Request, leases: Leases | None = None, *,
    settings: InMemoryConfigService | None = None, folded: bool = True, **more: Any,  # noqa: ANN401
) -> dict[str, Any]:
    """One request, answered and sent, its records counted as the page's route has them counted."""
    more.setdefault("source_of", partial(RecordsSource, folded=folded))
    got = await answer(asked, lambda: viewer(store, request, settings), Limits(leases or Leases()),
                       org_id=w.ORG, user_id=request.asker, started=clock.monotonic(), **more)
    await got.sent()
    return got.body


# --- the reference's tiles as a definition, and an answer as the reference shows one --------------------------------------

def _condition(cond: dict[str, Any]) -> dict[str, Any]:
    if "person" in cond and cond["person"].get("ids") == ["me"]:
        return {"person": {"role": cond["person"]["role"], "is": "me"}}
    if cond.get("field") in ("container", "parent"):
        return {cond["field"]: {"ids": cond["in"]} if "in" in cond else {"missing": cond["missing"]}}
    if "not" in cond:
        return {"not": _condition(cond["not"])}
    return {k: [_condition(c) for c in v] if k in ("all_of", "any_of") else v for k, v in cond.items()}


def as_definition(tile: t.Tile, **said: Any) -> Definition:  # noqa: ANN401
    """Raises DefinitionRefused where a dashboard cannot say what the reference can."""
    shape: dict[str, Any] = {"type": tile.kind, "title": "A tile", "width": "half", "query": "q"}
    if tile.kind == t.TABLE:
        shape |= {"columns": ["title", "due"], "sort": tile.sort, "rows": tile.rows}
    elif tile.kind == t.LINE:
        shape["group_by"] = {"month": "due"}
    elif tile.kind == t.BAR:
        shape["group_by"] = {"person_role": "assignee"} if tile.by == "assignee" else {"field": tile.by}
    elif not tile.counts:
        shape["measure"] = {"op": tile.measure, "field": "points"}
    return definition([shape], {"q": tile.where}, **said)


def definition(tiles: list[dict[str, Any]], queries: dict[str, Any], **said: Any) -> Definition:  # noqa: ANN401
    ids = {f"t{n + 1}" for n in range(len(tiles))}
    return check_draft({
        "schemaVersion": 1, "title": "A dashboard", "layout": "grid", "timezone": "viewer", "weekStartsOn": "monday",
        "refreshSeconds": 300, "queries": {name: {"where": [_condition(c) for c in where]} for name, where in queries.items()},
        "tiles": [{"id": f"t{n + 1}", **tile} for n, tile in enumerate(tiles)], **said}, issued=frozenset(ids))


def shown_in(body: dict[str, Any], tile: t.Tile, place: int = 0) -> t.Shown:
    """A tile of an answer as the reference says one. Why a tile is unsupported is ours alone to say."""
    got = body["tiles"][place]
    groups = tuple((g["key"], g["label"], g["count"]) for g in got.get("groups", ()))
    if tile.by == "assignee":
        groups = tuple((min(w.same_person(k)), _whose(k, label), n) for k, label, n in groups)
    return t.Shown(
        got["status"], None if got["status"] == "unsupported" else got["reason"], value=got["value"], total=got.get("total"),
        lower_bound=got.get("lowerBound"), groups=groups, ungrouped=got.get("ungrouped", 0), other_groups=got.get("otherGroups"),
        older=got.get("olderRecords", 0), rows=tuple(r["id"] for r in got.get("rows", ())), undecided=got.get("undecided", 0),
        without_number=got.get("withoutNumber", 0))


def as_far_as_said(want: t.Shown, got: t.Shown) -> t.Shown:
    """``want`` without the number of groups left out, where the answer does not know it."""
    return dataclasses.replace(want, other_groups=None if got.other_groups is None else want.other_groups)
