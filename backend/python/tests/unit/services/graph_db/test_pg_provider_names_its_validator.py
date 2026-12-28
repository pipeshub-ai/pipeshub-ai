"""A PostgreSQL provider names the validator its writes are checked with: every shared writer uses ``_validator``.

A build whose registry adds node fields sets its own validator on its provider subclass; a writer that still checked with the
shared registry would refuse those fields. The store is a fake ``_q`` (no database).
"""
from __future__ import annotations

import json
from typing import Any

import pytest

from app.core.org_context import for_org
from app.schema.node_validator import NodeSchemaValidator, SchemaValidationError
from app.services.graph_db.conditions import Cond
from app.services.graph_db.postgres.base import PgBase
from app.services.graph_db.postgres.provider import PostgresGraphProvider

ORG, KEY, APPS = "org-1", "app-1", "apps"
EXTRA = {"addedByThisBuild": True}      # a field the shared registry does not list
_FULL = {"name": "w1", "type": "Web", "appGroup": "Web", "scope": "team", "isActive": True, "createdAtTimestamp": 1}

WRITERS = {
    "update_node": lambda p: p.update_node(KEY, APPS, dict(EXTRA)),
    "update_node_fields_if": lambda p: p.update_node_fields_if(KEY, APPS, dict(EXTRA), [Cond("scope", "eq", "team")]),
    "update_node_fields_if_match": lambda p: p.update_node_fields_if_match(KEY, APPS, dict(EXTRA), {"scope": "team"}),
    "update_nodes_if": lambda p: p.update_nodes_if(APPS, {KEY: dict(EXTRA)}, [Cond("scope", "eq", "team")]),
    "batch_update_nodes": lambda p: p.batch_update_nodes([{"id": KEY, **EXTRA}], APPS),
    "batch_upsert_nodes": lambda p: p.batch_upsert_nodes([{"id": KEY, **_FULL, **EXTRA}], APPS),
    "create_node_if_absent": lambda p: p.create_node_if_absent(KEY, APPS, {**_FULL, **EXTRA}),
    "update_node_if_match": lambda p: p.update_node_if_match(KEY, APPS, {**_FULL, **EXTRA}, "scope", "team"),
}


class _AllowsTheExtraField(NodeSchemaValidator):
    def _drop(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in payload.items() if k not in EXTRA}

    def validate_node(self, collection: str, node: dict[str, Any]) -> None:
        super().validate_node(collection, self._drop(node))

    def validate_node_update(self, collection: str, updates: dict[str, Any]) -> None:
        super().validate_node_update(collection, self._drop(updates))

    def validate_node_upsert(self, collection: str, node: dict[str, Any]) -> list[str]:
        return super().validate_node_upsert(collection, self._drop(node))


class _ThisBuildsProvider(PostgresGraphProvider):
    _validator = _AllowsTheExtraField()


class _Tx:
    async def fetch(self, *_a: Any) -> list[dict]:  # noqa: ANN401
        return [{"id": KEY, "doc": json.dumps({"id": KEY})}]

    async def fetchval(self, *_a: Any) -> int:  # noqa: ANN401
        return 1

    async def fetchrow(self, *_a: Any) -> None:  # noqa: ANN401
        return None

    async def execute(self, *_a: Any) -> None:  # noqa: ANN401
        return None


def _provider(cls: type[PostgresGraphProvider]) -> tuple[PostgresGraphProvider, list[dict]]:
    provider = cls.__new__(cls)
    calls: list[dict] = []

    async def q(fn: Any, transaction: str | None = None, **kw: Any) -> Any:  # noqa: ANN401
        calls.append(kw)
        return await fn(_Tx())

    provider._q = q  # type: ignore[method-assign]
    return provider, calls


@pytest.fixture(autouse=True)
def _strict(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "strict")


def test_the_shared_provider_checks_with_the_shared_registry() -> None:
    assert type(PgBase._validator) is NodeSchemaValidator
    assert PostgresGraphProvider._validator is PgBase._validator


@pytest.mark.asyncio
@pytest.mark.parametrize("writer", sorted(WRITERS))
async def test_a_writer_checks_with_the_providers_validator(writer: str) -> None:
    shared, calls = _provider(PostgresGraphProvider)
    with for_org(ORG, job="t"), pytest.raises(SchemaValidationError):
        await WRITERS[writer](shared)
    assert not [c for c in calls if c.get("write")], "a refused write reached the store"
    named, calls = _provider(_ThisBuildsProvider)
    with for_org(ORG, job="t"):
        await WRITERS[writer](named)
    assert [c for c in calls if c.get("write")], "the write did not reach the store"
