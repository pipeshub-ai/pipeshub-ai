"""A delete that Neo4j refuses for memory is sent again in parts: each part is a write of its own for the link keys it changes."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

from neo4j.exceptions import Neo4jError

from app.services.graph_db.common.link_marks import collecting_tokened_keys
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider


async def test_each_part_of_a_split_delete_gives_its_keys_a_token_of_its_own() -> None:
    """The reconciler may have read an earlier part's token already: with the same one again it would take the later change for looked at."""
    tokens: dict[str, str] = {}

    async def execute(_query: str, *, parameters: dict[str, Any], txn_id: str | None = None) -> list[dict[str, Any]]:
        if len(parameters["keys"]) > 2:
            raise Neo4jError._hydrate_neo4j(code="Neo.TransientError.General.MemoryPoolOutOfMemoryError", message="memory limit reached")
        tokens.update(dict.fromkeys(parameters["keys"], parameters["link_token"]))
        return [{"deleted_count": len(parameters["keys"]), "linkTokened": [["org", f"key-of-{k}"] for k in parameters["keys"]]}]

    provider = Neo4jProvider.__new__(Neo4jProvider)
    provider.logger, provider.client = MagicMock(), MagicMock(execute_query=execute)
    rows: list[dict[str, Any]] = []
    with collecting_tokened_keys() as tokened:
        splits = await provider._delete_in_halves("DELETE", ["a", "b", "c", "d"], rows, name="keys", node="(n:Record)")

    assert (sum(row["deleted_count"] for row in rows), splits) == (4, 1)
    assert tokens["a"] == tokens["b"] != tokens["c"] == tokens["d"]
    assert tokened == {("org", f"key-of-{k}") for k in "abcd"}
