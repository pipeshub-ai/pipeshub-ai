"""Whether a document or comment is live at its source: current, a draft, or archived.

A lifecycle of content, apart from a work item's ``state_category``: an archived page is not cancelled, and a work item
can be done and archived. A record with no stored state is "not stated", never "current". The legacy record flag
``isArchived`` is not the source's state (nothing sets it): nothing may read it as this.
"""

from __future__ import annotations

from enum import Enum


class ContentState(str, Enum):
    CURRENT = "current"
    DRAFT = "draft"
    ARCHIVED = "archived"


#: The record property that holds it.
CONTENT_STATE_PROPERTY = "contentState"

#: Release switch, off in the release whose record schema first accepts ``contentState``: a process of the release before
#: validates a record against a schema without it, so nothing writes the field until the next release turns this on.
#: Conditions for turning it on:
#: - Not before ``attr_rev.ATTR_REV_WRITE``: with that off no store moves a record's change marker, so the record index
#:   never sees a state written meanwhile (a unit test pins the order). The first sync after the flip moves the change
#:   marker of every stored Confluence page and blog post once.
#: - The Confluence declaration names ``content_state`` (version 1, since 1) only for a connector instance that has
#:   finished one sync in which every space's state write settled, recorded on its own sync state; None before, and
#:   None while a space's write keeps failing. Until then the declaration would claim states no sync has written.
#: - PostgreSQL serves the record query with ``contentState`` in its row read, and the engine real-store tests of
#:   ``test_content_state_real_backends.py`` run on it; until then the record query is not served there.
CONTENT_STATE_WRITE = False


def content_state_of(value: object) -> ContentState | None:
    """``value`` (a source's status word, any case) as a state; None for any other word."""
    try:
        return ContentState(str(value).strip().lower())
    except ValueError:
        return None


__all__ = ["CONTENT_STATE_PROPERTY", "CONTENT_STATE_WRITE", "ContentState", "content_state_of"]
