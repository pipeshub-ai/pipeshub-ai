"""With no author filter, the Knowledge listing's ``filters.applied`` has the same keys as before the filter existed (no
``authorIds``, not even null); with one, it echoes the ids as sent."""
from __future__ import annotations

import json

from app.connectors.sources.localKB.api.knowledge_hub_models import (
    AppliedFilters,
    FiltersInfo,
)

# The keys main's AppliedFilters serialises, null or not.
MAIN_KEYS = [
    "q", "nodeTypes", "recordTypes", "origins", "connectorIds", "indexingStatus",
    "createdAt", "updatedAt", "size", "sortBy", "sortOrder",
]


def test_an_unfiltered_listing_has_mains_applied_keys_and_no_author_ids() -> None:
    applied = json.loads(FiltersInfo(applied=AppliedFilters()).model_dump_json(by_alias=True))["applied"]
    assert list(applied) == MAIN_KEYS
    assert "authorIds" not in applied
    assert "authorIds" not in AppliedFilters(q="x").model_dump()


def test_a_filtered_listing_echoes_the_author_ids_as_sent() -> None:
    sent = ["u-2", "p-1"]
    applied = json.loads(FiltersInfo(applied=AppliedFilters(authorIds=sent)).model_dump_json(by_alias=True))["applied"]
    assert applied["authorIds"] == sent
    assert [k for k in applied if k != "authorIds"] == MAIN_KEYS


def test_an_empty_author_list_sent_is_echoed() -> None:
    assert AppliedFilters(authorIds=[]).model_dump()["authorIds"] == []


def test_an_unfiltered_listing_has_no_modifier_ids_key() -> None:
    assert "modifierIds" not in AppliedFilters(q="x").model_dump()
    applied = json.loads(FiltersInfo(applied=AppliedFilters(authorIds=["u-1"])).model_dump_json(by_alias=True))["applied"]
    assert "modifierIds" not in applied


def test_a_filtered_listing_echoes_the_modifier_ids_as_sent() -> None:
    sent = ["u-2", "p-1"]
    applied = json.loads(FiltersInfo(applied=AppliedFilters(modifierIds=sent)).model_dump_json(by_alias=True))["applied"]
    assert applied["modifierIds"] == sent
    assert [k for k in applied if k != "modifierIds"] == MAIN_KEYS
