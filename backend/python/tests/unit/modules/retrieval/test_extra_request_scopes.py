"""An extension point in the retrieval path that adds row-level scopes and does nothing by default. The default is
pinned here, and the hook is shown to take effect when something fills it."""

import importlib.util
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.modules.retrieval.selection_scope as mod
from app import edition_services
from app.modules.retrieval.selection_scope import resolve_request_scopes
from app.services.graph_db.interface.graph_db_provider import AccessCheck

if TYPE_CHECKING:
    from collections.abc import Iterator

IS_OSS = importlib.util.find_spec("ee") is None
ORIGINAL_HOOK = edition_services.extra_request_scopes


def _provider() -> MagicMock:
    provider = MagicMock()
    provider.check_access = AsyncMock(return_value=AccessCheck(node_ids=frozenset({"f1"})))
    provider.get_selection_nodes = AsyncMock(
        return_value={"groups": [], "records": [{"id": "r1", "vrid": "v1", "connectorId": "app-1"}]}
    )
    provider.get_nodes_by_field_in = AsyncMock(return_value=[])
    return provider


@pytest.fixture(autouse=True)
def _no_edition_scopes() -> "Iterator[None]":
    """What an unextended build resolves, whichever build runs this; a test that wants a scope injects its own."""
    with patch.object(edition_services, "extra_request_scopes", AsyncMock(return_value=[])):
        yield


@pytest.fixture(autouse=True)
def _clear_memo() -> "Iterator[None]":
    mod._memo.clear()
    yield
    mod._memo.clear()


class _Refuses:
    """A row scope that admits nothing."""

    def admits(self, row) -> bool:
        return False


class TestExtraRequestScopes:
    @pytest.mark.skipif(not IS_OSS, reason="a build that adds scopes fills the hook")
    @pytest.mark.asyncio
    async def test_the_oss_default_adds_no_scope(self) -> None:
        assert await ORIGINAL_HOOK(_provider(), "u", "o", {"records": ["f1"]}) == []

    @pytest.mark.asyncio
    async def test_a_request_resolves_to_exactly_its_selection_and_bounds_by_default(self) -> None:
        selection, scopes = await resolve_request_scopes(_provider(), "u", "o", {
            "records": ["f1"], "allowedApps": ["app-1"], "projectApps": ["app-1"],
        })
        assert len(scopes) == 3
        assert scopes[0] is selection

    @pytest.mark.asyncio
    async def test_no_selection_and_no_bound_leaves_no_scope(self) -> None:
        selection, scopes = await resolve_request_scopes(_provider(), "u", "o", {"apps": ["app-1"]})
        assert selection is None
        assert scopes == []

    @pytest.mark.asyncio
    async def test_a_scope_the_hook_returns_is_added_after_the_bounds_and_receives_the_request(self) -> None:
        extra = _Refuses()
        hook = AsyncMock(return_value=[extra])
        provider = _provider()
        filters = {"records": ["f1"], "projectApps": ["app-1"]}
        with patch.object(edition_services, "extra_request_scopes", hook):
            selection, scopes = await resolve_request_scopes(provider, "u", "o", filters)
        hook.assert_awaited_once_with(provider, "u", "o", filters)
        assert len(scopes) == 3
        assert scopes[0] is selection
        assert scopes[-1] is extra

    @pytest.mark.asyncio
    async def test_a_scope_the_hook_returns_applies_even_without_a_selection(self) -> None:
        extra = _Refuses()
        with patch.object(edition_services, "extra_request_scopes", AsyncMock(return_value=[extra])):
            selection, scopes = await resolve_request_scopes(_provider(), "u", "o", {"apps": ["app-1"]})
        assert selection is None
        assert scopes == [extra]
