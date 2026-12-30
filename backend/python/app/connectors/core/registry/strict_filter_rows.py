"""The saved filter rows a connector that reads its filters strictly cannot read, and what the start-up migration does about them.

``GitHub``, ``GitHub Teams``, ``Box`` and ``SharePoint Online`` read every saved filter with ``load_connector_filters(..., strict=True)``: a row that
cannot be read stops the run, where the lenient read (``FilterCollection.from_dict`` without ``strict``, ``filters.py:1063-1099``) ignored it or read it as
no filter. A row stored in a shape the dashboard never sends (by an API client) is such a row.

The baseline is the last release (v1.3.0), where all four read leniently (``filters.py``'s lenient branches are unchanged since: ``git diff v1.3.0 -- filters.py``
adds only the strict branches and the ``except`` that re-raises). For each of them every refused row had no effect: it was skipped (no ``type``, a ``select`` row
with ``is`` or a scalar, an empty operator over values, a null row), or kept as a filter that bounded nothing (a bare epoch or ISO date: no start and no end).
Taking such a row out of the active filters therefore gives exactly the old behaviour, where leaving it would stop the run.
One row shape is the exception: a row whose lenient read RAISES (a date bound ``int()`` cannot take, ``{"start": [1]}``: ``TypeError`` or ``OverflowError``). In v1.3.0 that
crashed the connector's sync, so it never ran with the row. Moving the row out would make the connector run without what the row says, which is wider than the
release was, so such a row is left in place: the strict read stops the run, as the crash effectively did, and the connector id and key are logged. The migration moves a row the lenient read skipped, verbatim,
to ``legacyIgnoredFilters[section][key]`` in the same stored config (nothing the admin entered is lost, and a repair would be a guess that applies a filter
the old read did not); a null row holds nothing and is dropped. A refused date is not always ignored: when the lenient read keeps a datetime filter (a rolling operator with a bare value, a ``{start, end}`` range with an extra
key such as ``label``, a bare epoch), ``sync_window_start`` applies the start it kept, or the operator's rolling window. Such a row stays active with the value
that read kept (null, or the ``{start, end}`` it parsed) and the same operator, which is what the old read made of it and the strict read accepts; the stored row
is kept verbatim in ``legacyIgnoredFilters``. Only a row the lenient read skipped is moved out.

The manual-indexing toggle is the one row the lenient read treats differently from v1.3.0: saved without a ``type`` or ``operator`` it now applies, so it stays
active with both filled in (moving it out would switch manual indexing off and queue every record).

A pin or an Include row (``CODE_ENTRY_ROWS``, which only the two GitHub connectors have) is never touched: an Include row that reads as absent reads as removed
entries and widens the repository. Box and SharePoint Online have no such rows, so a row of theirs that happens to carry one of those keys is handled like any other.
"""

from __future__ import annotations

import logging
from typing import Any

from app.connectors.core.registry.filters import (
    FilterCollection,
    FilterSettingsUnavailableError,
    IndexingFilterKey,
    SyncFilterKey,
)

#: The registered names of the connectors whose run reads every saved filter strictly (a test scans the sources, so a connector cannot be left out).
STRICT_FILTER_CONNECTORS = frozenset({"Github", "GitHub Teams", "Box", "SharePoint Online", "Notion", "Box Personal"})
#: The connectors the migration settles: a refused row was ignored or kept as the old read made it. Not Notion: its run stops on a stored
#: refused row, since reading it as no filter would index what the admin switched off. Not Box Personal: new since that release, it has read strictly
#: from its first build.
LENIENT_BEFORE = STRICT_FILTER_CONNECTORS - {"Notion", "Box Personal"}
#: The lenient and strict reads log what they skip, and the pydantic text of a skip can quote the stored value: these reads get a logger that says nothing.
_SILENT = logging.getLogger("strict_filter_rows.silent")
_SILENT.disabled = True
#: The stored-config field the moved rows go to, ``{section: {key: row}}``. Nothing reads it; it keeps what the admin entered.
LEGACY_FIELD = "legacyIgnoredFilters"
#: The connectors that declare pins and Include paths.
CODE_ENTRY_CONNECTORS = frozenset({"Github", "GitHub Teams"})
#: Rows that are never touched (on those connectors).
CODE_ENTRY_ROWS = (SyncFilterKey.PINNED_REVISIONS.value, SyncFilterKey.INCLUDE_PATHS.value)


def refusal_of(key: str, row: object) -> FilterSettingsUnavailableError | None:
    """The strict read's refusal of one saved row, or None when it reads."""
    try:
        FilterCollection.from_dict({key: row}, _SILENT, strict=True)
    except FilterSettingsUnavailableError as why:
        return why
    return None


def crashed_the_old_read(key: str, row: object) -> bool:
    """Whether the lenient read RAISES on this row (a date bound ``int()`` cannot take, or a ``type`` that is a list): in v1.3.0 that crashed the connector's sync."""
    try:
        FilterCollection.from_dict({key: row}, _SILENT)
    except (TypeError, OverflowError):
        return True
    return False


def _as_the_old_read_kept_it(key: str, row: object) -> dict[str, Any] | None:
    """For a date row or the manual-indexing toggle that the lenient read keeps as a filter: the row holding what that read kept (same operator, and for a date
    the value null or the parsed range); None otherwise."""
    if not isinstance(row, dict):
        return None
    if key == IndexingFilterKey.ENABLE_MANUAL_SYNC.value:
        toggle = FilterCollection.from_dict({key: row}, _SILENT).get(key)
        return None if toggle is None else {**row, "operator": toggle.operator_value, "type": toggle.type.value, "value": toggle.value}
    if str(row.get("type") or "").lower() != "datetime":
        return None
    kept = FilterCollection.from_dict({key: row}, _SILENT).get(key)
    if kept is None:
        return None
    start, end = kept.get_datetime_start(), kept.get_datetime_end()
    return {**row, "value": {"start": start, "end": end} if start is not None or end is not None else None}


def settle_rows(values: dict[str, Any], *, move: bool, code_entry_rows: tuple[str, ...] = CODE_ENTRY_ROWS) -> tuple[list[str], dict[str, Any], list[str]]:
    """Take the refused rows out of ``values``. Returns (the null rows dropped, the rows moved ``{key: row}``, the refused keys left).

    A null row is always dropped. With ``move`` every other refused row that the lenient read skipped (so not a pin or an Include row on the GitHub connectors, and not a row the lenient read raised on) is removed from ``values`` and returned for the
    caller to keep (a date the old read kept stays active as that read had it, see the module docstring). It is left without ``move``, and, with ``move`` too, for a pin or an
    Include row (``code_entry_rows``, given only for the GitHub connectors) and for a row whose lenient read raised."""
    dropped: list[str] = []
    moved: dict[str, Any] = {}
    left: list[str] = []
    for key, row in list(values.items()):
        try:
            refused = refusal_of(key, row) is not None
            crashed = refused and key not in code_entry_rows and row is not None and crashed_the_old_read(key, row)
            kept_row = None if not refused or crashed or key in code_entry_rows or row is None else _as_the_old_read_kept_it(key, row)
            keeps = kept_row is not None and refusal_of(key, kept_row) is None
        except Exception:      # one row nobody foresaw never blocks the others, or the migration of the deployment
            left.append(key)
            continue
        if not refused:
            continue
        if key in code_entry_rows or crashed:
            left.append(key)
        elif row is None:
            del values[key]
            dropped.append(key)
        elif move and keeps:
            values[key] = kept_row      # what the old read made of it
            moved[key] = row
        elif move:
            moved[key] = values.pop(key)
        else:
            left.append(key)
    return dropped, moved, left


def explained(why: FilterSettingsUnavailableError) -> FilterSettingsUnavailableError:
    """The strict read's refusal with what to do about it, for the run's error: the message already names the row, never a value."""
    return FilterSettingsUnavailableError(
        f"{why}. Open the connector's filters, correct or remove that row and save. Pinned revisions and Include paths take the operator "
        "\"in\" and the type \"list\"."
    )
