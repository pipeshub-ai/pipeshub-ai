"""Drupal Wiki vocabulary and errors shared by the connector and its permission reading
(``app.ee.permission_sync.drupal_wiki``)."""

from dataclasses import dataclass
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


class DrupalWikiRefusedItemError(DrupalWikiSyncError):
    """The wiki refused one item while the token still reads the wiki: the token's user may
    not read it (moved to a space they cannot read, or into the trash)."""


class DrupalWikiAuthError(RuntimeError):
    """The wiki rejected the token. Nothing else can be read, so the run fails.

    Not a ``DrupalWikiSyncError``: those are recorded and skipped one item at a time.
    """

    log_error_class = "auth_expired"


def _listing_over(payload: dict[str, Any], what: str, before: dict[str, Any] | None) -> bool:
    """Whether a Spring listing has no window after this one. ``before`` is the window read before it, None for the first.

    An empty window ends the walk, unless it says it is not the last and its own totals do not say it is past the
    end: then the listing is unfinished, and an unfinished listing is never read as complete. Any other window that
    does not say (no boolean ``last``) could be one of several, and an answer that holds no ``content`` list is no
    window at all: taking either for the last would silently drop everything after it, so both fail the listing
    instead.
    """
    content, last = payload.get("content"), payload.get("last")
    if content == []:
        number, total_pages = payload.get("number"), payload.get("totalPages")
        past_the_end = type(number) is int and type(total_pages) is int and number + 1 >= total_pages
        if last is not False or past_the_end:
            return True
        raise DrupalWikiSyncError(f"Drupal Wiki answered {what} with an empty window that is not the last")
    if not isinstance(content, list) or not isinstance(last, bool):
        raise DrupalWikiSyncError(
            f"Drupal Wiki answered {what} without saying whether it is the last window, so the rest of the listing "
            "could not be told from nothing"
        )
    if not last and before is not None and content == before.get("content"):
        # Asking on would get the same rows for ever.
        raise DrupalWikiSyncError(
            f"Drupal Wiki answered {what} with the same rows again instead of the next ones, so the rest of it could not "
            "be read"
        )
    return last


def _as_int(value: object) -> int | None:
    """Ids arrive as numbers, strings or nulls depending on the endpoint."""
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class SpaceProblem:
    """A problem that hits spaces the same way, reported as one line that names them.

    ``incomplete``: the run did not read the whole wiki, so a full sync unlinks nothing.
    """

    message: str
    incomplete: bool


MEMBERS_REFUSED = SpaceProblem(
    "Drupal Wiki refused to list the members of the protected spaces {spaces}, so their pages "
    "are synced but nobody can see them in PipesHub until it lists them.",
    incomplete=False,
)
