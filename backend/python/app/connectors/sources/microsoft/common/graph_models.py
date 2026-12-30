"""Load the Graph SDK's model classes off the event loop.

The SDK imports its models inside the methods that parse an answer. ``Entity``, the base of nearly everything Graph
returns, imports every kind of entity there, so the first answer a process parses held the event loop for seconds.
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor

from msgraph.generated.models.entity import Entity

# One thread of its own: connectors that start together queue here for one load, instead of each holding a thread of
# the loop's default executor, which name lookups need too.
_loader = ThreadPoolExecutor(max_workers=1, thread_name_prefix="graph-models")
_loaded = False


def _import_models() -> None:
    global _loaded  # noqa: PLW0603 - loaded once for the process
    if _loaded:
        return
    Entity().get_field_deserializers()
    _loaded = True


async def load_graph_models() -> None:
    """Await this before a connector's first Graph call. Only the first load in a process does any work."""
    if not _loaded:
        await asyncio.get_running_loop().run_in_executor(_loader, _import_models)
