"""With no date window, the statements the date windows touch are the text they were before the windows were added.

``fixtures/undated_statements.json`` pins the sha256 of each statement rendered on the code before the change: the
Neo4j entity candidate reads (every type and mode), the PostgreSQL person reads and the Knowledge listing filters, and
the ArangoDB ones whose text is pinned there. ``UPDATE_UNDATED_STATEMENTS=1`` rewrites the pinned entries from this
tree; run it only for a change that means to alter them. The ArangoDB candidate reads are also checked by shape (below):
with no window they carry no window line and the record read keeps its one-document array."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.models.entities import EntityType
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.common.utils import PERSON_ENTITY_TYPE
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.graph_db.postgres import entity_access
from app.services.graph_db.postgres.kg.listing import Params, filters_sql

FIXTURE = Path(__file__).parent / "fixtures" / "undated_statements.json"
ENTITY_TYPES = tuple(t.value for t in EntityType)
NEO4J_MODES = ({}, {"any_order": True}, {"by_key": True}, {"listed": True, "by_key": True})


def _text(build: object, *args: object, **kwargs: object) -> str:
    """The statement, or the refusal of a type the read does not serve (pinned too: the same types must refuse)."""
    try:
        return build(*args, **kwargs)  # type: ignore[operator]
    except Exception as exc:
        return f"refused: {type(exc).__name__}"


def _render() -> dict[str, str]:
    neo4j = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    arango = ArangoHTTPProvider(MagicMock(), MagicMock())
    out: dict[str, str] = {}
    for entity_type in ENTITY_TYPES:
        for mode in NEO4J_MODES:
            for record_types in (True, False):
                key = f"{entity_type}|{','.join(sorted(mode))}|{record_types}"
                arango_mode = {k: v for k, v in mode.items() if k != "any_order"}
                out[f"neo4j|{key}"] = _text(neo4j._permitted_entity_records_cypher, entity_type, role_test=record_types, **mode)
                out[f"arango|{key}"] = _text(arango._permitted_entity_records_aql, entity_type,
                                             filter_record_types=record_types, **arango_mode)
    for name in ("_PERSON_ANY_ORDER_SQL", "_PERSON_BY_KEY_SQL", "_PERSON_ANY_ORDER_LISTED_SQL", "_PERSON_BY_KEY_LISTED_SQL"):
        out[f"postgres|{name}"] = getattr(entity_access, name)
    for label, window in (("none", None), ("plain", {"gte": 1, "lte": 2})):
        out[f"neo4j-kh|{label}"] = repr(neo4j._kh_v2_filters_cypher(created_at=window, updated_at=window))
        out[f"arango-kh|{label}"] = repr(arango._kh_v2_filters_aql(created_at=window, updated_at=window))
        out[f"postgres-kh|{label}"] = filters_sql({"created_at": window, "updated_at": window} if window else {}, Params())
    return out


def _digests() -> dict[str, str]:
    return {key: hashlib.sha256(text.encode()).hexdigest() for key, text in sorted(_render().items())}


def test_undated_statements_are_the_text_they_were() -> None:
    got = _digests()
    if os.environ.get("UPDATE_UNDATED_STATEMENTS") == "1":
        pinned = json.loads(FIXTURE.read_text())
        FIXTURE.write_text(json.dumps({key: got[key] for key in pinned}, indent=1, sort_keys=True) + "\n")
    pinned = json.loads(FIXTURE.read_text())
    assert pinned and set(pinned) <= set(got)
    assert [key for key in pinned if got[key] != pinned[key]] == []


WINDOW = {"source_created_after_ms": 1, "source_created_before_ms": 2}


async def _arango_reads(entity_type: str, time_range: dict | None) -> list[str]:
    """The candidate statements ``get_permitted_entity_records`` runs for one ref, as sent."""
    arango = ArangoHTTPProvider(MagicMock(), MagicMock())
    sent: list[str] = []

    async def walk(query: str, *_: object, **__: object) -> dict:
        sent.append(query)
        return {}

    arango._walk_permitted_windows = walk  # type: ignore[method-assign]
    modes = ({}, {"any_order": True}, {"by_key": True}, {"listed": True, "by_key": True})
    for mode in modes if entity_type == PERSON_ENTITY_TYPE else modes[:2]:     # by key pages person refs only
        await arango.get_permitted_entity_records(
            [{"id": "e1", "type": entity_type, "connectorIds": ["c1"]}], "org-1", "user-1",
            app_level_connector_ids=[], time_range=time_range, **mode)
    return sent


def _window_lines(statement: str) -> list[str]:
    return [line for line in statement.splitlines() if "@sourceCreated" in line]


@pytest.mark.asyncio
@pytest.mark.parametrize("entity_type", ["record", PERSON_ENTITY_TYPE, "topic"])
async def test_arango_candidate_reads_gain_only_the_window_lines(entity_type: str) -> None:
    undated, dated = await _arango_reads(entity_type, None), await _arango_reads(entity_type, WINDOW)
    assert undated and len(undated) == len(dated)
    for plain, windowed in zip(undated, dated, strict=True):
        assert not _window_lines(plain) and "FOR rec IN [one]" not in plain
        assert _window_lines(windowed)
        if entity_type == "record":
            assert "? [one] : []" in plain and "? [one] : []" not in windowed
            continue
        # Each window condition is a line of its own, added to the statement and nothing else changed.
        assert [line for line in windowed.splitlines() if line not in _window_lines(windowed)] == plain.splitlines()
