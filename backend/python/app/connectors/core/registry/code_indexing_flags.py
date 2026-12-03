"""Indexing-filter reads shared by the code-repository connectors."""
from __future__ import annotations

from app.connectors.core.registry.filters import (
    FilterCategory,
    FilterCollection,
    FilterField,
    FilterType,
    IndexingFilterKey,
    ListOperator,
    OptionSourceType,
    SyncFilterKey,
)
from app.modules.parsers.code_parser.path_match import refusal


def code_indexing_flags(indexing_filters: FilterCollection | None) -> tuple[bool, bool]:
    """``(code_files_enabled, test_files_enabled)`` for a connector.

    Code files are on unless switched off. Test files are off unless opted in,
    even when the filters object exists but has no ``test_files`` row: a
    connector configured before that filter existed must not start indexing
    tests just because its config has no row for them.
    """
    if not indexing_filters:
        return True, False
    return (
        indexing_filters.is_enabled(IndexingFilterKey.CODE_FILES),
        indexing_filters.is_enabled(IndexingFilterKey.TEST_FILES, default=False),
    )


_CODE_INDEXING_KEYS = (IndexingFilterKey.CODE_FILES.value, IndexingFilterKey.TEST_FILES.value)


def _stored_values(stored: dict | None) -> dict:
    """The filter rows of a stored indexing config: wrapped in ``values`` as saved, or flat."""
    stored = stored or {}
    values = stored.get("values")
    return values if isinstance(values, dict) else stored


def _stored_code_flags(values: dict) -> tuple[bool, bool]:
    return code_indexing_flags(FilterCollection.from_dict(values) if values else None)


def code_indexing_filters_changed(old: dict | None, new: dict | None) -> bool:
    """Whether a save changed which code files are indexed, as stored config dicts.

    Compares the effective flags, so a save that only rewrites the rows, or drops a
    row that was at its default, changes nothing, and switching manual sync mode does.
    A config with no code row on either side is not a code connector's: its mode
    switch is not a code change.
    """
    old_values, new_values = _stored_values(old), _stored_values(new)
    if not any(key in values for values in (old_values, new_values) for key in _CODE_INDEXING_KEYS):
        return False
    return _stored_code_flags(old_values) != _stored_code_flags(new_values)


def indexing_filters_changed(old: dict | None, new: dict | None) -> bool:
    """Whether a save changed any indexing filter row, as stored config dicts (wrapped in ``values`` or flat)."""
    return _stored_values(old) != _stored_values(new)


_REF_KEYS = (SyncFilterKey.BRANCH.value, SyncFilterKey.PINNED_REVISIONS.value)


def _without_ref_filters(filters: dict | None) -> dict:
    filters = dict(filters or {})
    values = filters.get("values")
    if isinstance(values, dict):
        kept = {k: v for k, v in values.items() if k not in _REF_KEYS}
        if kept:
            filters["values"] = kept
        else:
            filters.pop("values")  # no filters left: the same as never having saved any
    return filters


def _only_pins(filters: dict | None) -> bool:
    """A first save that holds nothing but pinned revisions: a pin is a difference sync, never a reason to walk everything."""
    values = (filters or {}).get("values")
    return isinstance(values, dict) and bool(values) and set(values) == {SyncFilterKey.PINNED_REVISIONS.value}


def sync_filters_changed_beyond_branch(old: dict | None, new: dict | None) -> bool:
    """Whether a save changed the sync filters, as stored config dicts, other than the branch and the pinned revisions.

    A branch or pin change alone needs no full resync: each code connector keeps the ref it synced in its checkpoint, and
    on a different one syncs the difference between the two commits. The full resync deleted that checkpoint and the code
    graph's build state with it, so every file was walked and every edge rebuilt.
    """
    return _without_ref_filters(old) != _without_ref_filters(new)


def code_filters_need_full_sync(old_config: dict | None, new_config: dict | None) -> bool:
    """Whether saving ``new_config`` over ``old_config`` makes the next sync a full one.

    One decision for every route that writes filters: a first save of sync filters, a change of any sync filter other
    than the branch, and a change of the code indexing switches all re-walk the repositories, whose prune then removes
    what the new filters no longer keep.
    """
    old_filters = (old_config or {}).get("filters") or {}
    new_filters = (new_config or {}).get("filters") or {}
    old_sync, new_sync = old_filters.get("sync") or {}, new_filters.get("sync") or {}
    return (
        sync_filters_changed_beyond_branch(old_sync, new_sync)
        or (not old_sync and bool(new_sync) and not _only_pins(new_sync))
        or code_indexing_filters_changed(old_filters.get("indexing"), new_filters.get("indexing"))
    )


def exclude_path_problems(sync_values: object, stored_sync_values: object = None) -> list[str]:
    """Why the Exclude Paths entries a save adds cannot be saved: one message naming every entry and construct.

    An entry already saved keeps working as it did (it may use a construct git reads differently); only entries
    outside the stored list are held to the exact grammar of ``path_match``.
    """
    def values(source: object) -> list[str]:
        entry = source.get(SyncFilterKey.EXCLUDE_PATHS.value) if isinstance(source, dict) else None
        raw = entry.get("value") if isinstance(entry, dict) else None
        # An entry may be sent as {"id": ..., "label": ...}; the filter reads its id, so that is what is compared and judged.
        items = [v.get("id") if isinstance(v, dict) else v for v in (raw if isinstance(raw, list) else [raw])]
        return [str(v).strip() for v in items if v is not None and str(v).strip()]

    stored = set(values(stored_sync_values))
    bad = [f"{v!r}: {why}" for v in values(sync_values) if v not in stored and (why := refusal(v)) is not None]
    if not bad:
        return []
    return [
        "Exclude Paths entries not accepted (git reads these differently from this connector, so they would not "
        "exclude what you expect): " + "; ".join(bad)
    ]


def exclude_paths_filter_field() -> FilterField:
    """The "Exclude paths" sync filter every code-repository connector declares (P-1)."""
    return FilterField(
        name=SyncFilterKey.EXCLUDE_PATHS.value,
        display_name="Exclude Paths",
        filter_type=FilterType.LIST,
        category=FilterCategory.SYNC,
        description=(
            "Paths to leave out of the index, gitignore-style: `docs/`, `**/fixtures/**`, "
            "`*.snap`. Dependency, build-output, generated and credential files are "
            "always left out."
        ),
        option_source_type=OptionSourceType.MANUAL,
        default_operator=ListOperator.IN.value,
    )


def pinned_revisions_filter_field() -> FilterField:
    """The "Pinned revisions" sync filter of the GitHub connectors: one entry per repository."""
    return FilterField(
        name=SyncFilterKey.PINNED_REVISIONS.value,
        display_name="Pinned Revisions",
        filter_type=FilterType.LIST,
        category=FilterCategory.SYNC,
        description=(
            "Sync a repository at a fixed tag or commit instead of its branch. One entry per repository: "
            "`owner/repo@v1.2.0` for a tag, or `owner/repo@<40-character commit id>` for a commit; a commit must be on "
            "the repository's default branch, or on the branch or tag you add as `~<branch>` "
            "(`owner/repo@<commit>~release/1.2`). Repositories without an entry follow their branch."
        ),
        option_source_type=OptionSourceType.MANUAL,
        default_operator=ListOperator.IN.value,
    )


def include_paths_filter_field() -> FilterField:
    """The "Include paths" sync filter of the GitHub connectors: one entry per repository and path."""
    return FilterField(
        name=SyncFilterKey.INCLUDE_PATHS.value,
        display_name="Include Paths",
        filter_type=FilterType.LIST,
        category=FilterCategory.SYNC,
        description=(
            "Sync only these paths of a repository: `owner/repo:chrome/`, `owner/repo:third_party/blink/renderer`, "
            "`owner/repo:components/*/content`. A path is matched from the repository root, whole; a directory that "
            "matches includes everything below it, and a trailing `/` does not restrict a pattern to directories. "
            "Several entries for one repository add up. Repositories without an entry are synced in full. "
            "Exclude Paths, credential files and the built-in rules still apply."
        ),
        option_source_type=OptionSourceType.MANUAL,
        default_operator=ListOperator.IN.value,
    )


def branch_filter_field() -> FilterField:
    """The "Branch" sync filter every code-repository connector declares."""
    return FilterField(
        name=SyncFilterKey.BRANCH.value,
        display_name="Branch",
        filter_type=FilterType.SELECT,
        category=FilterCategory.SYNC,
        description=(
            "The branch whose files are indexed. Leave it unset to follow the "
            "repository's default branch."
        ),
        option_source_type=OptionSourceType.DYNAMIC,
    )


def code_branch(sync_filters: FilterCollection | None) -> str | None:
    """The branch the admin picked for a code connector; None means the default branch."""
    if not sync_filters:
        return None
    found = sync_filters.get(SyncFilterKey.BRANCH)
    if found is None or found.is_empty():
        return None
    value = found.get_value(default=None)
    # A SELECT is stored as a one-element list.
    if isinstance(value, (list, tuple)):
        value = value[0] if value else None
    branch = str(value).strip() if value is not None else ""
    return branch or None


def code_exclude_globs(sync_filters: FilterCollection | None) -> tuple[str, ...]:
    """The admin's exclude globs for a code connector; none when unset."""
    if not sync_filters:
        return ()
    found = sync_filters.get(SyncFilterKey.EXCLUDE_PATHS)
    values = found.get_value(default=[]) if found is not None else []
    return tuple(str(v).strip() for v in (values or []) if str(v).strip())
