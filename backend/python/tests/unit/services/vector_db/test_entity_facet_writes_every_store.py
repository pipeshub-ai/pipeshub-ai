"""The facet backfill writes ``metadata.<facet>`` keys by id. Every store must
merge such a key into the point's metadata, never store it as a literal
top-level key a filter on ``metadata.recordType`` would not see."""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from app.models.entities import ENTITY_FACET_FIELDS
from app.services.vector_db.filters import split_metadata_keys
from app.services.vector_db.opensearch.utils import OpenSearchUtils
from app.services.vector_db.pgvector.writes import _merge_args
from app.services.vector_db.redis.redis_vector import RedisVectorService

FACETS = {f"metadata.{facet}": value for facet, value in zip(ENTITY_FACET_FIELDS, ("RELEASE", "EPIC", "PROJECT"))}


def test_the_facet_keys_split_into_the_metadata() -> None:
    top, nested = split_metadata_keys({**FACETS, "connectorIds": ["c1"]})
    assert top == {"connectorIds": ["c1"]}
    assert nested == {"recordType": "RELEASE", "itemType": "EPIC", "groupType": "PROJECT"}


def test_opensearch_nests_them_into_the_partial_document() -> None:
    assert OpenSearchUtils.nest_dotted_keys(FACETS) == {
        "metadata": {"recordType": "RELEASE", "itemType": "EPIC", "groupType": "PROJECT"},
    }


def test_pgvector_merges_them_into_the_metadata_key_by_key() -> None:
    doc, content = _merge_args(FACETS)
    assert json.loads(doc) == {"metadata": {"recordType": "RELEASE", "itemType": "EPIC", "groupType": "PROJECT"}}
    assert content is None


class _Pipeline:
    def __init__(self) -> None:
        self.commands: list[tuple[Any, ...]] = []

    def execute_command(self, *args: Any) -> None:  # noqa: ANN401
        self.commands.append(args)

    async def execute(self) -> list[int]:
        return [1 for _ in self.commands]


@pytest.mark.asyncio
async def test_redis_writes_them_as_the_metadata_hash_fields_it_indexes() -> None:
    pipeline = _Pipeline()
    store = object.__new__(RedisVectorService)
    store.client = SimpleNamespace(pipeline=lambda **_: pipeline)

    await store._hset_keys("entities", FACETS, ["k1"])

    (command,) = pipeline.commands
    assert command[:2] == ("HSET", "k1")
    assert dict(zip(command[2::2], command[3::2])) == {
        "metadata_recordType": "RELEASE", "metadata_itemType": "EPIC", "metadata_groupType": "PROJECT",
    }
