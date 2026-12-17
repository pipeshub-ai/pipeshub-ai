"""Folder filter values are checked wherever sync filters are validated."""

import copy
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.connectors.api.router import (
    _normalize_filter_sections,
    _require_filter_sections_are_objects,
    _validate_sync_filter_selections,
)


def _registry() -> AsyncMock:
    registry = AsyncMock()
    registry.get_connector_metadata = AsyncMock(
        return_value={"config": {"filters": {"sync": {"schema": {"fields": [{"name": "folder_paths"}]}}}}}
    )
    return registry


def _config(value: object) -> dict:
    return {"filters": {"sync": {"values": {"folder_paths": {"operator": "in", "value": value}}}}}


async def test_a_folder_that_climbs_out_of_the_share_is_a_400() -> None:
    with pytest.raises(HTTPException) as exc_info:
        await _validate_sync_filter_selections(_registry(), "SMB", _config(["../../etc"]), "saving")

    assert exc_info.value.status_code == 400
    assert '"../../etc"' in exc_info.value.detail


async def test_a_folder_inside_the_share_is_accepted() -> None:
    await _validate_sync_filter_selections(_registry(), "SMB", _config(["finance/restricted"]), "saving")


@pytest.mark.parametrize("values", ["x", ["folder_paths"], 3])
def test_filter_values_that_are_not_an_object_are_a_400(values: object) -> None:
    with pytest.raises(HTTPException) as exc_info:
        _require_filter_sections_are_objects({"sync": {"values": values}})

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "filters.sync.values must be an object"


@pytest.mark.parametrize("filters", [{"sync": {"values": {}}}, {"indexing": {"values": None}}, {"sync": {}}])
def test_filter_values_that_are_an_object_or_unset_are_accepted(filters: dict) -> None:
    _require_filter_sections_are_objects(filters)


def _normalized(filters: dict) -> dict:
    _require_filter_sections_are_objects(filters)
    _normalize_filter_sections(filters)
    return filters


_MANUAL = {"key": "enable_manual_sync", "type": "boolean", "operator": "is", "value": True}


def test_a_readable_indexing_filter_saved_beside_values_is_moved_into_values() -> None:
    files = {"operator": "is", "type": "boolean", "value": False}
    filters = _normalized({
        # A boolean indexing filter gets its type and operator first, so it is readable and moved too.
        "indexing": {"enable_manual_sync": {"value": True}, "files": dict(files)},
    })
    assert filters == {
        "indexing": {"values": {"enable_manual_sync": {"type": "boolean", "operator": "is", "value": True}, "files": files}},
    }


def test_a_sync_filter_beside_values_is_stored_as_sent() -> None:
    # Moved, a readable sync filter would change the sync scope (a full sync owed) or meet validation it never met.
    sent = {"sync": {"values": {}, "folder_ids": {"operator": "in", "type": "multiselect", "value": ["a"]}}}
    assert _normalized(copy.deepcopy(sent)) == sent


@pytest.mark.parametrize("entry", [
    {"operator": "in", "value": ["123"]},  # no type
    {"type": "list", "operator": "", "value": ["123"]},  # values but no operator
    {"type": "multiselect", "operator": "no_such_operator", "value": ["123"]},  # an operator the model refuses
])
def test_an_indexing_filter_beside_values_a_strict_load_refuses_stays_where_it_was_sent(entry: dict) -> None:
    # Moved, it would stop a strict loader's sync; left beside values it is ignored, as before.
    sent = {"indexing": {"values": {}, "folder_ids": entry}}
    assert _normalized(copy.deepcopy(sent)) == sent


def test_a_filter_already_in_values_wins_over_one_beside_it() -> None:
    off = {**_MANUAL, "value": False}
    filters = _normalized({"indexing": {"values": {"enable_manual_sync": dict(_MANUAL)}, "enable_manual_sync": off}})
    assert filters == {"indexing": {"values": {"enable_manual_sync": _MANUAL}}}


@pytest.mark.parametrize("entry", [{"value": True}, {"operator": "is", "value": True}, {"type": "boolean", "value": True}])
def test_a_boolean_indexing_filter_without_type_or_operator_gets_them(entry: dict) -> None:
    filters = _normalized({"indexing": {"values": {"enable_manual_sync": entry}}})
    assert filters["indexing"]["values"]["enable_manual_sync"] == {"type": "boolean", "operator": "is", "value": True}


def test_other_filters_are_left_as_sent() -> None:
    sent = {
        # A sync filter without type, as some callers still send them.
        "sync": {"values": {"folder_paths": {"operator": "in", "value": ["a"]},
                            # The dashboard's never-configured row: an empty operator, a type and a range of nulls.
                            "modified": {"operator": "", "type": "datetime", "value": {"start": None, "end": None}}}},
        "indexing": {"values": {"enable_manual_sync": dict(_MANUAL), "files": {"type": "string", "value": True},
                                "pages": {"operator": "", "type": "boolean", "value": None}}},
    }
    assert _normalized(copy.deepcopy(sent)) == sent


def test_keys_beside_values_that_are_not_filters_are_kept() -> None:
    sent = {"sync": {"values": {}, "schema": {"fields": []}}, "indexing": {"values": {}, "note": "x"}}
    assert _normalized(copy.deepcopy(sent)) == sent
