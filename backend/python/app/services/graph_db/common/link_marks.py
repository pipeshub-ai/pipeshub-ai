"""The keys a graph write gave a link token to, handed to the code that runs the link work after the commit.

A soft delete, restore or hard delete of records sets a token on every key the records lived at, in its own
statement, on every store. The token alone is enough: the reconciler finds it. This lets the caller probe those keys
right after its commit instead of after the reconciler's grace, without the provider knowing who calls it.
"""

from __future__ import annotations

import contextlib
import contextvars
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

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
