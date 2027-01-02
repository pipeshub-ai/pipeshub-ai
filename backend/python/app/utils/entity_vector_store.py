"""The entity store behind the knowledge-graph entity tools, as one request (legacy) or one durable run sees it.

Shared by the query service's routes and the durable worker's assembly (DUR3-B2), so both loops offer
``search_entities`` and ``find_records_by_entity`` under the same rule.
"""

from __future__ import annotations

import inspect
import logging
from typing import Any

from app.services.model_identity.call_context import ModelCallContext, bind_call_context
from app.services.model_identity.principal import service_principal
from app.services.model_identity.workload import Workload
from app.utils.error_class import error_text, key_refusal_level


async def load_entity_vector_store(
    container: Any, logger_: Any, org_id: str | None,  # noqa: ANN401
) -> Any | None:  # noqa: ANN401
    """The entity store backing the knowledge-graph entity tools, or None.

    None hides the tools and their prompt paragraph: when the provider is
    missing or fails, and when *org_id*'s entities collection does not
    exist yet, so a deployment with nothing indexed does not pay for tools
    that can only come back empty. Never raises; chat must not fail over an
    optional dependency.
    """
    provider = getattr(container, "entity_vector_store", None)
    if provider is None:
        return None
    try:
        store = provider()
        if inspect.isawaitable(store):
            store = await store
        if store is None or not await store.collection_exists(org_id):
            return None
        return store
    except Exception as exc:
        logger_.warning("entity_vector_store unavailable: %s", error_text(exc))
        return None


async def warm_up_entity_vector_store(container: Any, logger_: Any) -> None:  # noqa: ANN401
    """Load the entity store's embedding models at startup. Loaded lazily,
    they used up the first entity search's deadline, which then dropped every
    match unchecked. Skipped without an entities collection: initialising
    would create one, and chat hides the tools until there is one. Never
    raises; a failed load is retried after the store's back-off, as a failed
    first search would be."""
    store = await load_entity_vector_store(container, logger_, None)
    if store is None:
        return
    await _wait_for_the_bundled_embedder(container, logger_)
    try:
        logger_.info("Warming up entity vector store in background")
        # The service's own work, with no org: unbound, it reads as a request that lost its org.
        with bind_call_context(ModelCallContext(principal=service_principal("warmup"), workload=Workload.SYSTEM)):
            await store.embedding_fingerprint()
        logger_.info("Entity vector store warmup complete")
    except Exception as exc:
        # A refused model key fails every retry too, so it follows the key's alert rule; anything else may pass by itself.
        level = key_refusal_level(exc) or logging.WARNING
        logger_.log(level, "Entity vector store warmup failed (a later search retries): %s", error_text(exc))


async def _wait_for_the_bundled_embedder(container: Any, logger_: Any) -> None:  # noqa: ANN401
    """When the deployment embeds with the bundled server, wait for it to listen: started with the stack, it binds its
    port only once its model is loaded, and a warm-up before that logged a warning for each refused attempt. Read as
    start-up reads the embedding models, with no org bound. Settings that cannot be read: no wait, the warm-up retries
    as it did."""
    from app.config.constants.ai_models import (
        LOCAL_EMBEDDING_PROVIDERS,
        embedder_in_use,
    )
    from app.edition_services import startup_embedding_configs
    from app.utils.embedding_server_client import wait_until_serving

    try:
        configs = await startup_embedding_configs(container.config_service())
    except Exception:
        return
    if embedder_in_use({"embedding": configs})[0] in LOCAL_EMBEDDING_PROVIDERS:
        await wait_until_serving(logger_)


__all__ = ["load_entity_vector_store", "warm_up_entity_vector_store"]
