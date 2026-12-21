"""A record deleted while a history write waits on its lock is left unwritten; the rest of the batch is written and nothing raises.

Neo4j fails the whole statement when a lock it waited on belonged to a delete that then committed. Rerunning the batch meets the next
such delete, round after round under batch deletes, until the batch fails for every record in it.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from app.modules.attributes.history import merge
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider


class EntityNotFound(Exception):
    code = "Neo.ClientError.Statement.EntityNotFound"


class DeletingClient:
    """Each statement that reaches a doomed record fails as the delete it waited on commits; that record is then gone."""

    def __init__(self, doomed: set[str]) -> None:
        self.doomed = set(doomed)
        self.statements = 0

    async def execute_query(self, query: str, parameters: dict[str, Any] | None = None, **_: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        self.statements += 1
        ids = [row["id"] for row in (parameters or {}).get("rows", [])]
        hit = next((i for i in ids if i in self.doomed), None)
        if hit is not None:
            self.doomed.discard(hit)
            raise EntityNotFound(hit)
        return [{"id": i} for i in ids if not i.startswith("gone")]


def _provider(client: DeletingClient) -> Neo4jProvider:
    p = Neo4jProvider.__new__(Neo4jProvider)
    p.logger = MagicMock()
    p.client = client
    return p


def _rows(ids: list[str]) -> list[tuple[str, str, dict, None]]:
    return [(i, "c", merge(None, [{"k": "s", "f": "1", "t": "2", "at": 1, "by": None, "src": "a", "o": "source"}]), None) for i in ids]


async def test_neo4j_writes_the_rest_of_a_batch_whose_records_are_deleted_one_after_another() -> None:
    doomed = [f"gone{i}" for i in range(5)]
    live = ["live1", "live2"]
    client = DeletingClient(set(doomed))
    written = await _provider(client).cas_record_histories("o", _rows(sorted([*doomed, *live])))
    assert sorted(written) == live
    # the batch once, then each row once: bounded by the batch, whatever the number of deletes
    assert client.statements <= 1 + len(doomed) + len(live)


async def test_neo4j_raises_any_other_failure() -> None:
    class Down(DeletingClient):
        async def execute_query(self, *_: Any, **__: Any) -> list[dict[str, Any]]:  # noqa: ANN401
            raise ConnectionError("down")

    with pytest.raises(ConnectionError):
        await _provider(Down(set())).cas_record_histories("o", _rows(["live1"]))
