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


def _as_int(value: object) -> int | None:
    """Ids arrive as numbers, strings or nulls depending on the endpoint."""
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _more_windows(payload: dict[str, Any], content: list[Any], what: str) -> bool:
    """Whether a Spring envelope says another window follows. An absent ``last`` stops rather
    than loops; an empty window that says it is not the last leaves the listing unfinished,
    and an unfinished listing is never read as complete."""
    if payload.get("last", True):
        return False
    if not content:
        raise DrupalWikiSyncError(f"Drupal Wiki answered {what} with an empty window that is not the last")
    return True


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
