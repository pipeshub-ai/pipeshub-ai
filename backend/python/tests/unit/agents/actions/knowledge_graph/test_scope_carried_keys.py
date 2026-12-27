"""The filter keys the agent knowledge operations carry from a turn into its scope: the server-set bounds, plus any
request key a build adds. With none added they are the bounds alone; a key a build adds reaches the scope."""

import importlib.util
from unittest.mock import patch

import pytest

from app import edition
from app.agents.actions.knowledge_graph.ops import listing, scope
from app.services.graph_db.interface import graph_db_provider as gdp

IS_OSS = importlib.util.find_spec("ee") is None


def test_the_carried_keys_are_the_bounds_and_the_keys_the_build_adds() -> None:
    assert gdp.SCOPE_CARRIED_FILTER_KEYS == (*gdp.ALLOWED_FILTER_KEYS, *edition.EXTRA_REQUEST_FILTER_KEYS)


@pytest.mark.skipif(not IS_OSS, reason="a build that adds request keys fills the tuple")
def test_the_oss_default_carries_the_bounds_alone() -> None:
    assert gdp.SCOPE_CARRIED_FILTER_KEYS == tuple(gdp.ALLOWED_FILTER_KEYS)


BOUNDS = tuple(gdp.ALLOWED_FILTER_KEYS)
WITH_EXTRA = (*BOUNDS, "Extra")


def _state(filters: dict) -> dict:
    return {"filters": filters, "apps": ["app-1"], "kb": [], "is_placeholder_agent": False}


def test_the_search_scope_carries_an_added_key() -> None:
    with patch.object(scope, "SCOPE_CARRIED_FILTER_KEYS", WITH_EXTRA):
        carried = scope.search_scope(_state({"apps": ["app-1"], "Extra": ["t1"]}))
    assert carried.passthrough["Extra"] == ("t1",)


def test_the_search_scope_drops_an_unlisted_key() -> None:
    with patch.object(scope, "SCOPE_CARRIED_FILTER_KEYS", BOUNDS):
        carried = scope.search_scope(_state({"apps": ["app-1"], "Extra": ["t1"]}))
    assert "Extra" not in carried.passthrough


def test_a_navigation_with_only_an_added_key_is_limited() -> None:
    state = _state({"Extra": ["t1"]})
    with patch.object(scope, "SCOPE_CARRIED_FILTER_KEYS", WITH_EXTRA):
        assert scope._navigation_is_limited(state) is True
    with patch.object(scope, "SCOPE_CARRIED_FILTER_KEYS", BOUNDS):
        assert scope._navigation_is_limited(state) is False


def test_the_listing_reads_the_same_carried_keys() -> None:
    assert tuple(listing.SCOPE_CARRIED_FILTER_KEYS) == tuple(gdp.SCOPE_CARRIED_FILTER_KEYS)
