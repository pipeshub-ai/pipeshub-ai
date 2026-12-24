"""The catalog and backfill checkpoints, kept in the config store through
``ConfigurationService`` (never the key-value store directly)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from app.config.configuration_service import delete_config_confirmed
from app.modules.attributes.definition import InvalidAttribute
from app.modules.record_index.catalog import (
    AttributeDefinition,
    definitions_from_rows,
    definitions_to_rows,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from app.config.configuration_service import ConfigurationService

CATALOG_ROOT = "/services/recordIndex/catalog"
CHECKPOINT_ROOT = "/services/recordIndex/backfill"
#: Definitions per stored page of a scope. A definition is about 300 bytes, so a page stays near 150 KB at most:
#: a source's thousands of custom fields never become one value past a store's request limit (etcd's is 1.5 MiB).
CATALOG_PAGE_SIZE = 500
#: Bytes a page may take in the store. The encrypted store writes ``json.dumps(page)`` (ASCII, so every non-ASCII
#: character becomes a 6- or 12-byte escape) as hex ``iv:ciphertext:tag``, twice that plus the iv and tag; etcd refuses a
#: request past 1,572,864 bytes, and the key and request envelope need room too.
CATALOG_PAGE_MAX_STORED_BYTES = 1_200_000
#: Hex iv (24), hex tag (32) and two separators around the hex ciphertext.
_CIPHER_OVERHEAD = 58


class StoreWriteFailed(RuntimeError):
    """The config store did not save a value; the caller must not act as if it had."""


def stored_page_bytes(page: list[dict[str, Any]]) -> int:
    """What the encrypted store writes for ``page``: its default ``json.dumps``, hex-encrypted."""
    return 2 * len(json.dumps(page)) + _CIPHER_OVERHEAD


def paginate(rows: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Rows in pages of at most ``CATALOG_PAGE_SIZE`` rows and ``CATALOG_PAGE_MAX_STORED_BYTES`` stored bytes."""
    pages: list[list[dict[str, Any]]] = []
    page: list[dict[str, Any]] = []
    plain = 2  # the brackets
    for row in rows:
        row_plain = len(json.dumps(row)) + 2  # the ", " before it, counted for the first row too: an upper bound
        if 2 * (2 + row_plain) + _CIPHER_OVERHEAD > CATALOG_PAGE_MAX_STORED_BYTES:
            raise InvalidAttribute(f"definition {row.get('key')!r} is larger than a catalog page")
        if page and (len(page) >= CATALOG_PAGE_SIZE
                     or 2 * (plain + row_plain) + _CIPHER_OVERHEAD > CATALOG_PAGE_MAX_STORED_BYTES):
            pages.append(page)
            page, plain = [], 2
        page.append(row)
        plain += row_plain
    if page:
        pages.append(page)
    return pages


def _scope_slug(scope: str) -> str:
    return "any" if scope == "*" else scope


class ConfigCatalogStore:
    def __init__(self, config: ConfigurationService) -> None:
        self._config = config

    async def load(self, org_id: str) -> list[AttributeDefinition]:
        """Every scope of the org. A store failure raises: a scope read as empty would answer "no such attribute"
        for a source whose attributes exist."""
        out: list[AttributeDefinition] = []
        # The trailing slash: the store lists a directory by its own prefix scan, but matches a bare prefix by
        # reading every key it holds, and a bare prefix also takes in another org whose id starts with this one.
        for key in await self._config.list_keys_in_directory(f"{CATALOG_ROOT}/{org_id}/"):
            out.extend(definitions_from_rows(await self._config.get_config(key, use_cache=False, raise_on_error=True)))
        return out

    async def save_scope(self, org_id: str, scope: str, definitions: Sequence[AttributeDefinition]) -> None:
        """Store the scope in key order as pages ``paginate`` bounds by rows and by stored bytes, writing only a page that
        changed and then deleting the pages past the new last one, so a sync whose fields did not change writes
        nothing.

        The pages are not written together. While a save of a scope over ``CATALOG_PAGE_SIZE`` fields is between
        two page writes, a field added or removed before the last page moves definitions across a page boundary:
        a reader in that window may see one twice (harmless, the catalog keys them) or miss one, and answers that
        one describe without it. The next read after the save sees every definition. Generation pages behind a
        pointer key, which give every reader one snapshot, are the follow-up in docs/record-index.md."""
        directory = f"{CATALOG_ROOT}/{org_id}/{_scope_slug(scope)}/"
        rows = sorted(definitions_to_rows(definitions), key=lambda row: str(row["key"]))
        pages = paginate(rows)
        stored = set(await self._config.list_keys_in_directory(directory))
        wanted = [f"{directory}{n:05d}" for n in range(len(pages))]
        for key, page in zip(wanted, pages):
            if key in stored and await self._config.get_config(key, use_cache=False, raise_on_error=True) == page:
                continue
            try:
                saved = await self._config.update_config(key, lambda _current, page=page: page)
            except ConnectionError as e:  # the store refused the write, as a False from it did
                raise StoreWriteFailed(f"catalog scope {scope} of org {org_id} was not saved") from e
            if not saved:
                raise StoreWriteFailed(f"catalog scope {scope} of org {org_id} was not saved")
        for key in sorted(stored - set(wanted)):
            if not await delete_config_confirmed(self._config, key):
                raise StoreWriteFailed(f"catalog scope {scope} of org {org_id} kept a page it no longer has")


class ConfigCheckpointStore:
    """One checkpoint per (org, connector): ``{"after": last key written, "done": bool}``."""

    def __init__(self, config: ConfigurationService) -> None:
        self._config = config

    @staticmethod
    def _key(org_id: str, connector_id: str) -> str:
        return f"{CHECKPOINT_ROOT}/{org_id}/{connector_id}"

    async def load(self, org_id: str, connector_id: str) -> dict[str, Any]:
        """The saved checkpoint, or ``{}`` when there is none. A store failure raises: read as none, a finished or
        far-advanced backfill would start over and save over its checkpoint."""
        raw = await self._config.get_config(self._key(org_id, connector_id), use_cache=False, raise_on_error=True)
        return raw if isinstance(raw, dict) else {}

    async def save(self, org_id: str, connector_id: str, checkpoint: dict[str, Any]) -> None:
        try:
            saved = await self._config.update_config(self._key(org_id, connector_id), lambda _current: checkpoint)
        except ConnectionError as e:  # the store refused the write, as a False from it did
            raise StoreWriteFailed(f"backfill checkpoint of connector {connector_id} was not saved") from e
        if not saved:
            raise StoreWriteFailed(f"backfill checkpoint of connector {connector_id} was not saved")


class InMemoryCheckpointStore:
    def __init__(self) -> None:
        self.saved: dict[tuple[str, str], dict[str, Any]] = {}

    async def load(self, org_id: str, connector_id: str) -> dict[str, Any]:
        return dict(self.saved.get((org_id, connector_id), {}))

    async def save(self, org_id: str, connector_id: str, checkpoint: dict[str, Any]) -> None:
        self.saved[(org_id, connector_id)] = dict(checkpoint)
