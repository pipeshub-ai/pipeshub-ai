"""A graph provider over a reference world, held in memory: what the record query needs of a store, with counters of
what was asked of it. It computes grants top-down from the containers, where the reference (``world.py``) walks
bottom-up, so a mistake in one is not repeated in the other."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.modules.retrieval.entity_permissions import EntityAccessContext
from app.services.graph_db.common.record_query_rows import (
    CandidateKey,
    RecordCandidates,
    WalkEdge,
    bounded_walk,
)
from app.services.graph_db.interface.graph_db_provider import AccessCheck
from tests.unit.modules.retrieval.record_query_reference import world as w

if TYPE_CHECKING:
    from collections.abc import Iterable

APP_NAMES = {w.APP_LEVEL_APP: "All", w.RECORD_LEVEL_APP: "Tracker", w.DEMO_APP: "Demo"}


@dataclass
class Counters:
    grants_reads: int = 0
    admission_calls: int = 0
    ids_per_admission: list[int] = field(default_factory=list)
    scans: int = 0
    row_reads: int = 0
    facts_read: list[str] = field(default_factory=list)


class GrantsProvider:
    """A graph provider over a world: keys-only scans, an access check that
    computes each record's grants top-down from its containers (the reference
    walks bottom-up), and a row read that records every id it is given."""

    def __init__(self, records: list[w.Record], *, fail: str | None = None) -> None:
        self.records = {r.id: r for r in records}
        self.fail = fail
        self.counters = Counters()
        effective: dict[str, frozenset[str]] = {}
        for cid in _top_down(w.CONTAINERS):
            c = w.CONTAINERS[cid]
            effective[cid] = c.grants | (effective[c.parent] if c.parent and c.inherits else frozenset())
        self._groups = effective
        self._acl = {r.id: r.direct | (effective[r.container] if r.inherits else frozenset()) for r in records}

    def _maybe_fail(self, step: str) -> None:
        if self.fail == step:
            raise RuntimeError(f"{step} failed")

    async def get_knowledge_hub_access_v3(self, user_key: str, org_id: str, **_: Any) -> dict[str, Any]:  # noqa: ANN401
        self.counters.grants_reads += 1
        self._maybe_fail("grants")
        groups, todo = {user_key}, [user_key]
        while todo:
            for g in w.MEMBER_OF.get(todo.pop(), ()):
                if g not in groups:
                    groups.add(g)
                    todo.append(g)
        return {"grantees": frozenset(groups), "apps": w.APP_GRANTS[user_key]}

    async def get_entity_access_context(
        self, user_id: str, org_id: str, source_ids: list[str] | None = None, *,
        exclude_app_ids: Iterable[str] = (),
    ) -> dict[str, Any]:
        """The apps and record groups the user reaches, narrowed to ``source_ids`` when given."""
        self._maybe_fail("context")
        grantees = (await self.get_knowledge_hub_access_v3(user_id, org_id))["grantees"]
        apps = [a for a in (w.RECORD_LEVEL_APP, *sorted(w.APP_GRANTS[user_id]))
                if a not in set(exclude_app_ids) and (not source_ids or a in source_ids)]
        groups = [c for c, granted in self._groups.items()
                  if (w.CONTAINER_APPS[c] in apps if c in w.CONTAINER_APPS
                      else w.RECORD_LEVEL_APP in apps and bool(granted & grantees))]
        return {"user_key": user_id, "record_group_ids": groups, "apps": [
            {"id": a, "name": APP_NAMES[a], "type": "TRACKER",
             "permissionModel": "APP_LEVEL" if a in w.APP_LEVEL_APPS else "RECORD_LEVEL"} for a in apps]}

    async def check_access(self, user_key: str, org_id: str, *, node_ids: Any, access: Any, **_: Any) -> AccessCheck:  # noqa: ANN401
        self.counters.admission_calls += 1
        self.counters.ids_per_admission.append(len(list(node_ids)))
        self._maybe_fail("check")
        admitted = set()
        for rid in node_ids:
            r = self.records.get(rid)
            if r is None:
                continue
            if (r.app in access["apps"]) if r.app in w.APP_LEVEL_APPS else bool(self._acl[rid] & access["grantees"]):
                admitted.add(rid)
        return AccessCheck(node_ids=frozenset(admitted), node_ids_in_scope=frozenset())

    async def get_nodes_by_field_in(self, collection: str, field: str, values: list[str], **_: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        """Containers by id or by app, whoever asks: which of them a person reaches, only ``get_entity_access_context`` says."""
        self._maybe_fail("containers")
        rows = [{"id": c, "groupName": c, "connectorId": w.CONTAINER_APPS.get(c, w.RECORD_LEVEL_APP), "connectorName": "TRACKER"}
                for c in w.CONTAINERS]
        return [r for r in rows if r.get(field) in values]

    async def get_role_carriers(self, org_id: str, app_ids: list[str]) -> dict[str, frozenset[str]]:
        """Every ticket of every app can have an assignee and a reporter, so one without has none."""
        return dict.fromkeys(app_ids, frozenset({f"TICKET:{w.ASSIGNEE}", f"TICKET:{w.REPORTER}"}))

    async def get_person_nodes(self, org_id: str, ids: list[str], *, limit: int = 200) -> list[dict[str, Any]]:
        emails = {w.EMAILS[i].casefold() for i in ids if i in w.EMAILS}
        return [{"id": i, "collection": "users", "name": i.removeprefix("u-").title(), "email": e}
                for i, e in sorted(w.EMAILS.items()) if e.casefold() in emails][:limit]

    def _walk(self, spec: dict[str, Any], cap: int) -> tuple[tuple[WalkEdge, ...], bool]:
        """PARENT_CHILD edges down from the roots, one level past the depth, access aside (the engine prunes)."""
        edges, frontier = [], set(spec["ids"])
        for _ in range(int(spec["depth"]) + 1):
            step = [r for r in self.records.values() if r.parent in frontier]
            edges += [WalkEdge(r.id, str(r.parent), r.app) for r in step]
            frontier = {r.id for r in step}
        return bounded_walk(list(spec["ids"]), edges, min(cap, int(spec.get("max_nodes") or cap)))

    async def get_record_query_candidates(self, org_id: str, **kw: Any) -> RecordCandidates:  # noqa: ANN401
        """Of the pushed conditions only the walk and the containers are applied: the engine decides no other record
        by them, and decides every other pushed condition again."""
        self.counters.scans += 1
        self._maybe_fail("scan")
        rows = sorted((r for r in self.records.values() if r.app in kw["connector_ids"]),
                      key=lambda r: (-r.updated, r.id))
        for named in kw["pushdown"].get("containers") or ():
            rows = [r for r in rows if _groups_above(r.container) & set(named)]
        walk, walk_capped = (), False
        if "walk" in kw["pushdown"]:
            walk, walk_capped = self._walk(kw["pushdown"]["walk"], kw["scan_cap"])
            rows = [r for r in rows if r.id in {e.id for e in walk}]
        capped = len(rows) >= kw["scan_cap"]
        return RecordCandidates([CandidateKey(r.id, r.updated) for r in rows[: kw["scan_cap"]]], capped=capped,
                                walk=walk, walk_capped=walk_capped)

    async def get_record_query_rows(
        self, org_id: str, *, admitted: Any, pushdown: Any = None, **_: Any,  # noqa: ANN401
    ) -> list[dict[str, Any]]:
        self.counters.row_reads += 1
        self._maybe_fail("rows")
        admitted.check_org(org_id)
        self.counters.facts_read.extend(admitted.ids)
        parents = bool(((pushdown or {}).get("facts") or {}).get("parents"))
        return [row(self.records[i], parents=parents) for i in admitted.ids if i in self.records]


def _top_down(containers: dict[str, w.Container]) -> list[str]:
    order: list[str] = []
    while len(order) < len(containers):
        order += [c for c, v in containers.items() if c not in order and (v.parent is None or v.parent in order)]
    return order


def _groups_above(container: str) -> set[str]:
    """The container and every one it is nested in."""
    found: set[str] = set()
    at: str | None = container
    while at is not None:
        found.add(at)
        at = w.CONTAINERS[at].parent
    return found


def row(r: w.Record, *, parents: bool = False) -> dict[str, Any]:
    due = None if r.due is None else int(
        dt.datetime.combine(r.due, r.due_time or dt.time(), tzinfo=dt.UTC).timestamp() * 1000)
    return ({"parentIds": [r.parent] if r.parent else []} if parents else {}) | {
        "_key": r.id, "recordName": r.name, "recordType": r.kind, "connectorName": "TRACKER", "connectorId": r.app,
        "recordGroupId": r.container, "createdAt": r.updated, "updatedAt": r.updated,
        **({"ticket": {"status": r.status, "sourceStatus": str(r.status).title(), "priority": r.priority, "labels": list(r.labels),
                       "storyPoints": r.points, "stateCategory": r.category, "dueAt": due}} if r.kind == "TICKET" else {}),
        "people": [{**p, "collection": "users"} if "email" in p else p for p in r.people],
        "organizations": [], "links": [],
    }


def context(asker: str) -> EntityAccessContext:
    return EntityAccessContext(
        org_id=w.ORG, user_key=asker,
        app_level_app_ids=frozenset({w.APP_LEVEL_APP}) if asker == w.ADMIN else frozenset(),
        record_level_app_ids=frozenset({w.RECORD_LEVEL_APP}), record_group_ids=frozenset(),
        app_names={w.APP_LEVEL_APP: "All", w.RECORD_LEVEL_APP: "Tracker"},
    )


__all__ = ["Counters", "GrantsProvider", "context", "row"]
