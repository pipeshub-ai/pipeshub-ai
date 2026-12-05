"""An extra family of server-set bounds, ANDed on every hit like the others. Every test injects the edition's value
(this file passes unchanged in a build that fills the family); the empty OSS default is pinned apart and only where
this is the OSS build."""

import importlib.util
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.modules.retrieval.selection_scope as mod
from app import edition
from app.modules.retrieval.selection_scope import (
    SERVER_SET_FILTER_KEYS,
    allowed_filters,
    resolve_request_scopes,
)
from app.services.graph_db.interface.graph_db_provider import (
    AGENT_BOUND_FILTER_KEYS,
    ALLOWED_FILTER_KEYS,
    CONNECTION_BOUND_FILTER_KEYS,
    EXTRA_BOUND_FILTER_KEYS,
    PROJECT_BOUND_FILTER_KEYS,
    AccessCheck,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

IS_OSS = importlib.util.find_spec("ee") is None

NINE_KEYS = {
    "allowedApps", "allowedRecordGroups", "allowedRecords",
    "projectApps", "projectRecordGroups", "projectRecords",
    "connectionApps", "connectionRecordGroups", "connectionRecords",
}


def _provider() -> MagicMock:
    provider = MagicMock()
    provider.check_access = AsyncMock(return_value=AccessCheck(node_ids=frozenset({"f1"})))
    provider.get_selection_nodes = AsyncMock(
        return_value={"groups": [], "records": [{"id": "r1", "vrid": "v1", "connectorId": "app-1"}]}
    )
    provider.get_nodes_by_field_in = AsyncMock(return_value=[])
    return provider


def _nine() -> dict[str, str]:
    return {**AGENT_BOUND_FILTER_KEYS, **PROJECT_BOUND_FILTER_KEYS, **CONNECTION_BOUND_FILTER_KEYS}


@pytest.fixture(autouse=True)
def _clear_memo() -> "Iterator[None]":
    mod._memo.clear()
    yield
    mod._memo.clear()


@pytest.fixture(autouse=True)
def _no_extra_family() -> "Iterator[None]":
    """The standard three families only, whatever this build adds; a test that wants a family injects it."""
    with patch.object(mod, "EXTRA_BOUND_FILTER_KEYS", {}), patch.object(mod, "ALLOWED_FILTER_KEYS", _nine()):
        yield


class TestExtraBoundFamily:
    @pytest.mark.skipif(not IS_OSS, reason="a build that adds a family fills it")
    def test_the_oss_default_family_is_empty(self) -> None:
        assert edition.EXTRA_BOUND_FILTER_KEYS == {}
        assert EXTRA_BOUND_FILTER_KEYS == {}
        assert set(ALLOWED_FILTER_KEYS) == NINE_KEYS
        assert set(SERVER_SET_FILTER_KEYS) == NINE_KEYS | {"selectionApps"}

    def test_the_provider_folds_the_editions_family_into_the_allowed_keys(self) -> None:
        assert EXTRA_BOUND_FILTER_KEYS == dict(edition.EXTRA_BOUND_FILTER_KEYS)
        assert set(ALLOWED_FILTER_KEYS) == NINE_KEYS | set(edition.EXTRA_BOUND_FILTER_KEYS)

    def test_the_three_standard_families_are_the_nine_keys(self) -> None:
        assert set(_nine()) == NINE_KEYS

    def test_a_request_with_no_bound_has_no_bounds(self) -> None:
        assert allowed_filters({"apps": ["a"], "records": ["r"]}) == []
        assert allowed_filters({"extraRecords": ["r"]}) == []  # with no family injected, the key means nothing

    def test_the_three_families_give_one_bound_each(self) -> None:
        bounds = allowed_filters({"allowedApps": ["a"], "projectRecords": ["r"], "connectionApps": ["c"]})
        assert bounds == [
            {"apps": ["a"], "recordGroups": [], "records": []},
            {"apps": [], "recordGroups": [], "records": ["r"]},
            {"apps": ["c"], "recordGroups": [], "records": []},
        ]

    def test_an_extra_family_gives_a_bound_of_its_own_after_the_others(self) -> None:
        extra = {"extraApps": "apps", "extraRecordGroups": "recordGroups", "extraRecords": "records"}
        with patch.object(mod, "EXTRA_BOUND_FILTER_KEYS", extra):
            bounds = allowed_filters({"projectApps": ["a"], "extraRecords": ["r"]})
        assert bounds == [
            {"apps": ["a"], "recordGroups": [], "records": []},
            {"apps": [], "recordGroups": [], "records": ["r"]},
        ]

    def test_an_extra_family_that_is_present_and_lists_nothing_is_a_bound_that_admits_nothing(self) -> None:
        with patch.object(mod, "EXTRA_BOUND_FILTER_KEYS", {"extraRecords": "records"}):
            assert allowed_filters({"extraRecords": []}) == [{"apps": [], "recordGroups": [], "records": []}]

    @pytest.mark.asyncio
    async def test_an_extra_bound_is_anded_with_the_selection_and_the_other_bounds(self) -> None:
        extra = {"extraApps": "apps", "extraRecordGroups": "recordGroups", "extraRecords": "records"}
        provider = _provider()
        with patch.object(mod, "EXTRA_BOUND_FILTER_KEYS", extra):
            selection, scopes = await resolve_request_scopes(provider, "u", "o", {
                "records": ["f1"], "projectApps": ["app-1"], "extraApps": ["app-2"],
            })
        assert len(scopes) == 3
        row = {"id": "r1", "connectorId": "app-1", "groupIds": []}
        assert scopes[0].admits(row) and scopes[1].admits(row)
        assert not scopes[2].admits(row)
