"""Options for a filter that names people of the source (owners, authors): the users a connector has synced.

Read from the graph only, never from the source, so picking people costs no source call. An option's id is the user's
id at the source (``AppUser.source_user_id``), which is what the filters match on; a login typed into a filter before
it had a picker still matches, and its label is found by login too.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from app.connectors.core.registry.filters import FilterOption, FilterOptionsResponse

if TYPE_CHECKING:
    from collections.abc import Iterable

    from app.models.entities import AppUser


def person_label(user: AppUser) -> str:
    name = (user.full_name or "").strip()
    login = (user.email or "").strip()
    if name and login and name.lower() != login.lower():
        return f"{name} ({login})"
    return login or name or user.source_user_id


def _matches(user: AppUser, words: list[str]) -> bool:
    text = " ".join((user.full_name or "", user.email or "", user.source_user_id or "")).lower()
    return all(word in text for word in words)


def people_options(users: Iterable[AppUser], page: int, limit: int, search: str | None) -> FilterOptionsResponse:
    """One page of the users matching every word of ``search`` in their name, login or source id (any case)."""
    page = max(page, 1)
    limit = max(limit, 1)
    words = (search or "").lower().split()
    found: dict[str, FilterOption] = {}
    for user in users:
        if user.source_user_id and user.source_user_id not in found and _matches(user, words):
            found[user.source_user_id] = FilterOption(id=user.source_user_id, label=person_label(user))
    ordered = sorted(found.values(), key=lambda o: (o.label.lower(), o.id))
    start = (page - 1) * limit
    return FilterOptionsResponse(
        success=True, options=ordered[start:start + limit], page=page, limit=limit,
        has_more=start + limit < len(ordered),
    )


def people_labels(users: Iterable[AppUser], values: Iterable[str]) -> list[FilterOption]:
    """The labels of saved values that name a synced user, by source id or by login, ignoring case as the filters
    match; values naming no one are left out, so a caller can show them as not found."""
    by_key: dict[str, AppUser] = {}
    for user in users:
        for key in (user.source_user_id, user.email):
            if key and key.strip():
                by_key.setdefault(key.strip().lower(), user)
    labels = []
    for value in values:
        if not isinstance(value, str) or not value.strip():
            continue
        user = by_key.get(value.strip().lower())
        if user is not None:
            labels.append(FilterOption(id=value, label=person_label(user)))
    return labels


class _SyncedUsers(Protocol):
    async def get_all_app_users(self, connector_id: str, *, raise_on_error: bool = False) -> list[AppUser]: ...


async def people_filter_options(
    processor: _SyncedUsers, connector_id: str, page: int, limit: int, search: str | None,
) -> FilterOptionsResponse:
    """``get_filter_options`` for a people filter: one graph read, and a failed read raises (an outage is not
    "nobody")."""
    users = await processor.get_all_app_users(connector_id, raise_on_error=True)
    return people_options(users, page, limit, search)
