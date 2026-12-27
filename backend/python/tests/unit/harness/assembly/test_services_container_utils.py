"""The agent-harness worker opens its stores through the ``ContainerUtils`` the service containers use."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

from app import edition
from app.harness.assembly import services

if TYPE_CHECKING:
    import pytest


def test_the_worker_builds_with_the_class_of_every_service_container() -> None:
    from app.edition_containers import (
        ConnectorAppContainer,
        IndexingAppContainer,
        QueryAppContainer,
    )

    built = type(services._utils())
    for container in (QueryAppContainer, ConnectorAppContainer, IndexingAppContainer):
        assert type(container.container_utils) is built, container.__name__


async def test_the_worker_opens_the_graph_through_the_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    utils = MagicMock()
    utils.create_graph_provider = AsyncMock(return_value="graph")
    monkeypatch.setattr(edition, "container_utils", lambda: utils)
    logger, config, cache = logging.getLogger("t"), object(), object()

    assert await services._graph_provider(logger, config, cache) == "graph"
    utils.create_graph_provider.assert_awaited_once_with(
        logger=logger, config_service=config, accessible_records_cache=cache
    )


async def test_the_worker_builds_its_entity_store_with_the_process_registry() -> None:
    from app.modules.transformers.entity_vectorstore import EntityVectorStore

    store = await services._entity_vector_store(MagicMock(), MagicMock(), MagicMock(), MagicMock())

    assert isinstance(store, EntityVectorStore)
    assert services.HarnessServices.entity_vector_store.kwargs["collection_registry"] is (
        services.HarnessServices.collection_registry
    )
