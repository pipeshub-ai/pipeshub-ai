"""Frozen: the v1 attribute catalog code of commit c2c731c50c (#6912), the oldest build that reads and writes v1.

Do not edit. A test pins this file's hash: the v1 seal is proved against what that build does, not against today's code.
Copied unchanged from that commit's ``backend/python/app/modules/record_index/catalog.py`` (the enums, the definition,
``definitions_to_rows`` and ``definitions_from_rows``) and ``backend/python/app/modules/record_index/stores.py``
(``ConfigCatalogStore``); only the imports are gathered here. ``delete_config_confirmed`` is the configuration
service's own, as that build called it.
"""
# ruff: noqa

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING

from app.config.configuration_service import delete_config_confirmed

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService

FROZEN_AT = "c2c731c50c9df335fe6bb52a71568598c00e5a21"

KEY_SEPARATOR = "/"
CATALOG_ROOT = "/services/recordIndex/catalog"
CATALOG_PAGE_SIZE = 500


class AttributeType(str, Enum):
    KEYWORD = "keyword"
    NUMBER = "number"
    DATE = "date"  # epoch ms


class Visibility(str, Enum):
    """Who may see an attribute's values.

    RECORD: whoever may read the record. RESTRICTED: the source restricts the field
    per user (Salesforce field-level security); such values are never indexed and
    the attribute is never shown until field grants are synced."""

    RECORD = "record"
    RESTRICTED = "restricted"


class InvalidAttribute(ValueError):
    pass


def attribute_key(scope: str, field_id: str) -> str:
    key = f"{scope}{KEY_SEPARATOR}{field_id}"
    if not scope or not field_id or "=" in key or any(c.isspace() for c in key):
        raise InvalidAttribute(f"not an attribute key: {key!r}")
    return key


@dataclass(frozen=True)
class AttributeDefinition:
    """One attribute. ``origin`` is ``connector`` or ``pack:<name>``."""

    key: str
    label: str
    type: AttributeType
    connector_name: str
    connector_id: str
    origin: str = "connector"
    description: str = ""
    visibility: Visibility = Visibility.RECORD
    aliases: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        scope, sep, field_id = self.key.partition(KEY_SEPARATOR)
        if not sep:
            raise InvalidAttribute(f"{self.key!r} has no scope")
        attribute_key(scope, field_id)
        if scope != self.connector_id:
            raise InvalidAttribute(f"{self.key!r} is not scoped to its connector {self.connector_id!r}")
        if not self.label.strip():
            raise InvalidAttribute(f"{self.key!r} has no label")

    @property
    def field_id(self) -> str:
        return self.key.partition(KEY_SEPARATOR)[2]


def definitions_to_rows(definitions: Iterable[AttributeDefinition]) -> list[dict[str, object]]:
    return [{"key": d.key, "label": d.label, "type": d.type.value, "connectorName": d.connector_name,
             "connectorId": d.connector_id, "origin": d.origin, "description": d.description,
             "visibility": d.visibility.value, "aliases": list(d.aliases)} for d in definitions]


def definitions_from_rows(rows: object) -> list[AttributeDefinition]:
    """Rows a store returned; an unreadable row is dropped, never guessed."""
    out: list[AttributeDefinition] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, Mapping):
            continue
        try:
            out.append(AttributeDefinition(
                key=str(row["key"]), label=str(row["label"]), type=AttributeType(row["type"]),
                connector_name=str(row.get("connectorName") or ""), connector_id=str(row["connectorId"]),
                origin=str(row.get("origin") or "connector"), description=str(row.get("description") or ""),
                visibility=Visibility(row.get("visibility") or Visibility.RECORD.value),
                aliases=tuple(str(a) for a in row.get("aliases") or ()),
            ))
        except (KeyError, ValueError):
            continue
    return out


class StoreWriteFailed(RuntimeError):
    """The config store did not save a value; the caller must not act as if it had."""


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
        """Store the scope as pages of ``CATALOG_PAGE_SIZE`` definitions in key order, writing only a page that
        changed and then deleting the pages past the new last one, so a sync whose fields did not change writes
        nothing.

        The pages are not written together. While a save of a scope over ``CATALOG_PAGE_SIZE`` fields is between
        two page writes, a field added or removed before the last page moves definitions across a page boundary:
        a reader in that window may see one twice (harmless, the catalog keys them) or miss one, and answers that
        one describe without it. The next read after the save sees every definition. Generation pages behind a
        pointer key, which give every reader one snapshot, are the follow-up in docs/record-index.md."""
        directory = f"{CATALOG_ROOT}/{org_id}/{_scope_slug(scope)}/"
        rows = sorted(definitions_to_rows(definitions), key=lambda row: str(row["key"]))
        pages = [rows[i:i + CATALOG_PAGE_SIZE] for i in range(0, len(rows), CATALOG_PAGE_SIZE)]
        stored = set(await self._config.list_keys_in_directory(directory))
        wanted = [f"{directory}{n:05d}" for n in range(len(pages))]
        for key, page in zip(wanted, pages):
            if key in stored and await self._config.get_config(key, use_cache=False, raise_on_error=True) == page:
                continue
            if not await self._config.set_config(key, page):
                raise StoreWriteFailed(f"catalog scope {scope} of org {org_id} was not saved")
        for key in sorted(stored - set(wanted)):
            if not await delete_config_confirmed(self._config, key):
                raise StoreWriteFailed(f"catalog scope {scope} of org {org_id} kept a page it no longer has")
