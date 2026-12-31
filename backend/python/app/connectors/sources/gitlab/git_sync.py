"""The GitLab connector lists and diffs a repository with git; the API path stays as the fallback.

What lives here (``repos.py`` calls it and keeps writing the records):

* ``GitLabGit``: opens a project's tree-only listing (one shallow ``--filter=blob:none`` fetch of the synced head into the shared
  cache, ``content_cache.git_source``), decides what a failure of git means (``verdict_for``, the table of "when git cannot be used"),
  and keeps the account's git rate limit and the per-project git-off spacing.
* ``GitLabHost``: the host's details (URL, Basic user ``oauth2``, classifier, OAuth renewal after a 401).
* Pure rules, each with its own test: the scheme stamp (``stamp_valid``) and the exact scan (``encoded_ids``) that say when git may list a
  project, the key of a path (``escape_path``/``blob_web_url``), non-UTF-8 names (``resolve_names``), moves (``pair_moves``),
  and the diff of two trees (``map_raw_diff``).

Everything read from a repository is hostile: git runs through the cache's one spawn chain and no blob is read from a listing repository.
The only blob read is ``.gitattributes``, by an explicit-want fetch capped in bytes (``read_gitattributes``).
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import hashlib
import inspect
import logging
import os
import shutil
import time
import uuid
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path  # noqa: TC003
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple
from urllib.parse import quote

from app.connectors.core.base.content_cache import layout, lifecycle
from app.connectors.core.base.content_cache import owner as owner_mod
from app.connectors.core.base.content_cache.access import (
    CacheAccess,
    access_stamp,
    repo_lock,
)
from app.connectors.core.base.content_cache.content_fetch import ContentCache, GitRemote
from app.connectors.core.base.content_cache.git_host import (
    AUTH_FORBIDDEN,
    EMPTY_TREE,
    classify_git_failure,
    is_forbidden_or_missing,
    is_unauthorized,
)
from app.connectors.core.base.content_cache.git_spawn import (
    DEFAULT_BASIC_USER as _DEFAULT_USER,  # noqa: F401
)
from app.connectors.core.base.content_cache.owner import HeartbeatWatcher
from app.connectors.core.base.content_cache.probe import probe_git_mode
from app.connectors.core.base.content_cache.size_budget import ChunkPlan
from app.connectors.core.base.content_cache.tombstone import (
    Tombstones,
    default_cache_root,
)
from app.connectors.core.base.content_cache.types import Budget, RepoKey, StopReason
from app.connectors.sources.github_teams.git_source import (
    DiffEntry,
    GitFetchRunner,
    ListingError,
    ListingRepo,
    ListingResult,
    off_loop,
)
from app.core.org_context import spawn_detached
from app.utils import error_class
from harness_core.repos import git_cli

from .code_scheme import read_code_scheme, write_code_scheme
from .git_destination import REFUSED, GitDestination, GitDestinationRefused, client_rule
from .walk_state import read_walk

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Iterable, Sequence

    from app.connectors.core.base.content_cache.access import Lease
    from app.connectors.sources.gitlab.repos import ReposSync

logger = logging.getLogger(__name__)
_HEARTBEATS = HeartbeatWatcher()
# Refused copies not removed yet, for every instance of this process: claims are counted per process, so one instance's refusal
# must keep another's lease off the copy even when nothing could be written to disk. Keyed by cache root; entries leave once removed.
_REFUSED_IN_PROCESS: set[tuple[str, RepoKey]] = set()

MODE_ENV: Final = "GITLAB_GIT_MODE"  # "auto" (the default), "git" (never the API path for listing; tests), "api" (git off)
GITLAB_BASIC_USER: Final = "oauth2"
EMPTY_BLOB: Final = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"
GITATTRIBUTES: Final = ".gitattributes"
GITATTRIBUTES_MAX_BYTES: Final = 1024 * 1024  # as today's API rule for the file
STAMP_VERSION: Final = 2
# GitLab writes a path into ``webPath``/``webUrl`` with Rails' ``escape_path``: the RFC 3986 path characters stay.
GITLAB_PATH_SAFE: Final = "/-._~!$&'()*+,;=:@"
# A git failure that is not lasting is tried again inside the run after these waits (seconds); a rate limit waits longer.
TRANSIENT_WAITS: Final = (1.0, 3.0)
RATE_LIMIT_WAITS: Final = (5.0, 15.0)
RATE_LIMIT_BLOCK_S: Final = 60.0  # after a refused rate limit no project tries git for this long: they are deferred at once
TRANSIENT_RUNS_LASTING: Final = 3  # the same transient cause on this many runs in a row counts as lasting
MAX_SKIP_EXPONENT: Final = 5  # git-off spacing: 1, 3, 7, 15, 31 runs skipped, then 31 again
MIN_FREE_BYTES: Final = 256 * 1024 * 1024
MAX_LIVE_SERVERS: Final = 8  # object servers kept between index-time reads (one git process each)
ACCESS_RECHECK_S: Final = 30.0  # the account is looked at again at most this often (index-time reads come one per file)
LISTING_LIMITS: Final = (180.0, 1800.0)  # first-byte wait, whole-fetch deadline (seconds)
EMPTY_PROOF_TIMEOUT_S: Final = 30.0  # one local rev-parse; past this the head is not proved empty

_BLOB_MODE_TYPES: Final = (0o10, 0o12)  # regular file, symlink
_GITLINK_TYPE: Final = 0o16


def _touch(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()


async def _sleep(seconds: float) -> None:
    """The one place this module waits (tests replace it)."""
    await asyncio.sleep(seconds)


# --------------------------------------------------------------------------------------------------------------------
# Keys and links
# --------------------------------------------------------------------------------------------------------------------
def escape_path(path: str) -> str:
    """A repository path as GitLab writes it into a link: percent-encoded with GitLab's safe set. The record id stays raw."""
    return quote(path, safe=GITLAB_PATH_SAFE)


def blob_web_url(base_url: str, project_path: str, ref: str, path: str) -> str:
    return f"{base_url.rstrip('/')}/{project_path}/-/blob/{ref}/{escape_path(path)}"


# --------------------------------------------------------------------------------------------------------------------
# When git may list a project
# --------------------------------------------------------------------------------------------------------------------
def new_nonce() -> str:
    return uuid.uuid4().hex


def stamp_valid(checkpoint: dict[str, Any] | None, scheme: dict[str, Any]) -> bool:
    """The scheme stamp of the keep-point proves the stored code ids are raw (so git may list).

    Valid = present with ``stampV == 2`` and either no code checkpoint exists (a platform full sync deleted it and nothing has written one
    since) or the checkpoint's nonce, sha and project path equal the stamp's. A checkpoint an older build wrote has no nonce, and its merged
    writes move the sha or the path (an older build rewalks a renamed project at the same sha), so a rollback always invalidates the stamp;
    a checkpoint written without earning the stamp has a nonce the stamp never saw."""
    if scheme.get("stampV") != STAMP_VERSION or isinstance(scheme.get("stampV"), bool):
        return False
    nonce, sha, path = scheme.get("stampNonce"), scheme.get("stampSha"), scheme.get("stampPath")
    if not all(isinstance(v, str) and v for v in (nonce, sha, path)):
        return False
    cp = checkpoint or {}
    if not cp.get("last_commit_sha"):
        return True
    return cp.get("nonce") == nonce and cp["last_commit_sha"] == sha and cp.get("project_path") == path


def encoded_ids(rows: Iterable[tuple[str, str | None]]) -> bool:
    """The exact scan: whether any ``(externalRecordId, filePath)`` of a project's code files holds an id that is not the one built from
    its path. The project path is taken from the id's own prefix, so a renamed project is not flagged; a literal ``%`` in a name rebuilds
    to the same id, so it is not either. A row with no ``filePath`` or an id that is not a blob id is read as encoded (fail to the walk)."""
    marker = "/-/blob/HEAD/"
    for external_id, file_path in rows:
        if not file_path or not isinstance(external_id, str):
            return True
        head, sep, _ = external_id.partition(marker)
        if not sep or external_id != f"{head}{marker}{file_path}":
            return True
    return False


# --------------------------------------------------------------------------------------------------------------------
# What a git failure means
# --------------------------------------------------------------------------------------------------------------------
class Action(Enum):
    DEFER = "defer"  # keep the checkpoint and the stored code; this project's code step waits for the next run
    API = "api"  # git is unusable for this project: today's API path, with git-off spacing
    API_ONCE = "api_once"  # the one-off "not our ref": the API path this run, no spacing


@dataclass(frozen=True, slots=True)
class Verdict:
    action: Action
    cause: str  # a short neutral name, never git's text
    transient: bool = False  # a transient cause counts toward "three runs in a row = lasting"
    rate_limited: bool = False


def verdict_for(failure: git_cli.GitFailure) -> Verdict:
    """The row of the table for a failed git command (the host's classifier has already told 401 from 403)."""
    kind, detail = failure.kind, failure.detail
    if kind == "http_status" and detail == "429":
        return Verdict(Action.DEFER, "rate_limit", rate_limited=True)
    if kind == "auth":
        return Verdict(Action.API, "forbidden" if detail == AUTH_FORBIDDEN else "unauthorized")
    if kind == "not_found":
        return Verdict(Action.API, "not_found")
    if kind in {"object_format", "filter_ignored"}:
        return Verdict(Action.API, kind)
    if kind in {"disk", "memory", "admission"} and detail in {"budget", "alone"}:
        return Verdict(Action.API, f"{kind}_budget")
    if kind == "not_our_ref":
        return Verdict(Action.API_ONCE, "not_our_ref")
    return Verdict(Action.DEFER, kind if kind else "other", transient=True)


@dataclass(frozen=True, slots=True)
class Spacing:
    fails: int
    skips: int


def spacing_after_failure(fails: int) -> Spacing:
    """The next ``2**n - 1`` runs (at most 31) skip git after the ``n``th lasting failure in a row."""
    n = max(1, fails + 1)
    return Spacing(n, 2 ** min(n, MAX_SKIP_EXPONENT) - 1)


# --------------------------------------------------------------------------------------------------------------------
# Moves
# --------------------------------------------------------------------------------------------------------------------
def pair_moves(deletes: dict[str, str], adds: dict[str, str]) -> list[tuple[str, str]]:
    """Delete+add pairs with the same blob id are moves that keep the record id: ``[(old path, new path)]``.

    The empty blob is never paired (every empty file shares it). A blob id with exactly one delete and one add pairs them whatever their
    names. When several deletes or adds share a blob id the same basename wins, in path order; a pair with no such match stays delete+add."""
    by_sha_del: dict[str, list[str]] = {}
    by_sha_add: dict[str, list[str]] = {}
    for path, sha in deletes.items():
        if sha != EMPTY_BLOB:
            by_sha_del.setdefault(sha, []).append(path)
    for path, sha in adds.items():
        if sha != EMPTY_BLOB:
            by_sha_add.setdefault(sha, []).append(path)
    pairs: list[tuple[str, str]] = []
    for sha in sorted(by_sha_del.keys() & by_sha_add.keys()):
        old, new = sorted(by_sha_del[sha]), sorted(by_sha_add[sha])
        if len(old) == 1 and len(new) == 1:
            pairs.append((old[0], new[0]))
            continue
        free: dict[str, collections.deque[str]] = {}
        for path in old:
            free.setdefault(path.rsplit("/", 1)[-1], collections.deque()).append(path)
        for target in new:
            same_name = free.get(target.rsplit("/", 1)[-1])
            if same_name:
                pairs.append((same_name.popleft(), target))
    return pairs


# --------------------------------------------------------------------------------------------------------------------
# The diff of two trees
# --------------------------------------------------------------------------------------------------------------------
def _is_file_mode(mode: int) -> bool:
    return (mode >> 12) in _BLOB_MODE_TYPES


def map_raw_diff(entries: Iterable[DiffEntry]) -> tuple[dict[bytes, str], dict[bytes, str], dict[bytes, str]]:
    """``(deletes, adds, modifies)`` as ``{raw path: blob id}``. Gitlinks are not files (a gitlink turned into a file is an add, a file
    turned into a gitlink a delete). A change of the executable bit alone, with the same blob, changes no record; a file turned into a symlink
    (or back) is a modify even with the same blob, because the record's content is read differently."""
    deletes: dict[bytes, str] = {}
    adds: dict[bytes, str] = {}
    modifies: dict[bytes, str] = {}
    for e in entries:
        old_file, new_file = _is_file_mode(e.old_mode), _is_file_mode(e.new_mode)
        if old_file and not new_file:
            deletes[e.path] = e.old_sha
        elif new_file and not old_file:
            adds[e.path] = e.new_sha
        elif old_file and new_file:
            flipped = (e.old_mode >> 12) != (e.new_mode >> 12)
            if e.old_sha != e.new_sha or flipped:
                modifies[e.path] = e.new_sha
    return deletes, adds, modifies


# --------------------------------------------------------------------------------------------------------------------
# Names GitLab spells differently
# --------------------------------------------------------------------------------------------------------------------
class GlEntry(NamedTuple):
    """One entry of GitLab's own listing of a folder: its name as GitLab spells it."""

    name: str
    type: Literal["blob", "tree"]
    sha: str


Lister = "Callable[[str], Awaitable[list[GlEntry] | None]]"


@dataclass(frozen=True, slots=True)
class Item:
    """One kept entry: ``path`` is the path as GitLab spells it (what the record id is built from)."""

    path: str
    kind: Literal["blob", "tree"]
    sha: str
    raw: bytes

    @property
    def name(self) -> str:
        return self.path.rsplit("/", 1)[-1]


@dataclass(slots=True)
class Resolution:
    items: list[Item] = field(default_factory=list[Item])
    unresolved: list[bytes] = field(default_factory=list[bytes])  # names GitLab's listing could not be matched to
    collisions: list[tuple[str, bytes]] = field(default_factory=list[tuple[str, bytes]])  # (the path kept by another, the raw path left out)
    gitlinks: int = 0


def _valid(raw: bytes) -> bool:
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _expected_spellings(raw: bytes, kind: str) -> set[str]:
    """The ways gitlab.com is seen to spell a name that is not valid UTF-8: its bytes read as Latin-1, or the invalid bytes dropped (a
    file name and a folder name have been seen both ways)."""
    return {raw.decode("latin-1"), raw.decode("utf-8", "ignore")}


def _addressable_prefix(raw_folder: bytes) -> str:
    """The longest leading part of a raw folder path whose every name is valid UTF-8: the deepest folder GitLab can be asked about by path."""
    keep: list[str] = []
    for part in raw_folder.split(b"/") if raw_folder else []:
        try:
            keep.append(part.decode())
        except UnicodeDecodeError:
            break
    return "/".join(keep)


async def resolve_names(
    entries: Sequence[git_cli.TreeEntry], lister: Callable[[str, bool], Awaitable[list[GlEntry] | None]],
) -> Resolution:
    """The GitLab spelling of every listed path.

    A name that is valid UTF-8 is its own spelling. For each folder with a non-UTF-8 name among its children, GitLab's own listing of
    that folder (``lister``, one call per folder) is matched by (type, blob or tree id), with the name only as the tie-break; the stored
    key is GitLab's spelling, as the walk gives it today. An entry whose folder or name cannot be matched is ``unresolved`` (its stored
    record is kept, never guessed).

    A collision (GitLab spells a non-UTF-8 path as an existing valid one, or two invalid ones alike) is settled once, after the
    spelling: the entry whose every component is valid UTF-8 keeps the key; among invalid ones the bytewise smallest raw path keeps it. The
    others are left out and returned in ``collisions``."""
    out = Resolution()
    children: dict[bytes, list[git_cli.TreeEntry]] = {}
    for entry in entries:
        if entry.kind == b"commit" or entry.mode == b"160000":
            out.gitlinks += 1
            continue
        parent = entry.path.rpartition(b"/")[0]
        children.setdefault(parent, []).append(entry)
    gl_path: dict[bytes, str | None] = {b"": ""}
    spelled: dict[tuple[str, bool], list[GlEntry] | None] = {}
    for parent in sorted(children, key=lambda p: p.count(b"/") if p else -1):
        base = gl_path.get(parent)
        group = children[parent]
        if base is None:
            for e in group:
                gl_path[e.path] = None
            continue
        if _valid(parent):
            names: dict[bytes, str | None] = {}
            kept: list[tuple[git_cli.TreeEntry, str]] = []
            invalid: list[git_cli.TreeEntry] = []
            for e in group:
                leaf = e.path.rpartition(b"/")[2]
                if _valid(leaf):
                    names[e.path] = leaf.decode()
                    kept.append((e, leaf.decode()))
                else:
                    invalid.append(e)
            if invalid:
                if (base, False) not in spelled:
                    spelled[(base, False)] = await lister(base, False)
                listing = spelled[(base, False)]
                if listing is None:
                    names.update({e.path: None for e in invalid})
                else:
                    pool = _Pool(listing)
                    for e, name in kept:
                        pool.take(_type(e), e.sha.decode(), name)  # one entry per kept child: a twin spelled alike stays for the odd name
                    for e in sorted(invalid, key=lambda x: x.path):
                        chosen = _match(e, pool)
                        names[e.path] = None if chosen is None else chosen.name
            for e in group:
                name = names[e.path]
                gl_path[e.path] = None if name is None else (f"{base}/{name}" if base else name)
            continue
        # The folder's own path is not valid UTF-8, so GitLab cannot be asked for it by path, and the folder part of its children's paths
        # need not be spelled like the folder's own entry. Every child (odd name or not) is matched by (type, id) in the listing of the
        # nearest addressable ancestor, among the entries whose folder part reads as this folder: the children's paths are GitLab's.
        anc = _addressable_prefix(parent)
        if (anc, True) not in spelled:
            spelled[(anc, True)] = await lister(anc, True)
        whole = spelled[(anc, True)]
        pool = _Pool(g for g in (whole or []) if _reads_as(g.name.rpartition("/")[0], parent))
        for e in sorted(group, key=lambda x: x.path):
            chosen = _match(e, pool) if whole is not None else None
            gl_path[e.path] = None if chosen is None else chosen.name
    ranked: list[tuple[int, bytes, Item]] = []
    for e in entries:
        if e.kind == b"commit" or e.mode == b"160000":
            continue
        resolved = gl_path.get(e.path)
        if resolved is None:
            out.unresolved.append(e.path)
            continue
        ranked.append((0 if _valid(e.path) else 1, e.path, Item(resolved, _type(e), e.sha.decode(), e.path)))
    seen: dict[tuple[str, str], Item] = {}
    for _flag, _raw, item in sorted(ranked, key=lambda r: (r[0], r[1])):
        key = (item.kind, item.path)
        if key in seen:
            out.collisions.append((item.path, item.raw))
            continue
        seen[key] = item
    out.items = [item for _f, _r, item in ranked if seen.get((item.kind, item.path)) is item]
    return out


def _type(entry: git_cli.TreeEntry) -> Literal["blob", "tree"]:
    return "tree" if entry.kind == b"tree" else "blob"


def _reads_as(spelled_folder: str, raw_folder: bytes) -> bool:
    """Whether a folder part of a GitLab path can be this raw folder path: name by name, a valid name as it is, an odd one in either of
    the ways GitLab is seen to spell it."""
    shown, raw = spelled_folder.split("/"), raw_folder.split(b"/")
    return len(shown) == len(raw) and all(s in _expected_spellings(r, "tree") if not _valid(r) else s == r.decode() for s, r in zip(shown, raw, strict=True))


class _Pool:
    """The entries of one GitLab listing still free to match, by (type, id) and then by name, so a folder with many odd names is not
    scanned once per name. Entries alike in name, type and id are equal, so which copy is taken does not matter."""

    def __init__(self, entries: Iterable[GlEntry]) -> None:
        self._by_id: dict[tuple[str, str], dict[str, list[GlEntry]]] = {}
        self._by_last: dict[tuple[str, str, str], set[str]] = {}
        for g in entries:
            self._by_id.setdefault((g.type, g.sha), {}).setdefault(g.name, []).append(g)
            self._by_last.setdefault((g.type, g.sha, g.name.rpartition("/")[2]), set()).add(g.name)

    def names(self, kind: str, sha: str) -> Collection[str]:
        return self._by_id.get((kind, sha), {}).keys()

    def names_ending(self, kind: str, sha: str, lasts: Iterable[str]) -> set[str]:
        return set().union(*(self._by_last.get((kind, sha, last), ()) for last in lasts))

    def take(self, kind: str, sha: str, name: str) -> GlEntry | None:
        by_name = self._by_id.get((kind, sha))
        same = by_name.get(name) if by_name else None
        if not same:
            return None
        taken = same.pop()
        if not same:
            del by_name[name]
            self._by_last[(kind, sha, name.rpartition("/")[2])].discard(name)
        return taken


def _match(entry: git_cli.TreeEntry, pool: _Pool) -> GlEntry | None:
    raw = entry.path.rpartition(b"/")[2]
    kind, sha = _type(entry), entry.sha.decode()
    names = pool.names(kind, sha)
    if len(names) > 1:
        names = pool.names_ending(kind, sha, _expected_spellings(raw, kind) | {raw.decode("utf-8", "ignore")}) or names
    if len(names) != 1:
        return None  # none, or two GitLab names fit and nothing tells them apart: never guessed
    return pool.take(kind, sha, next(iter(names)))


KEEP_SPELLINGS_CAP: Final = 256


def unresolved_keep_ids(project_path: str, raws: Iterable[bytes]) -> set[str] | None:
    """The record ids that may belong to names GitLab's listing could not be matched to (each of their ancestors too): every way GitLab is
    seen to spell the name (valid names as they are; an invalid name read as Latin-1, or with the invalid byte dropped). ``None`` when there
    are too many to enumerate: the caller then keeps every stored record."""
    ids: set[str] = set()
    seen_paths: set[bytes] = set()
    for raw in raws:
        parts = raw.split(b"/")
        options = [sorted({part.decode("latin-1"), part.decode("utf-8", "ignore")}) if not _valid(part) else [part.decode()] for part in parts]
        total = 1
        for o in options:
            total *= len(o)
        if total > KEEP_SPELLINGS_CAP:
            return None
        paths = [""]
        for o in options:
            paths = [f"{p}/{n}" if p else n for p in paths for n in o]
        for path in paths:
            if path.encode("utf-8", "surrogateescape") in seen_paths:
                continue
            seen_paths.add(path.encode("utf-8", "surrogateescape"))
            ids.add(f"/{project_path}/-/blob/HEAD/{path}")
            pieces = path.split("/")
            for k in range(1, len(pieces) + 1):
                ids.add(f"/{project_path}/-/tree/HEAD/{'/'.join(pieces[:k])}")
    return ids


# --------------------------------------------------------------------------------------------------------------------
# The host
# --------------------------------------------------------------------------------------------------------------------
class GitLabHost:
    """GitLab (gitlab.com and self-managed): ``<base>/<full path>.git``, Basic user ``oauth2``, committer date, merges are not looked into."""

    connector_type = "gitlab"
    basic_user = GITLAB_BASIC_USER
    date_format = "%ct"
    merge_flag: tuple[str, ...] = ()

    def __init__(self, base: Callable[[], str], token: Callable[[], str | None],
                 renew: Callable[[], Awaitable[bool]] | None = None) -> None:
        self._base, self._token, self._renew = base, token, renew

    def url_for(self, repo: str) -> str:
        return f"{self._base().rstrip('/')}/{repo}.git"

    def classify(self, stderr: str, returncode: int | None = None, *, hit_file_limit: bool = False) -> git_cli.GitFailure:
        return classify_git_failure(stderr, returncode, hit_file_limit=hit_file_limit)

    async def refresh_token(self, token_at_entry: str | None) -> str | None:
        """After a 401: the token to retry with. Single flight (the runtime's lock): a caller that finds the token already changed gets it
        at once. A personal access token cannot be renewed (None)."""
        current = self._token()
        if current and token_at_entry and current != token_at_entry:
            return current
        if self._renew is None or not await self._renew():
            return None
        fresh = self._token()
        return fresh if fresh and fresh != token_at_entry else None


# --------------------------------------------------------------------------------------------------------------------
# Outcomes of opening a listing
# --------------------------------------------------------------------------------------------------------------------
@dataclass(slots=True)
class GitSession:
    """One project's tree-only listing at one head, open for reading."""

    git: GitLabGit
    key: RepoKey
    repo: ListingRepo
    listing: ListingResult
    head_sha: str
    _entries: list[git_cli.TreeEntry] | None = None

    async def entries(self) -> list[git_cli.TreeEntry]:
        """Every entry of the head (``ls-tree -r -t``), read once off the loop."""
        if self._entries is None:
            stream = off_loop(self.repo.list_tree(self.listing), kill=self.repo.kill_streams)
            async with contextlib.aclosing(stream):
                self._entries = [entry async for entry in stream]
        return self._entries

    def diff(self, from_sha: str, to_sha: str | None = None) -> Any:  # noqa: ANN401
        """The raw difference from ``from_sha`` to the head, or to ``to_sha`` (a commit the fetched listing also holds)."""
        listing = self.listing if to_sha in (None, self.head_sha) else replace(self.listing, head_sha=to_sha)
        return off_loop(self.repo.diff_tree(listing, from_sha), kill=self.repo.kill_streams)

    def has_commit(self, sha: str) -> bool:
        return self.repo.has_commit_tree(self.listing.version_dir, sha)

    async def proved_empty(self) -> bool:
        """Whether the head's tree is the empty tree, read off the loop. A read that fails or takes too long is no proof."""
        tree = await asyncio.to_thread(
            self.repo.head_tree, self.listing.version_dir, self.head_sha, timeout=EMPTY_PROOF_TIMEOUT_S,
        )
        return tree == EMPTY_TREE


@dataclass(frozen=True, slots=True)
class GitReady:
    session: GitSession


@dataclass(frozen=True, slots=True)
class GitDefer:
    cause: str


@dataclass(frozen=True, slots=True)
class GitApi:
    cause: str
    spaced: bool = False
    lasting: bool = False  # git is unusable for this project; the caller records the spacing once the API path has worked


GitOpen = GitReady | GitDefer | GitApi


class _Stop:
    """The listing run's stop channel: a deleted connector's mark (the tombstone) stops the fetch."""

    def __init__(self, tombstones: Tombstones, key: RepoKey) -> None:
        self._tombstones, self._key = tombstones, key

    def reason(self) -> StopReason | None:
        return StopReason.TOMBSTONE if self._tombstones.exists(self._key.org_id, self._key.connector_id) else None


class _Beat:
    """The heartbeat of the owner files of the git groups of one fetch, so a sweep elsewhere does not take them for dead."""

    def __init__(self) -> None:
        self.files: dict[Path, owner_mod.OwnerFile] = {}
        self._task: asyncio.Task[None] | None = None

    def on_spawn(self, directory: Path, pid: int) -> None:
        target = directory.parent if directory.name == "repo" else directory
        self.files[layout.owner_file(target)] = lifecycle.record_group(target, pid, tick_s=1.0)

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            for path, held in list(self.files.items()):
                try:
                    self.files[path] = await asyncio.to_thread(owner_mod.beat, path, held)
                except FileNotFoundError:
                    self.files.pop(path, None)
                except OSError:
                    continue

    def __enter__(self) -> _Beat:
        self._task = spawn_detached(self._loop(), name="gitlab-git-heartbeat")
        return self

    def __exit__(self, *_: object) -> None:
        if self._task is not None:
            self._task.cancel()


class GitLabGit:
    def __init__(
        self,
        repos: ReposSync,
        *,
        cache_root: Path | None = None,
        git_bin: str | None = None,
        ca_file: str | None = None,
        base_url: str | None = None,
        environ: dict[str, str] | None = None,
    ) -> None:
        env = os.environ if environ is None else environ
        mode = (env.get(MODE_ENV) or "auto").strip().lower()
        self.mode: str = mode if mode in {"auto", "git", "api"} else "auto"
        self.r = repos
        self.cache_root = cache_root or default_cache_root()
        self.git_bin = git_bin or "git"
        self.ca_file = ca_file
        self.base_override = base_url  # a test seam: git is served from another address than the API
        self.host = GitLabHost(self._base, self._token, self._renew)
        # Git reaches only the addresses the connector's REST client may reach (see ``git_destination``).
        self.destination = GitDestination(self._base, lambda: client_rule(self.c))
        self.tombstones = Tombstones(self.cache_root)
        self._enabled: bool | None = None
        self._blocked_until = 0.0  # monotonic: the account's git rate limit was refused until then
        self._content: ContentCache | None = None
        self._last_sweep = 0.0
        self._paths: dict[RepoKey, str] = {}  # project id -> its path, for the cache's remote
        self._account_lock = asyncio.Lock()
        self._account_tried = -ACCESS_RECHECK_S
        self._access_warned = False
        self._auth_memo: tuple[float, str] | None = None
        self._closed = False
        self._run_without_git = False  # ``start_run`` failed: the API path serves this run
        self._held: dict[RepoKey, list[Lease]] = {}  # project -> the leases of its open listings (one per open)
        self._drop_pending: set[RepoKey] = set()  # refused copies that could not be removed yet: never leased until they are
        self.stats: dict[str, int] = {"fetches": 0, "bytes": 0, "listings": 0}

    def configure(self, *, cache_root: Path | None = None, ca_file: str | None = None, base_url: str | None = None) -> None:
        """Point this instance at another cache directory, CA file or git address (tests; an operator's settings reach it through the
        environment and the constructor)."""
        if cache_root is not None:
            self.cache_root = cache_root
            self.tombstones = Tombstones(cache_root)
            self._content = None
        if ca_file is not None:
            self.ca_file = ca_file
        if base_url is not None:
            self.base_override = base_url

    # -- plumbing ----------------------------------------------------------------------------------------------------
    @property
    def c(self) -> Any:  # noqa: ANN401
        return self.r.c

    def _base(self) -> str:
        return (self.base_override or self.c._gitlab_base_url).rstrip("/")

    def _token(self) -> str | None:
        c = self.c
        with contextlib.suppress(Exception):
            token = c.external_client.get_client().get_token()
            if isinstance(token, str) and token:
                return token
        token = getattr(c.data_source, "token", None)
        return token if isinstance(token, str) and token else None

    async def _renew(self) -> bool:
        return bool(await self.c.runtime.force_refresh_oauth_token())

    def key_of(self, project_id: int) -> RepoKey:
        return RepoKey(str(self.c.data_entities_processor.org_id), str(self.c.connector_id), str(project_id))

    def remember_path(self, key: RepoKey, project_path: str) -> None:
        """The path the cache fetches ``key`` from (its remote is built from it)."""
        self._paths[key] = project_path

    def path_of(self, key: RepoKey) -> str | None:
        return self._paths.get(key)

    def rate_limit_wait(self) -> float:
        """Seconds left of the account's refused git rate limit (0 when none)."""
        return max(0.0, self._blocked_until - time.monotonic())

    def block_after_rate_limit(self) -> None:
        """A refused rate limit: no project tries git for a minute, it is deferred at once."""
        self._blocked_until = time.monotonic() + RATE_LIMIT_BLOCK_S

    def content_runner(self, project_path: str, beat: _Beat, *, filter_spec: str, tip: str | None) -> Any:  # noqa: ANN401
        """A fetch with a size filter of its own (and a negotiation tip) for the content step."""
        from .git_content import FilteredFetch
        return FilteredFetch(
            self.git_bin, self.host.url_for(project_path), self._token, self.cache_root / ".git-home",
            on_spawn=beat.on_spawn, ca_file=self.ca_file, user=self.host.basic_user, classify=self.host.classify,
            refresh_token=self.host.refresh_token, fsize_bytes=self._fsize, limits=lambda: LISTING_LIMITS,
            filter_spec=filter_spec, tip=tip, resolve=self.destination.pinned(),
        )

    # -- who the cache belongs to -----------------------------------------------------------------------------------
    async def _auth_type(self) -> str | None:
        """The auth configuration's type; ``None`` when it cannot be read (the cache is then neither judged nor used this run)."""
        try:
            config = await self.c.config_service.get_config(f"/services/connectors/{self.c.connector_id}/config", raise_on_error=True)
        except Exception:
            return None
        # The service answers None for a store it could not read as well as for a key nobody wrote: neither says what the type is.
        auth = config.get("auth") if isinstance(config, dict) else None
        kind = auth.get("authType") if isinstance(auth, dict) else None
        return kind if isinstance(kind, str) and kind.strip() else None

    def start_run(self) -> None:
        """A sync begins: a failing check warns again (once per run), and a repository that cannot be removed is named again."""
        self._access_warned = False
        self._run_without_git = False
        try:
            CacheAccess.start_run()
        except Exception as e:  # nothing here may fail a sync: no git this run, the API path serves it
            self._run_without_git = True
            error_class.log_failure(logger, "gitlab.git_sync.start_run_failed", e, level=logging.WARNING, include_error_text=False)

    def _unusable(self, why: str) -> bool:
        """The check could not be made (an error in it fails closed): the git cache is skipped for this run, the API path serves it, one
        warning says so, and nothing is dropped. The next run tries again."""
        if not self._access_warned:
            self._access_warned = True
            logger.warning("gitlab.git_sync.cache_unchecked why=%s: the git cache is not used this run", why)
        return False

    async def lease(self, key: RepoKey) -> Lease | None:
        """The one gate in front of every way into git for this repository (listing, content fetch, queued fetch, blob read, eviction):
        a lease on its copy, or ``None`` (the API serves it). The caller holds the lease until its git operation, a queued fetch
        included, has ended, and releases it in a ``finally``; while it is held another account's check finds the repository in use and
        neither drops nor settles with it. The answer is asked of the disk each time, never remembered.
        - No resolved account (``GET /user`` failed, asked again at most every ``ACCESS_RECHECK_S``): no git, one warning per run,
          nothing dropped.
        - Claim first, then ask: settled for this account (``owns``) means go.
        - Otherwise the claim is given back and ``check`` runs (it drops every copy nobody uses). A repository still in use is not
          used; otherwise it is claimed again and must still be this account's settled state (``owns``), or another account took
          over in between.
        - The auth configuration cannot be read, or anything raises: no git, one warning per run, nothing dropped."""
        if self._run_without_git or self._closed:
            return None
        if self._refused(key) and not await self._drop(key):
            return None
        held: Lease | None = None
        try:
            held = await self._lease(key)
            if self._closed:  # close() ran while the gate checked: nothing starts after it
                return None
            if self._refused(key):  # a refusal landed while the gate checked: the copy is not read again
                return None
            lease, held = held, None
            return lease
        except Exception as e:
            self._unusable(f"error:{type(e).__name__}")
            return None
        finally:
            if held is not None:
                held.release()

    async def _lease(self, key: RepoKey) -> Lease | None:
        c = self.c
        if getattr(c, "_token_account_id", None) is None:
            await self._resolve_account()
            if getattr(c, "_token_account_id", None) is None:
                self._unusable("account")
                return None
        auth = await self._auth_type_recent()
        if auth is None:
            self._unusable("auth_config")
            return None
        account = account_key(self._base(), getattr(c, "_token_account_id", None), str(c.connector_id))
        stamp = access_stamp(account, auth)
        org, connector = str(c.data_entities_processor.org_id), str(c.connector_id)
        access = CacheAccess(self.cache_root, _HEARTBEATS)
        lease: Lease | None = None
        try:
            with contextlib.suppress(OSError):  # a directory nobody can write into cannot be claimed: the check handles it
                lease = access.claim(key)  # claim, then ask: the two are one step
            if lease is not None and access.owns(org, connector, stamp):  # one small file, read in place: this runs on every blob read
                held, lease = lease, None
                return held
            if lease is not None:
                lease.release()
                lease = None
            result = await asyncio.to_thread(access.check, org, connector, stamp)
            if result.contended or layout.repo_dir(self.cache_root, key).name in result.busy:
                return None  # another check of this connector is running, or a process uses this repository: no git this time
            lease = access.claim(key)
            # Settled, not only stamped: a check of this account that found another account's copy in use leaves the state unsettled.
            if access.owns(org, connector, stamp):
                held, lease = lease, None
                return held
            return None
        finally:
            if lease is not None:
                lease.release()

    def release_held(self, key: RepoKey) -> None:
        """Gives back every lease the open listings of this project hold (the run is done with the repository)."""
        for lease in self._held.pop(key, ()):
            lease.release()

    def _release_own(self, key: RepoKey, lease: Lease) -> None:
        """Gives back one open's lease and leaves the ones other opens of the project still hold."""
        held = self._held.get(key)
        if held is not None and lease in held:
            held.remove(lease)
            if not held:
                del self._held[key]
        lease.release()

    async def _auth_type_recent(self) -> str | None:
        """The auth type (an input of the stamp, not an answer about access), read again at most once per recheck window."""
        now = time.monotonic()
        if self._auth_memo is not None and now - self._auth_memo[0] < ACCESS_RECHECK_S:
            return self._auth_memo[1]
        auth = await self._auth_type()
        self._auth_memo = (now, auth) if auth is not None else None
        return auth

    async def _resolve_account(self) -> None:
        """The account the token signs in as, read when it is not known (a restart, before any sync; a sync whose read failed), at most
        once in the recheck window: no account is not a change of account."""
        async with self._account_lock:
            c = self.c
            if getattr(c, "_token_account_id", None) is not None or time.monotonic() - self._account_tried < ACCESS_RECHECK_S:
                return
            self._account_tried = time.monotonic()
            with contextlib.suppress(Exception):
                read = getattr(c, "_read_token_account", None)
                result = read() if callable(read) else None
                if inspect.isawaitable(result):
                    await result

    async def drop_if_refused(self, key: RepoKey, failure: git_cli.GitFailure | None) -> None:
        """The host refused this account for this project (403, 404, or a 401 that a renewal did not cure): its local copy goes.
        Nothing is removed from the graph: only the API says a project is gone. Never raises: the caller's fallback to the API
        does not wait on the clean-up, and a copy that could not be removed is not leased until a later attempt removes it."""
        if failure is None or not (is_forbidden_or_missing(failure) or is_unauthorized(failure)):
            return
        logger.warning("gitlab.git_sync.cache_dropped kind=%s", failure.kind)
        self.release_held(key)  # the copy is dropped only when nothing, this run included, uses it
        self._drop_pending.add(key)
        _REFUSED_IN_PROCESS.add((str(self.cache_root), key))
        # On disk too: a restarted service, or another instance, must not lease the copy before it is gone.
        marker = self._refused_marker(key)
        marked = True
        try:
            await asyncio.to_thread(_touch, marker)
        except OSError as e:
            marked = False
            error_class.log_failure(logger, "gitlab.git_sync.cache_refusal_unmarked", e, level=logging.WARNING, include_error_text=False)
        if await self._drop(key) or marked:
            return
        # No marker for a later instance and the removal failed: move the copy off its key (a rename beside it needs no new space,
        # unlike the removal's move into the trash), then remove what is left.
        await asyncio.to_thread(self._set_aside, key)
        await self._drop(key)

    def _set_aside(self, key: RepoKey) -> None:
        repo = layout.repo_dir(self.cache_root, key)
        aside = repo.with_name(f"refused-{repo.name}-{uuid.uuid4().hex[:8]}")
        try:
            # Under the claim lock, as the removal does: no claim lands between the check and the rename. No lock, no move.
            with repo_lock(repo):
                if CacheAccess(self.cache_root, _HEARTBEATS)._in_use(repo):
                    return
                repo.rename(aside)
        except FileNotFoundError:
            return
        except OSError as e:
            error_class.log_failure(logger, "gitlab.git_sync.cache_set_aside_failed", e, level=logging.WARNING, include_error_text=False)
            return
        shutil.rmtree(aside, ignore_errors=True)  # best effort: a copy left here is under no key, and a later check discards it

    def _refused_marker(self, key: RepoKey) -> Path:
        repo = layout.repo_dir(self.cache_root, key)
        return repo.with_name(f".refused.{repo.name}")

    def _refused(self, key: RepoKey) -> bool:
        """A refused copy not removed yet, by this instance or by one before it (the marker on disk)."""
        if key in self._drop_pending or (str(self.cache_root), key) in _REFUSED_IN_PROCESS:
            return True
        try:
            return self._refused_marker(key).exists()
        except OSError:
            return True

    async def _drop(self, key: RepoKey) -> bool:
        """One attempt to remove a refused copy. True (and no longer pending) once it is gone."""
        try:
            gone = await asyncio.to_thread(CacheAccess(self.cache_root, _HEARTBEATS).drop_repo, key)
        except Exception as e:
            error_class.log_failure(logger, "gitlab.git_sync.cache_drop_failed", e, level=logging.WARNING, include_error_text=False)
            return False
        if not gone:
            logger.warning("gitlab.git_sync.cache_drop_pending: the refused copy is in use or cannot be removed; it is not used")
            return False
        try:
            await asyncio.to_thread(self._refused_marker(key).unlink, missing_ok=True)
        except OSError as e:
            error_class.log_failure(logger, "gitlab.git_sync.cache_refusal_unmark_failed", e, level=logging.WARNING, include_error_text=False)
            return False
        self._drop_pending.discard(key)
        _REFUSED_IN_PROCESS.discard((str(self.cache_root), key))
        return True

    async def evict(self, project_id: int | str) -> None:
        """A project taken out of the connector: its local copy goes now, not when it ages out. One in use or that cannot be
        removed stays pending, and each ``sweep`` tries again (GitLab's sweep removes no copy by age). Never raises (``_drop``
        logs its own failure)."""
        key = self.key_of(int(project_id))
        self.release_held(key)
        if not await self._drop(key):
            self._drop_pending.add(key)  # not leased while pending; a re-added project first retries the removal

    async def enabled(self) -> bool:
        """False under the kill switch or when a startup probe fails: git then fails closed to the API path."""
        if self.mode == "api":
            return False
        if self._enabled is None:
            result = await probe_git_mode(self.git_bin)
            self._enabled = result.ok
            if not result.ok:
                logger.warning("gitlab.git_mode.closed reason=%s", result.reason)
            else:
                with contextlib.suppress(OSError):
                    self.cache_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        return self._enabled

    def _listing_repo(self, project_path: str, beat: _Beat) -> ListingRepo:
        url = self.host.url_for(project_path)
        runner = GitFetchRunner(
            self.git_bin, url, self._token, self.cache_root / ".git-home",
            on_spawn=beat.on_spawn, ca_file=self.ca_file, user=self.host.basic_user, classify=self.host.classify,
            refresh_token=self.host.refresh_token, fsize_bytes=self._fsize, limits=lambda: LISTING_LIMITS,
            resolve=self.destination.pinned(),
        )
        return ListingRepo(self.cache_root, runner, git_bin=self.git_bin, home=self.cache_root / ".git-home", claim=lifecycle.claim)

    def _fsize(self) -> int | None:
        """The disk a fetch may write: half of what is free, at most 8 GiB. Nothing to write into is refused before the fetch."""
        try:
            free = shutil.disk_usage(self.cache_root if self.cache_root.exists() else self.cache_root.parent).free
        except OSError:
            return None
        if free < MIN_FREE_BYTES:
            raise ListingError(git_cli.GitFailure("disk", "budget"))
        return min(free // 2, 8 * 1024**3)

    # -- the keep-point's git state --------------------------------------------------------------------------------------
    async def _scheme(self, project_id: int) -> dict[str, Any]:
        return await read_code_scheme(self.c.record_sync_point, project_id)

    async def _note(self, project_id: int, **fields: object) -> None:
        with contextlib.suppress(Exception):
            await write_code_scheme(self.c.record_sync_point, project_id, **fields)

    async def _succeeded(self, project_id: int, scheme: dict[str, Any]) -> None:
        if scheme.get("gitOffFails") or scheme.get("gitOffSkips") or scheme.get("gitTrRuns"):
            await self._note(project_id, gitOffFails=0, gitOffSkips=0, gitTrKind="", gitTrRuns=0)

    async def _lasting(self, project_id: int, scheme: dict[str, Any], cause: str) -> None:
        spacing = spacing_after_failure(int(scheme.get("gitOffFails") or 0))
        await self._note(project_id, gitOffFails=spacing.fails, gitOffSkips=spacing.skips, gitTrKind="", gitTrRuns=0)
        logger.warning("gitlab.git_sync.api_path project=%s cause=%s skips=%s", project_id, cause, spacing.skips)

    # -- opening a listing ---------------------------------------------------------------------------------------------
    async def open(self, project_id: int, project_path: str, head_sha: str) -> GitOpen:
        """The listing of ``head_sha`` for the project, or what the run does instead (the table of "when git cannot be used")."""
        if not await self.enabled():
            return GitApi("disabled")
        key = self.key_of(project_id)
        lease = await self.lease(key)
        if lease is None:
            return GitApi("access_unsettled")
        self._held.setdefault(key, []).append(lease)  # held until the run is done with the repository (``repos`` gives it back)
        try:
            opened = await self._open(project_id, project_path, head_sha, key)
        except BaseException:
            self._release_own(key, lease)
            raise
        if not isinstance(opened, GitReady):
            self._release_own(key, lease)
        return opened

    async def _open(self, project_id: int, project_path: str, head_sha: str, key: RepoKey) -> GitOpen:
        try:
            scheme = await self._scheme(project_id)
        except Exception as e:
            logger.warning("Could not read the git state of project %s: %s", project_id, e)
            return GitApi("state_unreadable")
        skips = scheme.get("gitOffSkips")
        if isinstance(skips, int) and not isinstance(skips, bool) and skips > 0:
            await self._note(project_id, gitOffSkips=skips - 1)
            return GitApi("spaced", spaced=True)
        if time.monotonic() < self._blocked_until:
            return GitDefer("rate_limit")
        try:
            await self.destination.check()
        except GitDestinationRefused as refused:
            logger.warning("gitlab.git_sync.destination_refused project=%s cause=%s", project_id, refused.cause)
            return GitApi(refused.cause, lasting=refused.cause == REFUSED)
        failure: git_cli.GitFailure | None = None
        verdict = Verdict(Action.DEFER, "other", transient=True)
        waits = TRANSIENT_WAITS
        attempt = 0
        while True:
            try:
                session = await self._refresh(key, project_path, head_sha, await self._walk_commits(project_id))
            except GitDestinationRefused as refused:  # the pins went while the walk state was read (another request re-checks the host)
                logger.warning("gitlab.git_sync.destination_refused project=%s cause=%s", project_id, refused.cause)
                return GitApi(refused.cause, lasting=refused.cause == REFUSED)
            except ListingError as err:
                failure = err.failure
            except OSError as e:
                failure = git_cli.GitFailure("other", type(e).__name__)
            else:
                self.stats["listings"] += 1
                await self.sweep()
                return GitReady(session)
            verdict = verdict_for(failure)
            waits = RATE_LIMIT_WAITS if verdict.rate_limited else TRANSIENT_WAITS
            if verdict.action is not Action.DEFER or verdict.cause == "stopped" or attempt >= len(waits):
                break
            await _sleep(waits[attempt])
            attempt += 1
        logger.warning("gitlab.git_sync.listing_failed project=%s kind=%s cause=%s", project_id, failure.kind, verdict.cause)
        await self.drop_if_refused(key, failure)
        if verdict.rate_limited:
            self._blocked_until = time.monotonic() + RATE_LIMIT_BLOCK_S
            return GitDefer("rate_limit")
        if verdict.action is Action.API_ONCE:
            return GitApi(verdict.cause)
        if verdict.action is Action.API:
            return GitApi(verdict.cause, lasting=True)
        if await self.transient(project_id, verdict.cause, scheme):
            return GitApi(verdict.cause, lasting=True)
        return GitDefer(verdict.cause)

    async def transient(self, project_id: int, cause: str, scheme: dict[str, Any] | None = None) -> bool:
        """Counts one run on which ``cause`` stopped git. True when the same cause has now stopped it on this many runs in a row: git is
        unusable (lasting) and the run lists through the API. False: the run defers and the count is kept."""
        if scheme is None:
            try:
                scheme = await self._scheme(project_id)
            except Exception:
                return False
        runs = int(scheme.get("gitTrRuns") or 0) + 1 if scheme.get("gitTrKind") == cause else 1
        if runs >= TRANSIENT_RUNS_LASTING:
            return True
        await self._note(project_id, gitTrKind=cause, gitTrRuns=runs)
        return False

    async def listed_ok(self, project_id: int) -> None:
        """Git listed this project and everything the run needed from it was readable: the failure counts start again."""
        with contextlib.suppress(Exception):
            await self._succeeded(project_id, await self._scheme(project_id))

    async def record_lasting(self, project_id: int, cause: str) -> None:
        """After the API path worked in place of git: the next runs skip git for a growing number of runs. Nothing is recorded when the API
        path failed too (then nothing is known about git)."""
        with contextlib.suppress(Exception):
            await self._lasting(project_id, await self._scheme(project_id), cause)

    async def _walk_commits(self, project_id: int) -> list[str]:
        """The commits the project's open walk is positioned at (and moving to): the listing keeps them through its compaction."""
        try:
            walk = await read_walk(self.c.record_sync_point, project_id)
        except Exception as e:
            logger.warning("Could not read the open walk of project %s: %s", project_id, e)
            return []
        return [sha for sha in (walk.sha, walk.moving_to) if sha] if walk is not None else []

    async def _refresh(self, key: RepoKey, project_path: str, head_sha: str, keep: Sequence[str] = ()) -> GitSession:
        beat = _Beat()
        repo = self._listing_repo(project_path, beat)
        with beat:
            listing = await repo.refresh(key, head_sha, stop=_Stop(self.tombstones, key), keep=keep)
        self.stats["fetches"] += 1 if listing.refetched else 0
        self.stats["bytes"] += listing.bytes_received
        return GitSession(self, key, repo, listing, head_sha)

    async def sweep(self) -> None:
        """The cache's own cleanup (old listing versions, dead processes' leftovers). Never fails a sync; at most once a minute."""
        if time.monotonic() - self._last_sweep < 60.0:
            return
        self._last_sweep = time.monotonic()
        # shortcut: pending removals live in this process only; a restart leaves an evicted copy until the connector goes.
        for key in list(self._drop_pending):
            await self._drop(key)
        from app.config.constants.arangodb import CollectionNames
        from app.connectors.core.base.content_cache.sweeper import Sweeper

        async def live(_org: str, connector: str) -> str | None:
            graph = getattr(self.c.data_entities_processor.data_store_provider, "graph_provider", None)
            if graph is None:
                return "ACTIVE"
            doc = await graph.get_document(connector, CollectionNames.APPS.value, raise_on_error=True)
            if doc is None:
                # None here can also be a connector of another org (a store that scopes reads by org): only a connector no
                # org holds is gone, so the sweeper removes its directory.
                from app.connectors.services.connector_intents import exists_in_any_org

                return "ACTIVE" if await exists_in_any_org(graph, connector) else None
            return doc.get("status") or "ACTIVE"

        try:
            await Sweeper(
                self.cache_root, owed=getattr(self.c, "config_service", None),
                own=(str(self.c.data_entities_processor.org_id), str(self.c.connector_id)), connector_type=self.host.connector_type,
            ).run_once(time.time(), live)
        except Exception as exc:
            logger.warning("gitlab.git_mode.sweep_failed error_class=%s", type(exc).__name__)

    # -- .gitattributes --------------------------------------------------------------------------------------------
    @property
    def content(self) -> ContentCache:
        if self._content is None:
            async def remote_for(key: RepoKey) -> GitRemote:
                return GitRemote(
                    self.host.url_for(self._paths.get(key) or ""), self._token(), self.host.basic_user,
                    resolve=await self.destination.check(),
                )

            self._content = ContentCache(
                self.cache_root, remote_for, git_bin=self.git_bin, ca_file=self.ca_file,
                classify=self.host.classify, refresh_token=self.host.refresh_token,
            )
        return self._content

    async def read_gitattributes(self, session: GitSession, sha: str, project_path: str) -> bytes | None:
        """The bytes of the root ``.gitattributes`` blob ``sha`` (taken from the listing), by one explicit-want fetch whose disk is capped at
        the file's limit; ``None`` when they cannot be obtained (the caller defers: nothing is created or pruned on a guessed policy)."""
        cache = self.content
        self._paths[session.key] = project_path
        try:
            held = await cache.read_blob(session.key, sha, max_bytes=GITATTRIBUTES_MAX_BYTES)
            if held is not None:
                return held
            plan = ChunkPlan(index=0, shas=(sha,), est_bytes=GITATTRIBUTES_MAX_BYTES, fsize_bytes=GITATTRIBUTES_MAX_BYTES + 64 * 1024)
            budget = Budget(disk_bytes=GITATTRIBUTES_MAX_BYTES * 8, mem_anon_bytes=0, mem_cache_bytes=0, inodes=1000)
            fetched = await cache.fetch_chunk(session.key, plan, stop=_Stop(self.tombstones, session.key), budget=budget, observe=False)
            if fetched.failure is not None or sha in fetched.missing or sha in fetched.not_our_ref:
                return None
            return await cache.read_blob(session.key, sha, max_bytes=GITATTRIBUTES_MAX_BYTES)
        except Exception as e:
            logger.warning("gitlab.git_sync.gitattributes_unreadable error_class=%s", type(e).__name__)
            return None
        finally:
            await self.close_servers()

    async def trim_servers(self, keep: RepoKey) -> None:
        """At most ``MAX_LIVE_SERVERS`` object servers stay for the index-time reads, the one just read kept."""
        if self._content is not None:
            await self._content.trim_servers(MAX_LIVE_SERVERS, keep=keep)

    async def close_servers(self) -> None:
        """Stops the per-project object servers (each waits for a read in progress): none is kept between projects or runs. Git stays
        usable; the next read starts its server again."""
        if self._content is not None:
            await self._content.close()

    async def close(self) -> None:
        self._closed = True  # no use of git starts from here on
        if self._content is not None:
            await self._content.close()


def account_key(base_url: str, account_id: str | None, connector_id: str) -> str:
    """The account the owed calls belong to: the GitLab user the token reads as (with the host); a connector that has not resolved one is
    its own account."""
    if account_id:
        return hashlib.sha256(f"{base_url.rstrip('/')}|{account_id}".encode()).hexdigest()[:16]
    return f"connector-{connector_id}"


PAGE_SIZE: Final = 500


class GitListing:
    """A git listing as the pages the walk writes: the entries of a head, keyed as GitLab's own walk keys them (the record id built from
    the raw path as GitLab spells it, the link percent-encoded with GitLab's safe set)."""

    def __init__(
        self, items: Sequence[Item], *, project_path: str, base_url: str, head_sha: str, link_ref: str,
        unresolved: Sequence[bytes] = (), proved_empty: bool = False,
    ) -> None:
        self.items = list(items)
        self.project_path, self.base_url, self.head_sha, self.link_ref = project_path, base_url.rstrip("/"), head_sha, link_ref
        self.unresolved = list(unresolved)
        self.proved_empty = proved_empty

    def node(self, item: Item) -> dict[str, Any]:
        kind = item.kind
        web_path = f"/{self.project_path}/-/{kind}/HEAD/{item.path}"
        ref = self.head_sha if kind == "blob" else self.link_ref
        url = f"{self.base_url}{escape_path(f'/{self.project_path}/-/{kind}/{ref}/{item.path}')}"
        return {"name": item.name, "path": item.path, "sha": item.sha, "type": kind, "webPath": web_path,
                "webUrl": url, "movedFrom": None}

    def pages(self) -> Iterable[tuple[list[dict[str, Any]], list[dict[str, Any]]]]:
        for start in range(0, len(self.items), PAGE_SIZE):
            chunk = self.items[start:start + PAGE_SIZE]
            yield ([self.node(i) for i in chunk if i.kind == "tree"], [self.node(i) for i in chunk if i.kind == "blob"])

    def blob_paths(self) -> list[str]:
        return [i.path for i in self.items if i.kind == "blob"]
