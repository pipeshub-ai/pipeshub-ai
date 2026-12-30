"""An in-memory graph with the interface calls the user lifecycle uses."""

from __future__ import annotations

import copy
import logging
from typing import TYPE_CHECKING, Any

from tests.support.config_double import bridge_cas_class

if TYPE_CHECKING:
    from collections.abc import Callable


class FakeGraph:
    """A transaction writes at once, and stays with ``rolls_back`` off; ``in_transaction`` runs, once, as one opens, for what another writer did just before it."""

    logger = logging.getLogger("fake-graph")

    def __init__(self) -> None:
        self.in_transaction: Callable[[], None] | None = None
        self.rolls_back = False  # on: only for a test in which nobody else writes during a transaction
        self.docs: dict[str, dict[str, dict[str, Any]]] = {}
        # (edge collection, from coll, from key, to coll, to key) -> properties
        self.edges: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
        self.calls: list[str] = []

    def put(self, coll: str, key: str, **fields: Any) -> None:  # noqa: ANN401
        self.docs.setdefault(coll, {})[key] = {"_key": key, **fields}

    def link(self, coll: str, fc: str, fk: str, tc: str, tk: str, **props: Any) -> None:  # noqa: ANN401
        self.edges[(coll, fc, fk, tc, tk)] = props

    def edge(self, coll: str, fc: str, fk: str, tc: str, tk: str) -> dict[str, Any] | None:
        return self.edges.get((coll, fc, fk, tc, tk))

    async def begin_transaction(self, read: list[str], write: list[str], *, explicit: bool | None = None) -> str:
        assert explicit is True
        meanwhile, self.in_transaction = self.in_transaction, None
        if meanwhile:
            meanwhile()
        self._before = copy.deepcopy((self.docs, self.edges))
        return "txn"

    async def commit_transaction(self, transaction: str) -> None: ...

    async def rollback_transaction(self, transaction: str) -> None:
        if self.rolls_back:
            self.docs, self.edges = self._before

    def opens_explicit_transaction(self, explicit: bool | None) -> bool:
        return explicit is not False

    def is_write_conflict(self, error: BaseException) -> bool:
        return False

    async def lock_external_app_memberships(self, grants: list, transaction: str | None = None, *, lock: bool = True) -> list:
        return []

    async def close_push_doors(self, org_id: str, user_ids: list[str]) -> int:
        """As the stores do: a node that names one of the accounts loses every push field."""
        self.calls.append(f"close_push_doors:{org_id}:{','.join(user_ids)}")
        named = [d for d in self.docs.get("users", {}).values() if d.get("orgId") == org_id and {
            d.get("userId"), d.get("pushOpenFor"), str(d.get("pushCheck") or "").split(":")[0]} & set(user_ids)]
        for doc in named:
            for name in [n for n in doc if n.startswith("push")]:
                del doc[name]
        return len(named)

    async def get_user_by_user_id(self, user_id: str, *, raise_on_error: bool = False, org_id: str | None = None, **_: Any) -> dict | None:  # noqa: ANN401
        """A user put without an organization is one of any."""
        users = self.docs.get("users", {}).values()
        return next((dict(d) for d in users if d.get("userId") == user_id and d.get("orgId", org_id) == org_id), None)

    async def get_document(self, key: str, coll: str, transaction: str | None = None, *, raise_on_error: bool = False) -> dict | None:
        doc = self.docs.get(coll, {}).get(key)
        return dict(doc) if doc else None

    async def get_nodes_by_filters(self, collection: str, filters: dict, **_: Any) -> list[dict]:  # noqa: ANN401
        return [dict(d) for d in self.docs.get(collection, {}).values() if all(d.get(k) == v for k, v in filters.items())]

    async def get_nodes_by_field_in(self, collection: str, field_name: str, field_values: list, **_: Any) -> list[dict]:  # noqa: ANN401
        assert field_name == "id"
        return [dict(self.docs[collection][k]) for k in field_values if k in self.docs.get(collection, {})]

    async def update_nodes_fields_if_match(self, collection: str, rows: list, transaction: str | None = None) -> list[str]:
        self.calls.append(f"update_nodes_fields_if_match:{collection}")
        applied = []
        for key, updates, expected in rows:
            doc = self.docs.get(collection, {}).get(key)
            if doc is not None and all(doc.get(k) == v for k, v in expected.items()):
                for k, v in updates.items():
                    if v is None:
                        doc.pop(k, None)
                    else:
                        doc[k] = v
                applied.append(key)
        return applied

    async def update_node_fields_if_match(
        self, key: str, collection: str, updates: dict, expected: dict, transaction: str | None = None, **_: Any,  # noqa: ANN401
    ) -> bool:
        self.calls.append(f"update_node_fields_if_match:{collection}")
        doc = self.docs.get(collection, {}).get(key)
        if doc is None or any(doc.get(k) != v for k, v in expected.items()):
            return False
        doc.update(updates)
        return True

    async def update_node(self, key: str, collection: str, updates: dict, transaction: str | None = None) -> bool:
        self.calls.append(f"update_node:{collection}")
        self.docs[collection][key].update(updates)
        return True

    async def update_nodes_if(self, collection: str, updates_by_key: dict, conditions: list) -> list[str]:
        from app.services.graph_db.conditions import holds

        self.calls.append(f"update_nodes_if:{collection}")
        done = []
        for key, updates in updates_by_key.items():
            doc = self.docs[collection].get(key)
            if doc is not None and all(holds(c, doc) for c in conditions):
                doc.update(updates)
                done.append(key)
        return done

    async def batch_create_edges(self, edges: list[dict], collection: str, transaction: str | None = None, **_: Any) -> bool:  # noqa: ANN401
        for e in edges:
            props = {k: v for k, v in e.items() if k not in ("from_id", "from_collection", "to_id", "to_collection")}
            self.link(collection, e["from_collection"], e["from_id"], e["to_collection"], e["to_id"], **props)
        return True

    async def batch_upsert_nodes(self, nodes: list[dict], collection: str, transaction: str | None = None) -> bool:
        for n in nodes:
            self.put(collection, n["id"], **{k: v for k, v in n.items() if k != "id"})
        return True

    async def batch_delete_edges(self, edges: list[dict], collection: str, transaction: str | None = None) -> int:
        gone = 0
        for e in edges:
            gone += self.edges.pop((collection, e["from_collection"], e["from_id"], e["to_collection"], e["to_id"]), None) is not None
        return gone

    async def ensure_app_membership(self, principal_id: str, principal_collection: str, connector_id: str, *, is_external: bool = False, **_: Any) -> None:  # noqa: ANN401
        if self.edge("userAppRelation", principal_collection, principal_id, "apps", connector_id) is None:
            self.link("userAppRelation", principal_collection, principal_id, "apps", connector_id, isExternalUser=is_external)

    async def get_edges_from_node(self, node_id: str, edge_collection: str, transaction: str | None = None, *, raise_on_error: bool = False) -> list[dict]:
        fc, _, fk = node_id.partition("/")
        return [
            {**props, "_from": f"{k[1]}/{k[2]}", "_to": f"{k[3]}/{k[4]}"}
            for k, props in self.edges.items() if k[0] == edge_collection and k[1] == fc and k[2] == fk
        ]

    async def get_edges_to_node(self, node_id: str, edge_collection: str, transaction: str | None = None, *, raise_on_error: bool = False) -> list[dict]:
        tc, _, tk = node_id.partition("/")
        return [
            {**props, "from_id": k[2], "from_collection": k[1], "to_id": k[4], "to_collection": k[3]}
            for k, props in self.edges.items() if k[0] == edge_collection and k[3] == tc and k[4] == tk
        ]

    async def get_edge(
        self, from_id: str, from_collection: str, to_id: str, to_collection: str, collection: str,
        transaction: str | None = None, *, raise_on_error: bool = False,
    ) -> dict | None:
        return self.edge(collection, from_collection, from_id, to_collection, to_id)

    async def get_user_kb_permission(self, kb_id: str, user_id: str, transaction: str | None = None, *, org_id: str | None = None) -> str | None:
        """The person's own role, else what a team of theirs is granted."""
        if self.docs["apps"][kb_id].get("orgId") != org_id:
            return None
        own = self.edge("permission", "users", user_id, "apps", kb_id)
        if own:
            return own.get("role")
        return next((
            props.get("role") or "READER" for k, props in self.edges.items()
            if k[:2] == ("permission", "teams") and k[3:] == ("apps", kb_id) and self.edge("permission", "users", user_id, "teams", k[2])
        ), None)

    async def external_memberships_kept(self, memberships: list[tuple], transaction: str | None = None) -> list[tuple]:
        """Only the person's own grant on a live record of the app."""
        return [
            (coll, key, app) for coll, key, app in memberships
            if any(k[:4] == ("permission", coll, key, "records") and self.docs["records"][k[4]]["connectorId"] == app for k in self.edges)
        ]

    async def get_user_team_roles(self, user_key: str, org_id: str) -> list[dict]:
        return [
            {"teamId": k[4], "role": props.get("role")} for k, props in self.edges.items()
            if k[:4] == ("permission", "users", user_key, "teams") and self.docs.get("teams", {}).get(k[4], {}).get("orgId") == org_id
        ]

    async def edge_neighbors(self, collection: str, keys: list[str], *, match: Any, **_: Any) -> dict[str, list[str]]:  # noqa: ANN401
        """Only ``EdgeSpec(edge collection, "in")``, the one the lifecycle asks for."""
        assert match.direction == "in"
        out: dict[str, list[str]] = {}
        for (ec, fc, fk, tc, tk) in self.edges:
            if ec == match.collection and tc == collection and tk in keys and match.other_collection in (None, fc):
                out.setdefault(tk, []).append(f"{fc}/{fk}")
        return out

    async def delete_nodes_and_edges(self, keys: list[str], collection: str, **_: Any) -> None:  # noqa: ANN401
        self.calls.append(f"delete_nodes_and_edges:{collection}")
        for key in keys:
            self.docs.get(collection, {}).pop(key, None)
            for k in [k for k in self.edges if (k[1], k[2]) == (collection, key) or (k[3], k[4]) == (collection, key)]:
                del self.edges[k]

    async def delete_node_if_match(self, key: str, collection: str, expected: dict, **_: Any) -> bool:  # noqa: ANN401
        doc = self.docs.get(collection, {}).get(key)
        if doc is None or any(doc.get(k) != v for k, v in expected.items()):
            return False
        await self.delete_nodes_and_edges([key], collection)
        return True

    async def delete_nodes(self, keys: list[str], collection: str, transaction: str | None = None) -> bool:
        for key in keys:
            self.docs.get(collection, {}).pop(key, None)
        return True


@bridge_cas_class  # the code writes with update_config; the fake keeps what it saved
class FakeKv:
    def __init__(self, keys: dict[str, object]) -> None:
        self.keys = dict(keys)

    async def get_config(self, key: str, **_: object) -> object:
        return self.keys.get(key)

    async def set_config(self, key: str, value: object, **_: object) -> bool:
        self.keys[key] = value
        return True

    async def compare_and_set_config(self, key: str, expected: object, new: object) -> bool:
        if self.keys.get(key) != expected:
            return False
        self.keys[key] = new
        return True

    async def list_keys_in_directory(self, prefix: str) -> list[str]:
        return [k for k in self.keys if k.startswith(prefix)]

    async def delete_config(self, key: str, **_: object) -> bool:
        return self.keys.pop(key, None) is not None
