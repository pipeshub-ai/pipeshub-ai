"""``record_projection``: the field list a projected ``get_records_by_record_ids`` reads (sorted, keys left to the store), and
the names it refuses before they reach a query."""

from __future__ import annotations

import pytest

from app.services.graph_db.interface.graph_db_provider import record_projection


def test_none_reads_every_field_and_a_list_is_sorted_without_the_keys() -> None:
    assert record_projection(None) is None
    assert record_projection(["mimeType", "_key", "recordName", "id", "mimeType", "_id"]) == ("mimeType", "recordName")
    assert record_projection([]) == ()


@pytest.mark.parametrize("name", ["a b", "x}", "doc->>k", "", "1abc", "r.name", "n`"])
def test_a_name_that_is_not_a_plain_identifier_is_refused(name: str) -> None:
    with pytest.raises(ValueError, match="not a record field name"):
        record_projection(["recordName", name])
