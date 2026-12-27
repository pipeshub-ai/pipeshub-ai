"""The SharePoint "Created by" sync filter (``created_by``): which files a sync covers, by who created them.

A filter value is an Entra user object ID, a sign-in name (userPrincipalName) or an email. In syncs only the files
those people created, Not in leaves them out. A driveItem names its creator in ``createdBy.user``; it has no other
owner.

Each value is resolved against the connector's synced users: a value names every user whose object ID, sign-in name
or email it equals, ignoring case. A file is matched on its creator's object ID when Graph gives one, and on the
creator's email only when it does not, so a person matches whichever of the three the admin typed.

Only files are filtered. Folders, a library's root and notebooks are always kept, so a kept file never loses the
folders above it and the access they carry; pages are not drive items and never meet it.

A file whose creator is not a user (an app, a device, SharePoint's System Account, or no ``createdBy`` at all) is
by nobody the filter names: In leaves it out, Not in keeps it.

Under In, a value no synced user has holds the filter (``missing``): a mistyped value must not decide what is
deleted. Under Not in such a value does not hold, as leaving out fewer files deletes nothing; the admin is told of
it under both (``unmatched``).

Once a value resolves, it keeps what it resolved to (``resolved_key``, in KV): later runs only add to it, so a cut
user listing, a renamed sign-in name or mail, or a person no longer listed never narrows Not in nor holds In. What
is kept resets only when the admin changes the filter.

Delta reports only what changed, so a change of the filter, or of the users its values resolve to, is applied by
listing every library in full once; a mark in KV (``applied_key``) holds the filter last applied that way with its
resolution, which the reindex uses so that it decides as that sync did.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.connectors.core.registry.filters import (
    FilterOperator,
    FilterSettingsUnavailableError,
    SyncFilterKey,
)
from app.connectors.core.registry.folder_id_scope import ScopeOutcome

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from app.config.configuration_service import ConfigurationService
    from app.connectors.core.registry.filters import FilterCollection
    from app.models.entities import AppUser

CREATED_BY_FILTER = SyncFilterKey.CREATED_BY.value
_GUID = re.compile(r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}")
# An address as a directory holds one: no quotes, brackets, scheme, separators or spaces, and a dotted domain.
_EMAIL = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?")
_SYSTEM_ACCOUNT = "system account"


def creator_value(value: object) -> str | None:
    """``id:<object id>`` for an Entra user object ID, ``email:<address>`` for a sign-in name or email, both
    lower-cased; None for anything else."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if _GUID.fullmatch(text):
        return f"id:{text.lower()}"
    if _EMAIL.fullmatch(text):
        return f"email:{text.lower()}"
    return None


def _id_key(value: object) -> str | None:
    return f"id:{value.strip().lower()}" if isinstance(value, str) and _GUID.fullmatch(value.strip()) else None


def _email_key(value: object) -> str | None:
    return f"email:{value.strip().lower()}" if isinstance(value, str) and value.strip() else None


def user_keys(user: object, principal_name: object = None) -> tuple[str, ...]:
    """Every key a synced user is known by: object ID, email and sign-in name."""
    keys = (
        _id_key(getattr(user, "source_user_id", None)),
        _email_key(getattr(user, "email", None)),
        _email_key(principal_name),
    )
    return tuple(dict.fromkeys(k for k in keys if k))


def creator_keys(created_by: object) -> tuple[str, ...]:
    """The key a driveItem's creator is matched on: its object ID, or its email when Graph gives no ID; () when the
    creator is not a user (an app, a device, the System Account, or no ``createdBy``)."""
    user = getattr(created_by, "user", None) if created_by is not None else None
    if user is None:
        return ()
    if (getattr(user, "display_name", None) or "").strip().casefold() == _SYSTEM_ACCOUNT:
        return ()
    by_id = _id_key(getattr(user, "id", None))
    if by_id:
        return (by_id,)
    by_email = _email_key((getattr(user, "additional_data", None) or {}).get("email"))
    return (by_email,) if by_email else ()


def is_drive_file(item: object) -> bool:
    return (
        getattr(item, "root", None) is None
        and getattr(item, "folder", None) is None
        and getattr(item, "package", None) is None
    )


def _entries(sync_filters: FilterCollection | None) -> list[object]:
    chosen = sync_filters.get(CREATED_BY_FILTER) if sync_filters else None
    return list(chosen.as_list()) if chosen is not None and not chosen.is_empty() else []


def entry_positions(entries: Iterable[object], keys: Iterable[str]) -> list[int]:
    """The 1-based positions in the saved list of the entries whose value is one of ``keys``, as the save check
    numbers them (blank entries count)."""
    wanted = set(keys)
    return [n for n, value in enumerate(entries, start=1) if creator_value(value) in wanted]


def value_problems(sync_values: Mapping[str, Any]) -> list[str]:
    """Why a saved ``created_by`` filter cannot be read, fit to show the user. Entries are named by position: a value
    may be an email."""
    entry = sync_values.get(CREATED_BY_FILTER)
    raw = entry.get("value") if isinstance(entry, dict) else None
    items = [raw] if isinstance(raw, str) else raw if isinstance(raw, list) else []
    # The form saves a picked person as {id, label}; the sync reads its id (FilterCollection), so the id is checked.
    saved = [value["id"] if isinstance(value, dict) and "id" in value else value for value in items]
    return [
        f"Created by: entry {n} is not an Entra user object ID, a sign-in name or an email."
        for n, value in enumerate(saved, start=1)
        if not (isinstance(value, str) and not value.strip()) and creator_value(value) is None
    ]


@dataclass(frozen=True)
class CreatedByScope:
    """The values a ``created_by`` filter names (``chosen``, as keys), whether it leaves them out (``exclude``), and
    what each resolves to among the synced users (``resolved``: value → the keys of the users it names; None until
    ``located``)."""

    chosen: frozenset[str] = frozenset()
    exclude: bool = False
    resolved: tuple[tuple[str, tuple[str, ...]], ...] | None = None

    @classmethod
    def from_filters(cls, sync_filters: FilterCollection | None) -> CreatedByScope:
        """Raises FilterSettingsUnavailableError for a value that is not an object ID, a sign-in name or an email."""
        keys = set()
        for value in _entries(sync_filters):
            if isinstance(value, str) and not value.strip():
                continue
            key = creator_value(value)
            if key is None:
                raise FilterSettingsUnavailableError(
                    f"The saved filter {CREATED_BY_FILTER!r} holds a value that is not a user ID or an email"
                )
            keys.add(key)
        if not keys:
            return cls()
        chosen = sync_filters.get(CREATED_BY_FILTER) if sync_filters else None
        return cls(frozenset(keys), chosen is not None and chosen.operator_value == FilterOperator.NOT_IN)

    @property
    def is_everything(self) -> bool:
        return not self.chosen

    @property
    def unmatched(self) -> frozenset[str]:
        """The values that name no synced user (every value until ``located``)."""
        names = dict(self.resolved or ())
        return frozenset(v for v in self.chosen if not names.get(v))

    @property
    def missing(self) -> frozenset[str]:
        """Under In, the values no synced user has: while one is, the filter holds."""
        return frozenset() if self.exclude else self.unmatched

    @property
    def held(self) -> bool:
        return bool(self.missing)

    @property
    def matched(self) -> frozenset[str]:
        """Every key a creator can be matched on: the values and the keys of the users they name."""
        return self.chosen | {key for _, keys in (self.resolved or ()) for key in keys}

    def _chosen_key(self) -> dict[str, Any]:
        return {"exclude": self.exclude, "values": sorted(self.chosen)}

    def key(self) -> str:
        """What the filter means, in any order, repetition or letter case, with what its values resolve to; '' with
        no filter."""
        if self.is_everything:
            return ""
        resolved = {value: list(keys) for value, keys in (self.resolved or ())}
        return json.dumps({"created_by": self._chosen_key(), "resolved": resolved}, sort_keys=True)

    def located(self, users: Iterable[AppUser], principal_names: Mapping[str, str] | None = None) -> CreatedByScope:
        """This scope with each value resolved among the synced ``users`` (``principal_names``: sign-in name by
        object ID, where the listing gave one)."""
        if self.is_everything:
            return self
        names = principal_names or {}
        known = [user_keys(user, names.get(getattr(user, "source_user_id", None) or "")) for user in users]
        resolved = tuple(sorted(
            (value, tuple(sorted({key for keys in known if value in keys for key in keys})))
            for value in self.chosen
        ))
        return CreatedByScope(self.chosen, self.exclude, resolved)

    def kept_with(self, before: CreatedByScope | None) -> CreatedByScope:
        """This located scope with what each value resolved to ``before`` (the same filter as kept by an earlier run)
        added: a value never loses a user it named, so a cut listing, a rename or a person no longer listed never
        narrows Not in nor holds In. None, or a scope not yet located, adds nothing."""
        if before is None or before.resolved is None or self.resolved is None:
            return self
        kept = dict(before.resolved)
        resolved = tuple(sorted(
            (value, tuple(sorted({*keys, *kept.get(value, ())}))) for value, keys in self.resolved
        ))
        return CreatedByScope(self.chosen, self.exclude, resolved)

    def as_applied(self, applied: str | None) -> CreatedByScope | None:
        """This filter resolved as the sync that wrote ``applied`` (a ``key()``) resolved it; None when that sync
        applied another filter, or none."""
        if self.is_everything or not applied:
            return None
        try:
            state = json.loads(applied)
            if state.get("created_by") != self._chosen_key():
                return None
            resolved = tuple(sorted(
                (value, tuple(sorted(str(k) for k in keys))) for value, keys in dict(state["resolved"]).items()
            ))
        except (ValueError, TypeError, KeyError, AttributeError):
            return None
        if {value for value, _ in resolved} != self.chosen:
            return None
        return CreatedByScope(self.chosen, self.exclude, resolved)

    def found_among(self, users: Iterable[AppUser]) -> bool:
        """Whether every value still names a synced user (always, under Not in): under In, a value whose user is no
        longer synced holds the filter."""
        if self.exclude or self.is_everything:
            return True
        if self.resolved is None:
            return False
        known = {key for user in users for key in user_keys(user)}
        return all(known & {value, *keys} for value, keys in self.resolved)

    def outcome(self, item: object) -> ScopeOutcome:
        """KEEP or SKIP for a driveItem read at the source; anything but a file is KEEP."""
        if self.is_everything or not is_drive_file(item):
            return ScopeOutcome.KEEP
        named = bool(self.matched.intersection(creator_keys(getattr(item, "created_by", None))))
        return ScopeOutcome.KEEP if named is not self.exclude else ScopeOutcome.SKIP


def _resolved_path(connector_id: str) -> str:
    return f"/services/connectors/{connector_id}/sharepoint/created_by_resolved"


async def resolved_key(config_service: ConfigurationService, connector_id: str) -> str | None:
    """What the filter's values have resolved to so far (a ``key()``), kept across runs until the filter changes;
    None when nothing is kept. Raises FilterSettingsUnavailableError when it cannot be read."""
    try:
        state = await config_service.get_config(
            _resolved_path(connector_id), use_cache=False, keep_in_cache=False, raise_on_error=True,
        )
    except Exception as e:
        raise FilterSettingsUnavailableError(
            f"What the Created by filter of connector {connector_id} resolved to could not be read"
        ) from e
    value = state.get("resolved") if isinstance(state, dict) else None
    return value if isinstance(value, str) else None


async def save_resolved_key(config_service: ConfigurationService, connector_id: str, key: str | None) -> bool:
    return bool(await config_service.update_config(_resolved_path(connector_id), lambda _current: {"resolved": key},
                                                   keep_in_cache=False))


def _applied_path(connector_id: str) -> str:
    return f"/services/connectors/{connector_id}/sharepoint/created_by_applied"


async def applied_key(config_service: ConfigurationService, connector_id: str) -> str | None:
    """The filter last applied by a complete full listing: '' when none was ever set, None when unknown (a change is
    being applied, or a run held it). Raises FilterSettingsUnavailableError when it cannot be read."""
    try:
        state = await config_service.get_config(
            _applied_path(connector_id), use_cache=False, keep_in_cache=False, raise_on_error=True,
        )
    except Exception as e:
        raise FilterSettingsUnavailableError(
            f"Which Created by filter connector {connector_id} last applied could not be read"
        ) from e
    if state is None:
        return ""
    return state.get("applied") if isinstance(state, dict) else None


async def save_applied_key(config_service: ConfigurationService, connector_id: str, key: str | None) -> bool:
    return bool(await config_service.update_config(_applied_path(connector_id), lambda _current: {"applied": key},
                                                   keep_in_cache=False))
