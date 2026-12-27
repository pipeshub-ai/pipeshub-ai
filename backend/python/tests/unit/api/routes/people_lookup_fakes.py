"""A fake graph for the people lookup (``GET /search/people``) that behaves as the stores do where it matters.

* ``find_named_nodes``: the user and person nodes of ``ORG`` whose lower-cased full name, first + last name or email
  contains the fragment. Ordered by collection, then id, after the ``after`` keyset; ``LIMIT limit``.
* ``get_permitted_entity_records``: a person ref's linked records (by the ref's nodes and edge types), in a fixed
  newest-first order, one window at a time, the provider's scan cap (``SCAN_CAP``) included; ``any_order`` reverses
  that order with no cap, ``by_key`` reads record-key order after the ref's ``after`` with no cap. Every candidate is
  returned as permitted, so ``check_access`` (``readable``) alone decides, as ``admitted_node_ids`` makes it.
* ``find_nodes_by_emails``: the user and person nodes whose lower-cased email is one of the emails, ordered by
  collection, then id, after the ``(collection, id)`` keyset ``after``; ``LIMIT limit``.
* ``get_entity_access_context``: the caller reaches the apps of ``World.apps``; a source list narrows them.

So ``entity_permissions.probe_any_readable`` and the lookup's own name rules run for real over it: who is linked
to a readable record and who the name names are their decisions, never a stub of them.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from app.modules.retrieval.entity_permissions import EntityAccessContext
from app.services.graph_db.common.record_people_summary import display_name
from app.services.graph_db.common.utils import PermittedEntityRows

ORG, OTHER_ORG, USER, ME_KEY = "org-1", "org-2", "user-1", "ukey"
ME = {"_key": ME_KEY, "id": ME_KEY, "fullName": "Ada Lovelace", "email": "ada@acme.test", "orgId": ORG}
APP = "app-1"
SCAN_CAP = 10_000


@dataclass
class World:
    """``users`` and ``people`` are directory nodes (``{id, fullName, email}``). ``links`` maps a node id to the records
    it is linked to, as ``(record key, edge type)``, newest first. ``readable`` holds the record keys the reader can
    read. ``record_apps`` puts a record in an app other than ``APP``."""

    users: list[dict[str, Any]] = field(default_factory=list)
    people: list[dict[str, Any]] = field(default_factory=list)
    links: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    readable: set[str] = field(default_factory=set)
    apps: tuple[str, ...] = (APP,)
    record_apps: dict[str, str] = field(default_factory=dict)
    # A record's source time (``sourceLastModifiedTimestamp``); a record without one is the oldest.
    record_ts: dict[str, int] = field(default_factory=dict)

    def pruned(self) -> World:
        """The same world with every record the reader cannot read deleted, and every non-member left linked to
        nothing. Members stay: they are the org's directory, not known through a record."""
        links = {n: [(k, e) for k, e in ls if k in self.readable] for n, ls in self.links.items()}
        links = {n: ls for n, ls in links.items() if ls}
        return World(
            users=copy.deepcopy(self.users),
            people=[p for p in copy.deepcopy(self.people) if p["id"] in links],
            links=links,
            readable=set(self.readable),
            apps=self.apps,
            record_apps=dict(self.record_apps),
            record_ts=dict(self.record_ts),
        )


def context(world: World | None = None, *, org_id: str = ORG) -> EntityAccessContext:
    return EntityAccessContext(
        org_id=org_id, user_key=ME_KEY, app_level_app_ids=frozenset(),
        record_level_app_ids=frozenset((world or World()).apps), record_group_ids=frozenset(), app_names={},
    )


def graph_of(world: World, *, fail: str | None = None, me: dict[str, Any] | None = ME) -> MagicMock:
    """A graph serving ``world``; ``fail`` names one method that raises instead."""
    graph = MagicMock()
    nodes = [("users", n) for n in world.users] + [("person", n) for n in world.people]
    order = {(coll, n["id"]): i for i, (coll, n) in enumerate(nodes)}

    async def find_named_nodes(org_id: str, fragment: str, *, limit: int, after: tuple[str, str] | None = None) -> list[dict]:
        if org_id != ORG or not fragment:
            return []
        f = fragment.lower()
        out = []
        for coll, n in nodes:
            texts = ((n.get("fullName") or "").lower(),
                     f"{n.get('firstName') or ''} {n.get('lastName') or ''}".lower(), (n.get("email") or "").lower())
            if any(f in t for t in texts) and (after is None or (coll, n["id"]) > after):
                out.append({"id": n["id"], "collection": coll, "fullName": n.get("fullName"),
                            "firstName": n.get("firstName"), "lastName": n.get("lastName"), "email": n.get("email")})
        return sorted(out, key=lambda r: (r["collection"], r["id"]))[:limit]

    async def permitted(refs: list[dict], org_id: str, user_key: str, *, app_level_connector_ids: list[str],
                        record_types: list[str] | None = None, within: Any = None, limit_per_entity: int = 20,  # noqa: ANN401
                        offset: int = 0, window: int = 200, timeout_seconds: float | None = None,
                        any_order: bool = False, by_key: bool = False, listed: bool = False) -> dict:
        out = {}
        for ref in refs:
            ids = {("users", i) for i in ref.get("userIds") or ()} | {("person", i) for i in ref.get("personIds") or ()}
            types = set(ref.get("outTypes") or ()) | set(ref.get("inTypes") or ())
            apps = set(ref.get("connectorIds") or ())
            cands: dict[str, None] = {}
            for coll, node_id in sorted(ids, key=lambda i: order.get(i, -1)):
                if (coll, node_id) not in order or org_id != ORG:
                    continue
                for key, edge in world.links.get(node_id, ()):
                    if edge in types and world.record_apps.get(key, APP) in apps:
                        cands.setdefault(key)
            cands = list(cands)
            if by_key:
                # Record-key order after the ref's cursor, never capped.
                assert offset == 0 and not any_order
                after = ref.get("after")
                capped, win = False, sorted(k for k in cands if after is None or k > after)[:window]
            elif any_order:
                # Another order than the walk's, with no cap: an any-order window must not depend on it.
                assert offset == 0
                capped, win = False, cands[::-1][:window]
            else:
                capped = len(cands) >= SCAN_CAP
                win = cands[:SCAN_CAP][offset:offset + window]
            out[(ref["type"], ref["id"])] = PermittedEntityRows.from_window(
                ({"pos": i, "row": {"_key": k}} for i, k in enumerate(win)),
                limit=window, window_size=len(win), capped=capped,
            )
        return out

    async def check_access(user_key: str, org_id: str, *, node_ids: list[str], access: Any = None, scopes: Any = None) -> Any:  # noqa: ANN401
        ok = [i for i in node_ids if i in world.readable and org_id == ORG]
        return SimpleNamespace(node_ids=ok, node_ids_in_scope=ok)

    async def access_context(user_id: str, org_id: str, scope: list[str] | None = None, **_: Any) -> dict:  # noqa: ANN401
        apps = [a for a in world.apps if scope is None or a in scope]
        return {"user_key": ME_KEY, "apps": [{"id": a, "type": "drive", "name": a} for a in apps], "record_group_ids": []}

    async def find_nodes_by_emails(org_id: str, emails: Any, *, limit: int | None = None,  # noqa: ANN401
                                   after: tuple[str, str] | None = None) -> list[dict]:
        wanted = set(emails or ())
        if org_id != ORG or not wanted:
            return []
        out = [{"id": n["id"], "collection": coll, **{k: n.get(k) for k in ("fullName", "firstName", "lastName", "email")}}
               for coll, n in nodes if (n.get("email") or "").strip().lower() in wanted
               and (after is None or (coll, n["id"]) > after)]
        return sorted(out, key=lambda r: (r["collection"], r["id"]))[:5_000 if limit is None else limit]

    async def recent_keys(org_id: str, *, connector_ids: list[str], limit: int, after: tuple[int, str] | None = None,
                          within: Any = None, timeout_seconds: float | None = None) -> list:  # noqa: ANN401
        # Every record some node links to, in the connectors asked, sorted newest first then id BEFORE the limit
        # (a record without a time sorts as 0), after the ``(sort_ts, id)`` keyset.
        if org_id != ORG:
            return []
        keys = {k for ls in world.links.values() for k, _ in ls if world.record_apps.get(k, APP) in connector_ids}
        ordered = sorted(keys, key=lambda k: (-world.record_ts.get(k, 0), k))
        if after is not None:
            ordered = [k for k in ordered if (world.record_ts.get(k, 0), k) != after
                       and ((-world.record_ts.get(k, 0), k) > (-after[0], after[1]))]
        return [SimpleNamespace(id=k, sort_ts=world.record_ts.get(k, 0)) for k in ordered[:limit]]

    async def people_summary(record_ids: Any, org_id: str, *, author_edges: Any, modifier_edges: Any,  # noqa: ANN401
                             name_from_email: bool = False) -> dict:
        # The earliest-listed author node of each asked record, as the stores pick it (by node id here).
        assert len(set(record_ids)) <= 500
        out: dict[str, dict] = {}
        if org_id != ORG:
            return out
        for rid in record_ids:
            hits = sorted((n_id, coll) for coll, n in nodes for n_id in [n["id"]]
                          if (display_name(n.get("fullName"), n.get("firstName"), n.get("lastName"))
                              or (name_from_email and coll == "users" and (n.get("email") or "").strip()))
                          and any(k == rid and e in set(author_edges) for k, e in world.links.get(n_id, ())))
            if hits:
                n_id, coll = hits[0]
                n = next(n for c, n in nodes if c == coll and n["id"] == n_id)
                name = display_name(n.get("fullName"), n.get("firstName"), n.get("lastName")) or n["email"]
                out[rid] = {"author": {"id": n_id, "collection": coll, "name": name}, "lastModifiedBy": None}
        return out

    async def person_nodes(org_id: str, ids: list[str], *, limit: int = 200) -> list[dict]:
        if org_id != ORG:
            return []
        asked = [(c, n) for c, n in nodes if n["id"] in set(ids)]
        emails = {(n.get("email") or "").lower() for _, n in asked if n.get("email")}
        rows = [(c, n) for c, n in nodes if (c, n) in asked or (n.get("email") or "").lower() in emails]
        rows.sort(key=lambda cn: (cn[1]["id"], cn[0]))
        return [{"id": n["id"], "collection": c, "name": n.get("fullName"), "email": n.get("email")}
                for c, n in rows][:limit]

    graph.get_recent_record_keys = AsyncMock(side_effect=recent_keys)
    graph.get_records_people_summary = AsyncMock(side_effect=people_summary)
    graph.get_person_nodes = AsyncMock(side_effect=person_nodes)
    graph.find_named_nodes = AsyncMock(side_effect=find_named_nodes)
    graph.find_nodes_by_emails = AsyncMock(side_effect=find_nodes_by_emails)
    graph.get_permitted_entity_records = AsyncMock(side_effect=permitted)
    graph.check_access = AsyncMock(side_effect=check_access)
    graph.get_knowledge_hub_access_v3 = AsyncMock(return_value={})
    graph.get_entity_access_context = AsyncMock(side_effect=access_context)
    graph.find_users = AsyncMock(return_value=[])
    graph.find_people = AsyncMock(return_value=[])
    async def linked_to_records(org_id: str, fragment: str, *, record_ids: Any, edge_types: Any) -> list[dict]:  # noqa: ANN401
        # The store's answer before this change: nodes linked to ``record_ids`` whose text contains the fragment.
        ids, types, f = set(record_ids), set(edge_types), (fragment or "").lower()
        if org_id != ORG:
            return []
        rows = await find_named_nodes(org_id, f, limit=10**9) if f else [
            {"id": n["id"], "collection": c, **{k: n.get(k) for k in ("fullName", "firstName", "lastName", "email")}}
            for c, n in nodes]
        return [r for r in rows if any(k in ids and e in types for k, e in world.links.get(r["id"], ()))]

    graph.find_people_linked_to_records = AsyncMock(side_effect=linked_to_records)
    async def org_users(org_id: str, *, active: bool = True, raise_on_error: bool = False) -> list[dict]:
        # Every user node of ``world`` is an active member of ``ORG``; another org has none.
        return [{"_key": n["id"], "orgId": ORG, "isActive": True, **n} for n in world.users] if org_id == ORG else []

    graph.get_users = AsyncMock(side_effect=org_users)
    graph.get_user_by_user_id = AsyncMock(side_effect=lambda uid, **kw: dict(me) if me and uid == USER else None)
    if fail:
        getattr(graph, fail).side_effect = RuntimeError("store down")
    return graph


def node(node_id: str, name: str, email: str = "") -> dict[str, Any]:
    return {"id": node_id, "fullName": name, "email": email}


def authored(*keys: str) -> list[tuple[str, str]]:
    return [(k, "AUTHORED_BY") for k in keys]
