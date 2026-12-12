"""The saved filter rows a connector that reads its filters strictly cannot read, and what the start-up migration does about them.

``GitHub``, ``GitHub Teams``, ``Box`` and ``SharePoint Online`` read every saved filter with ``load_connector_filters(..., strict=True)``: a row that
cannot be read stops the run, where the lenient read (``FilterCollection.from_dict`` without ``strict``, ``filters.py:1063-1099``) ignored it or read it as
no filter. A row stored in a shape the dashboard never sends (by an API client) is such a row.

For GitHub and GitHub Teams, whose run read leniently before this release, every refused row had no effect: it was skipped (no ``type``, a ``select`` row
with ``is`` or a scalar, an empty operator over values, a null row), or kept as a filter that bounded nothing (a bare epoch or ISO date: no start and no end).
Taking such a row out of the active filters therefore gives exactly the old behaviour, where leaving it would stop the run. The migration moves it, verbatim,
to ``legacyIgnoredFilters[section][key]`` in the same stored config (nothing the admin entered is lost, and a repair would be a guess that applies a filter
the old read did not); a null row holds nothing and is dropped. Box and SharePoint Online already stopped on such a row, so the migration leaves theirs
(and logs them): removing one would widen what they sync. A refused date is not always ignored: when the lenient read keeps a datetime filter (a rolling operator with a bare value, a ``{start, end}`` range with an extra
key such as ``label``, a bare epoch), ``sync_window_start`` applies the start it kept, or the operator's rolling window. Such a row stays active with the value
that read kept (null, or the ``{start, end}`` it parsed) and the same operator, which is what the old read made of it and the strict read accepts; the stored row
is kept verbatim in ``legacyIgnoredFilters``. Only a row the lenient read skipped is moved out.

A pin or an Include row is never touched: an Include row that reads as absent reads as removed
entries and widens the repository.
"""

from __future__ import annotations

from typing import Any

from app.connectors.core.registry.filters import (
    FilterCollection,
    FilterSettingsUnavailableError,
    SyncFilterKey,
)

#: The registered names of the connectors whose run reads every saved filter strictly (a test scans the sources, so a connector cannot be left out).
STRICT_FILTER_CONNECTORS = frozenset({"Github", "GitHub Teams", "Box", "SharePoint Online"})
#: The strict readers whose run read leniently before this release: a refused row was ignored, so moving it out of the active filters changes nothing.
LENIENT_BEFORE = frozenset({"Github", "GitHub Teams"})
#: The stored-config field the moved rows go to, ``{section: {key: row}}``. Nothing reads it; it keeps what the admin entered.
LEGACY_FIELD = "legacyIgnoredFilters"
#: Rows that are never touched.
CODE_ENTRY_ROWS = (SyncFilterKey.PINNED_REVISIONS.value, SyncFilterKey.INCLUDE_PATHS.value)


def refusal_of(key: str, row: object) -> FilterSettingsUnavailableError | None:
    """The strict read's refusal of one saved row, or None when it reads."""
    try:
        FilterCollection.from_dict({key: row}, None, strict=True)
    except FilterSettingsUnavailableError as why:
        return why
    return None


def _as_the_old_read_kept_it(key: str, row: object) -> dict[str, Any] | None:
    """For a date row the lenient read keeps as a filter: the row holding what that read kept (same operator, value null or the parsed range); None otherwise."""
    if not isinstance(row, dict) or str(row.get("type") or "").lower() != "datetime":
        return None
    kept = FilterCollection.from_dict({key: row}, None).get(key)
    if kept is None:
        return None
    start, end = kept.get_datetime_start(), kept.get_datetime_end()
    return {**row, "value": {"start": start, "end": end} if start is not None or end is not None else None}


def settle_rows(values: dict[str, Any], *, move: bool) -> tuple[list[str], dict[str, Any], list[str]]:
    """Take the refused rows out of ``values``. Returns (the null rows dropped, the rows moved ``{key: row}``, the refused keys left).

    A null row is always dropped. With ``move`` every other refused row that is not a pin or an Include row is removed from ``values`` and returned for the
    caller to keep (a date the old read kept stays active as that read had it, see the module docstring); without it, or for a pin or an Include row, it is left."""
    dropped: list[str] = []
    moved: dict[str, Any] = {}
    left: list[str] = []
    for key, row in list(values.items()):
        if refusal_of(key, row) is None:
            continue
        if key in CODE_ENTRY_ROWS:
            left.append(key)
        elif row is None:
            del values[key]
            dropped.append(key)
        elif move and (kept_row := _as_the_old_read_kept_it(key, row)) is not None and refusal_of(key, kept_row) is None:
            values[key] = kept_row      # what the old read made of it
            moved[key] = row
        elif move:
            moved[key] = values.pop(key)
        else:
            left.append(key)
    return dropped, moved, left
