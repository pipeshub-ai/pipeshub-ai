"""The keys a graph write gave a link token to, handed to the code that runs the link work after the commit.

A soft delete, restore or hard delete of records sets a token on every key the records lived at, in its own
statement, on every store. The token alone is enough: the reconciler finds it. This lets the caller probe those keys
right after its commit instead of after the reconciler's grace, without the provider knowing who calls it.
"""

from __future__ import annotations

import contextlib
import contextvars
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

# The most LINK children's addresses a backfill page row carries for its holder: more than a holder's references
# keep (``MAX_LINKED_URLS``), since an address that names nothing is skipped.
LINK_BACKFILL_HOLDER_URLS = 100

_TOKENED: contextvars.ContextVar[set[tuple[str, str]] | None] = contextvars.ContextVar("link_tokened", default=None)


def note_tokened_keys(org_id: str, keys: Iterable[str]) -> None:
    """Record keys given a token; nothing when no caller collects them."""
    pending = _TOKENED.get()
    if pending is not None:
        pending.update((org_id, key) for key in keys if key)


@contextlib.contextmanager
def collecting_tokened_keys() -> Iterator[set[tuple[str, str]]]:
    found: set[tuple[str, str]] = set()
    token = _TOKENED.set(found)
    try:
        yield found
    finally:
        _TOKENED.reset(token)


def _ms(value: object) -> int | None:
    """A stored mark time as epoch milliseconds; PostgreSQL's vetted reads answer it as text."""
    return None if value is None else int(float(value))


@dataclass(frozen=True)
class OwedLinkHolder:
    """A holder whose link work is still owed, read across orgs by the reconciler (``owed_link_holders``).

    Fields, not a mapping: the org is the stored row's, and the reconciler binds it (``for_org``) before any work."""

    org_id: str
    id: str
    work: str | None
    work_at: int | None = None

    @classmethod
    def of(cls, org_id: object, holder_id: object, work: object, work_at: object = None) -> OwedLinkHolder:
        return cls(str(org_id), str(holder_id), None if work is None else str(work), _ms(work_at))


@dataclass(frozen=True)
class OwedLinkKey:
    """A key whose probe is still owed (a token set, or a cursor to continue from), read across orgs (``owed_link_keys``)."""

    org_id: str
    key: str
    token: str | None
    cursor: str | None
    token_at: int | None = None

    @classmethod
    def of(cls, org_id: object, key: object, token: object, cursor: object, token_at: object = None) -> OwedLinkKey:
        return cls(str(org_id), str(key), None if token is None else str(token), None if cursor is None else str(cursor),
                   _ms(token_at))
