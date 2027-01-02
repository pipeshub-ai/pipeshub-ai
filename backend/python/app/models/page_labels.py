"""A Confluence page's or blog post's labels on its ``Webpage`` node, as the list property ``labels``.

Generation 1 of the webpages rule adds the property. The rule ships a release before any connector writes it, so a build
rolled back by one release still accepts a page that holds it. Every bound here is part of that rule's hash: changing one
is a new generation.

Absent means unknown; an empty list is the known answer "no labels", and the property is never written as null. Only
labels with the ``global`` prefix are kept (personal and team labels are not the page's own), deduplicated. A list the
source did not give in full is never stored cut: the writer leaves the property absent.

``labelsReadAt`` is when the request that read the labels was sent, in epoch milliseconds. A label change moves no page
version or modification time, so a stored list is only as fresh as that read: the rule refuses ``labels`` without the
stamp and the stamp without ``labels``, and the two are written and removed together.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

from app.utils.clock import now_ms

if TYPE_CHECKING:
    from collections.abc import Iterator

PAGE_LABELS_PROPERTY = "labels"
PAGE_LABELS_READ_AT_PROPERTY = "labelsReadAt"
# A page's labels beyond this count are not stored: the writer leaves the whole list absent.
PAGE_LABELS_STORED_MAX = 200
# Confluence refuses a label longer than 255 characters.
PAGE_LABEL_MAX_LENGTH = 255
# A stored list read longer ago than this is not exact: it neither matches nor is excluded, and counts as not known. The
# connector reads every page's labels again within a pass that aims at seven days.
PAGE_LABELS_FRESH_MS = 30 * 24 * 60 * 60 * 1000

# The oldest read time an answer takes a stored list from, fixed for the whole of one query (``labels_read_since``).
_FRESH_AFTER: ContextVar[int | None] = ContextVar("page_labels_fresh_after", default=None)


def labels_fresh_after() -> int:
    """The oldest ``labelsReadAt`` a stored list may have and still be read: the one the query in progress fixed, else
    ``PAGE_LABELS_FRESH_MS`` before the product clock."""
    fixed = _FRESH_AFTER.get()
    return fixed if fixed is not None else now_ms() - PAGE_LABELS_FRESH_MS


@contextmanager
def labels_read_since(now: int | None = None) -> Iterator[int]:
    """Fix the freshness bound for one query, so its evaluation and its store prune read the same one. The product
    clock, never the request's stated time: how old a read is does not depend on what time the asker says it is. A query
    run inside another one keeps the outer bound, so the whole answer reads one."""
    outer = _FRESH_AFTER.get()
    if now is None and outer is not None:
        bound = outer
    else:
        bound = (now_ms() if now is None else now) - PAGE_LABELS_FRESH_MS
    token = _FRESH_AFTER.set(bound)
    try:
        yield bound
    finally:
        _FRESH_AFTER.reset(token)


def fresh_read_at(value: object) -> int | None:
    """``labelsReadAt`` when it is an epoch-ms integer within the freshness bound, else None (no stamp, or too old)."""
    if isinstance(value, bool) or not isinstance(value, int) or value < labels_fresh_after():
        return None
    return value
