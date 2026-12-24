"""A connector's declaration on its app node, on PostgreSQL against a real database: the same answers as on Neo4j and
ArangoDB (``test_connector_declarations_real_backends.py``).

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.connectors.core.interfaces.connector.declaration import (
    ConnectorDeclaration,
    FieldDeclaration,
    Membership,
    RecordTypeDeclaration,
    RoleDeclaration,
    SourceField,
    parse_declaration,
)
from app.core.org_context import MissingOrgContext
from app.exceptions.graph_db_exceptions import GraphQueryError

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    from .test_access import World

pytestmark = pytest.mark.integration


def _site(points_field: str) -> ConnectorDeclaration:
    return ConnectorDeclaration(version=1, record_types=(
        RecordTypeDeclaration(
            "TICKET",
            roles=(RoleDeclaration("ASSIGNED_TO"), RoleDeclaration("REPORTED_BY")),
            fields=(FieldDeclaration("points", (SourceField(points_field, "Story Points"),)),),
            membership=Membership.parent_child(),
        ),
        RecordTypeDeclaration("ITERATION", membership=Membership.in_property("iterationIds")),
    ))


async def _apps(w: World, *keys: str) -> None:
    await w.nodes("apps", *({"_key": k, "name": "Jira", "type": "JIRA", "appGroup": "Atlassian", "scope": "team",
                             "isActive": True, "createdAtTimestamp": 1} for k in keys))


async def _stored(w: World, app: str) -> str | None:
    return await w.p._q(lambda tx: tx.fetchval(
        "SELECT doc->>'connectorDeclaration' FROM graph.nodes WHERE org_id = $1 AND coll = 'apps' AND id = $2", w.org, app), None)


async def test_the_declaration_round_trip(orgs: Callable[[], World], org_ctx: Callable[[str], AbstractContextManager]) -> None:
    w = orgs()
    with org_ctx(w.org):
        await _apps(w, "a", "b", "c")
        assert await w.p.get_connector_declarations(w.org, ["a", "b"]) == {"a": None, "b": None}
        assert await w.p.get_connector_declarations(w.org, []) == {}

        text = _site("customfield_10016").validate()
        assert await w.p.set_connector_declaration(w.org, "a", text) is True
        assert await w.p.set_connector_declaration(w.org, "a", text) is False      # unchanged: nothing written
        assert await w.p.get_connector_declarations(w.org, ["a"]) == {"a": text}

        await w.p.set_connector_declaration(w.org, "b", _site("customfield_10106").validate())
        stored = await w.p.get_connector_declarations(w.org, ["a", "b", "c"])
        assert {k: parse_declaration(v) for k, v in stored.items()} == {
            "a": _site("customfield_10016"), "b": _site("customfield_10106"), "c": None,
        }

        assert await w.p.set_connector_declaration(w.org, "a", _site("customfield_2").validate()) is True
        assert await _stored(w, "a") == _site("customfield_2").to_json()
        assert await w.p.set_connector_declaration(w.org, "missing", text) is None

        # The status write every sync makes leaves the declaration as it is.
        await w.p.batch_upsert_nodes([{"id": "a", "status": "SYNCING", "updatedAtTimestamp": 2}], "apps")
        assert await _stored(w, "a") == _site("customfield_2").to_json()


async def test_another_org_s_connector_is_neither_read_nor_written(
    orgs: Callable[[], World], org_ctx: Callable[[str], AbstractContextManager],
) -> None:
    mine, theirs = orgs(), orgs()
    with org_ctx(theirs.org):
        await _apps(theirs, "x")
    with org_ctx(mine.org):
        await _apps(mine, "a")
        text = _site("customfield_1").validate()
        assert await mine.p.set_connector_declaration(mine.org, "x", text) is None
        assert await mine.p.get_connector_declarations(mine.org, ["x", "a"]) == {"a": None}
    with org_ctx(theirs.org):
        assert await _stored(theirs, "x") is None
        assert await theirs.p.set_connector_declaration(theirs.org, "x", text) is True
    with org_ctx(mine.org):
        assert await mine.p.get_connector_declarations(mine.org, ["x"]) == {}


async def test_a_failed_read_raises_and_is_never_read_as_undeclared(
    orgs: Callable[[], World], org_ctx: Callable[[str], AbstractContextManager], monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = orgs()
    with org_ctx(w.org):
        await _apps(w, "a")

        async def down(*_: object, **__: object) -> None:
            raise ConnectionError("store down")

        with monkeypatch.context() as m:      # undone before the fixture's cleanup, which needs the store
            m.setattr(w.p._db, "run", down)
            with pytest.raises(GraphQueryError):
                await w.p.get_connector_declarations(w.org, ["a"])


@pytest.mark.parametrize(("name", "args"), [
    ("get_connector_declarations", ("org-1", ["a"])),
    ("set_connector_declaration", ("org-1", "a", "{}")),
])
async def test_a_call_without_an_org_fails_instead_of_answering_empty(pg_provider, name: str, args: tuple) -> None:
    with pytest.raises(MissingOrgContext):
        await getattr(pg_provider, name)(*args)
