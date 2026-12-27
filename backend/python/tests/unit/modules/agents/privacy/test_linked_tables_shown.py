"""A SQL table's linked tables are named to the model with it, so the answer's label names them as shown
(`chat_helpers.linked_tables_shown`), under every key a fetched or found table carries them."""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from app.harness.citations import CitationJournal
from app.models.blocks import GroupType
from app.modules.agents.privacy.sources_read import sources_read_of_state
from app.utils.chat_helpers import (
    _fk_lines_text,
    build_message_content_array,
    linked_tables_shown,
    note_read_neighbours,
    note_search_neighbours,
)


def _fk(record_id: str, **fields: str) -> dict[str, str]:
    return {"record_id": record_id, "sourceColumn": "a", "targetColumn": "b", **fields}


@pytest.mark.parametrize(
    "key",
    [
        "fk_parent_record_ids", "fk_child_record_ids", "fk_parent_relations", "fk_child_relations",
        "implicit_fk_parent_relations", "implicit_fk_child_relations",
    ],
)
def test_each_key_of_linked_tables_is_noted(key: str) -> None:
    with patch("app.utils.chat_helpers.note_shown") as shown:
        linked_tables_shown({key: [_fk("t-2"), {"no": "id"}, "not a link"]})
    shown.assert_called_once_with(records=["t-2"])


def test_a_table_with_no_links_notes_nothing() -> None:
    with patch("app.utils.chat_helpers.note_shown") as shown:
        linked_tables_shown({"fk_parent_record_ids": [], "concept_context_record_ids": ["t-9"]})
    shown.assert_not_called()


def test_the_tables_a_concept_context_names_are_noted_with_it() -> None:
    with patch("app.utils.chat_helpers.note_shown") as shown:
        linked_tables_shown({"concept_context": "* Shared Business Concepts", "concept_context_record_ids": ["t-9"]})
    shown.assert_called_once_with(records=["t-9"])


def test_the_foreign_key_text_notes_the_tables_it_names() -> None:
    record = {
        "record_type": "SQL_TABLE",
        "fk_parent_record_ids": [_fk("t-parent", parentTable="customers")],
        "fk_child_record_ids": [_fk("t-child", childTable="items")],
    }
    with patch("app.utils.chat_helpers.note_shown") as shown:
        _fk_lines_text(record)
    shown.assert_called_once_with(records=["t-parent", "t-child"])


def test_every_record_a_search_result_prints_beside_its_hits_is_among_what_was_read() -> None:
    records = {
        "v1": {
            "id": "r-hit", "context_metadata": "Record ID: r-hit",
            "node_relations": [{"record_id": "r-child", "record_name": "Child", "labels": ["CHILD"]}],
            "address_links": {"mentioned_in": [{"record_id": "r-from", "record_name": "From"}],
                              "links_to": [{"record_id": "r-to", "record_name": "To"}]},
        },
        "v2": {"id": "r-not-shown", "node_relations": [{"record_id": "r-other", "record_name": "Other"}]},
    }
    units = [{
        "virtual_record_id": "v1", "block_type": GroupType.TABLE.value, "block_index": 0, "block_group_index": 0,
        "content": ("orders", []), "parent_node_relation": {"record_id": "r-parent", "record_name": "Parent"},
        "fk_parent_relations": [_fk("r-table", parentTable="customers")],
    }]
    parts, _ = build_message_content_array(units, records)
    text = "".join(item["text"] for part in parts for item in part if item["type"] == "text")
    printed = set(re.findall(r"\br-(?:hit|child|from|to|parent|table)\b", text))
    state: dict[str, Any] = {"known_record_ids": {"r-hit"}}
    note_search_neighbours(state, units, records)

    assert printed == {"r-hit", "r-child", "r-from", "r-to", "r-parent", "r-table"}
    assert sources_read_of_state(state) == {"recordIds": sorted(printed), "complete": True}
    # A durable run journals them, so its label names them too.
    delta = CitationJournal(SimpleNamespace(tool_state=state, root_agent_spec=None)).delta("c1")
    assert delta is not None and set(delta["knownRecordIds"]) == printed


_LOCATION = (
    "Drive (App ID: app-1) -> Plans (2026) (Record Group ID: g-1) -> Other (App ID: app-2) -> Folder (Record ID: r-dir)"
)


@pytest.mark.parametrize("read_by_id", [False, True])
def test_the_folders_and_groups_a_location_line_names_are_among_what_was_read(read_by_id: bool) -> None:
    """The record's own app is left out: whoever may open the record sees it."""
    record = {"id": "r-hit", "connector_id": "app-1", "context_metadata": f"Record ID: r-hit\nLocation: {_LOCATION}"}
    state: dict[str, Any] = {}
    if read_by_id:
        note_read_neighbours(state, record)
    else:
        note_search_neighbours(state, [{"virtual_record_id": "v1"}], {"v1": record})
    assert sources_read_of_state(state)["recordIds"] == ["app-2", "g-1", "r-dir"]


def test_the_location_line_of_a_related_record_is_read_from_its_header() -> None:
    """A related record holds only its header, so its own app is the one the header says."""
    def header(folder: str) -> str:
        return (
            f"Record ID: r-x\nConnector ID: app-1\n"
            f"Location: Drive (App ID: app-1) -> A name\nof two lines (Record Group ID: g-{folder}) -> F (Record ID: r-{folder})"
        )

    record = {"id": "r-hit", "context_metadata": "Record ID: r-hit",
              "node_relations": [{"record_id": "r-child", "context_metadata": header("child-dir")}]}
    unit = {"virtual_record_id": "v1", "parent_node_relation": {
        "record_id": "r-parent", "context_metadata": header("parent-dir"),
    }}
    state: dict[str, Any] = {}
    note_search_neighbours(state, [unit], {"v1": record})
    assert sources_read_of_state(state)["recordIds"] == [
        "g-child-dir", "g-parent-dir", "r-child", "r-child-dir", "r-parent", "r-parent-dir",
    ]


def test_the_products_a_deal_names_are_among_what_was_read() -> None:
    record = {"id": "r-deal", "context_metadata": (
        "Products in this deal:\n* [1] from records/r-product; product: Widget; qty: 2\n"
        "DealInfo relations:\n* [1] from organizations/org-9; stage: Won"
    )}
    state: dict[str, Any] = {}
    note_read_neighbours(state, record)
    assert sources_read_of_state(state)["recordIds"] == ["r-product"]
