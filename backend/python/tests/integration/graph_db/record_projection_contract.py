"""What ``get_records_by_record_ids(fields=...)`` answers, the same on every store: the records the whole read returns,
each restricted to the asked fields and its key (``RECORD_KEY_FIELDS``), a field a record lacks still absent. A field name
that is not a plain identifier is refused before any read, whatever ``raise_on_error`` says."""

from __future__ import annotations

from typing import Any

import pytest

from app.services.graph_db.interface.graph_db_provider import RECORD_KEY_FIELDS

ASKED = ["recordName", "mimeType", "virtualRecordId", "noSuchField"]


def _key(doc: dict[str, Any]) -> str:
    return str(doc.get("_key") or doc.get("id"))


async def assert_projection_matches_the_whole_read(graph: Any, record_ids: list[str], org_id: str, *, expect: int) -> None:  # noqa: ANN401
    whole = {_key(d): d for d in await graph.get_records_by_record_ids(record_ids, org_id, raise_on_error=True)}
    assert len(whole) == expect, f"the whole read found {len(whole)} of the {expect} live records of the org"
    part = {_key(d): d for d in await graph.get_records_by_record_ids(record_ids, org_id, raise_on_error=True, fields=ASKED)}
    assert set(part) == set(whole), "a projection returns the same records"
    for key, doc in whole.items():
        assert part[key] == {k: v for k, v in doc.items() if k in ASKED or k in RECORD_KEY_FIELDS}, key
        assert "noSuchField" not in part[key]
    keys_only = await graph.get_records_by_record_ids(record_ids, org_id, raise_on_error=True, fields=[])
    assert {_key(d) for d in keys_only} == set(whole) and all(set(d) <= RECORD_KEY_FIELDS for d in keys_only)
    for bad in (["recordName} RETURN 1 //"], ["a b"], ["doc->>x"]):
        with pytest.raises(ValueError, match="not a record field name"):
            await graph.get_records_by_record_ids(record_ids, org_id, fields=bad)
