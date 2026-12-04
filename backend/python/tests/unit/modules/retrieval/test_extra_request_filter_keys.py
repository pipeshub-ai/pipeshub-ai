"""Request filter keys a build may add: none by default, so the keys kept apart from metadata terms are the standard ones; a
key a build adds is kept as the request carried it and is not turned into a metadata term."""

import importlib.util
from unittest.mock import patch

import pytest

import app.modules.retrieval.retrieval_service as rs
from app import edition
from app.services.graph_db.interface.graph_db_provider import ALLOWED_FILTER_KEYS


IS_OSS = importlib.util.find_spec("ee") is None

STANDARD = frozenset({"recordGroups", "records", "recordsExact", "selectionApps"})


@pytest.mark.skipif(not IS_OSS, reason="a build that adds keys fills the tuple")
def test_the_oss_default_adds_no_key() -> None:
    assert edition.EXTRA_REQUEST_FILTER_KEYS == ()
    assert rs._SELECTION_REQUEST_KEYS == STANDARD | frozenset(ALLOWED_FILTER_KEYS)


def test_the_request_keys_are_the_standard_ones_the_bounds_and_the_editions_keys() -> None:
    assert rs._SELECTION_REQUEST_KEYS == STANDARD | frozenset(ALLOWED_FILTER_KEYS) | frozenset(
        edition.EXTRA_REQUEST_FILTER_KEYS
    )


def test_an_unknown_key_is_a_lowercased_metadata_term() -> None:
    with patch.object(rs, "_SELECTION_REQUEST_KEYS", STANDARD | frozenset(ALLOWED_FILTER_KEYS)):
        assert rs._graph_filters({"Unlisted": ["a"], "records": ["r"]}) == {"unlisted": ["a"]}


def test_a_key_a_build_adds_keeps_its_case_and_is_not_a_metadata_term() -> None:
    with patch.object(rs, "_SELECTION_REQUEST_KEYS", STANDARD | frozenset(ALLOWED_FILTER_KEYS) | {"Extra"}):
        assert rs._graph_filters({"Extra": ["a"], "records": ["r"], "Other": ["b"]}) == {"other": ["b"]}


class TestLimitsRows:
    """A turn that carries a key a build adds is limited, and the key is part of what the limit is cached by."""

    def test_with_no_extra_key_an_unknown_key_limits_nothing_and_changes_no_cache_key(self) -> None:
        import app.modules.retrieval.selection_scope as sel

        with patch.object(sel, "EXTRA_REQUEST_FILTER_KEYS", ()), patch.object(
            sel, "ALLOWED_FILTER_KEYS", {"projectApps": "apps"}
        ):
            assert sel.limits_rows({"Extra": ["a"]}) is False
            assert sel.limits_rows({"apps": ["a"]}) is False
            assert sel.limits_rows({"projectApps": []}) is True
            assert sel.limits_rows({"records": ["r"]}) is True
            assert sel.row_limit_key({"Extra": ["a"], "records": ["r"], "apps": ["a"]}) == (
                ("apps", ("a",)), ("records", ("r",)),
            )
            assert sel.row_limit_key(None) == ()

    def test_a_key_a_build_adds_limits_the_turn_and_is_in_its_cache_key(self) -> None:
        import app.modules.retrieval.selection_scope as sel

        with patch.object(sel, "EXTRA_REQUEST_FILTER_KEYS", ("Extra",)), patch.object(
            sel, "ALLOWED_FILTER_KEYS", {"projectApps": "apps"}
        ):
            assert sel.limits_rows({"Extra": ["a"]}) is True
            assert sel.limits_rows({"Extra": []}) is True
            assert sel.limits_rows({"apps": ["a"]}) is False
            assert sel.row_limit_key({"Extra": ["b", "a"]}) == (("Extra", ("a", "b")),)
            assert sel.row_limit_key({"Extra": ["a"]}) != sel.row_limit_key({"Extra": ["b"]})
