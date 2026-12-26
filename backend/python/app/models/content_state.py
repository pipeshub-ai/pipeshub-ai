"""Whether a document or comment is live at its source: current, a draft, or archived.

A lifecycle of content, apart from a work item's ``state_category``: an archived page is not cancelled, and a work item
can be done and archived. A record with no stored state is "not stated", never "current".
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
CONTENT_STATE_WRITE = False


def content_state_of(value: object) -> ContentState | None:
    """``value`` (a source's status word, any case) as a state; None for any other word."""
    try:
        return ContentState(str(value).strip().lower())
    except ValueError:
        return None


__all__ = ["CONTENT_STATE_PROPERTY", "CONTENT_STATE_WRITE", "ContentState", "content_state_of"]
