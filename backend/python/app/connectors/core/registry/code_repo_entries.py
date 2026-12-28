"""Per-repository entries of the code connectors' pin and include filters.

Both filters are lists whose entries name the repository they apply to, so a connector that syncs many repositories
never applies one repository's pin or include to another:

* ``owner/repo#<id>@<revision>[~<ref>]`` (Pinned revisions): ``revision`` is a tag name or a full 40-hex commit id;
  ``~<ref>`` (commit ids only) names the branch or tag of THIS repository that must contain the commit. It is
  stored qualified (``refs/heads/x`` or ``refs/tags/x``).
* ``owner/repo#<id>:<spec>`` (Include paths): a root-anchored glob pathspec, see ``path_match.spec_selects``.

``#<id>`` is the repository's numeric id, written by the server at save; entries match by
id first, so a rename keeps them and a new repository that reuses a name does not inherit them. A typed entry without
``#<id>`` matches by name until it is canonicalised on save.

A GitLab project lives in a group that may have subgroups (``group/sub/project``): for those connectors the entries are read with
``nested=True``, where everything before the last ``/`` is the owner. GitHub's ``owner/repo`` has no such form and stays refused.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.connectors.core.registry.filters import SyncFilterKey
from app.modules.parsers.code_parser.path_match import spec_refusal

if TYPE_CHECKING:
    from app.connectors.core.registry.filters import FilterCollection

__all__ = [
    "EntryError", "IncludeEntry", "PinEntry", "canonical_include", "canonical_pin", "code_include_for", "code_pin_for",
    "NESTED_ENTRY_CONNECTORS", "entry_problems", "entries_nested", "is_sha40", "parse_include_entry", "parse_pin_entry", "qualified_ref_refusal", "tag_name_refusal",
]

_REPO = re.compile(r"^(?P<owner>[A-Za-z0-9](?:[A-Za-z0-9_-]*[A-Za-z0-9])?)/(?P<name>[A-Za-z0-9_.-]+?)(?:#(?P<id>[0-9]{1,18}))?$")  # a GitHub id is far below 18 digits; the bound keeps ``int()`` away from Python's digit limit
_NESTED_REPO = re.compile(
    r"^(?P<owner>[A-Za-z0-9_](?:[A-Za-z0-9_.-]*[A-Za-z0-9_-])?(?:/[A-Za-z0-9_](?:[A-Za-z0-9_.-]*[A-Za-z0-9_-])?)*)"
    r"/(?P<name>[A-Za-z0-9_.-]+?)(?:#(?P<id>[0-9]{1,18}))?$"
)
#: Connector types (as registered) whose projects live in nested groups.
NESTED_ENTRY_CONNECTORS = frozenset({"GitLab", "GitLab Personal"})
_SHA40 = re.compile(r"^[0-9a-fA-F]{40}$")
_ABBREVIATED = re.compile(r"^[0-9a-fA-F]{7,39}$")
_NAMESPACES = ("refs/heads/", "refs/tags/")


class EntryError(ValueError):
    """The entry is malformed; the message names what is wrong, for the admin."""


@dataclass(frozen=True, slots=True)
class PinEntry:
    owner: str
    name: str
    repo_id: int | None
    revision: str
    ref: str | None  # qualified, or typed unqualified before canonicalisation

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"


@dataclass(frozen=True, slots=True)
class IncludeEntry:
    owner: str
    name: str
    repo_id: int | None
    spec: str

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"


def entries_nested(connector_type: object) -> bool:
    """Whether entries of this connector type may name a project in a subgroup (``group/sub/project``)."""
    return connector_type in NESTED_ENTRY_CONNECTORS


def is_sha40(text: str) -> bool:
    return bool(_SHA40.fullmatch(text))


def looks_abbreviated(text: str) -> bool:
    return bool(_ABBREVIATED.fullmatch(text))


def tag_name_refusal(name: str) -> str | None:
    """Why ``name`` is not a valid tag name (``git check-ref-format refs/tags/<name>``), or None. Real git is the oracle in tests."""
    if not name:
        return "an empty name"
    if len(name) > 255:
        return "longer than 255 characters"
    if name.startswith(("-", "/")) or name.endswith(("/", ".")):
        # A leading `-` is valid for git but is never a tag we want to pass on as a command-line argument.
        return "starts with `-` or `/`, or ends with `/` or `.`"
    if "@{" in name:
        return "contains `@{`"
    if ".." in name or "//" in name:
        return "contains `..` or `//`"
    if any(ord(c) < 0x20 or ord(c) == 0x7F or c in " ~^:?*[\\" for c in name):
        return "contains a space, control character or one of ~ ^ : ? * [ \\"
    if any(part.startswith(".") or part.endswith(".lock") for part in name.split("/")):
        return "a component starts with `.` or ends with `.lock`"
    return None


def qualified_ref_refusal(typed: str) -> str | None:
    """Why a typed ``~ref`` is refused. Only a branch or a tag of THIS repository may contain a pinned commit.

    A name typed qualified must be ``refs/heads/..`` or ``refs/tags/..`` (``refs/pull/N/head`` exists in the base
    repository for every pull request, forks included, so a fork-only commit is an ancestor of one). An unqualified
    name is looked up under heads/ and tags/ only (a real branch or tag whatever it is called), so no denylist applies.
    """
    if not typed or typed != typed.strip():
        return "an empty ref"
    if typed.startswith("refs/"):
        if not typed.startswith(_NAMESPACES):
            return "only `refs/heads/..` and `refs/tags/..` of this repository are accepted (not pull-request, remote or notes refs)"
        typed = typed.split("/", 2)[2]
    return tag_name_refusal(typed)


def _split_repo(text: str, entry: str | None = None, *, nested: bool = False) -> tuple[str, str, int | None]:
    """``entry``: the whole entry, named in the message (the repository part alone may be empty, as in ``@v1``)."""
    match = (_NESTED_REPO if nested else _REPO).match(text.strip())
    if match is None:
        shape = "`group/project` or `group/subgroup/project`" if nested else "`owner/repo`"
        raise EntryError(f"{(text if entry is None else entry)!r}: expected {shape} (optionally with `#<id>`)")
    return match["owner"], match["name"], int(match["id"]) if match["id"] else None


def parse_pin_entry(text: str, *, nested: bool = False) -> PinEntry:
    """``owner/repo[#id]@revision[~ref]``. A ``~ref`` is only valid on a full commit id.

    A 40-character hex revision is read as a commit id and lower-cased, so a tag whose name is 40 hex characters can be pinned only when that
    name is lower case (tag names are case-sensitive; an upper-case one is not worth a second spelling)."""
    repo_part, at, rest = text.strip().partition("@")
    if not at or not rest:
        raise EntryError(f"{text!r}: expected `owner/repo@<tag or 40-character commit id>`")
    owner, name, repo_id = _split_repo(repo_part, text, nested=nested)
    revision, tilde, ref = rest.partition("~")
    if tilde and not ref:
        raise EntryError(f"{text!r}: `~` must be followed by a branch or tag")
    if not revision:
        raise EntryError(f"{text!r}: no revision")
    if tilde and not is_sha40(revision):
        raise EntryError(f"{text!r}: `~<ref>` applies to a full 40-character commit id; a tag needs no containing ref")
    if ref and (why := qualified_ref_refusal(ref)):
        raise EntryError(f"{text!r}: ref {ref!r}: {why}")
    if not is_sha40(revision) and (why := tag_name_refusal(revision)):
        raise EntryError(f"{text!r}: revision {revision!r} is not a valid tag name ({why})")
    return PinEntry(owner, name, repo_id, revision.lower() if is_sha40(revision) else revision, ref or None)


def parse_include_entry(text: str, *, nested: bool = False) -> IncludeEntry:
    """``owner/repo[#id]:spec``; the spec must be inside the admitted pathspec grammar."""
    repo_part, colon, spec = text.strip().partition(":")
    spec = spec.strip()      # `acme/app: chrome/` is `chrome/`: a space kept in front of the spec would match no path and fail every sync
    if not colon or not spec.strip("/"):
        raise EntryError(f"{text!r}: expected `owner/repo:<path or glob>`")
    owner, name, repo_id = _split_repo(repo_part, text, nested=nested)
    if (why := spec_refusal(spec)) is not None:
        raise EntryError(f"{text!r}: spec {spec!r}: {why}")
    return IncludeEntry(owner, name, repo_id, spec)


def canonical_pin(entry: PinEntry) -> str:
    repo = f"{entry.full_name}#{entry.repo_id}" if entry.repo_id is not None else entry.full_name
    return f"{repo}@{entry.revision}" + (f"~{entry.ref}" if entry.ref else "")


def canonical_include(entry: IncludeEntry) -> str:
    repo = f"{entry.full_name}#{entry.repo_id}" if entry.repo_id is not None else entry.full_name
    return f"{repo}:{entry.spec}"


def entry_texts(raw: object) -> list[str]:
    """The entries of a LIST filter value as text. An item may arrive as ``{"id": ..., "label": ...}``; the filter reads its ``id``."""
    items = raw if isinstance(raw, list) else [raw]
    texts = [v.get("id") if isinstance(v, dict) else v for v in items]
    return [str(v).strip() for v in texts if v is not None and str(v).strip()]


def _values(sync_filters: FilterCollection | None, key: SyncFilterKey) -> list[str]:
    if not sync_filters:
        return []
    found = sync_filters.get(key)
    raw = found.get_value(default=[]) if found is not None else []
    return entry_texts(raw or [])


def _matches(entry_id: int | None, entry_name: str, repo_id: int, full_name: str) -> bool:
    return entry_id == repo_id if entry_id is not None else entry_name.casefold() == full_name.casefold()


def code_pin_for(sync_filters: FilterCollection | None, repo_id: int, full_name: str, *, nested: bool = False) -> PinEntry | None:
    """The repository's pin entry (by id, else by name), or None. A malformed stored entry is skipped here and refused at sync."""
    for text in _values(sync_filters, SyncFilterKey.PINNED_REVISIONS):
        try:
            entry = parse_pin_entry(text, nested=nested)
        except EntryError:
            continue
        if _matches(entry.repo_id, entry.full_name, repo_id, full_name):
            return entry
    return None


def code_include_for(sync_filters: FilterCollection | None, repo_id: int, full_name: str, *, nested: bool = False) -> tuple[str, ...]:
    """The include specs of one repository (several entries are a union); empty means "include everything"."""
    specs: list[str] = []
    for text in _values(sync_filters, SyncFilterKey.INCLUDE_PATHS):
        try:
            entry = parse_include_entry(text, nested=nested)
        except EntryError:
            continue
        if _matches(entry.repo_id, entry.full_name, repo_id, full_name):
            specs.append(entry.spec)
    return tuple(specs)


def stored_entry_problem(
    sync_filters: FilterCollection | None, repo_id: int, full_name: str, *, only: SyncFilterKey | None = None, nested: bool = False,
) -> str | None:
    """Why a stored entry that names this repository cannot be applied, or None.

    A malformed entry is skipped by ``code_pin_for`` and ``code_include_for`` (so it never leaks to another repository); read
    alone that would sync its own repository unpinned or whole. The caller fails that repository's run with this reason.
    Only an entry whose repository part parses and matches can be attributed; none of the save routes stores one that does not.
    ``only`` limits the check to one filter (a read outside a run asks about the pin alone).
    """
    for key, split in ((SyncFilterKey.PINNED_REVISIONS, "@"), (SyncFilterKey.INCLUDE_PATHS, ":")):
        if only is not None and key is not only:
            continue
        for text in _values(sync_filters, key):
            try:
                if key is SyncFilterKey.PINNED_REVISIONS:
                    parse_pin_entry(text, nested=nested)
                else:
                    parse_include_entry(text, nested=nested)
                continue
            except EntryError as why:
                reason = str(why)
            try:
                owner, name, entry_id = _split_repo(text.partition(split)[0], nested=nested)
            except EntryError:
                continue
            if _matches(entry_id, f"{owner}/{name}", repo_id, full_name):
                return reason
    return None


def entries_awaiting_lookup(sync_values: object) -> list[str]:
    """The pin and include entries in ``sync_values``: each names a repository that is looked up (its id, its refs) when the entry is saved.

    A new connector is not signed in, so nothing can be looked up: its entries would be stored as typed, with a typed ``#<id>`` taken as the
    repository's and never checked again."""
    found: list[str] = []
    for key in (SyncFilterKey.PINNED_REVISIONS, SyncFilterKey.INCLUDE_PATHS):
        entry = sync_values.get(key.value) if isinstance(sync_values, dict) else None
        raw = entry.get("value") if isinstance(entry, dict) else None
        found += entry_texts(raw)
    return found


def entry_problems(sync_values: object, stored_sync_values: object = None, *, nested: bool = False) -> list[str]:
    """Why a save's pin and include entries cannot be stored: every bad entry named at once, plus duplicate pins.

    Entries already stored are not re-judged (they keep working or fail their own repository at sync).
    """
    def values(source: object, key: SyncFilterKey) -> list[str]:
        entry = source.get(key.value) if isinstance(source, dict) else None
        raw = entry.get("value") if isinstance(entry, dict) else None
        return entry_texts(raw)

    problems: list[str] = []
    pins = values(sync_values, SyncFilterKey.PINNED_REVISIONS)
    stored_pins = set(values(stored_sync_values, SyncFilterKey.PINNED_REVISIONS))
    seen: dict[str, str] = {}
    for text in pins:
        try:
            entry = parse_pin_entry(text, nested=nested)
        except EntryError as why:
            if text not in stored_pins:
                problems.append(str(why))
            continue
        key = f"#{entry.repo_id}" if entry.repo_id is not None else entry.full_name.casefold()
        if key in seen:  # the same text twice is a second pin too: ``needs_canonicalisation`` would not look at it again
            problems.append(f"{text!r}: repository {entry.full_name} already has a pin ({seen[key]!r}); one pin per repository")
        seen[key] = text
    stored_includes = set(values(stored_sync_values, SyncFilterKey.INCLUDE_PATHS))
    for text in values(sync_values, SyncFilterKey.INCLUDE_PATHS):
        try:
            parse_include_entry(text, nested=nested)
        except EntryError as why:
            if text not in stored_includes:
                problems.append(str(why))
    # An option object with no usable ``id`` is dropped by ``entry_texts``; saved over an Include it would leave the repository unrestricted.
    for key in (SyncFilterKey.PINNED_REVISIONS, SyncFilterKey.INCLUDE_PATHS):
        row = sync_values.get(key.value) if isinstance(sync_values, dict) else None
        raw = row.get("value") if isinstance(row, dict) else None
        if any(isinstance(v, dict) and not str(v.get("id") or "").strip() for v in (raw if isinstance(raw, list) else [raw])):
            problems.append(f"{key.value}: an entry has no `id`; send each entry as text or as {{\"id\": ..., \"label\": ...}}")
    # The entries are a selection ("these repositories, these paths"); the sync reads only their values, so "not in" would act as its opposite.
    for key in (SyncFilterKey.PINNED_REVISIONS, SyncFilterKey.INCLUDE_PATHS):
        row = sync_values.get(key.value) if isinstance(sync_values, dict) else None
        # A row with no operator is not read back at all (``FilterCollection.from_dict`` skips it), so it must say ``in``.
        if isinstance(row, dict) and values(sync_values, key) and str(row.get("operator") or "") != "in":
            problems.append(f"{key.value}: the operator must be 'in', got {str(row.get('operator'))!r}")
    return ["Pinned revisions / Include paths entries not accepted: " + "; ".join(problems)] if problems else []
