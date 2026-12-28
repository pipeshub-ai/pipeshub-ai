"""The record index's backfill checkpoints and the catalog page bounds, kept in the config store through
``ConfigurationService`` (never the key-value store directly). No catalog page is written under ``CATALOG_ROOT`` (v1)
any more: ``app.modules.attributes.catalog_store`` reads one only for a scope it has not saved, and its save deletes
them and seals the directory."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from app.modules.attributes.definition import InvalidAttribute

if TYPE_CHECKING:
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


def stored_page_bytes(page: list[Any]) -> int:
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
