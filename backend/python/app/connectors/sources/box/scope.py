"""Which Box content a sync covers: the folder filter and the owner filter.

``folder_ids`` holds Box folder IDs or folder links (``app.box.com/folder/<ID>``). In syncs only those folders, with
everything in them, and the folders above them (their access reaches the chosen ones; their other content is left
out). Not in leaves those folders out, with everything in them. Box shows a folder under the same ID to everyone who
sees it, whatever their path to it, so this is the shared folder-ID scope (``folder_id_scope``). Under In each run
finds the chosen folders where their owners keep them (``BoxScope.locate_folders``).

``owner_ids`` holds Box user IDs or logins: In syncs only the content they own, Not in leaves it out. Box content
belongs to the owner of the tree it is in, so an item's owner is above every folder of that tree: the owner filter is
a folder-ID scope too, over owner keys (``id:<Box id>``, ``login:<login>``), whose only "folder" above an item is its
owner. That lets both filters share the removal and the reindex check.

An item is synced only when both filters keep it. A value that is neither an ID nor a link of its kind cannot be told
apart from what it meant, so the filters cannot be read: the sync stops (``FilterSettingsUnavailableError``).

While an owner or a folder an In filter names is not found, that filter is held (``BoxScope.held``): it removes
nothing, and what it would leave out is still read, so stored records stay up to date; nothing new it may leave out is
written.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from app.connectors.core.registry.filters import (
    FilterOperator,
    FilterSettingsUnavailableError,
    SyncFilterKey,
)
from app.connectors.core.registry.folder_id_scope import (
    Ancestry,
    FolderIdScope,
    ScopeOutcome,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from app.connectors.core.registry.filters import FilterCollection

FOLDER_FILTER = SyncFilterKey.FOLDER_IDS.value
OWNER_FILTER = SyncFilterKey.OWNER_IDS.value
# Every user's All Files: never a folder of anyone's tree, so never a filter value.
ROOT_ID = "0"
# A Box folder or user ID: ASCII digits with no leading zero. \d would take other scripts' digits, which name no ID.
_ID = re.compile(r"[1-9][0-9]*")
_LOGIN = re.compile(r"[^@\s]+@[^@\s]+")


def box_folder_id(value: object) -> str | None:
    """The Box folder ID a filter value names: the ID, or a folder link on a ``box.com`` host, with or without the
    scheme (``https://app.box.com/folder/123``, ``acme.app.box.com/folder/123?s=…``). None for anything else; a
    shared link (``/s/<hash>``) names no ID, and ``0`` is every user's All Files."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if _ID.fullmatch(text):
        return text
    try:
        parsed = urlsplit(text if "://" in text else f"https://{text}")
        host = (parsed.hostname or "").lower()
    except ValueError:  # not a URL at all ("[Draft" reads as a bad IPv6 host)
        return None
    if host != "box.com" and not host.endswith(".box.com"):
        return None
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) >= 2 and parts[-2] == "folder" and _ID.fullmatch(parts[-1]):
        return parts[-1]
    return None


def owner_key(value: object) -> str | None:
    """``id:<Box id>`` for a Box user ID, ``login:<login>`` (lower-cased) for a login; None for anything else."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if _ID.fullmatch(text):
        return f"id:{text}"
    if _LOGIN.fullmatch(text):
        return f"login:{text.lower()}"
    return None


def owner_keys(owned_by: Mapping[str, Any] | None) -> tuple[str, ...]:
    """The owner keys of an item's ``owned_by`` mini user: none when Box named no owner."""
    owned_by = owned_by or {}
    keys = []
    if owned_by.get("id"):
        keys.append(f"id:{owned_by['id']}")
    if owned_by.get("login"):
        keys.append(f"login:{str(owned_by['login']).lower()}")
    return tuple(keys)


def _values(sync_filters: FilterCollection | None, key: str) -> tuple[list[Any], bool] | None:
    chosen = sync_filters.get(key) if sync_filters else None
    if chosen is None or chosen.is_empty():
        return None
    return chosen.as_list(), chosen.operator_value == FilterOperator.NOT_IN


def value_problems(sync_values: Mapping[str, Any]) -> list[str]:
    """Why the Box folder and owner filters in saved ``sync_values`` cannot be read, each fit to show the user. Entries
    are named by position: a value may be an email."""
    problems = []
    for key, display, parse, kind in (
        (FOLDER_FILTER, "Folders", box_folder_id, "a Box folder ID or a folder link (app.box.com/folder/<ID>)"),
        (OWNER_FILTER, "Owners", owner_key, "a Box user ID or a login email"),
    ):
        entry = sync_values.get(key)
        raw = entry.get("value") if isinstance(entry, dict) else None
        items = [raw] if isinstance(raw, str) else raw if isinstance(raw, list) else []
        for n, value in enumerate(items, start=1):
            # The form saves a picked option as {id, label}; the sync reads its id (FilterCollection), so the id is
            # what is checked. Any other object is refused: the sync would read it as text that names nothing.
            saved = value["id"] if isinstance(value, dict) and "id" in value else value
            if isinstance(saved, str) and not saved.strip():
                continue
            if parse(saved) is None:
                problems.append(f"{display}: entry {n} is not {kind}.")
    return problems


def _scope_of(sync_filters: FilterCollection | None, key: str, parse: Any) -> FolderIdScope:  # noqa: ANN401
    found = _values(sync_filters, key)
    if found is None:
        return FolderIdScope()
    values, exclude = found
    parsed = set()
    for value in values:
        if isinstance(value, str) and not value.strip():
            continue
        one = parse(value)
        if one is None:
            raise FilterSettingsUnavailableError(f"The saved filter {key!r} holds a value that is not one of its kind")
        parsed.add(one)
    return FolderIdScope(frozenset(parsed), exclude) if parsed else FolderIdScope()


def combine(*outcomes: ScopeOutcome) -> ScopeOutcome:
    """Both filters' answer: out when either leaves the item out, unknown when either cannot tell."""
    for outcome in (ScopeOutcome.SKIP, ScopeOutcome.UNKNOWN, ScopeOutcome.PASS_THROUGH):
        if outcome in outcomes:
            return outcome
    return ScopeOutcome.KEEP


def owner_view_place(entry: Mapping[str, Any]) -> Ancestry:
    """An item's place as its owner reads it: the owner's ``path_collection`` holds every folder above it."""
    path = [str(p.get("id")) for p in ((entry.get("path_collection") or {}).get("entries") or []) if p.get("id")]
    own = str(entry.get("id")) if entry.get("type") == "folder" else None
    return Ancestry(own, tuple(reversed([p for p in path if p != ROOT_ID])), True)


@dataclass(frozen=True)
class Check:
    """One item's answer. ``removable``: a filter that is not held leaves it out, so a stored record of it is removed;
    while an owner the In filter names is not found, that filter removes nothing (a mistyped value would remove all)."""

    outcome: ScopeOutcome
    removable: bool = False

    @property
    def walk_through(self) -> bool:
        """Left out only by a filter that is held. The walk still reads it, so what is stored of it is written
        again as Box shows it and a full sync's unlink takes what Box took away silently, as with no filter; nothing of
        it that is not stored is written (``BoxConnector._in_scope``)."""
        return self.outcome is ScopeOutcome.SKIP and not self.removable


@dataclass(frozen=True)
class BoxScope:
    folders: FolderIdScope = field(default_factory=FolderIdScope)
    owners: FolderIdScope = field(default_factory=FolderIdScope)

    @classmethod
    def from_filters(cls, sync_filters: FilterCollection | None) -> BoxScope:
        """Raises FilterSettingsUnavailableError for a value that is not an ID or a link of its kind."""
        return cls(_scope_of(sync_filters, FOLDER_FILTER, box_folder_id), _scope_of(sync_filters, OWNER_FILTER, owner_key))

    @property
    def is_everything(self) -> bool:
        return self.folders.is_everything and self.owners.is_everything

    @property
    def held(self) -> bool:
        """An owner or a folder an In filter names was not found: that filter removes nothing and leaves nothing out of
        what is read. Not in needs nothing found."""
        return bool(self.owners.missing or self.folders.missing)

    def key(self) -> str:
        """What both filters mean; '' with neither set, which a walk from before these filters also holds."""
        if self.is_everything:
            return ""
        return json.dumps({"folders": json.loads(self.folders.key()), "owners": json.loads(self.owners.key())},
                          sort_keys=True)

    def locate_owners(self, users: Iterable[Mapping[str, Any]]) -> BoxScope:
        """The In owners found among ``users`` (Box users, or the ``owned_by`` of items met), by ID or login; those
        found before stay found."""
        if self.owners.exclude or self.owners.is_everything:
            return self
        known = {k for user in users for k in owner_keys(user)}
        found = {k: Ancestry(None) for k, _ in self.owners.located}
        found.update({k: Ancestry(None) for k in self.owners.folder_ids if k in known})
        return BoxScope(self.folders, self.owners.locate(found))

    def locate_folders(self, found: Mapping[str, Ancestry | None]) -> BoxScope:
        """The In folders found where their owners keep them, by folder ID (``FolderIdScope.locate``)."""
        return BoxScope(self.folders.locate(found), self.owners)

    def found_owner_keys(self, keys: Iterable[str]) -> BoxScope:
        """These In owner keys, found before (by a user list or a walk), count as found."""
        if self.owners.exclude or self.owners.is_everything:
            return self
        found = {k: Ancestry(None) for k, _ in self.owners.located}
        found.update({k: Ancestry(None) for k in keys})
        return BoxScope(self.folders, self.owners.locate(found))

    @property
    def found_owners(self) -> set[str]:
        return {k for k, _ in self.owners.located}

    def owner_check(self, owned_by: Mapping[str, Any] | None) -> ScopeOutcome:
        """The owner filter's answer for an item whose ``owned_by`` Box gave; none named is not known."""
        keys = owner_keys(owned_by)
        return self.owner_outcome(keys if keys else None)

    def owner_outcome(self, keys: tuple[str, ...] | None) -> ScopeOutcome:
        """The owner filter's answer for an owner with these keys; None: the owner is not known."""
        if self.owners.is_everything:
            return ScopeOutcome.KEEP
        return self.owners.outcome(Ancestry(None, keys or (), keys is not None))

    def check(self, owned_by: Mapping[str, Any] | None, place: Ancestry | None) -> Check:
        """Whether an item with this owner, placed at ``place`` (None: its folders are not known), is synced."""
        if self.is_everything:
            return Check(ScopeOutcome.KEEP)
        return self.decide(self.owner_check(owned_by), place)

    def decide(self, by_owner: ScopeOutcome, place: Ancestry | None) -> Check:
        """Both filters' answer, from the owner filter's and the item's place among the folders."""
        if self.folders.is_everything:
            by_folder = ScopeOutcome.KEEP
        else:
            by_folder = self.folders.outcome(place) if place is not None else ScopeOutcome.UNKNOWN
            if by_folder is ScopeOutcome.UNKNOWN and place is not None and place.complete and self.folders.missing:
                # Placed, and under none of the folders found: it may lead to one not found, so it is read through.
                by_folder = ScopeOutcome.SKIP
        removable = (by_folder is ScopeOutcome.SKIP and not self.folders.missing) or (
            by_owner is ScopeOutcome.SKIP and not self.owners.missing
        )
        return Check(combine(by_owner, by_folder), removable)

    def check_unplaced(self, entry: Mapping[str, Any]) -> Check:
        """The answer for an item before anything above it is read: settled (SKIP) only when its owner is left out or,
        for a folder, its own ID is excluded."""
        own = str(entry.get("id")) if entry.get("type") == "folder" else None
        return self.check(entry.get("owned_by"), Ancestry(own, (), False))
