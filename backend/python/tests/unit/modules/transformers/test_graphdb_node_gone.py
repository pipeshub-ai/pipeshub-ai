"""A category, topic or language that is deleted while a record is being linked to it (the delete of the connector that alone used it): the record's step writes the nodes again and
is repeated as a whole, a limited number of times."""

from unittest.mock import AsyncMock

import pytest

import app.modules.transformers.graphdb as graphdb_module
from app.exceptions.graph_db_exceptions import TaxonomyNodeGoneError
from app.modules.entity_resolution.models import TOPIC, ResolvedEntity

from .test_graphdb_entity_resolution import (
    TOPICS,
    _metadata,
    _resolution_with_spellings,
    _transformer,
    _tx_store,
)

FOUND = ResolvedEntity(kind=TOPIC, key="t1", name="Plan", normalized="plan", is_new=False, decision="matched", extracted_names=["Plan"])


def _step(gone: int) -> tuple:
    """The transformer, its store whose topic links are refused ``gone`` times, and the provider that writes the shared nodes."""
    store, provider = _tx_store(), AsyncMock()
    refusals = iter([TaxonomyNodeGoneError("gone")] * gone)

    async def create(edges: list, collection: str, *args: object, **kwargs: object) -> None:
        if collection == "belongsToTopic" and (refused := next(refusals, None)):
            raise refused
    store.batch_create_edges = AsyncMock(side_effect=create)
    transformer = _transformer(store, provider)
    provider.is_write_conflict = lambda e: False
    return transformer, store, provider


def _topic_writes(store) -> int:
    return sum(1 for call in store.batch_create_edges.await_args_list if call.args[1] == "belongsToTopic")


async def test_a_node_that_went_is_written_again_and_the_step_repeated() -> None:
    transformer, store, provider = _step(gone=1)
    await transformer.save_metadata_to_db("rec-1", _metadata(topics=["Plan"]), "vr-1", resolution=_resolution_with_spellings(FOUND))
    (call,) = provider.create_taxonomy_node_if_absent.await_args_list      # not on the first try: the node was there when the topic was resolved
    assert call.args[0] == TOPICS and call.args[1]["id"] == "t1" and _topic_writes(store) == 2
    transformer.logger.error.assert_not_called()


async def test_the_step_is_given_up_in_the_end() -> None:
    transformer, store, _ = _step(gone=99)
    with pytest.raises(TaxonomyNodeGoneError):
        await transformer.save_metadata_to_db("rec-1", _metadata(topics=["Plan"]), "vr-1", resolution=_resolution_with_spellings(FOUND))
    assert _topic_writes(store) == graphdb_module._NODE_GONE_ATTEMPTS


async def test_a_record_without_a_resolution_is_repeated_too() -> None:
    transformer, store, _ = _step(gone=1)
    await transformer.save_metadata_to_db("rec-1", _metadata(topics=["Plan"]), "vr-1")
    assert _topic_writes(store) == 2


async def test_a_node_written_again_gets_the_aliases_it_had() -> None:
    """The resolver knew "Roadmap" as an alias of the topic: found by that name before, it has to be found so again."""
    known = ResolvedEntity(
        kind=TOPIC, key="t1", name="Plan", normalized="plan", is_new=False, decision="matched", extracted_names=["Roadmap"], aliases=["Roadmap"],
    )
    transformer, _, provider = _step(gone=1)
    await transformer.save_metadata_to_db("rec-1", _metadata(topics=["Roadmap"]), "vr-1", resolution=_resolution_with_spellings(known))
    (call,) = provider.add_taxonomy_aliases.await_args_list
    assert call.args == (TOPICS, "t1", ["Roadmap"], ["roadmap"])
