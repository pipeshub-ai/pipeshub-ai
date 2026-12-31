"""Indexing-filter reads shared by the code-repository connectors."""
from __future__ import annotations

from typing import TYPE_CHECKING

from cachetools import TTLCache

from app.config.constants.arangodb import Connectors
from app.connectors.core.registry.filters import (
    FilterCategory,
    FilterCollection,
    FilterField,
    FilterType,
    IndexingFilterKey,
    ListOperator,
    OptionSourceType,
    SyncFilterKey,
    load_connector_filters,
)
from app.modules.parsers.code_parser.path_match import refusal
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Iterable

    from app.config.configuration_service import ConfigurationService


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


def generated_files_enabled(indexing_filters: FilterCollection | None) -> bool:
    """Whether the connector indexes generated code (symbols-only). Off unless the row says on: a connector configured before
    the switch existed keeps what it indexed (its form pre-checks the switch for a new connector)."""
    # The row itself, not ``is_enabled``: manual indexing reads every indexing switch as off, and this one decides which files
    # get a record at all (one left for manual indexing still needs its record).
    row = indexing_filters.get(IndexingFilterKey.GENERATED_FILES) if indexing_filters else None
    return row is not None and not row.is_empty() and bool(row.value)


#: The connectors that register "Index Generated Code" (their records carry ``connectorName`` with these values). The indexer
#: asks the switch only for their code files.
GENERATED_SWITCH_CONNECTORS = frozenset({
    Connectors.GITHUB.value, Connectors.GITHUB_TEAMS.value, Connectors.GITLAB.value, Connectors.GITLAB_PERSONAL.value,
})
# The indexer asks once per code file: a short memory keeps a burst of a repository's files to one config read.
_GENERATED_ON_TTL_S = 30
# connector id -> (on, when it was read, epoch ms)
_generated_on: TTLCache[str, tuple[bool, int]] = TTLCache(maxsize=256, ttl=_GENERATED_ON_TTL_S)


async def generated_code_on(
    config_service: ConfigurationService, connector_name: str | None, connector_id: str | None, *, not_before_ms: object = None,
) -> bool:
    """Whether the connector's "Index Generated Code" switch is on, as the indexer reads it. A connector outside
    ``GENERATED_SWITCH_CONNECTORS`` is off with no read. Settings that cannot be read raise ``FilterSettingsUnavailableError``:
    an outage is not "off" (the event is retried, never judged on a guess).

    ``not_before_ms``: a remembered answer read before this time (when the record was created, or the last filter save) is
    read again. A toggle is saved before the sync it starts creates the records it admits, so a record created since the last
    read may be one of them, and an answer from before the toggle would index it the old way (a generated file embedded in
    full). Not the record's last write: the indexer's own status writes would make every file read the config again."""
    if connector_name not in GENERATED_SWITCH_CONNECTORS or not connector_id:
        return False
    cached = _generated_on.get(connector_id)
    since = not_before_ms if isinstance(not_before_ms, int) and not isinstance(not_before_ms, bool) else 0
    if cached is not None and cached[1] >= since:
        return cached[0]
    read_at = get_epoch_timestamp_in_ms()
    _sync, indexing = await load_connector_filters(config_service, connector_name, connector_id, strict=True)
    on = generated_files_enabled(indexing)
    _generated_on[connector_id] = (on, read_at)
    return on


def generated_files_filter_field() -> FilterField:
    """The "Index Generated Code" indexing switch of the code-repository connectors, pre-checked for a new connector."""
    return FilterField(
        name=IndexingFilterKey.GENERATED_FILES.value,
        display_name="Index Generated Code",
        filter_type=FilterType.BOOLEAN, category=FilterCategory.INDEXING, default_value=True,
        description=(
            "Index machine-written code (gRPC and protobuf stubs, files a generator marks DO NOT EDIT, "
            "`linguist-generated` paths) for code navigation only: their symbols and links are kept, "
            "they are not embedded or classified. Off: they get no record. Changing it re-syncs the repositories."
        ),
    )


_CODE_INDEXING_KEYS = (
    IndexingFilterKey.CODE_FILES.value, IndexingFilterKey.TEST_FILES.value, IndexingFilterKey.GENERATED_FILES.value,
)


def _stored_values(stored: dict | None) -> dict:
    """The filter rows of a stored indexing config: wrapped in ``values`` as saved, or flat."""
    stored = stored or {}
    values = stored.get("values")
    return values if isinstance(values, dict) else stored


def _stored_code_flags(values: dict) -> tuple[bool, bool, bool]:
    filters = FilterCollection.from_dict(values) if values else None
    return (*code_indexing_flags(filters), generated_files_enabled(filters))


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


def _loaded_values(stored: dict | None) -> dict:
    """The indexing rows the loaders apply: only those under ``values`` (``load_connector_filters`` ignores flat rows)."""
    values = (stored or {}).get("values")
    return values if isinstance(values, dict) else {}


def indexing_filters_changed(old: dict | None, new: dict | None) -> bool:
    """Whether a save changed the indexing filter rows the loaders apply, as stored config dicts. A flat row the
    loaders ignored that a save moves under ``values`` takes effect, so it is a change."""
    return _loaded_values(old) != _loaded_values(new)


_REF_KEYS = (SyncFilterKey.BRANCH.value, SyncFilterKey.PINNED_REVISIONS.value)
# What a repository decides for itself on its next run: it compares the refs and the Include entries of its own checkpoint with the ones now saved,
# and re-lists only when its own differ. A change to anything else (an Exclude entry, the repository selection, a window) is the connector's.
# Tracked branches never change what the base sync indexes: each is a diff kept beside it.
_REPOSITORY_KEYS = (*_REF_KEYS, SyncFilterKey.INCLUDE_PATHS.value, SyncFilterKey.TRACKED_BRANCHES.value)


def _without_ref_filters(filters: dict | None, keys: tuple[str, ...] = _REF_KEYS) -> dict:
    filters = dict(filters or {})
    values = filters.get("values")
    if isinstance(values, dict):
        kept = {k: v for k, v in values.items() if k not in keys}
        if kept:
            filters["values"] = kept
        else:
            filters.pop("values")  # no filters left: the same as never having saved any
    return filters


def _only_pins(filters: dict | None) -> bool:
    """A first save that holds nothing but pinned revisions or Include entries: each repository acts on its own entries, so none is a reason to walk everything."""
    values = (filters or {}).get("values")
    return isinstance(values, dict) and bool(values) and set(values) <= {
        SyncFilterKey.PINNED_REVISIONS.value, SyncFilterKey.INCLUDE_PATHS.value, SyncFilterKey.TRACKED_BRANCHES.value}


def sync_filters_changed_beyond_branch(old: dict | None, new: dict | None) -> bool:
    """Whether a save changed the sync filters, as stored config dicts, other than the branch, the pinned revisions and the Include entries.

    A branch or pin change alone needs no full resync: each code connector keeps the ref it synced in its checkpoint, and
    on a different one syncs the difference between the two commits. The full resync deleted that checkpoint and the code
    graph's build state with it, so every file was walked and every edge rebuilt.
    """
    return _without_ref_filters(old, _REPOSITORY_KEYS) != _without_ref_filters(new, _REPOSITORY_KEYS)


def code_filters_need_full_sync(old_config: dict | None, new_config: dict | None) -> bool:
    """Whether saving ``new_config`` over ``old_config`` makes the next sync a full one.

    One decision for every route that writes filters: a first save of sync filters, a change of any sync filter other
    than the branch, the pins and the Include entries, and a change of the code indexing switches all re-walk the
    repositories, whose prune then removes what the new filters no longer keep. A repository whose own Include entries
    changed lists itself again on its next run, from the entries its checkpoint remembers.
    """
    old_filters = (old_config or {}).get("filters") or {}
    new_filters = (new_config or {}).get("filters") or {}
    old_sync, new_sync = old_filters.get("sync") or {}, new_filters.get("sync") or {}
    return (
        # Not the Include entries: a repository whose own entries changed re-lists itself (its checkpoint remembers the ones it was synced under),
        # and the others are left alone. A change of anything else still walks every repository.
        sync_filters_changed_beyond_branch(old_sync, new_sync)
        or (not old_sync and bool(new_sync) and not _only_pins(new_sync))
        or code_indexing_filters_changed(old_filters.get("indexing"), new_filters.get("indexing"))
    )


#: Paths no Exclude should leave out all of together: a file at the root, a nested one, a deep one, a dotfile, a document, a root file and a nested one with no dot in their names, and a root file and a nested one with an extension no list of real ones names
#: (an admin who excludes the languages they do not index must not be told they excluded everything). An entry that
#: keeps none of them leaves out every file of every repository (``*``, ``**/**``, ``/**/*``, ``?*``, ...), whatever its spelling.
PROBE_PATHS = ("main.py", "src/app.py", "a/b/c/d.py", ".github/ci.yml", "docs/guide.md", "lib/Makefile", "Makefile", "q.zz9", "zz9/q.zz9")


def excludes_every_probe(entries: str | Iterable[str]) -> bool:
    """Whether these Exclude entries, taken together, leave out every probe path."""
    from app.modules.parsers.code_parser.path_policy import PathPolicy

    policy = PathPolicy(exclude_globs=(entries,) if isinstance(entries, str) else tuple(entries))

    def kept(path: str) -> bool:      # a file is left out when its folder is: the walk never enters it
        folders = path.split("/")[:-1]
        return policy.keeps_file(path) and all(policy.keeps_folder("/".join(folders[: i + 1])) for i in range(len(folders)))

    return not any(kept(path) for path in PROBE_PATHS)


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
    sent = values(sync_values)
    added = [v for v in sent if v not in stored]
    bad = [f"{v!r}: {why}" for v in added if (why := refusal(v)) is not None]
    problems: list[str] = []
    if bad:
        problems.append(
            "Exclude Paths entries not accepted (git reads these differently from this connector, so they would not "
            "exclude what you expect): " + "; ".join(bad)
        )
    # The list as a whole, stored entries and new ones: each entry may keep something and together they keep nothing, which would empty every
    # repository on the next sync with nothing to say so. A list that already left out everything before this save is not held against it.
    # Every entry counts, also a stored one the grammar now refuses: the sync still applies it with its older reading (``PathPolicy``).
    if added and not bad and excludes_every_probe(sent) and not excludes_every_probe([v for v in sent if v in stored]):
        problems.append(
            "Exclude Paths would leave out every file of every repository (with " + ", ".join(repr(v) for v in added) + " added): remove or narrow an entry"
        )
    return problems


def exclude_paths_filter_field() -> FilterField:
    """The "Exclude paths" sync filter every code-repository connector declares (P-1)."""
    return FilterField(
        name=SyncFilterKey.EXCLUDE_PATHS.value,
        display_name="Exclude Paths",
        filter_type=FilterType.LIST,
        category=FilterCategory.SYNC,
        description=(
            "Paths to leave out of the index, gitignore-style: `docs/`, `**/fixtures/**`, "
            "`*.snap`. Dependency, build-output and credential files are always left out; "
            "generated files are left out unless Index Generated Code is on."
        ),
        option_source_type=OptionSourceType.MANUAL,
        default_operator=ListOperator.IN.value,
    )


def pinned_revisions_filter_field(*, nested: bool = False) -> FilterField:
    """The "Pinned revisions" sync filter of the code connectors: one entry per repository (``nested``: a GitLab project path)."""
    repo, unit, units = ("group/project", "project", "Projects") if nested else ("owner/repo", "repository", "Repositories")
    return FilterField(
        name=SyncFilterKey.PINNED_REVISIONS.value,
        display_name="Pinned Revisions",
        filter_type=FilterType.LIST,
        category=FilterCategory.SYNC,
        description=(
            f"Sync a {unit} at a fixed tag or commit instead of its branch. One entry per {unit}: "
            f"`{repo}@v1.2.0` for a tag, or `{repo}@<40-character commit id>` for a commit; a commit must be on "
            f"the {unit}'s default branch, or on the branch or tag you add as `~<branch>` "
            f"(`{repo}@<commit>~release/1.2`). {units} without an entry follow their branch."
        ),
        option_source_type=OptionSourceType.MANUAL,
        default_operator=ListOperator.IN.value,
        allowed_operators=[ListOperator.IN.value],  # the entries are read as a selection; "not in" would be read as the opposite of what it says
    )


def include_paths_filter_field(*, nested: bool = False) -> FilterField:
    """The "Include paths" sync filter of the code connectors: one entry per repository and path (``nested``: a GitLab project path)."""
    repo, unit, units = ("group/project", "project", "Projects") if nested else ("owner/repo", "repository", "Repositories")
    return FilterField(
        name=SyncFilterKey.INCLUDE_PATHS.value,
        display_name="Include Paths",
        filter_type=FilterType.LIST,
        category=FilterCategory.SYNC,
        description=(
            f"Sync only these paths of a {unit}: `{repo}:chrome/`, `{repo}:base/allocator`, "
            f"`{repo}:components/*/content`. A path is matched from the {unit} root, whole; a directory that "
            "matches includes everything below it, and a trailing `/` does not restrict a pattern to directories. "
            f"Several entries for one {unit} add up. {units} without an entry are synced in full. "
            "Exclude Paths, credential files and the built-in rules still apply."
        ),
        option_source_type=OptionSourceType.MANUAL,
        default_operator=ListOperator.IN.value,
        allowed_operators=[ListOperator.IN.value],  # the entries are read as a selection; "not in" would be read as the opposite of what it says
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


#: At most this many branches of one repository, and of one connector, are kept as diff graphs.
MAX_TRACKED_BRANCHES_PER_REPO = 20
MAX_TRACKED_BRANCHES_PER_CONNECTOR = 100


def tracked_branches_filter_field() -> FilterField:
    """The "Tracked Branches" sync filter of the code connectors (CG34; registered once branch diffs are built)."""
    return FilterField(
        name=SyncFilterKey.TRACKED_BRANCHES.value,
        display_name="Tracked Branches",
        filter_type=FilterType.LIST,
        category=FilterCategory.SYNC,
        description=(
            "Branches to answer code questions on besides the synced one: names or globs (`release/*`). Each is kept "
            f"as its changes against the synced branch; at most {MAX_TRACKED_BRANCHES_PER_REPO} per repository."
        ),
        option_source_type=OptionSourceType.MANUAL,
        default_operator=ListOperator.IN.value,
        allowed_operators=[ListOperator.IN.value],
    )


def code_tracked_branch_patterns(sync_filters: FilterCollection | None) -> tuple[str, ...]:
    """The admin's tracked-branch names and globs; none when unset (nothing is built: the feature stays off)."""
    found = sync_filters.get(SyncFilterKey.TRACKED_BRANCHES) if sync_filters else None
    values = found.get_value(default=[]) if found is not None and not found.is_empty() else []
    if isinstance(values, str):
        values = [values]
    return tuple(dict.fromkeys(str(v).strip() for v in values or [] if str(v).strip()))


def tracked_branches(patterns: Iterable[str], branches: Iterable[str], synced_branch: str | None) -> list[str]:
    """The repository's branches the patterns select, the synced one left out, sorted, at most the per-repo cap."""
    from fnmatch import fnmatchcase

    wanted = tuple(patterns)
    picked = sorted({b for b in branches if b != synced_branch and any(fnmatchcase(b, p) for p in wanted)})
    return picked[:MAX_TRACKED_BRANCHES_PER_REPO]


def code_exclude_globs(sync_filters: FilterCollection | None) -> tuple[str, ...]:
    """The admin's exclude globs for a code connector; none when unset."""
    if not sync_filters:
        return ()
    found = sync_filters.get(SyncFilterKey.EXCLUDE_PATHS)
    values = found.get_value(default=[]) if found is not None else []
    return tuple(str(v).strip() for v in (values or []) if str(v).strip())
