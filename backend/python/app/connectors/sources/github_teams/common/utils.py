"""Shared utility helpers for the GitHub Teams connector."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from app.connectors.core.registry.filters import (
    FilterCategory,
    FilterCollection,
    FilterField,
    FilterOperator,
    FilterType,
    SyncFilterKey,
)
from app.models.entities import SourcePerson
from app.utils.time_conversion import datetime_to_epoch_ms, get_epoch_timestamp_in_ms

from ..models import GitHubLiterals

# Operators the "updated since" filter offers. The connector UI turns the
# rolling ones into an absolute start when the filter is saved; a config written
# through the API can still carry one with no value, so they are resolved here
# too, against the time of the sync.
SYNC_WINDOW_OPERATORS: list[str] = [
    FilterOperator.LAST_7_DAYS,
    FilterOperator.LAST_14_DAYS,
    FilterOperator.LAST_30_DAYS,
    FilterOperator.LAST_90_DAYS,
    FilterOperator.LAST_180_DAYS,
    FilterOperator.LAST_365_DAYS,
    FilterOperator.IS_AFTER,
]

_RELATIVE_WINDOW_DAYS: dict[str, int] = {
    FilterOperator.LAST_7_DAYS: 7,
    FilterOperator.LAST_14_DAYS: 14,
    FilterOperator.LAST_30_DAYS: 30,
    FilterOperator.LAST_90_DAYS: 90,
    FilterOperator.LAST_180_DAYS: 180,
    FilterOperator.LAST_365_DAYS: 365,
}


def epoch_ms_or_now(dt: Any) -> int:
    """Epoch-ms for ``dt``, falling back to now when it is missing or unparseable.

    Record timestamps are non-nullable, so an absent ``updated_at`` has to
    resolve to something; ``datetime_to_epoch_ms`` alone returns ``None``.
    """
    return datetime_to_epoch_ms(dt) or get_epoch_timestamp_in_ms()


def listing_payload(obj: Any) -> dict[str, Any]:
    """The raw REST JSON behind a ``GhObject`` — for fields not worth
    modelling as attributes (e.g. ``type``, ``parent_issue_url``).

    Fields absent from a listing payload stay absent; callers that need the
    complete payload (the reindex path) fetch the object explicitly and pass
    that in, where this returns the full dict just the same.
    """
    return getattr(obj, "_rawData", None) or {}


def milestone_title(raw: dict[str, Any]) -> str | None:
    """The title of the milestone on an issue or pull request payload, if any.

    Both the ``/issues`` and ``/pulls`` listings carry the milestone object,
    so this needs no extra request.
    """
    milestone = raw.get("milestone")
    if not isinstance(milestone, dict):
        return None
    title = milestone.get("title")
    if not isinstance(title, str):
        return None
    return title.strip() or None


def github_person(user: Any, emails: dict[str, str]) -> SourcePerson | None:  # noqa: ANN401
    """A GitHub user object as a ``SourcePerson``: its numeric id (the id ``AppUser.source_user_id`` holds), its login
    for display, and its email where user sync bound the id to one. A bot or an organisation account is never linked
    as a person. None for a user with no id.
    """
    user_id = getattr(user, "id", None) if user is not None else None
    if user_id is None:
        return None
    account_type = str(getattr(user, "type", None) or "")
    return SourcePerson(
        source_id=str(user_id), email=emails.get(str(user_id)), display_name=getattr(user, "login", None),
        is_service_account=account_type in ("Bot", "Organization"),
    )


def updated_since_filter_field() -> FilterField:
    """The "updated since" sync filter, shared by the team and personal connectors.

    Unset means the full history, as before the filter existed. Code files are
    not dated this way and are not affected.
    """
    return FilterField(
        name=SyncFilterKey.MODIFIED.value,
        display_name="Sync issues and pull requests updated since",
        description=(
            "Only issues and pull requests updated on or after this date are synced. "
            "Leave it empty to sync the full history. A changed date takes full "
            "effect on the next full sync."
        ),
        filter_type=FilterType.DATETIME,
        category=FilterCategory.SYNC,
        allowed_operators=SYNC_WINDOW_OPERATORS,
        no_implicit_operator_default=True,
    )


def sync_window_start(sync_filters: FilterCollection | None) -> datetime | None:
    """Start of the "updated since" window, or ``None`` for the full history.

    Read from the ``modified`` sync filter, the key the GitLab connector uses
    for the same setting. Only the start is honoured: an end date would stop
    an incremental sync from ever seeing new activity.
    """
    window = sync_filters.get(SyncFilterKey.MODIFIED) if sync_filters else None
    if window is None:
        return None
    start_ms = window.get_datetime_start()
    if start_ms is not None:
        return datetime.fromtimestamp(start_ms / 1000, tz=timezone.utc)
    days = _RELATIVE_WINDOW_DAYS.get(window.operator_value)
    if days:
        return datetime.now(timezone.utc) - timedelta(days=days)
    return None


def relative_window(sync_filters: FilterCollection | None) -> str | None:
    """The rolling window ("last 90 days") the listing start counts back from, or ``None``."""
    window = sync_filters.get(SyncFilterKey.MODIFIED) if sync_filters else None
    if window is None or window.get_datetime_start() is not None:
        return None
    return window.operator_value if window.operator_value in _RELATIVE_WINDOW_DAYS else None


def listing_since(checkpoint: datetime | None, window: datetime | None) -> datetime | None:
    """Where a listing starts: the later of the checkpoint and the window start.

    A checkpoint inside the window wins, so an incremental sync still reads
    only what changed. A window start later than the checkpoint wins, so a
    narrowed window stops reading older items (it does not remove any).
    """
    if checkpoint is None:
        return window
    if window is None:
        return checkpoint
    return max(checkpoint, window)


_RESUME_FIELDS = (
    GitHubLiterals.RESUME_PAGE.value, GitHubLiterals.RESUME_CURSOR.value,
    GitHubLiterals.RESUME_SINCE.value, GitHubLiterals.RESUME_WATERMARK.value,
    GitHubLiterals.RESUME_CREATED.value, GitHubLiterals.RESUME_WINDOW.value,
    GitHubLiterals.RESUME_TOP.value,
)
# GitHub's answers when a saved listing place no longer reads: a cursor it has
# forgotten, or a page number past what it will page to.
STALE_RESUME_STATUSES = frozenset({400, 404, 410, 422})


def resume_point(
    checkpoint: dict[str, Any], since_ms: int | None, window: str | None = None,
) -> dict[str, Any] | None:
    """Where an interrupted listing of the same window stopped, or ``None``.

    A listing asked with another ``since`` lists other items, so its saved
    place is not used. The exception is a rolling ``window`` (see
    ``relative_window``): its start moves on with the clock, so the same window
    reads on with the start the interrupted listing used, which the caller
    takes from the returned checkpoint. Read with ``.get``: a Neo4j property set
    to null is gone.
    """
    if checkpoint.get(GitHubLiterals.RESUME_PAGE.value) is None:
        return None
    saved_since = checkpoint.get(GitHubLiterals.RESUME_SINCE.value)
    if saved_since == since_ms:
        return checkpoint
    if window is not None and saved_since is not None and checkpoint.get(GitHubLiterals.RESUME_WINDOW.value) == window:
        return checkpoint
    return None


def resume_fields_to_clear(checkpoint: dict[str, Any] | None) -> dict[str, Any]:
    """Nulls for a saved place the checkpoint still holds, or for every field when it is None. Sync-point writes merge."""
    if checkpoint is not None and all(checkpoint.get(field) is None for field in _RESUME_FIELDS):
        return {}
    return dict.fromkeys(_RESUME_FIELDS)
