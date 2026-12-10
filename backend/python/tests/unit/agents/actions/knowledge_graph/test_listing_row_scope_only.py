"""`knowledgegraph__list_files` on a turn bounded only by a scope an edition adds (no sources or collections picked):
it lists the rows across every source the person reads that the scope admits, not an empty answer or the sources."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app import edition_services
from app.agents.actions.knowledge_graph.ops import listing, scope
from app.agents.actions.knowledge_graph.ops.listing import execute_list_files

from .test_listing_row_scope import Rejects, _graph, _ids, _state

ROW_SCOPE_ONLY = {"apps": [], "kb": []}
EXTRA_KEY = "extraScopeIds"


@pytest.fixture(autouse=True)
def _edition_filter_key(monkeypatch: pytest.MonkeyPatch) -> None:
    # An edition adds its own request filter key; the scope it carries names no source.
    for module in (listing, scope):
        monkeypatch.setattr(module, "SCOPE_CARRIED_FILTER_KEYS", (*module.SCOPE_CARRIED_FILTER_KEYS, EXTRA_KEY))


def _row_scope_only_state() -> dict:
    return {**_state(_graph(), {**ROW_SCOPE_ONLY, EXTRA_KEY: ["s-1"]}), "kb": [], "has_knowledge": True}


@pytest.mark.parametrize("query", ["budget", None])
async def test_a_turn_bounded_only_by_a_row_scope_lists_what_it_admits(query) -> None:
    with patch.object(edition_services, "extra_request_scopes", AsyncMock(return_value=[Rejects("hr-2", "fin-1")])):
        ok, text = await execute_list_files(_row_scope_only_state(), query=query)
    assert ok is True
    assert _ids(text) == {"hr-1"}


async def test_a_row_scope_that_admits_nothing_still_names_nothing() -> None:
    scope = MagicMock()
    scope.admits.return_value = False
    with patch.object(edition_services, "extra_request_scopes", AsyncMock(return_value=[scope])):
        ok, text = await execute_list_files(_row_scope_only_state(), query=None)
    assert ok is True
    assert _ids(text) == set()


async def test_a_scoped_turn_whose_scope_resolves_to_nothing_lists_nothing() -> None:
    # A scope key with no scope behind it fails closed, as before.
    with patch.object(edition_services, "extra_request_scopes", AsyncMock(return_value=[])):
        ok, text = await execute_list_files(_row_scope_only_state(), query=None)
    assert ok is True
    assert _ids(text) == set()
