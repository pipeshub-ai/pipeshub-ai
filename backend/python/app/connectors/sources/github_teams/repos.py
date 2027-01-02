"""
Code repository synchronisation for the GitHub Teams connector.

Shared verbatim by the personal connector (identical logic; only the caller —
``ProjectsSync``'s scope resolution — differs).

The flow, top to bottom, mirrors this file's layout:

1. ``run``          — decide: full sync, incremental, or skip (checkpoint = HEAD SHA).
2. Full sync        — ONE recursive Git Tree call -> folders -> files -> prune
                      deletions (BFS per-subtree fallback for giant repos).
3. Incremental      — ONE Compare Commits call -> classify -> reconcile
                      squash-renames -> deletes, renames, upserts -> folder cleanup.
4. Folder lifecycle — folder records synthesised from path strings (no API);
                      emptied folders removed bottom-up.
5. Record builders  — plain records handed to the data-entities processor,
                      which owns new-vs-update, versioning, and reindex decisions.
6. Content streaming— raw bytes at index time: from the git content cache by
                      the record's sha (a miss is fetched from git by that sha,
                      no REST quota), else one Git Blob call (Contents API
                      when the size is unknown), and the oversized-413 guard.

Failure ladder: incremental failure -> full sync same run; any persist failure
-> checkpoint withheld -> redone next sync (all writes are idempotent upserts).
An untrusted delta (force-push, branch reset, GitHub's 300-file/250-commit
caps) is never applied — full sync re-baselines and pruning removes what the
delta could not see.

Dependency, build-output, cache and generated trees (the ``file_role`` list
GitLab uses) and files ``.gitattributes`` marks ``linguist-generated`` or
``linguist-vendored`` get no record: they are never fetched, parsed, embedded
or classified, and records left from before are pruned. Every other file in
the tree gets a record. Files above
``CODE_FILE_MAX_SIZE_BYTES`` still get a record (visible, name-searchable) but
have content indexing switched off with a reason; the stream-time 413 guard
covers records saved with no size (the incremental path, where Compare Commits
carries no blob size, and a full-sync chunk that went to REST), and indexing
stores that 413 as the same AUTO_INDEX_OFF with the same reason.

External IDs are anchored on the stable numeric ``repo.id`` — never
``owner/repo`` or branch name — so renames/transfers never orphan a checkpoint
or a record's identity. Source timestamps live in ``timestamps.py``.
"""

from __future__ import annotations

import base64
import dataclasses
import difflib
import hashlib
import json
import os
import uuid
from collections import deque
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from app.config.constants.arangodb import (
    Connectors,
    MimeTypes,
    OriginTypes,
    ProgressStatus,
    get_mime_type_for_extension,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.content_cache.content_fetch import BlobTooLarge
from app.connectors.core.base.content_cache.types import storable_path
from app.connectors.core.base.error.stream_errors import (
    not_downloadable,
    raise_for_stream_fetch,
)
from app.connectors.core.base.sync_point.sync_point import (
    generate_record_sync_point_key,
)
from app.connectors.core.code_file_limits import oversized_file, too_large_reason
from app.connectors.core.registry.code_indexing_flags import (
    code_branch,
    code_exclude_globs,
    code_indexing_flags,
    generated_files_enabled,
)
from app.connectors.core.registry.code_repo_entries import (
    code_include_for,
    code_pin_for,
    is_sha40,
    stored_entry_problem,
)
from app.connectors.core.registry.filters import SyncFilterKey
from app.connectors.sources.github_teams.pins import PinError, PinResolver, Target
from app.connectors.sources.github_teams.prune_guard import FilterTally
from app.models.entities import (
    CodeFileRecord,
    FileRecord,
    Record,
    RecordGroupType,
    RecordType,
)
from app.modules.code_graph.synced_commit import record_synced_commit
from app.modules.parsers.code_parser.file_role import (
    FileRole,
    is_sensitive_path,
    is_test_location,
)
from app.modules.parsers.code_parser.gitattributes import (
    LinguistExclusions,
    nested_gitattributes_paths,
    parse_linguist_exclusions,
    with_nested,
)
from app.modules.parsers.code_parser.lang_config import detect_language
from app.modules.parsers.code_parser.path_policy import (
    BUILTIN_RULES_VERSION,
    EXCLUDE_MEANING_VERSION,
    PathPolicy,
    exclude_meaning_stale,
    rules_key,
)
from app.services.graph_db.common.record_visibility import (
    RecordVisibility,
    in_connector_trash,
)
from app.utils.error_class import log_skipped_part

from .constants import (
    CODE_FILE_MAX_SIZE_BYTES,
    COMPARE_COMMITS_FILES_LIMIT,
    COMPARE_COMMITS_TOTAL_LIMIT,
    GIT_TREE_TRUNCATION_ENTRY_HINT,
    PREVIEW_RENDERABLE_EXTENSIONS,
)
from .git_sync import STOPPED, GitSync
from .models import (
    GitHubLiterals,
    blob_external_id,
    page_url,
    path_from_external_id,
    tree_external_id,
)
from .timestamps import TimestampBackfill

if TYPE_CHECKING:
    from collections.abc import Callable

    from app.connectors.sources.github_teams.connector import GitHubTeamsConnector
    from app.sources.external.github.github_async import GhObject


# Name comparisons the rename gate may make per deleted or added path before it stops comparing and asks Compare.
_RENAME_COMPARISONS_PER_PATH = 4


def _could_be_edited_renames(deletes: dict[str, str], adds: dict[str, str]) -> bool:
    """Whether a deleted and an added path look like one file moved and edited: the same file name in another directory, or in
    the same directory a similar name with the same extension (``b.py`` to ``b2.py``). Compare is asked only then, so a sync
    whose deletes and adds are unrelated costs no extra call (a file moved and renamed and edited at once is not paired)."""
    if not deletes or not adds:
        return False
    # Deleted paths bucketed by file name and by (directory, extension), so each added path is compared only with the deleted paths
    # it could pair with. Within one bucket the names are compared pair by pair, which is deletes times adds on a large change that
    # sits in one directory: the comparisons have a budget proportional to the paths, and a gate that spends it answers yes, which
    # costs one Compare call and is never wrong (a wrong yes pairs nothing).
    names: set[str] = set()
    stems: dict[tuple[str, str], list[str]] = {}
    for d in deletes:
        d_dir, d_name = d.rpartition("/")[0], d.rsplit("/", 1)[-1]
        d_stem, d_ext = os.path.splitext(d_name)
        names.add(d_name)
        stems.setdefault((d_dir, d_ext), []).append(d_stem)
    budget = _RENAME_COMPARISONS_PER_PATH * (len(deletes) + len(adds))
    for added in adds:
        a_dir, a_name = added.rpartition("/")[0], added.rsplit("/", 1)[-1]
        if a_name in names:
            return True
        a_stem, a_ext = os.path.splitext(a_name)
        for d_stem in stems.get((a_dir, a_ext), ()):
            if budget <= 0:
                return True
            budget -= 1
            if difflib.SequenceMatcher(None, a_stem, d_stem).ratio() >= 0.6:
                return True
    return False


def _has_stored_form(path: str) -> bool:
    """False for a path the API degraded (it holds U+FFFD, its bytes are lost): ``_kept_entries`` never creates it, so the guard must not count it either."""
    return "\ufffd" not in path


def _storable(path: str) -> bool:
    """Whether a path the API gave has a stored form (``types.storable_path``): the one rule of git mode and the REST full walk."""
    return storable_path(path.encode("utf-8", "surrogatepass")) is not None


def _git_tree_entries(prefix: str, tree: Any) -> list[tuple[str, str, str, int | None]]:
    """``(full_path, type, sha, size)`` for one Git Tree response, rebased on ``prefix``.

    A recursive response already carries paths relative to the tree it was
    fetched from, so prefixing is all that is needed to make them repo-relative.
    """
    entries: list[tuple[str, str, str, int | None]] = []
    for el in tree.tree or []:
        if not el.path:
            continue
        full_path = f"{prefix}/{el.path}" if prefix else el.path
        entries.append((full_path, el.type, el.sha, getattr(el, "size", None)))
    return entries



_oversized = oversized_file


_EXCLUDE_MEANING_KEY = "exclude_meaning"
# The built-in rules (``rules_key``) the last full walk judged paths under: another value walks the repository once in full.
_BUILTIN_RULES_KEY = "builtin_rules"
# Sync point of the nested `.gitattributes` the last listing or difference saw: ``{"files": JSON {path: {"sha", "text"}}}``.
_LINGUIST_POINT = "code-linguist"
# Runs in a row a nested `.gitattributes` may fail to read before the repository syncs without its new rules (as past the cap).
_NESTED_READ_TRIES = 3


def _nested_files(point: dict[str, Any] | None) -> dict[str, dict[str, str | None]]:
    """The nested `.gitattributes` a ``code-linguist`` sync point holds; none for a missing or unreadable value."""
    try:
        files = json.loads((point or {}).get("files") or "{}")
    except (TypeError, ValueError):
        return {}
    return {p: f for p, f in files.items() if isinstance(f, dict)} if isinstance(files, dict) else {}


class _Walk:
    """What a subtree walk reports back: whether every node was listed, and how many tree calls it made."""

    __slots__ = ("ok", "on_skipped", "tree_calls")

    def __init__(self, on_skipped: Callable[[str], None] | None = None) -> None:
        self.ok = True
        self.tree_calls = 0
        self.on_skipped = on_skipped  # told of each folder the walk does not enter because the filters drop it


class _EmptyRepository(Exception):
    """The repository has no commit: GitHub names a default branch for it and answers 404 for that branch."""


class ReposSync:
    """Handles code repository (file/blob) synchronisation for ``GitHubTeamsConnector``."""

    def __init__(self, connector: "GitHubTeamsConnector") -> None:
        self.c = connector
        self.logger = connector.logger
        self.timestamps = TimestampBackfill(connector)
        # Git smart HTTP as the listing and content source; every entry point answers None when it is not available.
        self.git = GitSync(self)
        # Per repo, loaded at the start of each run.
        self._policy = PathPolicy()
        self.pins = PinResolver(connector)
        # What each repository syncs in the run in progress, by repository id (never one shared field: one ReposSync serves
        # every repository in turn, and the timestamp backfill reads these after all of them).
        self._targets: dict[int, Target] = {}
        self._tag_commits: dict[tuple[int, str], str] = {}
        # 40-hex pins a lookup showed to be commits (so no tag answers for them); this run's memory, like the tag cache.
        self._commit_ids: set[tuple[int, str]] = set()
        # Pins a lookup showed to name nothing (no such commit, no such tag): the same answer for the rest of the run.
        self._absent_pins: set[tuple[int, str]] = set()
        # A tag lookup that started before a refusal (or a filter reload) must not store its answer after it: the eviction advances the key's
        # generation, the lookup stores only if the generation it started under is still current.
        self._tag_generation: dict[tuple[int, str], int] = {}
        self._reload_generation = 0
        # Repositories whose pin was refused in this process: a stored containment proof is not honoured for them until a run proves the commit again.
        self._pin_refused: set[int] = set()
        # False when the root ``.gitattributes`` could not be read (not merely absent): the policy of this run is then incomplete.
        self._linguist_complete = True
        # This run's root rules and nested `.gitattributes` ({path: {"sha", "text"}}); the policy holds both.
        self._root_linguist = LinguistExclusions()
        self._nested: dict[str, dict[str, str | None]] = {}
        # False when this run's listing found nested `.gitattributes` it judged the tree without (a streamed listing): the
        # rules stamp is then not written, so the next run walks again with them.
        self._rules_settled = True
        # Switch off: the policy with the nested rules, which only holds back new records (``_apply_nested``); None when on.
        self._new_only: PathPolicy | None = None

    # ------------------------------------------------------------------
    # 1. Entry point: dispatch + checkpoints
    # ------------------------------------------------------------------

    def branch_for(self, repo: GhObject) -> str | None:
        """The branch whose code is synced: the admin's pick, else the repo's default."""
        return code_branch(self.c.sync_filters) or repo.default_branch

    def ref_in_run(self, repo: GhObject) -> str | None:
        """The ref names and links use while a repository is being synced: the pinned commit, else the branch."""
        target = self._targets.get(repo.id)
        return target.sha if target is not None and target.pinned else self.branch_for(repo)

    async def _is_empty(self, repo: GhObject) -> bool:
        """True only when GitHub says so: it answers 409 "Git Repository is empty" for the commits."""
        res = await self.c.runtime.ds_call(
            self.c.data_source.list_commits_first_and_last, repo.owner.login, repo.name,
        )
        return res.status_code == HttpStatusCode.CONFLICT.value

    def forget_targets(self) -> None:
        """Drop what the previous run synced, when the filters are reloaded for a new one: until a repository runs again, ``ref_of`` must read the
        pin now saved (and prove it), not answer with the commit an earlier run left behind."""
        self._targets.clear()
        self._tag_commits.clear()
        self._commit_ids.clear()
        self._absent_pins.clear()
        self._reload_generation += 1

    async def ref_of(self, repo: GhObject) -> str | None:
        """The ref for a repository outside its run (backfill, a stream after a restart), never read from the checkpoint:
        saving filters deletes every checkpoint until each repository's next full sync. In a run: the run's target.
        Otherwise the filter's pin (a sha is the sha; a tag is resolved once per run of that repository), else the branch.
        Raises ``PinError`` when a pinned tag cannot be resolved: callers fail closed, never fall back to the branch."""
        target = self._targets.get(repo.id)
        if target is not None:
            return target.sha if target.pinned else self.branch_for(repo)
        entry = code_pin_for(self.c.sync_filters, repo.id, repo.full_name)
        if entry is None:
            # A stored pin that cannot be read is skipped by ``code_pin_for``; a run refuses it, so a read outside the run must not answer with the branch.
            broken = stored_entry_problem(self.c.sync_filters, repo.id, repo.full_name, only=SyncFilterKey.PINNED_REVISIONS)
            if broken is not None:
                raise PinError(f"the pin saved for {repo.full_name} cannot be read: {broken}")
            return self.branch_for(repo)
        started = (self._reload_generation, self._tag_generation.get((repo.id, entry.revision), 0))  # before any await below
        if entry.ref is None and is_sha40(entry.revision) and (repo.id, entry.revision) in self._tag_commits:
            return self._tag_commits[(repo.id, entry.revision)]  # answered by the tag lookup below earlier: no commit has this id
        if is_sha40(entry.revision):
            # GitHub serves any commit of the fork network by id, so the id alone is no proof it belongs to this repository: only one a run proved
            # (the stored containment proof) is read. Without it (a refused pin, or the proof deleted by a full sync's prep) the caller fails closed.
            proof = await self._read_point(repo.id, "pin-check")
            # The proof is for the ref the pin names now: an edit of only the ref (``S~release/a`` to ``S~release/b``) deletes nothing, and the new ref
            # has not been shown to contain the commit until a run does it.
            wanted = entry.ref or (f"refs/heads/{repo.default_branch}" if repo.default_branch else None)
            if (
                proof and proof.get("sha") == entry.revision and (wanted is None or proof.get("ref") == wanted)
                and repo.id not in self._pin_refused  # a refusal whose clearing of the stored proof failed must not leave it usable
            ):
                return entry.revision
            if entry.ref is not None:
                # A pin with a containing ref names a commit; a tag that happens to be named like it must never stand in for it.
                raise PinError(f"{repo.full_name} has no proof that commit {entry.revision[:10]} is on {entry.ref} yet")
            # No proof and no ref: the id may still be a TAG whose name is 40 hex characters. A run tries the commit first (``PinResolver.resolve``),
            # so a name that is a commit is that commit, never the tag of the same name: ask the same way, and fail closed on a commit with no proof.
            unproven = f"{repo.full_name} has no proof that commit {entry.revision[:10]} belongs to it yet"
            if (repo.id, entry.revision) in self._commit_ids or (repo.id, entry.revision) in self._absent_pins:
                raise PinError(unproven)
            commit = await self.c.runtime.ds_call(self.c.data_source.get_commit, repo.owner.login, repo.name, entry.revision)
            if getattr(commit, "success", False) and getattr(commit, "data", None):
                self._commit_ids.add((repo.id, entry.revision))
                raise PinError(f"{repo.full_name} has no proof that commit {entry.revision[:10]} belongs to it yet")
            if getattr(commit, "status_code", None) not in (404, 422):
                raise PinError(f"could not read commit {entry.revision[:10]} of {repo.full_name}: {getattr(commit, 'error', None)}")
        key = (repo.id, entry.revision)
        if key in self._absent_pins and not is_sha40(entry.revision):
            raise PinError(f"{repo.full_name} has no tag {entry.revision!r}")
        if key not in self._tag_commits:
            sha = await self.pins.tag_commit(repo.owner.login, repo.name, entry.revision)
            current = (self._reload_generation, self._tag_generation.get(key, 0)) == started
            if sha is None:
                if current:
                    self._absent_pins.add(key)
                if is_sha40(entry.revision):
                    raise PinError(f"{repo.full_name} has no proof that commit {entry.revision[:10]} belongs to it yet")
                raise PinError(f"{repo.full_name} has no tag {entry.revision!r}")
            if not current:
                return sha  # a refusal or a reload came while this was read: the answer serves this read only, the next one asks again
            self._tag_commits[key] = sha
        return self._tag_commits[key]

    def _sync_point_key(self, repo_id: int, what: str) -> str:
        return generate_record_sync_point_key(Connectors.GITHUB_TEAMS.value, f"{repo_id}-{what}", "")

    async def _read_point(self, repo_id: int, what: str) -> dict[str, Any] | None:
        try:
            return await self.c.record_sync_point.read_sync_point(self._sync_point_key(repo_id, what))
        except Exception:
            return None

    async def _pinned_target(self, repo: GhObject, entry: Any) -> Target | None:  # noqa: ANN401
        """Resolve a repository's pin; None (nothing read or written, records kept) when it cannot be applied."""
        verified = await self._read_point(repo.id, "pin-check")
        # Dropped before resolving, so a tag that no longer resolves is not served from an earlier run's answer by a read outside the run.
        self._tag_commits.pop((repo.id, entry.revision), None)
        self._absent_pins.discard((repo.id, entry.revision))
        gen_key = (repo.id, entry.revision)
        self._tag_generation[gen_key] = self._tag_generation.get(gen_key, 0) + 1  # a lookup begun before this point may not store its answer
        try:
            target = await self.pins.resolve(repo, entry, verified=verified)
        except PinError as why:
            self._tag_commits.pop(gen_key, None)
            self._absent_pins.discard(gen_key)
            self._tag_generation[gen_key] += 1  # and none begun before the refusal, either
            self._pin_refused.add(repo.id)
            self.logger.error("Pin %r of %s not applied, existing records kept: %s", entry.revision, repo.full_name, why)
            # The proof of an earlier run is no longer one (the commit may have been force-pushed off its ref): reads outside the run, which take
            # the pin's id from it (ref_of), fail closed until a run proves the commit again. Cleared on every refusal, also when the proof could
            # not be read here, and overwritten with one that matches nothing when it cannot be deleted.
            key = self._sync_point_key(repo.id, "pin-check")
            try:
                await self.c.record_sync_point.delete_sync_point(key)
            except Exception:
                self.logger.warning("Could not clear the pin proof of %s; overwriting it", repo.full_name, exc_info=True)
                try:
                    await self.c.record_sync_point.update_sync_point(key, {"sha": "", "ref": "", "tip": ""})
                except Exception:
                    self.logger.error("Could not overwrite the pin proof of %s", repo.full_name, exc_info=True)
            return None
        self._pin_refused.discard(repo.id)
        if target.ref_tip is not None and (
            (verified or {}).get("tip") != target.ref_tip
            or (verified or {}).get("sha") != target.sha
            or (verified or {}).get("ref") != target.ref  # two refs at one tip: the proof must name the ref the pin names now
        ):
            await self.c.record_sync_point.update_sync_point(
                self._sync_point_key(repo.id, "pin-check"), {"sha": target.sha, "ref": target.ref, "tip": target.ref_tip},
            )
        return target

    async def _branch_target(self, repo: GhObject, branch: str) -> Target | None:
        """The branch's head, or None when it cannot be read. Raises ``_EmptyRepository`` for a repository with no commit."""
        c = self.c
        branch_res = await c.runtime.ds_call(c.data_source.get_branch, repo.owner.login, repo.name, branch)
        if not branch_res.success or not branch_res.data:
            if branch_res.status_code == HttpStatusCode.NOT_FOUND.value and branch != repo.default_branch:
                # Never fall back to the default branch: its files would replace the
                # chosen branch's in the index without the admin asking for it.
                self.logger.warning(
                    "Branch %s chosen in the connector's filters does not exist in %s; "
                    "code not synced, existing records kept", branch, repo.full_name,
                )
            elif branch_res.status_code == HttpStatusCode.NOT_FOUND.value and await self._is_empty(repo):
                # GitHub names "main" as the default of a repository with no commit, yet
                # answers 404 for it. There is nothing to sync, and nothing to prune.
                self.logger.debug("Repo %s has no commits; skipping code sync", repo.full_name)
                raise _EmptyRepository
            else:
                self.logger.warning(
                    "Failed to fetch branch %s for %s: %s", branch, repo.full_name, branch_res.error
                )
            return None
        commit = getattr(branch_res.data, "commit", None)
        current_sha = getattr(commit, "sha", None) if commit else None
        if not current_sha:
            self.logger.warning("No HEAD commit SHA on branch %s for %s", branch, repo.full_name)
            return None
        return Target(label=branch, sha=current_sha)

    async def run(self, repo: GhObject) -> bool:
        """Sync a repo's code: incremental from the checkpoint's commit, full
        sync when there is none or the incremental pass fails.
        Returns False when the code could not be brought up to date."""
        c = self.c
        self._targets.pop(repo.id, None)
        # An unreadable Exclude entry stops the repository before anything is read, not just before anything is written.
        self._policy = PathPolicy(exclude_globs=code_exclude_globs(c.sync_filters))
        if not self._exclude_patterns_usable(repo):
            return False
        broken = stored_entry_problem(c.sync_filters, repo.id, repo.full_name)
        if broken is not None:
            # Skipped, an entry that does not parse would sync its repository unpinned or whole.
            self.logger.warning("Code of %s not synced, existing records kept: a stored pin or include entry cannot be read: %s", repo.full_name, broken)
            return False
        pin = code_pin_for(c.sync_filters, repo.id, repo.full_name)
        if pin is not None:
            target = await self._pinned_target(repo, pin)
        else:
            branch = self.branch_for(repo)
            if not branch:
                self.logger.warning("Repo %s has no default branch (empty repo?); skipping code sync", repo.full_name)
                return True
            try:
                target = await self._branch_target(repo, branch)
            except _EmptyRepository:
                return True       # nothing to sync, and nothing to prune
        if target is None:
            return False
        self._targets[repo.id] = target
        branch, current_sha = target.label, target.sha
        include = code_include_for(c.sync_filters, repo.id, repo.full_name)

        self._linguist_complete = True
        self._rules_settled = True
        self._new_only = None
        self._root_linguist = await self._load_linguist_exclusions(repo, current_sha)
        self._policy = PathPolicy(
            linguist=self._root_linguist,
            exclude_globs=code_exclude_globs(c.sync_filters),
            include_specs=include,
            generated_ok=generated_files_enabled(c.indexing_filters),
        )
        if not self._linguist_complete:
            # With rules that could not be read, a listing judges the tree on a policy the repository does not have, and its prune could remove files
            # the real policy keeps. Nothing is read further or written; an absent file (404) is not this.
            self.logger.warning("Code of %s not synced, existing records kept: its .gitattributes could not be read", repo.full_name)
            return False
        try:
            point = await self.c.record_sync_point.read_sync_point(self._sync_point_key(repo.id, _LINGUIST_POINT))
        except Exception:
            self.logger.warning("Code of %s not synced, existing records kept: its nested .gitattributes could not be read", repo.full_name, exc_info=True)
            return False
        self._nested = _nested_files(point)
        self._apply_nested(repo)

        try:
            checkpoint = await self._read_checkpoint(repo.id)
        except Exception:
            # Not "no checkpoint": a full listing would write records with nothing to say it began, so nothing is written and the next run retries.
            self.logger.warning("Code of %s not synced, existing records kept: its checkpoint could not be read", repo.full_name, exc_info=True)
            return False
        last_sha = checkpoint.get(GitHubLiterals.LAST_COMMIT_SHA.value) if checkpoint else None
        last_branch = checkpoint.get(GitHubLiterals.SYNCED_BRANCH.value) if checkpoint else None
        # The Include entries this repository was last synced under, kept in its checkpoint. A save of the filters leaves the checkpoint alone
        # (an Include change is not a reason to walk every repository), so the entries now saved are compared with these: a repository whose own
        # differ lists itself once, guarded, and prunes what the new entries no longer select (or adds what a removed entry had left out).
        # The checkpoint moves only when that listing ends clean, so a run cut short, or a crash between saving the filters and this run,
        # finds the difference again.
        include_changed = bool(checkpoint) and set(checkpoint.get("included") or ()) != set(include)
        if include_changed:
            self.logger.info(
                "Include paths of repository %s changed (%s entries -> %s); checking them on a full listing",
                repo.id, len(checkpoint.get("included") or ()), len(include),
            )
        # A difference sync that did not finish leaves records of two commits behind one checkpoint. Checked before both
        # short-circuits below: the unchanged-sha skip and the branch-change shortcut would call that index current.
        dirty = bool(checkpoint and checkpoint.get("applying"))
        marker_written = False

        if last_sha is not None and exclude_meaning_stale(
            code_exclude_globs(c.sync_filters), checkpoint.get(_EXCLUDE_MEANING_KEY),
        ):
            # Saved Exclude entries are read differently than when this repository was last synced: only a walk removes what they now exclude.
            self.logger.info("Exclude Paths of %s are read differently now; running one full sync", repo.full_name)
            last_sha = None
        if last_sha is not None and checkpoint.get(_BUILTIN_RULES_KEY) != rules_key(self._policy):
            # Files the rules now keep (or drop) are found only by a walk: an incremental sync looks at the files a commit touches.
            self.logger.info("Built-in path rules of %s changed; running one full sync", repo.full_name)
            last_sha = None
        # A pin or branch edit keeps the checkpoint (it is not a reason to walk everything), but a difference sync carries no guard: with Include or
        # Exclude entries set, a commit that lacks the included path would have its records deleted (and a full listing would have refused it).
        # So the move is one guarded listing, as a first sync is.
        # A pinned tag moved upstream keeps its label and changes its commit: the same unguarded delete, so it is covered too. A followed branch that
        # moves (or is renamed) upstream is the source's doing and keeps its difference sync.
        moved_under_filters = bool(
            last_sha is not None and last_sha != current_sha
            and ((last_branch and last_branch != branch) or target.pinned)
            and (self._policy.include_specs or self._policy.exclude_globs)
        )
        if moved_under_filters:
            self.logger.info("Synced ref of %s changed (%s -> %s) under path filters; checking the filters on a full listing", repo.full_name, last_branch, branch)
        if last_sha is None or dirty or moved_under_filters or include_changed:
            # A refusal is the answer of a full listing: only a run that takes one is held to it (a difference sync of the same commit is not).
            if await self._refused_before(repo, current_sha):
                return False
            if dirty:
                self.logger.warning("Code sync of %s was interrupted before; syncing it in full at %s", repo.full_name, current_sha[:8])
            elif not (include_changed or moved_under_filters):      # those two have said why above
                self.logger.debug("No code checkpoint for %s; running full sync", repo.full_name)
            if checkpoint:
                # A full listing writes records against a checkpoint that names another commit: a failure part-way must leave the marker, or restoring
                # that commit would read the partial writes as a clean index.
                marker_written = await self._mark_applying(repo, target)
            ok = await self._full_sync(repo, current_sha)
            if ok:
                await self._update_checkpoint(repo, current_sha, branch, include=include, clear_applying=marker_written or dirty, forget_include=include_changed)
            else:
                self.logger.warning("Full code sync for %s completed with errors; checkpoint not advanced", repo.full_name)
            return ok

        if last_branch and last_branch != branch:
            # The delta between the two branch heads is all that changes in the
            # index. Compare reports a diverged or behind branch as untrusted, so
            # `_incremental_sync` takes the two-tree diff for those, and a full
            # walk stays the fallback below.
            self.logger.info(
                "Synced branch changed for %s (%s -> %s); syncing the difference",
                repo.full_name, last_branch, branch,
            )
            if last_sha == current_sha:
                await self._update_checkpoint(repo, current_sha, branch, include=include)
                return True
        elif last_sha == current_sha:
            self.logger.debug("Code repo unchanged for %s (HEAD %s); skipping", repo.full_name, current_sha[:8])
            # A repo synced before the stamp existed gets it here, without a resync.
            await self._record_synced_commit(repo, current_sha)
            return True

        marker_written = await self._mark_applying(repo, target)
        ok = await self._incremental_sync(repo, last_sha, current_sha)
        if ok:
            await self._update_checkpoint(repo, current_sha, branch, include=include, clear_applying=marker_written)
            return True

        self.logger.warning("Incremental code sync failed for %s; falling back to full sync", repo.full_name)
        if await self._refused_before(repo, current_sha):
            return False
        ok = await self._full_sync(repo, current_sha)
        if ok:
            await self._update_checkpoint(repo, current_sha, branch, include=include, clear_applying=marker_written)
        else:
            self.logger.warning("Full sync fallback for %s completed with errors; checkpoint not advanced", repo.full_name)
        return ok

    async def _mark_applying(self, repo: GhObject, target: Target) -> bool:
        """Say, in the checkpoint, which commit this run is about to write toward. True when written.

        A run that finds it still there knows the index may hold records of two commits and syncs in full (a difference
        cannot describe a partial write). Stored flat (``applying`` is the commit's sha, ``applying_label`` its label): Neo4j properties cannot hold a map. Merged into the checkpoint; the success write sets both to null explicitly, because
        the stores merge rather than replace and ArangoDB keeps null attributes (readers treat null as absent).
        """
        await self.c.record_sync_point.update_sync_point(
            self._checkpoint_key(repo.id), {"applying": target.sha, "applying_label": target.label},
        )
        return True

    async def _refused_before(self, repo: GhObject, sha: str) -> bool:
        """True when this commit under these filters was refused before: the answer is the same, so no listing is paid for."""
        record = await self._read_point(repo.id, "code-refusal")
        if record and record.get("sha") == sha and record.get("filters") == self._filters_hash():
            self.logger.error("Code of %s at %s still refused under the current filters: %s", repo.full_name, sha[:8], record.get("why"))
            return True
        return False

    def _filters_hash(self) -> str:
        policy = self._policy
        # With generated code kept, a commit refused without it is listed again; an "off" policy hashes as before.
        rules = f"rules{BUILTIN_RULES_VERSION}.{EXCLUDE_MEANING_VERSION}" + ("g1" if policy.generated_ok else "")
        text = "\0".join([rules, *sorted(policy.exclude_globs), "|", *sorted(policy.include_specs)])
        return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()[:16]

    async def _refuse(self, repo: GhObject, sha: str, why: str) -> None:
        self.logger.error("Code of %s not synced, existing records kept: %s", repo.full_name, why)
        if not self._linguist_complete or not self._rules_settled:
            # The rules the refusal was judged on are incomplete, or the listing learnt newer nested ones: the same commit under the same filters may
            # pass once they apply, so the next run lists again.
            return
        await self.c.record_sync_point.update_sync_point(
            self._sync_point_key(repo.id, "code-refusal"), {"sha": sha, "filters": self._filters_hash(), "why": why},
        )

    # ------------------------------------------------------------------
    # Which paths get records
    # ------------------------------------------------------------------

    async def _read_gitattributes(self, repo: GhObject, path: str, sha: str) -> str | None:
        """The text of the ``.gitattributes`` at ``path`` and commit ``sha``: "" when absent (404) or undecodable, None when the
        read failed (the policy is then unknown)."""
        c = self.c
        try:
            res = await c.runtime.ds_call(c.data_source.get_file_contents, repo.owner.login, repo.name, path, sha)
        except Exception as e:
            self.logger.warning("Could not read %s for %s: %s", path, repo.full_name, e)
            return None
        if not res.success and getattr(res, "status_code", None) != HttpStatusCode.NOT_FOUND.value:
            return None
        content = getattr(res.data, "content", None) if res.success and res.data is not None else None
        if not content:
            return ""
        try:
            return base64.b64decode(content).decode(GitHubLiterals.UTF_8.value, errors="replace")
        except (ValueError, TypeError):
            return ""

    def _apply_nested(self, repo: GhObject) -> None:
        """Put this run's nested `.gitattributes` into the policy, after the root's (a deeper file wins).

        OQ-12 interim (b), pending the user: with "Index Generated Code" off the policy stays the root's, so nested rules never
        remove a record; they only hold back a record not yet stored (``_new_only``, applied in ``_process_records``)."""
        rules, complete = with_nested(self._root_linguist, {p: f.get("text") or "" for p, f in self._nested.items()})
        if not complete:
            self.logger.warning("%s: nested .gitattributes beyond the first ones that fit the cap are not read", repo.full_name)
        nested = dataclasses.replace(self._policy, linguist=rules)
        if self._policy.generated_ok:
            self._policy = nested
        else:
            self._new_only = nested if self._nested else None

    async def _refresh_nested(self, repo: GhObject, ref: str, seen: dict[str, str | None], *, removed: set[str] = frozenset(),
                              whole: bool) -> bool:
        """Bring the nested `.gitattributes` up to ``ref``: ``seen`` maps paths (any, filtered here) to blob shas (None: not known,
        so read). ``whole``: ``seen`` is the whole tree, so files not in it are gone. A file whose sha is unchanged is not read again.
        A read that fails returns False (the rules are unknown: nothing is judged on them) until it has failed ``_NESTED_READ_TRIES``
        runs in a row; then the file is judged on what is stored for it (nothing, if never read) until its sha changes, as a
        file past the cap is. The set is saved, and the policy updated."""
        wanted, complete = nested_gitattributes_paths(seen)
        if whole and not complete:
            self.logger.warning("%s: nested .gitattributes beyond the first %s are not read", repo.full_name, len(wanted))
        files = {} if whole else {p: f for p, f in self._nested.items() if p not in removed}
        if not whole:
            wanted = [p for p in wanted if p not in removed]
        for path in wanted:
            sha = seen.get(path)
            stored = self._nested.get(path)
            if stored is not None and sha is not None and stored.get("sha") == sha:
                files[path] = stored
                continue
            text = await self._read_gitattributes(repo, path, ref)
            if text is None:
                failures = int((stored or {}).get("failures") or 0) + 1
                kept = (stored or {}).get("text") or ""
                if failures < _NESTED_READ_TRIES:
                    # Counted, so a file that never reads stops holding the repository back; the stored rules stay meanwhile.
                    await self._save_nested(repo, {**self._nested, path: {"sha": None, "text": kept, "failures": failures}})
                    return False
                self.logger.warning("%s: %s could not be read %s times; judged without its new rules until it changes",
                                    repo.full_name, path, failures)
                files[path] = {"sha": sha, "text": kept, "failures": failures}
                continue
            files[path] = {"sha": sha, "text": text}
        if not whole:
            # The cap is on the whole set: files kept from earlier runs and this delta's together.
            files = {p: files[p] for p in nested_gitattributes_paths(files)[0]}
        if not files and not self._nested:
            return True  # none before, none now: the policy is the run's as it stands
        if files != self._nested and not await self._save_nested(repo, files):
            return False
        self._apply_nested(repo)
        return True

    async def _save_nested(self, repo: GhObject, files: dict[str, dict[str, Any]]) -> bool:
        try:
            await self.c.record_sync_point.update_sync_point(
                self._sync_point_key(repo.id, _LINGUIST_POINT), {"files": json.dumps(files, sort_keys=True)},
            )
        except Exception:
            self.logger.warning("Could not save the nested .gitattributes of %s", repo.full_name, exc_info=True)
            return False
        # Only after the write: memory ahead of the store would let a same-run fallback skip the save it still needs.
        self._nested = files
        return True

    async def _learn_nested(self, repo: GhObject, ref: str, seen: dict[str, str | None]) -> None:
        """After a streamed listing (judged on the stored nested rules): save what it found. A changed set is not settled, so the
        next run walks again with it."""
        before = {p: f.get("sha") for p, f in self._nested.items()}
        policy, new_only = self._policy, self._new_only  # this run goes on judging as its listing did
        refreshed = await self._refresh_nested(repo, ref, seen, whole=True)
        self._policy, self._new_only = policy, new_only
        if not refreshed:
            self._rules_settled = False
            return
        if {p: f.get("sha") for p, f in self._nested.items()} != before:
            self.logger.warning("%s: nested .gitattributes changed during a streamed listing; they apply from the next sync", repo.full_name)
            self._rules_settled = False

    async def _load_linguist_exclusions(self, repo: GhObject, sha: str) -> LinguistExclusions:
        """The repo's root ``.gitattributes`` linguist rules at ``sha``; none when absent."""
        text = await self._read_gitattributes(repo, ".gitattributes", sha)
        if text is None:
            # Absent (404) is "no rules"; any other failure leaves the policy unknown: a refusal judged on it must not be remembered.
            self._linguist_complete = False
            return LinguistExclusions()
        if not text:
            return LinguistExclusions()
        rules = parse_linguist_exclusions(text)
        if rules:
            self.logger.debug(
                "%s: %s linguist-generated/vendored rule(s) from .gitattributes", repo.full_name, len(rules.rules)
            )
        return rules

    def _exclude_patterns_usable(self, repo: GhObject) -> bool:
        """False, before anything is read or written, when an Exclude Paths entry cannot be compiled.

        Ignoring such an entry would index what the admin excluded, so the repository fails until it is fixed. An entry
        saved before the matcher was exact keeps its old meaning and is named once, as a warning.
        """
        for pattern, why in self._policy.legacy_patterns:
            self.logger.warning(
                "Exclude path %r for %s is not matched exactly as git would (%s); it keeps its old meaning. "
                "Rewrite it to apply git's rules.", pattern, repo.full_name, why,
            )
        invalid = self._policy.invalid_patterns
        if invalid:
            self.logger.error(
                "Code of %s not synced, existing records kept: Exclude path %s cannot be read. Fix or remove it.",
                repo.full_name, "; ".join(f"{pattern!r} ({why})" for pattern, why in invalid),
            )
            # What the owner reads: the same entry fails every repository, so the notice names it (once; ``note`` drops a repeat).
            self.c.run_state.note(
                "Not synced, because an Exclude Paths entry cannot be read: "
                + "; ".join(f"{pattern!r} ({why})" for pattern, why in invalid)
                + ". Fix or remove it; the records already synced are kept."
            )
        return not invalid

    def _keeps_file(self, path: str) -> bool:
        return self._policy.keeps_file(path)

    def _keeps_folder(self, path: str) -> bool:
        return self._policy.keeps_folder(path)

    def _kept_entries(
        self, entries: list[tuple[str, str, str, int | None]]
    ) -> list[tuple[str, str, str, int | None]]:
        # A path the API degraded (it holds U+FFFD, so its bytes are lost) is never created from lossy text.
        return [
            e for e in entries
            if _has_stored_form(e[0]) and (self._keeps_folder(e[0]) if e[1] == "tree" else self._keeps_file(e[0]))
        ]

    def _is_excluded_path(self, path: str) -> bool:
        """A stored record's path the rules now exclude. The store does not say
        whether it was a file or a folder, so either reading counts."""
        return not self._keeps_folder(path) or not self._keeps_file(path)

    def _drop_excluded_changes(
        self,
        deletes: dict[str, str],
        adds: dict[str, str],
        modifies: dict[str, str],
        renames: list[tuple[str, str, str]],
    ) -> tuple[dict[str, str], dict[str, str], dict[str, str], list[tuple[str, str, str]]]:
        """Filter a compare delta. A move out of an excluded tree is a fresh add;
        a move into one deletes the old record. A modified credential file's
        record is deleted: it may predate the rule that now excludes the path."""
        deletes = dict(deletes)
        deletes.update({p: "" for p in modifies if is_sensitive_path(p)})
        kept_renames: list[tuple[str, str, str]] = []
        for old_path, new_path, sha in renames:
            if not _storable(new_path) or not self._keeps_file(new_path):
                deletes[old_path] = ""  # a name with no stored form (the API degraded it) is never created, here as on a full walk
            elif not self._keeps_file(old_path):
                deletes[old_path] = ""
                adds = {**adds, new_path: sha}
            else:
                kept_renames.append((old_path, new_path, sha))
        adds = {p: sha for p, sha in adds.items() if _storable(p) and self._keeps_file(p)}
        modifies = {p: sha for p, sha in modifies.items() if _storable(p) and self._keeps_file(p)}
        return deletes, adds, modifies, kept_renames

    def _checkpoint_key(self, repo_id: int) -> str:
        return generate_record_sync_point_key(
            Connectors.GITHUB_TEAMS.value, f"{repo_id}-code-repository", ""
        )

    async def _read_checkpoint(self, repo_id: int) -> dict[str, Any] | None:
        """The checkpoint; None only when the store answers that there is none. A failed read raises."""
        return await self.c.record_sync_point.read_sync_point(self._checkpoint_key(repo_id))

    async def _get_checkpoint(self, repo_id: int) -> dict[str, Any] | None:
        try:
            return await self.c.record_sync_point.read_sync_point(self._checkpoint_key(repo_id))
        except Exception:
            return None

    async def _update_checkpoint(
        self, repo: GhObject, commit_sha: str, branch: str, *, include: tuple[str, ...] = (), clear_applying: bool = False, forget_include: bool = False,
    ) -> None:
        data: dict[str, Any] = {
            GitHubLiterals.LAST_COMMIT_SHA.value: commit_sha,
            GitHubLiterals.SYNCED_BRANCH.value: branch,
            GitHubLiterals.FULL_NAME.value: repo.full_name,
            _EXCLUDE_MEANING_KEY: EXCLUDE_MEANING_VERSION,
            # Written on every update: an incremental sync runs only when the stamp is current, so it never stamps a stale walk.
            _BUILTIN_RULES_KEY: rules_key(self._policy) if self._rules_settled else None,
        }
        # The entries this commit was listed under, which the next run compares with the saved ones; cleared once a listing ends without any.
        if include:
            data["included"] = list(include)
        elif forget_include:
            data["included"] = None
        if clear_applying:
            data["applying"] = None
            data["applying_label"] = None
        await self.c.record_sync_point.update_sync_point(self._checkpoint_key(repo.id), data)
        await self._record_synced_commit(repo, commit_sha)

    async def _record_synced_commit(self, repo: GhObject, commit_sha: str) -> None:
        await record_synced_commit(
            self.c.data_entities_processor, self.c.connector_id, f"{repo.id}-code-repository", commit_sha,
        )

    # ------------------------------------------------------------------
    # 2. Full sync: tree walk -> persist -> prune
    # ------------------------------------------------------------------

    async def _full_sync(self, repo: GhObject, head_sha: str) -> bool:
        """Full sync via a single recursive Git Tree call; falls back to a
        per-subtree walk when GitHub truncates the response."""
        git_done = await self.git.full_sync(repo, head_sha)
        if git_done is not None:
            return git_done
        c = self.c
        owner, name = repo.owner.login, repo.name
        tree_res = await c.runtime.ds_call(c.data_source.get_git_tree, owner, name, head_sha, True)
        if not tree_res.success or tree_res.data is None:
            self.logger.warning("get_git_tree failed for %s: %s", repo.full_name, tree_res.error)
            return False

        tree = tree_res.data
        if getattr(tree, "truncated", False):
            self.logger.warning(
                "Git tree truncated for %s (>%s entries or >7MB); falling back to per-subtree walk",
                repo.full_name,
                f"{GIT_TREE_TRUNCATION_ENTRY_HINT:,}",
            )
            return await self._full_sync_untruncated(repo, head_sha)

        all_entries = [
            (el.path, el.type, el.sha, getattr(el, "size", None))
            for el in (tree.tree or [])
            if el.path
        ]
        # The nested `.gitattributes` decide paths below them: read before any entry is judged.
        if not await self._refresh_nested(repo, head_sha, {p: s for p, kind, s, _ in all_entries if kind == "blob"}, whole=True):
            self._linguist_complete = False  # as a failed root read: the next run retries, nothing is remembered as refused
            self.logger.warning("Code of %s not synced, existing records kept: a nested .gitattributes could not be read", repo.full_name)
            return False
        tally = FilterTally(self._policy)
        if tally.active:
            tally.add(p for p, kind, *_ in all_entries if kind == "blob" and _has_stored_form(p))
            why = tally.refusal(repo.full_name, head_sha)
            if why is not None:
                await self._refuse(repo, head_sha, why)
                return False
        entries = self._kept_entries(all_entries)
        persisted_ok, folders, blobs = await self._persist_tree_entries(repo, entries, head_sha)
        self.logger.info(
            "Full code sync for %s: %s folder(s), %s file(s) persisted in 1 tree call "
            "(%s excluded as dependency/build/generated)",
            repo.full_name, folders, blobs, len(all_entries) - len(entries),
        )
        # A failed prune holds the checkpoint back, so the next sync walks and prunes again.
        return persisted_ok and await self._prune_deleted_paths(repo, {path for path, *_ in entries})

    async def _tree_nodes(self, repo: GhObject, head_sha: str, walk: "_Walk"):  # noqa: ANN202
        """Walk a truncated tree one node at a time and yield each node's entries (``(path, type, sha, size)``), nothing written.

        Each queued node is fetched *recursively*, so one call normally covers a whole subtree; only a node that itself comes back truncated is split
        into its immediate children and re-queued. A failed or unsplittable node sets ``walk.ok = False`` and is skipped. Folders the filters drop are
        not walked at all, which saves their tree calls on a giant repo."""
        c = self.c
        owner, name = repo.owner.login, repo.name
        # The root's recursive fetch already returned truncated — that is why this path is running — so it is seeded as pre-split.
        queue: deque[tuple[str, str, bool]] = deque([("", head_sha, True)])
        while queue:
            prefix, sha, known_truncated = queue.popleft()
            entries: list[tuple[str, str, str, int | None]] | None = None
            children: list[tuple[str, str]] = []

            if not known_truncated:
                walk.tree_calls += 1
                res = await c.runtime.ds_call(c.data_source.get_git_tree, owner, name, sha, True)
                if not res.success or res.data is None:
                    self.logger.warning(
                        "Recursive subtree fetch failed for %s at %r (sha=%s): %s", repo.full_name, prefix, sha, res.error,
                    )
                    walk.ok = False
                    continue
                if not getattr(res.data, "truncated", False):
                    entries = _git_tree_entries(prefix, res.data)

            if entries is None:
                walk.tree_calls += 1
                res = await c.runtime.ds_call(c.data_source.get_git_tree, owner, name, sha, False)
                if not res.success or res.data is None:
                    self.logger.warning(
                        "Subtree fetch failed for %s at %r (sha=%s): %s", repo.full_name, prefix, sha, res.error,
                    )
                    walk.ok = False
                    continue
                if getattr(res.data, "truncated", False):
                    # One directory with more direct children than the API will return: there is no smaller unit left to split into, so the
                    # walk is knowingly incomplete. Fail the sync so pruning is skipped and the checkpoint withheld — silently accepting it
                    # would let the next prune delete files that still exist.
                    self.logger.error(
                        "Directory %r in %s exceeds the Git Tree limit even without recursion; it cannot be split further, so this walk is "
                        "incomplete. Not pruning and not advancing the checkpoint.", prefix or "<root>", repo.full_name,
                    )
                    walk.ok = False
                    continue
                entries = _git_tree_entries(prefix, res.data)
                for p, t, sha_, _sz in entries:
                    if t != "tree":
                        continue
                    if self._keeps_folder(p):
                        children.append((p, sha_))
                    elif walk.on_skipped is not None:
                        walk.on_skipped(p)

            yield entries
            for child_path, child_sha in children:
                queue.append((child_path, child_sha, False))

    async def _full_sync_untruncated(self, repo: GhObject, head_sha: str) -> bool:
        """Subtree walk for a repo whose recursive Git Tree came back truncated, in one pass.

        Each node is persisted as the walk proceeds rather than accumulated — the streaming shape the GitLab connector uses — so a walk that dies at 90%
        keeps the 90%, and the tree is listed once (every ``git/trees`` call counts against the rate limit, and a giant tree has thousands). What the
        filters keep is counted on the way (``FilterTally``: a few counters, memory flat). A refusal (an Include path that selects nothing, or filters
        that leave no file) only has to stop the prune: nothing is removed until the end, and what was written meanwhile are files the filters keep.
        Out-of-order arrival is safe: a blob whose parent folder has not been written yet gets a placeholder parent from the data-entities
        processor, upgraded in place when the real folder record arrives.
        """
        tally = FilterTally(self._policy)
        walk = _Walk(tally.skipped_folder if tally.active else None)
        all_ok = True
        walked_paths: set[str] = set()
        folders_walked = blobs_walked = 0
        seen_nested: dict[str, str | None] = {}
        async for node in self._tree_nodes(repo, head_sha, walk):
            seen_nested.update((p, s) for p, kind, s, _ in node if kind == "blob" and p.endswith("/.gitattributes"))
            if tally.active:
                tally.add(p for p, kind, *_ in node if kind == "blob" and _has_stored_form(p))
            kept = self._kept_entries(node)
            if kept:
                ok, n_folders, n_blobs = await self._persist_tree_entries(repo, kept, head_sha)
                all_ok = ok and all_ok
                folders_walked += n_folders
                blobs_walked += n_blobs
                walked_paths.update(path for path, *_ in kept)
                self.logger.debug(
                    "Subtree walk %s: %s folder(s), %s file(s) [total %s folder(s), %s file(s)]",
                    repo.full_name, n_folders, n_blobs, folders_walked, blobs_walked,
                )
        all_ok = all_ok and walk.ok
        if walk.ok:
            await self._learn_nested(repo, head_sha, seen_nested)
        self.logger.info(
            "Full code sync for %s: %s folder(s), %s file(s) persisted in %s tree call(s)%s",
            repo.full_name, folders_walked, blobs_walked, walk.tree_calls,
            "" if all_ok else " (INCOMPLETE - checkpoint withheld)",
        )
        # Deliberately no pruning after a partial walk: anything "missing" may simply not have been walked.
        if not all_ok:
            return False
        why = tally.refusal(repo.full_name, head_sha)
        if why is not None:
            await self._refuse(repo, head_sha, why)
            return False
        return await self._prune_deleted_paths(repo, walked_paths)

    async def _persist_tree_entries(
        self, repo: GhObject, entries: list[tuple[str, str, str, int | None]],
        commit_sha: str | None = None,
    ) -> tuple[bool, int, int]:
        """Persist one batch of ``(path, type, sha, size)`` Git Tree entries.

        Folders go first, shallowest level first, so a parent is written before
        its children; blobs follow in processor-sized batches. Returns
        ``(ok, folders_persisted, blobs_persisted)`` — the caller owns the
        summary log, because the truncated path calls this once per subtree.
        """
        c = self.c
        folders = [(p, s) for p, t, s, _sz in entries if t == "tree"]
        blobs = [(p, s, sz) for p, t, s, sz in entries if t == "blob"]

        code_files_enabled = self._code_files_indexing_enabled()
        test_files_enabled = self._test_files_indexing_enabled()

        all_ok = True
        level_wise: dict[int, list[tuple[str, str]]] = {}
        for path, sha in folders:
            level_wise.setdefault(path.count("/"), []).append((path, sha))
        for _level, level_folders in sorted(level_wise.items()):
            records = [
                self._build_folder_record(repo, path, sha, code_files_enabled)
                for path, sha in level_folders
            ]
            all_ok = await self._process_records(records) and all_ok

        batch: list[Record] = []
        for path, sha, size in blobs:
            batch.append(
                self._build_code_file_record(
                    repo, path, sha, code_files_enabled, test_files_enabled, size=size,
                    commit_sha=commit_sha,
                )
            )
            if len(batch) >= c.batch_size * 4:
                all_ok = await self._process_records(batch) and all_ok
                batch = []
        if batch:
            all_ok = await self._process_records(batch) and all_ok

        return all_ok, len(folders), len(blobs)

    async def _prune_deleted_paths(self, repo: GhObject, walked_paths: set[str]) -> bool:
        """Delete code records whose path is absent from a complete tree walk;
        return False when the records could not be listed or removed.

        Full sync is the recovery path for a diverged history, a Compare Commits
        overflow, and a default-branch change — exactly the cases where the
        incremental path never sees the deletions. Without this, upserts alone
        leave those records permanently.

        Only ever called with a complete, successfully-persisted walk: the
        recursive tree reports truncation itself, and a truncated walk never gets
        here. A fraction valve used to refuse any prune above half the records,
        which left the files of a force push or a default-branch switch to a small
        branch in PipesHub for good, with the checkpoint already advanced.
        """
        external_group_id = f"{repo.id}-code-repository"
        try:
            existing = await self._list_code_records_by_path(external_group_id)
            # Listed apart so the valve below judges the walk by live records only,
            # and a trashed record sharing a live one's path cannot hide it.
            trashed = await self._list_code_records_by_path(
                external_group_id, visibility=RecordVisibility.DELETED
            )
        except Exception as e:
            log_skipped_part(self.logger, e, "Could not list code records for pruning in %s: %s", repo.full_name, e)
            return False

        stale = {p: i for p, i in existing.items() if p not in walked_paths}
        stale_trashed = {p: i for p, i in trashed.items() if p not in walked_paths}
        if not stale and not stale_trashed:
            return True
        # Records the rules now exclude (a node_modules ingested before them)
        # are deliberate removals, whatever the walk returned.
        missing = [path for path in stale if not self._is_excluded_path(path)]
        if not walked_paths and missing:
            # A complete walk that found nothing at all is the one answer not trusted
            # on its own; every other complete, untruncated tree is GitHub's
            # definite list of what exists.
            self.logger.error(
                "Refusing to prune %s code records in %s on an empty tree walk.",
                len(missing), repo.full_name,
            )
            return True
        self.logger.debug(
            "Pruning %s deleted code record(s) from %s", len(stale) + len(stale_trashed), repo.full_name
        )
        # Deepest-first so a stale folder is deleted only after its stale
        # children — the same bottom-up order _cleanup_emptied_folders uses.
        pruned = [*stale.items(), *stale_trashed.items()]
        ordered_ids = [rec_id for _, rec_id in sorted(pruned, key=lambda item: item[0].count("/"), reverse=True)]
        return await self._cascade_delete(repo, ordered_ids, set(stale_trashed.values()))

    async def _cascade_delete(self, repo: GhObject, ordered_ids: list[str], trashed_ids: set[str]) -> bool:
        """Delete records (children first) through the processor's cascade; False when any could not be removed.
        ``trashed_ids``: ids that were already in the trash, which a soft delete leaves there for the purge."""
        c = self.c
        try:
            result = await c.data_entities_processor.on_records_deleted_cascade(
                ordered_ids, c.connector_id, include_trashed_roots=True
            )
        except Exception as e:
            log_skipped_part(self.logger, e, "Failed to prune deleted code records in %s: %s", repo.full_name, e)
            return False
        # With the trash on, a record already in it stays there for the purge.
        already_trashed = set(trashed_ids) if (result or {}).get("softDeleted") else set()
        failed = [
            f.get("record_id") for f in (result or {}).get("failed_records") or []
            if f.get("record_id") not in already_trashed
        ]
        if not (result or {}).get("success", False) or failed:
            self.logger.warning(
                "Could not prune %s of %s deleted code record(s) in %s: %s",
                len(failed) or len(ordered_ids), len(ordered_ids), repo.full_name,
                failed[:20] or (result or {}).get("reason"),
            )
            return False
        return True

    async def _list_code_records_by_path(
        self, external_group_id: str, visibility: RecordVisibility = RecordVisibility.LIVE
    ) -> dict[str, str]:
        """``{repo_path: record_id}`` for every record under a code record group.

        Folders are ``FileRecord``s with no ``file_path`` attribute, so their
        path is recovered from the external id instead — keying on ``file_path``
        alone would leave pruning blind to folders.
        """
        c = self.c
        repo_id = int(external_group_id.split("-")[0])
        by_path: dict[str, str] = {}
        page_size = 500
        after_key: str | None = None
        while True:
            page = await c.data_entities_processor.get_records_in_record_group(
                connector_id=c.connector_id,
                external_group_id=external_group_id,
                limit=page_size,
                after_key=after_key,
                visibility=visibility,
            )
            if not page:
                break
            for rec in page:
                path = getattr(rec, "file_path", None) or path_from_external_id(
                    repo_id, getattr(rec, "external_record_id", None) or ""
                )
                if path:
                    by_path[path] = rec.id
            if len(page) < page_size:
                break
            after_key = page[-1].id
        return by_path

    # ------------------------------------------------------------------
    # 3. Incremental sync: compare -> classify -> reconcile -> apply
    # ------------------------------------------------------------------

    async def _incremental_sync(self, repo: GhObject, from_sha: str, to_sha: str) -> bool:
        """Compare-commits-based incremental sync, with a two-tree diff when the
        compare can't be trusted. Returns False (triggering a full-sync fallback)
        when neither gives a delta or an API call fails."""
        c = self.c
        owner, name = repo.owner.login, repo.name
        # Git first: a shallow tree-only fetch of the new commit and ``git diff-tree`` against the synced one give the
        # exact delta (gitlinks, mode-only and type changes mapped) without Compare's caps. None: the Compare path.
        git_delta = await self.git.delta(repo, from_sha, to_sha)
        if git_delta is STOPPED:
            return False  # told to stop: not a license to use Compare, and nothing is written; the checkpoint stays
        renames: list[tuple[str, str, str]] = []
        if git_delta is not None:
            deletes, adds, modifies = git_delta
            self.logger.debug("Using the git tree diff for %s", repo.full_name)
        else:
            cmp_res = await c.runtime.ds_call(c.data_source.compare_commits, owner, name, from_sha, to_sha)
            if not cmp_res.success or cmp_res.data is None:
                self.logger.warning("compare_commits failed for %s: %s", repo.full_name, cmp_res.error)
                return False

            comparison = cmp_res.data
            untrusted = self._untrusted_compare_reason(comparison)
            if untrusted:
                # Two tree calls give the exact delta between the snapshots, whatever
                # happened between them; only a truncated tree needs the full walk (SC-11).
                delta = await self._tree_delta(repo, from_sha, to_sha)
                if delta is None:
                    self.logger.warning("%s for %s and no tree diff; falling back to full sync",
                                        untrusted, repo.full_name)
                    return False
                self.logger.info("%s for %s; using the tree diff", untrusted, repo.full_name)
                deletes, adds, modifies = delta
            else:
                deletes, adds, modifies, renames = self._classify_compare_files(
                    list(getattr(comparison, "files", None) or []))
        self.logger.info(
            "Incremental code sync for %s: %s deletes, %s adds, %s modifies, %s renames (before SHA reconcile)",
            repo.full_name, len(deletes), len(adds), len(modifies), len(renames),
        )

        deletes, adds, extra_renames = await self._reconcile_sha_moves(repo, deletes, adds)
        renames = renames + extra_renames
        if git_delta is not None and _could_be_edited_renames(deletes, adds):
            # The listing holds no blobs, so git sees an exact move (the same blob, paired above) but not a move with an edit:
            # that is a delete and an add. The remaining pairs are asked of Compare, which detects renames from the content, so
            # the record keeps its id (and its links and citations) as it does on the Compare path.
            edited = await self._renames_from_compare(repo, from_sha, to_sha, deletes, adds)
            for old_path, new_path, _sha in edited:
                deletes.pop(old_path, None)
                adds.pop(new_path, None)
            renames = renames + edited
        if extra_renames:
            self.logger.debug(
                "SHA reconcile promoted %s delete+add pair(s) to rename for %s", len(extra_renames), repo.full_name
            )
        changed = {p: (sha or None) for p, sha in {**adds, **modifies}.items()}
        changed.update((new, sha or None) for _old, new, sha in renames)
        removed = set(deletes) | {old for old, _new, _sha in renames}
        if ".gitattributes" in changed or ".gitattributes" in removed:
            # The root rules may re-role files this commit did not touch: the next run walks, as for a nested edit.
            self._rules_settled = False
        if any(p.endswith("/.gitattributes") for p in [*changed, *removed]):
            before = {p: f.get("text") for p, f in self._nested.items()}
            if not await self._refresh_nested(
                repo, to_sha, changed, removed=removed, whole=False,  # the compare's blob shas: a changed one is read again
            ):
                self.logger.warning("A nested .gitattributes of %s could not be read; the changes are applied next run", repo.full_name)
                return False
            if {p: f.get("text") for p, f in self._nested.items()} != before:
                # The new rules may keep, drop or re-role files this commit did not touch: only a walk finds them, so the
                # checkpoint is not stamped current and the next run walks the tree.
                self._rules_settled = False
        deletes, adds, modifies, renames = self._drop_excluded_changes(deletes, adds, modifies, renames)

        # Order is load-bearing: deletes before upserts (file->folder swaps),
        # folder cleanup last (folder->file swaps).
        all_ok = True
        if deletes:
            await self._delete_code_files_by_paths(repo, list(deletes.keys()))
        if renames:
            all_ok = await self._apply_code_renames(repo, renames, to_sha) and all_ok
        upserts: dict[str, str] = {**adds, **modifies}
        if upserts:
            # Delta content as blob wants when the source choice says git is cheaper; the sizes it measured go on the records.
            sizes = await self.git.delta_content(repo, upserts, to_sha) if git_delta is not None else None
            if sizes is STOPPED:
                return False  # stopped between the listing and the content: the upserts are not applied
            all_ok = await self._upsert_code_files(repo, upserts, to_sha, sizes=sizes) and all_ok

        removed_paths = list(deletes.keys()) + [old for old, _new, _sha in renames]
        if removed_paths:
            await self._cleanup_emptied_folders(repo, removed_paths)

        if not all_ok:
            self.logger.warning(
                "Incremental sync for %s completed with partial failures; checkpoint not advanced", repo.full_name
            )
        return all_ok

    @staticmethod
    def _untrusted_compare_reason(comparison: GhObject) -> str | None:
        """Why a compare's files list is not the full delta; None when it is.

        Only "ahead" carries a trustworthy delta. "diverged" is a force-push;
        "behind" is a branch reset, where compare returns an EMPTY files list --
        applying it would advance the checkpoint and keep every rolled-back file.
        ("identical" can't reach here: equal SHAs short-circuit in run().)
        """
        status = getattr(comparison, "status", None)
        if status and status != "ahead":
            return f"compare_commits status={status} (force-push/branch reset)"
        files = getattr(comparison, "files", None) or []
        if len(files) >= COMPARE_COMMITS_FILES_LIMIT:
            return f"compare_commits files list capped ({len(files)})"
        total_commits = getattr(comparison, "total_commits", 0) or 0
        if total_commits >= COMPARE_COMMITS_TOTAL_LIMIT:
            return f"compare_commits total_commits={total_commits} (>={COMPARE_COMMITS_TOTAL_LIMIT})"
        return None

    async def _tree_delta(
        self, repo: GhObject, from_sha: str, to_sha: str,
    ) -> tuple[dict[str, str], dict[str, str], dict[str, str]] | None:
        """``(deletes, adds, modifies)`` as ``{path: blob sha}`` between two
        commits' recursive trees; None when either fetch fails or is truncated."""
        before = await self._blob_shas(repo, from_sha)
        after = await self._blob_shas(repo, to_sha) if before is not None else None
        if before is None or after is None:
            return None
        deletes = {p: sha for p, sha in before.items() if p not in after}
        adds = {p: sha for p, sha in after.items() if p not in before}
        modifies = {p: sha for p, sha in after.items() if p in before and before[p] != sha}
        return deletes, adds, modifies

    async def _blob_shas(self, repo: GhObject, sha: str) -> dict[str, str] | None:
        c = self.c
        res = await c.runtime.ds_call(c.data_source.get_git_tree, repo.owner.login, repo.name, sha, True)
        if not res.success or res.data is None or getattr(res.data, "truncated", False):
            return None
        return {el.path: el.sha for el in (res.data.tree or []) if el.path and el.type == "blob"}

    async def _renames_from_compare(
        self, repo: GhObject, from_sha: str, to_sha: str, deletes: dict[str, str], adds: dict[str, str]
    ) -> list[tuple[str, str, str]]:
        """The renames Compare reports between the two commits whose old path is one of ``deletes`` and whose new path is one
        of ``adds`` (a git tree diff cannot tell a move with an edit from a delete and an add). Nothing when Compare fails or
        its answer is not the full delta: the pair then stays a delete and an add, which is correct, only not id-preserving."""
        c = self.c
        try:
            res = await c.runtime.ds_call(c.data_source.compare_commits, repo.owner.login, repo.name, from_sha, to_sha)
        except Exception as exc:
            self.logger.warning("compare for renames failed for %s: %s", repo.full_name, type(exc).__name__)
            return []
        if not getattr(res, "success", False) or res.data is None or self._untrusted_compare_reason(res.data):
            return []
        renames = self._classify_compare_files(list(getattr(res.data, "files", None) or []))[3]
        return [(old, new, sha or adds[new]) for old, new, sha in renames if old in deletes and new in adds]

    def _classify_compare_files(
        self, files: list[Any]
    ) -> tuple[dict[str, str], dict[str, str], dict[str, str], list[tuple[str, str, str]]]:
        """Classify Compare Commits ``files[]`` entries.

        Returns ``(deletes, adds, modifies, renames)`` where deletes/adds/modifies
        are ``{path: sha}`` (sha is ``None``/empty for deletes) and renames are
        ``(previous_filename, filename, sha)`` tuples. ``copied`` is treated as
        an add (new independent identity).
        """
        deletes: dict[str, str] = {}
        adds: dict[str, str] = {}
        modifies: dict[str, str] = {}
        renames: list[tuple[str, str, str]] = []

        for f in files:
            status = getattr(f, "status", "")
            filename = getattr(f, "filename", None)
            previous_filename = getattr(f, "previous_filename", None)
            sha = getattr(f, "sha", "") or ""

            if status == "removed":
                if filename:
                    deletes[filename] = sha
                continue
            if status == "renamed":
                old_path = previous_filename or filename
                new_path = filename or previous_filename
                if not old_path or not new_path:
                    continue
                renames.append((old_path, new_path, sha))
                continue

            target = filename or previous_filename
            if not target:
                continue
            if status == "added" or status == "copied":
                adds[target] = sha
            else:  # "modified" | "changed"
                modifies[target] = sha

        return deletes, adds, modifies, renames

    async def _reconcile_sha_moves(
        self, repo: GhObject, deletes: dict[str, str], adds: dict[str, str]
    ) -> tuple[dict[str, str], dict[str, str], list[tuple[str, str, str]]]:
        """Promote delete+add pairs whose blob SHA matches into renames
        (squash-merge/rebase reports a rename as delete+add).

        The deleted path's "before" SHA comes from our own DB (the previously
        indexed record's ``external_revision_id`` / ``file_hash``) — Compare's
        ``removed`` entries do not reliably carry a usable SHA — while the added
        path's SHA comes directly off the compare response, so no extra API
        call is needed.
        """
        if not deletes or not adds:
            return deletes, adds, []
        c = self.c
        sha_to_new_path: dict[str, str] = {}
        for new_path, sha in adds.items():
            if sha:
                sha_to_new_path.setdefault(sha, new_path)

        extra_renames: list[tuple[str, str, str]] = []
        promoted_deletes: set[str] = set()
        promoted_adds: set[str] = set()
        for old_path in deletes:
            old_external_id = blob_external_id(repo.id, old_path)
            existing = await c.data_entities_processor.get_record_by_external_id(c.connector_id, old_external_id)
            if existing is None:
                continue
            stored_sha = getattr(existing, "external_revision_id", None) or getattr(existing, "file_hash", None)
            if not stored_sha:
                continue
            new_path = sha_to_new_path.get(stored_sha)
            if new_path is None or new_path in promoted_adds:
                continue
            extra_renames.append((old_path, new_path, stored_sha))
            promoted_deletes.add(old_path)
            promoted_adds.add(new_path)

        remaining_deletes = {p: s for p, s in deletes.items() if p not in promoted_deletes}
        remaining_adds = {p: s for p, s in adds.items() if p not in promoted_adds}
        return remaining_deletes, remaining_adds, extra_renames

    async def _delete_code_files_by_paths(self, repo: GhObject, paths: list[str]) -> None:
        c = self.c
        for path in paths:
            external_id = blob_external_id(repo.id, path)
            record = await c.data_entities_processor.get_record_by_external_id(c.connector_id, external_id)
            if record:
                await c.data_entities_processor.on_record_deleted(record.id)

    async def _apply_code_renames(self, repo: GhObject, renames: list[tuple[str, str, str]],
                                  commit_sha: str | None = None) -> bool:
        """Apply in-place renames via ``on_records_moved`` — reuses the existing
        DB vertex, so permission/parent edges survive and no reindex fires
        unless the blob SHA also changed."""
        if not renames:
            return True
        c = self.c
        new_paths = [new_p for _old, new_p, _sha in renames]
        folders_ok = await self._ensure_folder_records_for_paths(repo, new_paths)

        code_files_enabled = self._code_files_indexing_enabled()
        test_files_enabled = self._test_files_indexing_enabled()
        moves = [
            (blob_external_id(repo.id, old_path),
             self._build_code_file_record(
                 repo, new_path, new_sha, code_files_enabled, test_files_enabled,
                 commit_sha=commit_sha,
             ),
             [])
            for old_path, new_path, new_sha in renames
        ]
        try:
            moves = await self._moves_without_new_nested_only(moves)
            await c.data_entities_processor.on_records_moved(moves)
        except Exception as e:
            # Caught here (rather than left to propagate) so a rename failure
            # is reported as all_ok=False, letting `run` fall back to a full
            # sync this cycle instead of raising past the checkpoint decision.
            log_skipped_part(self.logger, e, "Failed to apply GitHub code renames for %s: %s", repo.full_name, e)
            return False
        return folders_ok

    async def _upsert_code_files(self, repo: GhObject, path_to_sha: dict[str, str],
                                 commit_sha: str | None = None, *, sizes: dict[str, int] | None = None) -> bool:
        """Upsert (add/modify) code file records for the given repo-relative paths."""
        if not path_to_sha:
            return True
        folders_ok = await self._ensure_folder_records_for_paths(repo, list(path_to_sha.keys()))
        code_files_enabled = self._code_files_indexing_enabled()
        test_files_enabled = self._test_files_indexing_enabled()
        # Exact per-file dates at sync time (~2 GraphQL queries per 100 files)
        # — the ONLY way a modified file's source_updated stays fresh: the
        # processor carries stored dates forward when the incoming record has
        # None, and the backfill's missing-only query never revisits an
        # already-dated record.
        dates = await self.timestamps.fetch_commit_dates(
            repo.owner.login, repo.name, list(path_to_sha.keys()), commit_sha or self.ref_in_run(repo),
        )
        records: list[Record] = []
        for path, sha in path_to_sha.items():
            record = self._build_code_file_record(
                repo, path, sha, code_files_enabled, test_files_enabled, commit_sha=commit_sha,
                size=(sizes or {}).get(path),
            )
            created_ms, updated_ms = dates.get(path, (None, None))
            if created_ms is not None or updated_ms is not None:
                record.source_created_at = created_ms
                record.source_updated_at = updated_ms
            records.append(record)
        return await self._process_records(records) and folders_ok

    # ------------------------------------------------------------------
    # 4. Folder lifecycle
    # ------------------------------------------------------------------

    async def _ensure_folder_records_for_paths(self, repo: GhObject, file_paths: list[str]) -> bool:
        """Create missing folder records for the parent-directory chain of changed files.

        No API call is needed: a file existing at ``a/b/c.py`` implies ``a`` and
        ``a/b`` exist in the tree, so folder records can be synthesised purely
        from the path string. Only the DB existence check requires a lookup.
        """
        c = self.c
        prefixes: set[str] = set()
        for path in file_paths:
            parts = path.split("/")
            for i in range(1, len(parts)):
                prefixes.add("/".join(parts[:i]))
        if not prefixes:
            return True

        code_files_enabled = self._code_files_indexing_enabled()
        records: list[Record] = []
        for prefix in sorted(prefixes, key=lambda p: p.count("/")):
            external_id = tree_external_id(repo.id, prefix)
            existing = await c.data_entities_processor.get_record_by_external_id(c.connector_id, external_id)
            # One emptied earlier is in the trash (_cleanup_emptied_folders); it holds a file again, so it comes back.
            if existing and not in_connector_trash(existing):
                continue
            records.append(self._build_folder_record(repo, prefix, sha=None, code_files_enabled=code_files_enabled))

        if records:
            return await self._process_records(records)
        return True

    async def _cleanup_emptied_folders(self, repo: GhObject, removed_paths: list[str]) -> None:
        """Delete folder records that became empty after deletes/renames (bottom-up)."""
        c = self.c
        candidate_dirs: set[str] = set()
        for path in removed_paths:
            parts = path.split("/")
            for i in range(1, len(parts)):
                candidate_dirs.add("/".join(parts[:i]))
        if not candidate_dirs:
            return

        deleted_count = 0
        for dir_path in sorted(candidate_dirs, key=lambda p: p.count("/"), reverse=True):
            external_id = tree_external_id(repo.id, dir_path)
            folder = await c.data_entities_processor.get_record_by_external_id(c.connector_id, external_id)
            if folder is None:
                continue
            children = await c.data_entities_processor.get_records_by_parent(c.connector_id, external_id)
            if children:
                continue
            await c.data_entities_processor.on_record_deleted(folder.id)
            deleted_count += 1
        if deleted_count:
            self.logger.debug("Folder cleanup removed %s emptied folder record(s) for %s", deleted_count, repo.full_name)

    # ------------------------------------------------------------------
    # 5. Record builders + persistence
    # ------------------------------------------------------------------

    def _build_folder_record(
        self, repo: GhObject, path: str, sha: str | None, code_files_enabled: bool
    ) -> FileRecord:
        """A folder record, stamped with the same indexing flag as the code files
        it contains — folders hold no content, so publishing indexing events for
        them when files are AUTO_INDEX_OFF would be pure waste."""
        c = self.c
        name = path.rsplit("/", 1)[-1]
        parent_path = path.rpartition("/")[0] if "/" in path else None
        external_id = tree_external_id(repo.id, path)
        parent_external_id = tree_external_id(repo.id, parent_path) if parent_path else None
        weburl = page_url(repo.html_url, "tree", self.ref_in_run(repo), path)
        record = FileRecord(
            id=str(uuid.uuid4()), org_id=c.data_entities_processor.org_id, record_name=name,
            record_type=RecordType.FILE.value, connector_name=c.connector_name, connector_id=c.connector_id,
            external_record_id=external_id, version=0, origin=OriginTypes.CONNECTOR.value,
            record_group_type=RecordGroupType.PROJECT.value,
            external_record_group_id=f"{repo.id}-code-repository",
            mime_type=MimeTypes.FOLDER.value, external_revision_id=str(sha) if sha else "",
            preview_renderable=False, parent_external_record_id=parent_external_id,
            parent_record_type=(RecordType.FILE if parent_external_id else None),
            is_file=False, inherit_permissions=True, weburl=weburl,
        )
        if not code_files_enabled:
            record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
        return record

    def _build_code_file_record(
        self,
        repo: GhObject,
        path: str,
        sha: str | None,
        code_files_enabled: bool,
        test_files_enabled: bool,  # noqa: FBT001 - callers pass it positionally, like code_files_enabled
        size: int | None = None,
        commit_sha: str | None = None,
    ) -> CodeFileRecord:
        """A code file record. Every file gets one — oversized files (size only
        known on the full-sync path; Compare Commits carries no blob size) keep
        theirs with content indexing switched off and a reason, so the file
        stays visible and name-searchable instead of silently not existing.
        The incremental path is covered by the 413 guard in
        ``fetch_code_file_content``."""
        c = self.c
        name = path.rsplit("/", 1)[-1]
        extension = name.rsplit(".", 1)[-1] if "." in name else ""
        mime_type = get_mime_type_for_extension(extension, fallback=MimeTypes.PLAIN_TEXT.value)
        external_id = blob_external_id(repo.id, path)
        parent_path = path.rpartition("/")[0] if "/" in path else None
        parent_external_id = tree_external_id(repo.id, parent_path) if parent_path else None
        file_role = self._policy.role(path, name)
        record = CodeFileRecord(
            id=str(uuid.uuid4()), org_id=c.data_entities_processor.org_id, record_name=name,
            record_type=RecordType.CODE_FILE.value, connector_name=c.connector_name, connector_id=c.connector_id,
            external_record_id=external_id, version=0, origin=OriginTypes.CONNECTOR.value,
            record_group_type=RecordGroupType.PROJECT.value,
            external_record_group_id=f"{repo.id}-code-repository",
            mime_type=mime_type, external_revision_id=str(sha) if sha else "",
            # None, not "", for extensionless names (LICENSE, Dockerfile).
            extension=extension.lower() or None,
            preview_renderable=extension.lower() in PREVIEW_RENDERABLE_EXTENSIONS if extension else True,
            file_path=path, file_hash=sha, file_role=file_role.value,
            size_in_bytes=size,
            language=detect_language(name),
            inherit_permissions=True, parent_external_record_id=parent_external_id,
            parent_record_type=(RecordType.FILE if parent_external_id else None),
            # Pinned to the commit the file was synced at: a citation keeps
            # pointing at the lines it quoted after the branch moves (P-8, A-12).
            weburl=page_url(repo.html_url, "blob", commit_sha or self.ref_in_run(repo), path),
            commit_sha=commit_sha,
        )
        # The save re-indexes a file whose generated outcome changed.
        record._generated_ok = self._policy.generated_ok  # pyright: ignore[reportPrivateUsage]
        if not code_files_enabled:
            record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
        elif (
            file_role is FileRole.TEST or (file_role is FileRole.GENERATED and is_test_location(path, name))
        ) and not test_files_enabled:
            record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
        if size is not None and size > CODE_FILE_MAX_SIZE_BYTES:
            record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
            record.reason = too_large_reason(size)
        return record

    async def _process_records(self, records: list[Record]) -> bool:
        """Persist a batch via the data-entities processor (which owns
        new-vs-update, versioning, and reindex decisions); returns False on
        failure so callers can withhold checkpoint advancement instead of
        silently losing the batch."""
        if not records:
            return True
        try:
            records = await self._without_new_nested_only(records)
            await self.c.data_entities_processor.on_new_records([(r, []) for r in records])
            return True
        except Exception as e:
            log_skipped_part(self.logger, e, "Error persisting GitHub code repo records: %s", e)
            return False

    async def _without_new_nested_only(self, records: list[Record]) -> list[Record]:
        """Drop the code files only a nested `.gitattributes` refuses (switch off, OQ-12 interim (b)) that have no record yet: a
        stored one is kept and updated, as before nested rules were read. A failed lookup raises (the batch is not written)."""
        if self._new_only is None:
            return records
        held = {
            r.external_record_id for r in records
            if isinstance(r, CodeFileRecord) and r.file_path and not self._new_only.keeps_file(r.file_path)
        }
        if not held:
            return records
        stored = await self.c.data_entities_processor.get_records_by_external_ids(self.c.connector_id, sorted(held))
        return [r for r in records if r.external_record_id not in held or r.external_record_id in stored]

    async def _moves_without_new_nested_only(self, moves: list[tuple[str, Record, list]]) -> list[tuple[str, Record, list]]:
        """``_without_new_nested_only`` for renames: a move whose source has no record is an add, so one to a path only a nested
        `.gitattributes` refuses is dropped; a stored record still moves."""
        if self._new_only is None:
            return moves
        held = {
            old for old, r, _ in moves
            if isinstance(r, CodeFileRecord) and r.file_path and not self._new_only.keeps_file(r.file_path)
        }
        if not held:
            return moves
        stored = await self.c.data_entities_processor.get_records_by_external_ids(self.c.connector_id, sorted(held))
        return [m for m in moves if m[0] not in held or m[0] in stored]

    def _code_files_indexing_enabled(self) -> bool:
        return code_indexing_flags(self.c.indexing_filters)[0]

    def _test_files_indexing_enabled(self) -> bool:
        return code_indexing_flags(self.c.indexing_filters)[1]

    # ------------------------------------------------------------------
    # 6. Content streaming (index time)
    # ------------------------------------------------------------------

    async def fetch_code_file_content(self, record: CodeFileRecord) -> bytes:
        """Fetch raw code file content at stream time (no blocks — raw bytes)."""
        c = self.c
        external_group_id = getattr(record, "external_record_group_id", None)
        if not external_group_id:
            raise HTTPException(
                HttpStatusCode.BAD_REQUEST.value,
                f"Repository id not found on record {record.id}",
            )
        repo_id = int(external_group_id.split("-")[0])
        file_path = record.file_path
        if not file_path:
            raise HTTPException(
                HttpStatusCode.BAD_REQUEST.value,
                f"Cannot resolve repo path for record {record.id}",
            )

        repo_res = await c.runtime.get_repo_by_id(repo_id)
        if not repo_res.success or not repo_res.data:
            raise_for_stream_fetch(
                success=repo_res.success,
                has_payload=bool(repo_res.data),
                connector=c.display_name,
                status=repo_res.status_code,
                retry_after=repo_res.retry_after_seconds,
                message=repo_res.error,
            )
        repo = repo_res.data

        # A full sync records each blob's size, so its file is one Git Blob call
        # by sha. The Contents API costs the same call plus a second for files
        # over 1 MB; it stays for incremental records, whose size is unknown and
        # whose content must not be downloaded before the size guard below.
        size = getattr(record, "size_in_bytes", None)
        if record.file_hash and size is not None and size > CODE_FILE_MAX_SIZE_BYTES:
            raise _oversized(size)
        if record.file_hash:
            # The blob fetched at sync time, hashed against its sha. A miss (a chunk the sync sent to REST, an eviction)
            # is fetched from git by its sha, which costs no REST quota; only when git cannot serve it does the per-file
            # REST path below run.
            cached = await self._read_from_git(repo_id, record.file_hash)
            if cached is None and await self.git.fetch_blobs(repo, {record.file_hash: [file_path]}):
                cached = await self._read_from_git(repo_id, record.file_hash)
            if cached is not None:
                return cached
        if record.file_hash and size is not None:
            if size > CODE_FILE_MAX_SIZE_BYTES:
                raise _oversized(size)
            if size == 0:
                return b""
            content = await self._fetch_blob_by_sha(repo, record, file_path)
            if content is not None:
                return content

        # At the commit the record was synced at, not the moving branch head:
        # the content indexed is the content the record describes (P-8).
        try:
            ref = getattr(record, "commit_sha", None) or await self.ref_of(repo)
        except PinError as why:
            # A pinned repository never falls back to the moving branch.
            raise HTTPException(HttpStatusCode.SERVICE_UNAVAILABLE.value, f"Cannot resolve the pin of {repo.full_name}: {why}") from why
        content_res = await c.runtime.ds_call(
            c.data_source.get_file_contents, repo.owner.login, repo.name, file_path, ref,
        )
        if content_res.status_code == HttpStatusCode.NOT_FOUND.value:
            # The lookup may be remembered from before the default branch was
            # renamed; the old ref 404s and the record would fail for good.
            # Ask again, and retry once only if the answer changed. A 404 on
            # the current branch is a file that is really gone.
            await c.runtime.forget_repo_lookup(repo_id)
            fresh_res = await c.runtime.get_repo_by_id(repo_id)
            if not fresh_res.success or not fresh_res.data:
                # A failed lookup (rate limit, auth, 5xx) proves nothing about
                # the file. Report it, so indexing can retry, not the 404.
                raise_for_stream_fetch(
                    success=fresh_res.success,
                    has_payload=bool(fresh_res.data),
                    connector=c.display_name,
                    status=fresh_res.status_code,
                    retry_after=fresh_res.retry_after_seconds,
                    message=fresh_res.error,
                )
            fresh = fresh_res.data
            if (fresh.owner.login, fresh.name, self.branch_for(fresh)) != (
                repo.owner.login, repo.name, self.branch_for(repo),
            ):
                repo = fresh
                # The record's own commit when it has one (a renamed repository serves it too); otherwise the ref of the
                # repository as it is now. Never the moving branch of a pinned repository (ref_of refuses that).
                try:
                    retry_ref = getattr(record, "commit_sha", None) or await self.ref_of(repo)
                except PinError as why:
                    raise HTTPException(HttpStatusCode.SERVICE_UNAVAILABLE.value, f"Cannot resolve the pin of {repo.full_name}: {why}") from why
                content_res = await c.runtime.ds_call(
                    c.data_source.get_file_contents, repo.owner.login, repo.name, file_path, retry_ref,
                )
        if not content_res.success or content_res.data is None:
            raise_for_stream_fetch(
                success=content_res.success,
                has_payload=content_res.data is not None,
                connector=c.display_name,
                status=content_res.status_code,
                retry_after=content_res.retry_after_seconds,
                message=content_res.error,
            )
        content_file = content_res.data
        # Incrementally-added/modified files bypass the full-sync size stamp
        # (Compare Commits entries carry no blob size), so this is the only
        # remaining checkpoint before an oversized file's content would be
        # indexed.
        blob_size = getattr(content_file, "size", None)
        if blob_size is not None and blob_size > CODE_FILE_MAX_SIZE_BYTES:
            raise _oversized(blob_size)
        try:
            decoded = content_file.decoded_content
            if decoded:
                return decoded
        except Exception as e:
            self.logger.warning(
                "Could not decode Contents API payload for %s in %s: %s", file_path, repo.full_name, e,
            )

        raw = getattr(content_file, "content", None)
        if raw:
            return base64.b64decode(raw)

        # The Contents API returns empty content for blobs over 1 MB while the
        # guard above admits up to CODE_FILE_MAX_SIZE_BYTES, so an incremental
        # 1-5 MB file lands here. The Git Data API serves it by sha.
        if blob_size:
            if not record.file_hash:
                raise not_downloadable(
                    f"Contents API returned no content for {file_path!r} ({blob_size} bytes) in "
                    f"{repo.full_name} and the record carries no blob sha to fall back on",
                    connector=c.display_name,
                )
            content = await self._fetch_blob_by_sha(repo, record, file_path)
            if content is None:
                raise_for_stream_fetch(
                    success=False, has_payload=False, connector=c.display_name,
                    status=HttpStatusCode.NOT_FOUND.value,
                )
            return content
        return b""

    async def _read_from_git(self, repo_id: int, sha: str) -> bytes | None:
        try:
            return await self.git.read_blob(repo_id, sha, max_bytes=CODE_FILE_MAX_SIZE_BYTES)
        except BlobTooLarge as large:  # refused from its header: a 100 MiB blob is never read into memory to be refused
            raise _oversized(large.size) from None

    async def _fetch_blob_by_sha(
        self, repo: Any, record: CodeFileRecord, file_path: str,
    ) -> bytes | None:
        """The record's blob, or None on a 404: a force-push GitHub has since
        garbage-collected, or a repository renamed under the cached lookup."""
        c = self.c
        blob_sha = record.file_hash
        blob_res = await c.runtime.ds_call(c.data_source.get_git_blob, repo.owner.login, repo.name, blob_sha)
        if blob_res.status_code == HttpStatusCode.NOT_FOUND.value:
            return None
        if not blob_res.success or blob_res.data is None:
            raise_for_stream_fetch(
                success=blob_res.success,
                has_payload=blob_res.data is not None,
                connector=c.display_name,
                status=blob_res.status_code,
                retry_after=blob_res.retry_after_seconds,
                message=blob_res.error,
            )
        blob_size = getattr(blob_res.data, "size", None)
        if blob_size is not None and blob_size > CODE_FILE_MAX_SIZE_BYTES:
            raise _oversized(blob_size)
        blob_content = getattr(blob_res.data, "content", None)
        if not blob_content:
            raise not_downloadable(
                f"Blob {blob_sha} for {file_path!r} in {repo.full_name} returned no content",
                connector=c.display_name,
            )
        if getattr(blob_res.data, "encoding", "base64") != "base64":
            return blob_content.encode(GitHubLiterals.UTF_8.value)
        return base64.b64decode(blob_content)
