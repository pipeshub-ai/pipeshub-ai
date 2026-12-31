"""Which version of a SharePoint file or page the people who may only read it can see.

A library can keep its drafts from readers: minor versions, and items waiting for approval, are then shown only to
people who can edit or approve ("Draft Item Security"). A reader sees the last published version instead, and does
not see an item that has never been published, or whose publication was taken back. The app reads with rights that see
the drafts, and a file's content reaches everyone who can read the file, so the content read is the version a reader
sees; a draft is read only when the connector's admin chose to include unpublished files.

What cannot be told is not read: a version is read only when the library and the item say it is one readers see.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

_SETTINGS: Final = ("EnableMinorVersions", "EnableModeration", "DraftVersionVisibility")
# Read with a list's REST URL: its draft settings.
LIBRARY_FIELDS: Final = ",".join(_SETTINGS)
# Read with ``GetFileById(...)/ListItemAllFields``: the item's version and approval, and its library's draft settings.
ITEM_FIELDS: Final = "OData__UIVersionString,OData__ModerationStatus," + ",".join(f"ParentList/{s}" for s in _SETTINGS)
ITEM_EXPAND: Final = "ParentList"
# Read with ``ListItemAllFields/versions``.
VERSION_FIELDS: Final = "VersionLabel,IsCurrentVersion"
# What ``get_signed_url`` and the page read answer for the item's current version.
CURRENT: Final = "current"

_ANY_READER: Final = 0  # DraftVisibilityType.Reader: every reader sees drafts
DRAFTS_SHOWN: Final = {"DraftVersionVisibility": _ANY_READER}
_APPROVED: Final = 0  # SPModerationStatusType.Approved
_LABEL = re.compile(r"^(\d+)\.(\d+)$")


def version_label(value: object) -> tuple[int, int] | None:
    """A version label such as ``"2.1"`` as (major, minor), or None for anything else."""
    match = _LABEL.match(value) if isinstance(value, str) else None
    return (int(match.group(1)), int(match.group(2))) if match else None


def published_as_listed(publication: object) -> bool | None:
    """From the publication facet Graph lists a page with: True when its current version is the published one, False
    when none is, None for a draft over an older version, which may be published or may have been taken back. True tells
    nothing in a library with approval: what waits for it has a major number there too."""
    label = version_label(getattr(publication, "version_id", None))
    if label is None:
        return None
    if getattr(publication, "level", None) == "published":
        return True if label[0] >= 1 and label[1] == 0 else None
    return False if label[0] == 0 else None


def _flag(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def settings_digest(library: Mapping[str, object]) -> str:
    """What a library's draft settings say, as one string: a change of it changes what readers see."""
    return json.dumps({name: library.get(name) for name in _SETTINGS}, sort_keys=True)


@dataclass(frozen=True)
class DraftState:
    """An item's current version and its library's draft settings; None for a value that was not given."""

    label: tuple[int, int] | None
    approved: bool | None
    minor_versions: bool | None
    approval: bool | None
    drafts_shown_to_readers: bool

    @classmethod
    def library(cls, library: Mapping[str, object] | None) -> DraftState:
        """A library's draft settings alone (the ``d`` body of a list read with ``LIBRARY_FIELDS``); None: unread."""
        return cls.from_item({"ParentList": library or {}})

    @classmethod
    def from_item(cls, item: Mapping[str, object]) -> DraftState:
        """From the ``d`` body of a ``ListItemAllFields`` read with ``ITEM_FIELDS`` and ``ITEM_EXPAND``."""
        library = item.get("ParentList")
        library = library if isinstance(library, Mapping) else {}
        status = item.get("OData__ModerationStatus")
        visibility = library.get("DraftVersionVisibility")
        return cls(
            label=version_label(item.get("OData__UIVersionString")),
            approved=status == _APPROVED if isinstance(status, int) and not isinstance(status, bool) else None,
            minor_versions=_flag(library.get("EnableMinorVersions")),
            approval=_flag(library.get("EnableModeration")),
            drafts_shown_to_readers=isinstance(visibility, int) and not isinstance(visibility, bool)
            and visibility == _ANY_READER,
        )

    def _published(self, label: tuple[int, int]) -> bool:
        return label[1] == 0 and label[0] >= 1

    @property
    def settings(self) -> tuple[bool | None, bool | None, bool]:
        """The library's draft settings as read with the item: two reads that differ saw a settings change."""
        return self.minor_versions, self.approval, self.drafts_shown_to_readers

    @property
    def _current_published(self) -> bool:
        """Whether the current version is one readers see even with drafts kept from them."""
        return (
            self.label is not None and self._published(self.label)
            and (self.approval is False or self.approved is True)
        )

    @property
    def depends_on_draft_settings(self) -> bool:
        """Whether which version readers see depends on the library's draft settings: the library drafts (or may), the
        current version is not one readers see whatever those settings are, and either drafts are shown now or the
        settings were read. With drafts hidden and a setting unread, the fetch reads only a version known to be shown,
        or nothing, so there is nothing to compare."""
        known = self.minor_versions is not None and self.approval is not None
        return (
            not (self.minor_versions is False and self.approval is False) and not self._current_published
            and (self.drafts_shown_to_readers or known)
        )

    @property
    def may_hide_drafts(self) -> bool:
        """Whether a reader may see another version than the current one: drafts kept from readers, or not known."""
        return not (self.drafts_shown_to_readers or (self.minor_versions is False and self.approval is False))

    @property
    def current_is_shown(self) -> bool:
        """Whether a reader sees the current version."""
        return not self.may_hide_drafts or self._current_published

    def shown_version(self, versions: Mapping[str, Mapping[str, object]]) -> str | None:
        """``CURRENT``, the label of the older version a reader sees, or None when a reader sees no version that can be
        told: the item was never published or was taken back, or the library's settings are not known well enough to say
        an older major version was approved. ``versions``: the item's, by label, read with ``VERSION_FIELDS``."""
        if self.current_is_shown:
            return CURRENT
        if self.label is None or (self.approval is None and self.minor_versions is not True):
            return None
        # What waits for approval has the next number: 2.1 with minor versions, 2.0 without, so its status tells and not
        # its number. The published version under it, or under a draft, is a current one as well; when an item is taken
        # back none is, and the major versions left in its history are no longer shown.
        older = [
            (parsed, label) for label, version in versions.items()
            if version.get("IsCurrentVersion") is True
            and (parsed := version_label(label)) and self._published(parsed) and parsed < self.label
        ]
        return max(older)[1] if older else None


__all__ = [
    "CURRENT", "DRAFTS_SHOWN", "ITEM_EXPAND", "ITEM_FIELDS", "LIBRARY_FIELDS", "VERSION_FIELDS", "DraftState", "published_as_listed",
    "settings_digest", "version_label",
]
