"""``get_record_parent_adjacency(raise_on_error=True)`` lets a caller tell a failed read from a record with no parents.

The classify stage needs it: the folder trail is part of what it sends the model and of the stage's fingerprint, so a
store that was down must fail the job, not classify the file as one kept in no folder. The default still answers the
empty adjacency, so the location trails of search results are unchanged."""
from __future__ import annotations

from typing import Any

import pytest

from tests.unit.services.graph_db.test_connector_listings_raise import (
    ORG,
    STORES,
    _Down,
    _failure_lines,
    _org,  # noqa: F401 - the org the PostgreSQL provider reads
)

_EMPTY = {"nodes": {}, "parents": {}}


@pytest.mark.parametrize("store", list(STORES))
class TestRaiseOnError:
    async def test_a_failed_read_answers_the_empty_adjacency_by_default(self, store: str) -> None:
        provider = STORES[store]("down")
        assert await provider.get_record_parent_adjacency(["r1"], ORG) == _EMPTY
        assert len(_failure_lines(provider)) == 1

    async def test_a_failed_read_raises_when_asked_and_logs_nothing(self, store: str) -> None:
        provider = STORES[store]("down")
        with pytest.raises(_Down):
            await provider.get_record_parent_adjacency(["r1"], ORG, raise_on_error=True)
        assert _failure_lines(provider) == []

    async def test_a_record_with_no_parents_is_unchanged(self, store: str) -> None:
        provider = STORES[store]("up")
        assert await provider.get_record_parent_adjacency(["r1"], ORG, raise_on_error=True) == _EMPTY


@pytest.mark.parametrize(("store", "attribute"), [("neo4j", "client"), ("arango", "http_client")])
async def test_a_store_with_no_client_raises_when_asked(store: str, attribute: str) -> None:
    provider: Any = STORES[store]("up")
    setattr(provider, attribute, None)
    assert await provider.get_record_parent_adjacency(["r1"], ORG) == _EMPTY
    with pytest.raises(RuntimeError, match="not connected"):
        await provider.get_record_parent_adjacency(["r1"], ORG, raise_on_error=True)
