"""``find_records`` ``describe`` for a name that is not a declared field: the
attributes of that name in the sources the asker can read.

The catalog is never listed. A lookup answers one name with at most
``MAX_MATCHES`` attributes, each labelled with its source so two same-named
fields of different tools stay apart.
"""

from __future__ import annotations

import asyncio
import logging
from difflib import get_close_matches
from typing import TYPE_CHECKING

from app.modules.attributes.catalog_store import GenerationalCatalogStore
from app.modules.record_index.catalog import (
    MAX_MATCHES,
    AttributeMatch,
    CatalogCache,
    closest_by_spelling,
)
from app.modules.record_index.packs import pack_registry
from app.modules.retrieval.record_fields import FIELDS

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from app.config.configuration_service import ConfigurationService

logger = logging.getLogger(__name__)

LOOKUP_UNAVAILABLE = "Attribute lookup did not run (the attribute catalog could not be read); this is not an empty result."
NOT_FILTERABLE_YET = "These attributes are listed for reference: find_records cannot filter or group on them yet."

_caches: dict[int, tuple[CatalogCache, GenerationalCatalogStore]] = {}


def not_declared_line(name: str) -> str:
    """What describe answered before attributes could be looked up: the declared fields, and the nearest one."""
    near = get_close_matches(name.lower(), list(FIELDS), n=1, cutoff=0.75)
    hint = f" (did you mean {near[0]}?)" if near else ""
    return f'"{name}" is not a declared field{hint}; fields: {", ".join(sorted(FIELDS))}'


def _match_line(m: AttributeMatch, app_names: Mapping[str, str]) -> str:
    d = m.definition
    source = app_names.get(d.connector_id) or d.connector_name or "every source"
    return f"- {d.label} ({d.type.value}, from {source}; key {d.key})"


def catalog_cache(config: ConfigurationService) -> CatalogCache:
    """The process's cache of org catalogs read through ``config``."""
    return _cache_and_store(config)[0]


def catalog_store(config: ConfigurationService) -> GenerationalCatalogStore:
    """The store ``catalog_cache(config)`` reads through. A scope read from it again shares the generations the cache's
    load already parsed, so confirming an unchanged scope costs its pointer read alone."""
    return _cache_and_store(config)[1]


def _cache_and_store(config: ConfigurationService) -> tuple[CatalogCache, GenerationalCatalogStore]:
    pair = _caches.get(id(config))
    if pair is None:
        store = GenerationalCatalogStore(config)
        pair = _caches[id(config)] = (CatalogCache(store), store)
    return pair


async def describe_attributes(
    config: ConfigurationService | None, org_id: str, readable_connectors: Iterable[str],
    names: Iterable[str], app_names: Mapping[str, str], *, correlation_id: str = "",
) -> list[str]:
    names = list(names)
    if not names:
        return []
    if config is None:
        return [LOOKUP_UNAVAILABLE]
    try:
        catalog = await catalog_cache(config).catalog(org_id)
    except Exception as exc:
        logger.warning("record query %s: attribute catalog not read (%s)", correlation_id, type(exc).__name__)
        return [LOOKUP_UNAVAILABLE]
    # A domain pack's attributes are found by the same lookup as a source's own; adding by key is idempotent.
    catalog.add(pack_registry().attributes(org_id))
    readable = list(readable_connectors)
    lines: list[str] = []
    found_any = False
    for name in names:
        matches = catalog.search(name, readable, limit=MAX_MATCHES)
        logger.debug("record query %s: attribute lookup matched %d", correlation_id, len(matches))
        if matches:
            found_any = True
            lines.append(f'Attributes named like "{name}":')
            lines += [_match_line(m, app_names) for m in matches]
            continue
        lines.append(not_declared_line(name))
        # Comparing spellings over a catalog of thousands takes a while, so it runs off the event loop, over a list
        # taken here: another request may add to the cached catalog meanwhile.
        closest = await asyncio.to_thread(closest_by_spelling, name, catalog.visible(readable), limit=MAX_MATCHES)
        if not closest:
            lines.append(f'No attribute named like "{name}" in the sources you can open.')
            continue
        found_any = True
        lines.append(f'Closest attributes to "{name}":')
        lines += [_match_line(m, app_names) for m in closest]
    if found_any:
        lines.append(NOT_FILTERABLE_YET)
    return lines
