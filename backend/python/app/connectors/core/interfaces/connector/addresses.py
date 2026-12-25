"""Address schemes: how a web address names a record, one scheme per address family.

A family is a kind of site whose addresses have a known shape (Jira issues, Confluence
pages, GitHub pull requests). Its scheme reads such an address into the forms the record
there may be stored under. Connector types map to a family; several types share one (every
Jira connector reads ``/browse/KEY`` the same way). An address no scheme reads is a generic
address (``record_links``).

Schemes are partitioned, never ordered. A host-bound scheme (one whose addresses are told
apart by host, as GitHub's are) is asked first, and the host-free schemes only about an
address no host-bound scheme reads. Inside each of the two groups at most one scheme may
read an address: registering a scheme that reads another's sample is an error, and a
property test over generated addresses checks the same for addresses no sample lists.

Schemes are code, run in the connectors process when a record is saved. They read no store.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    import re
    from collections.abc import Iterable

    from app.models.entities import RecordType

# Every form a record's address can be stored under is looked up exactly, so this caps
# the reads per address as well.
MAX_CANDIDATES = 8


@dataclass(frozen=True)
class LinkTarget:
    """Where a linked address can be found.

    ``candidates`` are the exact ``webUrl`` values the linked record may be stored
    under, most likely first. ``record_type`` is the kind of record the address usually
    names; it is only a label, since a link never creates one.
    """

    url: str
    candidates: tuple[str, ...]
    record_type: RecordType


@dataclass(frozen=True)
class AddressParts:
    """A cleaned web address: ``origin`` is ``scheme://host`` in lower case, without
    credentials; ``path`` and ``query`` are as written. Most schemes read the path only;
    one whose site names a record in the query (``?pageId=``) reads it too."""

    origin: str
    path: str
    query: str = ""

    @property
    def host(self) -> str:
        return self.origin.split("://", 1)[1]


def dedup(values: Iterable[str], cap: int = MAX_CANDIDATES) -> tuple[str, ...]:
    seen: list[str] = []
    for value in values:
        if value and value not in seen:
            seen.append(value)
    return tuple(seen[:cap])


def address_parts(url: str) -> AddressParts | None:
    """The parts of an ``http(s)`` address, for a scheme's ``parse``; None otherwise."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme.casefold() not in ("http", "https") or not parts.netloc:
        return None
    # userinfo (``user:pass@``) is a credential, never part of the address.
    host = parts.netloc.rsplit("@", 1)[-1].casefold()
    return AddressParts(f"{(parts.scheme or 'https').casefold()}://{host}", parts.path, parts.query)


class BareKey:
    """A family whose records are also named by a bare key in prose ("PA-12"), resolved
    on every site of the family the org syncs."""

    pattern: re.Pattern[str]

    def address_at(self, site: str, key: str) -> str:
        raise NotImplementedError

    def site_of(self, address: str) -> str | None:
        """The site an address of this family is on, or None when it is not one."""
        raise NotImplementedError

    def is_on_site(self, address: str, site: str) -> bool:
        raise NotImplementedError

    def key_at(self, address: str) -> str | None:
        """The bare key an address of this family names, or None when it is not one."""
        raise NotImplementedError


class AddressScheme:
    """One address family. Subclasses set ``family`` and ``samples`` and override
    ``parse``; the rest is optional."""

    family: str = ""
    # Asked before every host-free scheme, about addresses on hosts it owns
    # (``owns_host``) only: its addresses are recognised by host.
    host_bound: bool = False
    # Addresses this scheme reads. Registration checks no other scheme of its group
    # reads them, and that this one does.
    samples: tuple[str, ...] = ()
    # Its connectors keep each pasted address as a LINK record under the record that
    # pasted it, so a record saved later can find who linked it.
    keeps_link_records: bool = False
    bare_key: BareKey | None = None

    def parse(self, parts: AddressParts) -> LinkTarget | None:
        return None

    def owns_host(self, host: str) -> bool:
        """For a host-bound scheme, whether ``host`` is one of its hosts. Required:
        registration refuses a host-bound scheme that does not give it."""
        raise NotImplementedError

    def identity(self, target: LinkTarget) -> str:
        """What names the record ``target`` points at, whatever form the address took: two addresses with one
        identity are one record. A scheme whose site serves one record at several addresses overrides it."""
        return target.url

    def also_served_at(self, target: LinkTarget) -> tuple[str, ...]:
        """More addresses the record at ``target`` is served at that this scheme cannot read back from the address
        alone (another site may use the same shape for something else). A paste of one is a generic address, so the
        record also lives at the generic key of each."""
        return ()

    def linking_forms(self, target: LinkTarget) -> tuple[str, ...]:
        """More forms a link to ``target`` may have been stored under before link
        records kept the canonical form (a pull request's tab, say)."""
        return ()


class AddressSchemeConflict(ValueError):
    """A scheme cannot be registered: its family or a connector type is taken, or two
    schemes of one group read the same address."""


def _has_host_test(scheme: AddressScheme) -> bool:
    return type(scheme).owns_host is not AddressScheme.owns_host


def _reads(scheme: AddressScheme, parts: AddressParts) -> LinkTarget | None:
    # A host-bound scheme is never asked about another host, so being asked first
    # cannot let it take an address a host-free scheme reads elsewhere.
    if scheme.host_bound and not scheme.owns_host(parts.host):
        return None
    return scheme.parse(parts)


class AddressRegistry:
    """The registered schemes, by family, and the family of each connector type."""

    def __init__(self) -> None:
        self.families: dict[str, AddressScheme] = {}
        self.family_of: dict[str, str] = {}

    def register(self, scheme: AddressScheme, connector_types: Iterable[str]) -> None:
        if not scheme.family or scheme.family in self.families:
            raise AddressSchemeConflict(f"address family {scheme.family!r} is empty or already registered")
        types = tuple(connector_types)
        taken = [t for t in types if t in self.family_of]
        if taken:
            raise AddressSchemeConflict(f"connector types {taken} already have an address family")
        if scheme.bare_key is not None and any(s.bare_key is not None for s in self.families.values()):
            # A bare key carries no family, so two families reading keys could not tell
            # whose key a mention is.
            raise AddressSchemeConflict(f"a second family reads bare keys: {scheme.family!r}")
        if scheme.host_bound and not _has_host_test(scheme):
            raise AddressSchemeConflict(f"host-bound family {scheme.family!r} gives no host test")
        for sample in scheme.samples:
            parts = address_parts(sample)
            if parts is not None and scheme.host_bound and not scheme.owns_host(parts.host):
                raise AddressSchemeConflict(f"{scheme.family!r} has a sample on a host it does not own")
            if parts is None or _reads(scheme, parts) is None:
                raise AddressSchemeConflict(f"{scheme.family!r} does not read its own sample")
        peers = [s for s in self.families.values() if s.host_bound == scheme.host_bound]
        for peer in peers:
            for owner, reader in ((scheme, peer), (peer, scheme)):
                for sample in owner.samples:
                    parts = address_parts(sample)
                    if parts is not None and _reads(reader, parts) is not None:
                        raise AddressSchemeConflict(
                            f"{owner.family!r} and {reader.family!r} both read {sample!r}"
                        )
        self.families[scheme.family] = scheme
        for connector_type in types:
            self.family_of[connector_type] = scheme.family

    def readers(self, parts: AddressParts) -> list[str]:
        """The families that read ``parts``, within the group that decides it: the
        host-bound schemes if any reads it, else the host-free ones. Never more than one
        for registered schemes; the property test asks this."""
        for host_bound in (True, False):
            found = [
                family for family, scheme in self.families.items()
                if scheme.host_bound == host_bound and _reads(scheme, parts) is not None
            ]
            if found:
                return found
        return []

    def target(self, parts: AddressParts) -> tuple[AddressScheme, LinkTarget] | None:
        for host_bound in (True, False):
            for scheme in self.families.values():
                if scheme.host_bound != host_bound:
                    continue
                target = _reads(scheme, parts)
                if target is not None:
                    return scheme, target
        return None

    def bare_key(self) -> BareKey | None:
        return next((s.bare_key for s in self.families.values() if s.bare_key is not None), None)

    def bare_key_connector_types(self) -> list[str]:
        return [t for t, family in self.family_of.items() if self.families[family].bare_key is not None]

    def link_holder_connector_types(self) -> list[str]:
        return [t for t, family in self.family_of.items() if self.families[family].keeps_link_records]
