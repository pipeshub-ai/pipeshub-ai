"""Drupal Wiki vocabulary and errors shared by the connector and its permission reading
(``app.ee.permission_sync.drupal_wiki``)."""

from typing import Any

# ---------------------------------------------------------------------------
# Spaces
# ---------------------------------------------------------------------------
SPACE_ACCESS_PRIVATE = "PRIVATE"
SPACE_ACCESS_AUTHENTICATED = "AUTHENTICATED"
SPACE_ACCESS_ANONYMOUS = "ANONYMOUS"
# Everyone on the wiki can read these, so they map to an org-wide permission.
OPEN_SPACE_ACCESS_STATUSES = frozenset({SPACE_ACCESS_AUTHENTICATED, SPACE_ACCESS_ANONYMOUS})

# ---------------------------------------------------------------------------
# Sync
# ---------------------------------------------------------------------------
PAGE_SIZE = 100  # the API allows up to 2000; 100 keeps responses small


class DrupalWikiSyncError(RuntimeError):
    """A sync phase failed; the run is reported as failed and no checkpoint moves."""


class DrupalWikiAuthError(RuntimeError):
    """The wiki rejected the token. Nothing else can be read, so the run fails.

    Not a ``DrupalWikiSyncError``: those are recorded and skipped one item at a time.
    """


def _listing_over(payload: dict[str, Any], what: str) -> bool:
    """Whether a Spring listing has no window after this one.

    An empty window ends the walk whatever it says. Any other that does not say (no boolean ``last``) could be one of
    several, and an answer that holds no ``content`` list is no window at all: taking either for the last would silently
    drop everything after it, so both fail the listing instead.
    """
    content, last = payload.get("content"), payload.get("last")
    if content == []:
        return True
    if not isinstance(content, list) or not isinstance(last, bool):
        raise DrupalWikiSyncError(
            f"Drupal Wiki answered {what} without saying whether it is the last window, so the rest of the listing "
            "could not be told from nothing"
        )
    return last


def _as_int(value: object) -> int | None:
    """Ids arrive as numbers, strings or nulls depending on the endpoint."""
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
