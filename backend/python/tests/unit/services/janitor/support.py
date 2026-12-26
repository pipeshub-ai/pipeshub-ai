"""An in-memory graph with the generic primitives the cleanup tasks use, and a context to run a task batch in."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from app.services.janitor.settings import RetentionSettings, TaskSettings
from app.services.janitor.state import AttemptLedger, TaskState
from app.services.janitor.task import JanitorContext

NOW = 1_800_000_000_000
DAY = 86_400_000


class FakeGraph:
    def __init__(self, orgs: list[str] | None = None) -> None:
        self.orgs = orgs if orgs is not None else ["org-a"]
        self.docs: dict[str, dict[str, dict[str, Any]]] = {}
        self.edges: list[tuple[str, str, str]] = []
        self.fail_on: set[str] = set()

    def put(self, coll: str, key: str, **fields: object) -> None:
        self.docs.setdefault(coll, {})[key] = {"_key": key, **fields}

    def link(self, edge_coll: str, src: str, dst: str) -> None:
        self.edges.append((edge_coll, src, dst))

    def has(self, coll: str, key: str) -> bool:
        return key in self.docs.get(coll, {})

    def _check(self, op: str) -> None:
        if op in self.fail_on:
            raise RuntimeError(op)

    async def get_all_orgs(self, active: bool = True, is_external: bool = False, raise_on_error: bool = False) -> list[dict]:
        self._check("get_all_orgs")
        return [] if is_external else [{"_key": o} for o in self.orgs]

    async def get_document(self, key: str, coll: str, transaction: str | None = None, *, raise_on_error: bool = False) -> dict | None:
        self._check("get_document")
        doc = self.docs.get(coll, {}).get(key)
        return dict(doc) if doc else None

    async def get_documents_paginated(
        self, collection: str, skip: int = 0, limit: int = 100, filters: dict | None = None, sort_field: str = "_key",
        after_key: str | None = None, raise_on_error: bool = False, return_fields: list | None = None,
    ) -> list[dict]:
        self._check("get_documents_paginated")
        docs = sorted(self.docs.get(collection, {}).values(), key=lambda d: d["_key"])
        docs = [d for d in docs if all(d.get(k) == v for k, v in (filters or {}).items())]
        if after_key is not None:
            docs = [d for d in docs if d["_key"] > after_key]
        return [dict(d) for d in docs[skip: skip + limit]]

    async def get_nodes_by_filters(
        self, collection: str, filters: dict, return_fields: list | None = None, transaction: str | None = None,
        *, raise_on_error: bool = False,
    ) -> list[dict]:
        self._check("get_nodes_by_filters")
        return [dict(d) for d in self.docs.get(collection, {}).values() if all(d.get(k) == v for k, v in filters.items())]

    async def get_edges_from_node(self, node_id: str, edge_collection: str, raise_on_error: bool = False) -> list[dict]:
        return [{"_from": s, "_to": t} for c, s, t in self.edges if c == edge_collection and s == node_id]

    async def get_edges_to_node(self, node_id: str, edge_collection: str, raise_on_error: bool = False) -> list[dict]:
        return [{"_from": s, "_to": t} for c, s, t in self.edges if c == edge_collection and t == node_id]

    async def update_node(self, key: str, coll: str, updates: dict) -> bool:
        self.docs[coll][key].update(updates)
        return True

    async def delete_nodes(self, keys: list[str], coll: str, transaction: str | None = None) -> bool:
        self._check("delete_nodes")
        for key in keys:
            self.docs.get(coll, {}).pop(key, None)
        return True

    async def delete_nodes_and_edges(self, keys: list[str], coll: str, graph_name: str = "", transaction: str | None = None) -> None:
        self._check("delete_nodes_and_edges")
        ids = {f"{coll}/{k}" for k in keys}
        self.edges = [e for e in self.edges if e[1] not in ids and e[2] not in ids]
        await self.delete_nodes(keys, coll)

    async def delete_node_if_match(self, key: str, coll: str, expected: dict, transaction: str | None = None) -> bool:
        doc = self.docs.get(coll, {}).get(key)
        if not doc or any(doc.get(k) != v for k, v in expected.items()):
            return False
        await self.delete_nodes_and_edges([key], coll)
        return True


def make_ctx(
    graph: object, *, cursor: dict | None = None, dry_run: bool = False, raw: dict | None = None,
    env: dict[str, str] | None = None, config: object = None,
) -> JanitorContext:
    return JanitorContext(
        app_container=MagicMock(),
        graph_provider=graph,
        config_service=MagicMock(),
        raw_config_service=config if config is not None else AsyncMock(),
        settings=RetentionSettings.from_config(raw or {}, env=env or {}),
        task=TaskSettings(enabled=True, dry_run=dry_run),
        cursor=cursor or {},
        attempts=AttemptLedger(TaskState(), now_ms=NOW),
        now_ms=NOW,
        logger=logging.getLogger("test.janitor"),
    )
