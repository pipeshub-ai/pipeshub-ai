"""Link keys: what a record's references name and where a record can be found, as opaque keys.

A reference (a pasted address, a bare issue key) and the record it names meet at a key node: the holder stores
``REFERS_TO`` the key, the target lives at it (``LIVES_AT``). Both sides compute the key from the address alone, so
they meet whichever is saved first, and no clear address is stored.

A key is ``<family>:<digest>``, the digest taken over the org, the family and what names the record in that family.
One function, :func:`link_key`, computes it.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.connectors.core.base.data_processor import link_events
from app.connectors.core.base.data_processor.record_links import (
    MAX_ISSUE_KEYS,
    MAX_LINKED_URLS,
    read_address,
)
from app.connectors.core.interfaces.connector.addresses import address_parts
from app.connectors.core.registry.address_families import REGISTRY
from app.models.entities import RecordType, RelatedExternalRecord

if TYPE_CHECKING:
    from collections.abc import Iterable

    from app.models.entities import Record

# A change of how keys are computed is a new version: the backfill re-keys every record of an org below it.
LINK_KEYS_VERSION = 1
# Family of an address no registered scheme reads.
GENERIC_FAMILY = "web"
DIGEST_CHARS = 32
# The part of a holder a connector's sync writes; content read later adds parts of its own.
SYNC_PART = "sync"
MATCHED_BY_URL = "url"
MATCHED_BY_KEY = "key"
ADDRESS_MATCHED = (MATCHED_BY_URL, MATCHED_BY_KEY)


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()[:DIGEST_CHARS]


def link_key(org_id: str, family: str, payload: str) -> str:
    """The key of ``payload`` in ``family`` for one org."""
    return f"{family}:{_digest(org_id, family, payload)}"


def _bare_payload(key: str) -> str:
    return f"key:{key}"


@dataclass(frozen=True, order=True)
class Ref:
    """One stored reference of a holder: the key it names, the relation, and how it names it."""

    key: str
    relation: str
    matched_by: str

    def as_row(self) -> dict:
        return {"key": self.key, "relation": self.relation, "matchedBy": self.matched_by}


@dataclass(frozen=True, order=True)
class KeyAt:
    """A key a record lives at. ``origin`` is set on a bare key: the site the record is on."""

    key: str
    origin: str | None = None

    def as_row(self) -> dict:
        return {"key": self.key, "origin": self.origin}


@dataclass(frozen=True)
class RecordKeys:
    """Where a record lives, and the origin a bare key it names prefers (its own site)."""

    keys: tuple[KeyAt, ...]
    dependent: bool
    origin: str | None


def _site_origin(org_id: str, family: str, site: str) -> str:
    return _digest(org_id, family, "site", site)


def _bare_family() -> str | None:
    for family, scheme in REGISTRY.families.items():
        if scheme.bare_key is not None:
            return family
    return None


def origin_of(org_id: str, weburl: str | None) -> str | None:
    """The site a record's own address is on, as a digest, when that address is one of the bare-key family's."""
    if not isinstance(weburl, str) or not weburl:
        return None
    scheme, target = read_address(weburl)
    if scheme is None or target is None or scheme.bare_key is None:
        return None
    site = scheme.bare_key.site_of(target.url)
    return _site_origin(org_id, scheme.family, site) if site else None


def references_of(org_id: str, related: Iterable[object] | None, *, count_generic: bool = True) -> list[Ref]:
    """The stored references of a record's mentions: an address or a bare key, at most ``MAX_LINKED_URLS`` and
    ``MAX_ISSUE_KEYS``. A related record named by its id in the record's own connector is not one."""
    refs: dict[tuple[str, str], Ref] = {}
    addresses = keys = 0
    bare_family = _bare_family()
    for item in related or ():
        if not isinstance(item, RelatedExternalRecord):
            continue
        relation = item.relation_type.value
        if item.weburl:
            if addresses >= MAX_LINKED_URLS:
                continue
            ref = _address_ref(org_id, item.weburl, relation, count_generic=count_generic)
            if ref is None:
                continue
            addresses += 1
        elif item.issue_key and bare_family is not None:
            if keys >= MAX_ISSUE_KEYS:
                continue
            ref = Ref(link_key(org_id, bare_family, _bare_payload(item.issue_key)), relation, MATCHED_BY_KEY)
            keys += 1
        else:
            continue
        refs.setdefault((ref.key, ref.relation), ref)
    return sorted(refs.values())


def _address_ref(org_id: str, weburl: str, relation: str, *, count_generic: bool) -> Ref | None:
    """The reference a pasted address makes, or None when it is not a web address."""
    scheme, target = read_address(weburl)
    if target is None:
        return None
    if scheme is None:
        family, payload = GENERIC_FAMILY, target.url
        if count_generic:
            # A host a host-bound scheme learns later cannot re-key this reference: counted.
            link_events.emit(link_events.KEYED_GENERIC, family="unknown")
    else:
        family, payload = scheme.family, scheme.identity(target)
    return Ref(link_key(org_id, family, payload), relation, MATCHED_BY_URL)


def address_references(org_id: str, urls: Iterable[str], relation: str, *, count_generic: bool = True) -> list[Ref]:
    """The references of pasted addresses alone, as :func:`references_of` gives them for ``RelatedExternalRecord``
    items naming only a ``weburl``, from plain strings: a reader of stored rows needs no model per address."""
    refs: dict[tuple[str, str], Ref] = {}
    addresses = 0
    for url in urls:
        if addresses >= MAX_LINKED_URLS:
            break
        if not url or (ref := _address_ref(org_id, url, relation, count_generic=count_generic)) is None:
            continue
        addresses += 1
        refs.setdefault((ref.key, ref.relation), ref)
    return sorted(refs.values())


def keys_of(org_id: str, record: Record) -> RecordKeys:
    """Where ``record`` can be found (see :func:`keys_at`)."""
    return keys_at(
        org_id, record.weburl, getattr(record.record_type, "value", record.record_type),
        dependent=bool(record.is_dependent_node), placeholder=bool(record.is_placeholder),
    )


def keys_at(
    org_id: str, weburl: str | None, record_type: str | None, *, dependent: bool = False, placeholder: bool = False,
) -> RecordKeys:
    """Where a record with these fields can be found: its family's key, the generic key of its canonical address when
    its family is host-bound, and its bare key with its site. None for a placeholder or a ``LINK`` record, which are
    never a target. Takes the fields it reads, so a reader of stored rows builds no ``Record``: pydantic's
    ``model_construct`` costs milliseconds a row on ``Record``, far more than the keys."""
    origin = origin_of(org_id, weburl)
    if placeholder or record_type == RecordType.LINK.value or not weburl:
        return RecordKeys((), dependent, origin)
    scheme, target = read_address(weburl)
    if target is None:
        return RecordKeys((), dependent, origin)
    found: dict[str, KeyAt] = {}

    def add(family: str, payload: str, key_origin: str | None = None) -> None:
        key = link_key(org_id, family, payload)
        found[key] = KeyAt(key, key_origin)

    if scheme is None:
        add(GENERIC_FAMILY, target.url)
    else:
        add(scheme.family, scheme.identity(target))
        if scheme.host_bound:
            _, generic = read_address(weburl, generic_only=True)
            if generic is not None:
                add(GENERIC_FAMILY, generic.url)
        for served in scheme.also_served_at(target):
            if (alias := _generic_alias(served)) is not None:
                add(GENERIC_FAMILY, alias)
        if scheme.bare_key is not None and (issue := scheme.bare_key.key_at(target.url)) and origin:
            add(scheme.family, _bare_payload(issue), origin)
    return RecordKeys(tuple(sorted(found.values())), dependent, origin)


def _generic_alias(address: str) -> str | None:
    """The generic key payload of an address a record publishes, or None when the generic reading would lose part of
    it: a reader that folded path case would make ``/x/OT`` and ``/x/ot`` one key, joining another page."""
    # A scheme that reads it keys a paste of it under its own family: the generic key would meet nothing.
    if read_address(address)[0] is not None:
        return None
    _, generic = read_address(address, generic_only=True)
    if generic is None:
        return None
    published, read = address_parts(address), address_parts(generic.url)
    if published is None or read is None or read.path != published.path.rstrip("/"):
        return None
    return generic.url


def keys_digest(keys: RecordKeys) -> str:
    """The digest of where a record lives: ``linkKeysDigest``. An unchanged digest costs a save no link write."""
    rows = "|".join(f"{k.key}@{k.origin or ''}" for k in keys.keys)
    return _digest(str(LINK_KEYS_VERSION), rows, "d" if keys.dependent else "-", keys.origin or "")


def refs_digest(refs: Iterable[Ref]) -> str:
    """The digest of a holder's stored references of one save: ``linkRefsDigest``."""
    return _digest(str(LINK_KEYS_VERSION), *(f"{r.key}>{r.relation}>{r.matched_by}" for r in sorted(refs)))
