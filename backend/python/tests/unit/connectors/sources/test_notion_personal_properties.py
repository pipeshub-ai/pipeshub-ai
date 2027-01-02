"""Notion Personal reads data source properties the way the team connector does.

It is built on the team connector but runs its own sync: a sync that walks rows without the property steps around
the walks saves every row with no values, and reads nothing the retype guard owes.
"""

from __future__ import annotations

import ast
import inspect
import textwrap
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.sources.notion.connector import NotionConnector
from app.connectors.sources.notion_personal.connector import NotionPersonalConnector
from app.models import entities
from app.services.graph_db import attr_rev
from tests.unit.connectors.sources.test_notion_personal_connector import (
    _FILTERS,
    _make_connector,
)

_PROPERTY_STEPS = ("_load_property_definitions", "_reread_owed_data_sources", "_record_property_coverage")
_WALKS = ("_sync_objects_by_type",)


def _steps(connector: NotionPersonalConnector) -> list[str]:
    order: list[str] = []

    def step(name: str) -> AsyncMock:
        async def run(*args: Any, **_: Any) -> None:  # noqa: ANN401
            order.append(f"{name}:{args[0]}" if args and isinstance(args[0], str) else name)
        return AsyncMock(side_effect=run)

    for name in (*_PROPERTY_STEPS, *_WALKS, "_sync_users", "_finish_sync", "_assert_required_capabilities",
                 "ensure_creator_user_app_relation"):
        setattr(connector, name, step(name))
    connector._get_fresh_datasource = AsyncMock()
    connector.creator_email = "me@example.com"
    return order


async def test_a_personal_sync_reads_the_definitions_before_the_walks_and_the_owed_reads_and_coverage_after() -> None:
    connector = _make_connector()
    order = _steps(connector)
    with patch(_FILTERS, AsyncMock(return_value=(None, None))):
        await connector._run_sync_once()
    assert order == [
        "_assert_required_capabilities", "ensure_creator_user_app_relation", "_sync_users",
        "_load_property_definitions", "_sync_objects_by_type:data_source", "_sync_objects_by_type:page",
        "_reread_owed_data_sources", "_record_property_coverage", "_finish_sync",
    ]


def test_personal_values_go_through_the_claim_writer_as_the_team_connector_s_do(monkeypatch: pytest.MonkeyPatch) -> None:
    # Its row saves leave the map to the claim writer (``_set_row_values``, ``_write_row_values``): outside it, a
    # row upsert would write only the chunk of this save and the retype guard would never read the rows again.
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.NOTION, Connectors.NOTION_PERSONAL}))
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)
    assert entities.writes_claims(Connectors.NOTION_PERSONAL) == entities.writes_claims(Connectors.NOTION) is True


def _calls(function: object) -> set[str]:
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    return {n.func.attr for n in ast.walk(tree)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}


@pytest.mark.parametrize("connector", [NotionConnector, NotionPersonalConnector])
def test_no_notion_sync_walks_records_outside_the_one_sequence(connector: type[NotionConnector]) -> None:
    called = _calls(connector._run_sync_once)
    assert "_walk_records" in called
    assert not called & {*_WALKS, *_PROPERTY_STEPS}, "a sync walks rows outside _walk_records"
