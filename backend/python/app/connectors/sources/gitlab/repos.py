"""
Repository synchronisation for the GitLab connector.

Responsibilities:
- ``_sync_repo_main``: dispatch between full and incremental sync, manage checkpoints.
- ``_sync_repo_full``: GraphQL-paginated full sync of folders and code blobs.
- ``_sync_repo_incremental``: compare-commits-based incremental sync.
- Blob SHA reconciliation (promote delete+add pairs to renames).
- In-place code file rename handling.
- Folder record creation and cleanup.
- Code file content streaming (``_fetch_code_file_content``).
- Timestamp backfill background task.
"""

from __future__ import annotations

import asyncio
import base64
import bisect
import contextlib
import hashlib
import itertools
import json
import math
import mimetypes
import os
import re
import time
import uuid
from collections.abc import AsyncGenerator
from dataclasses import replace
from datetime import datetime, timezone
from enum import Enum
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple
from urllib.parse import unquote

from fastapi import HTTPException

from app.config import file_types
from app.config.constants.arangodb import (
    SUPPORTED_CODE_FILE_EXTENSIONS,
    CollectionNames,
    MimeTypes,
    OriginTypes,
    ProgressStatus,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.connector.stream_purpose import is_streaming_for_indexing
from app.connectors.core.base.content_cache.content_fetch import BlobTooLarge
from app.connectors.core.base.error.stream_errors import (
    map_source_status,
    mark_connector_paused,
    raise_for_stream_fetch,
)
from app.connectors.core.code_file_limits import (
    CODE_FILE_MAX_SIZE_BYTES,
    oversized_file,
    too_large_reason,
)
from app.connectors.core.registry.code_indexing_flags import (
    code_branch,
    code_exclude_globs,
    code_indexing_flags,
    generated_files_enabled,
)
from app.connectors.core.registry.code_repo_entries import (
    code_include_for,
    code_pin_for,
    stored_entry_problem,
)
from app.connectors.core.registry.filters import SyncFilterKey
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
    EXCLUDE_MEANING_VERSION,
    PathPolicy,
    exclude_meaning_stale,
    rules_key,
)
from app.services.graph_db.common.record_visibility import (
    in_connector_trash,
    is_live_record,
)
from app.utils.error_class import log_skipped_part
from app.utils.user_errors import unsupported_file_type

from .code_scheme import (
    FIELD_WALKED_NESTED,
    FIELD_WALKED_RULES,
    current_folder_policy,
    folder_policy_current,
    read_code_scheme,
    write_code_scheme,
)
from .constants import (
    _GITLAB_BACKFILL_CONCURRENCY,
    _GITLAB_RATE_LIMIT_WINDOW_MAX_SECONDS,
    _GITLAB_TREE_PAGE_MAX_ATTEMPTS,
    _GITLAB_TREE_PAGE_RETRY_BACKOFF_SECONDS,
    GITLAB_COMPARE_DIFF_LIMIT,
    PREVIEW_RENDERABLE_EXTENSIONS,
)
from .git_content import (
    FIELD_TIP,
    FIELD_TIP_DIGEST,
    LIMIT,
    ContentRequest,
    GitContent,
    Holder,
    clear_tip,
    filter_digest,
    usable_tip,
)
from .git_dates import FALLBACK_PAGE_CAP, GitLabDates
from .git_destination import GitDestinationRefused
from .git_sync import (
    EMPTY_BLOB,
    GITATTRIBUTES,
    PAGE_SIZE,
    STAMP_VERSION,
    GitApi,
    GitDefer,
    GitLabGit,
    GitListing,
    GitReady,
    GitSession,
    GlEntry,
    encoded_ids,
    escape_path,
    map_raw_diff,
    new_nonce,
    pair_moves,
    resolve_names,
    stamp_valid,
    unresolved_keep_ids,
    verdict_for,
)
from .models import GitlabLiterals, RecordUpdate
from .pins import PinError, PinResolver, Target
from .runtime import is_rate_limited
from .walk_state import (
    SOURCE_API,
    SOURCE_GIT,
    WalkLimits,
    WalkPlan,
    WalkState,
    clear_walk,
    may_continue,
    policy_fingerprint,
    read_walk,
    save_walk,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.connectors.core.base.content_cache.types import RepoKey
    from app.connectors.sources.gitlab.connector import GitLabConnector


# Records read or deleted per store call when a change set is applied (a 10,000-file push is 20 calls, not 10,000).
_DELTA_CHUNK = 500

# Rules alone, before a project's .gitattributes and filters are loaded.
_BUILT_IN_POLICY = PathPolicy()

# Code record ids are built from GitLab's raw ``path`` (2); an older build keyed walked
# records by GitLab's percent-encoded ``webPath``. The stamp "2:<sha>:<path>" says the
# project's ids were checked at that checkpoint; an older build's checkpoint write moves the
# sha or path, so a rollback and roll-forward checks again. A string: Neo4j stores no maps.
CODE_ID_SCHEME = 2
# A project whose encoded ids could not be moved tries the moving walk at most once a day.
_ID_SCHEME_RETRY_MS = 24 * 3600 * 1000
_SIZE_TTL_S = 6 * 3600
# What the date backfill reads of a record: its id, the path it was stored under and the two dates.
_DATE_FIELDS = [
    "_key", "externalRecordId", "recordName", "webUrl", "isDeleted", "sourceCreatedAtTimestamp", "sourceLastModifiedTimestamp",
]
_SHA_40 = re.compile(r"[0-9a-f]{40}")


class LinguistRead(NamedTuple):
    """What reading a project's root ``.gitattributes`` came to: no file (``absent``, which means no rules),
    its rules, or a read that failed (``failed``: the rules are not known, so nothing may be judged by them)."""

    state: Literal["absent", "rules", "failed"]
    rules: LinguistExclusions = LinguistExclusions()
    # The root's rules with the nested `.gitattributes` after them; None when there are none (the API path reads the root only).
    nested: LinguistExclusions | None = None


PENDING_STATUSES: Final = frozenset({"NOT_STARTED", "QUEUED", "IN_PROGRESS", "PAUSED"})
KEEP_SETTLED_PACKS: Final = 8  # at most this many indexed packs of blobs still current stay in content.git as delta bases for the next incremental
SETTLED_DISK_FACTOR: Final = 1.5  # ... and together with the packs still queued they stay within this many times the largest pack (about the head)


class ContentDeferred(Exception):
    """The content step met a git rate limit: this project's code waits for the next run (nothing was written)."""

    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


class BlobFact(NamedTuple):
    """What the content step learned of one blob id: its size, or that it is over the download limit."""

    size: int | None = None
    over: bool = False


def _entry_key(item: Any) -> str:  # noqa: ANN401
    """An entry's place in git's tree order: its path, and a ``/`` after a folder (so ``a.b`` < ``a`` < ``a/x``)."""
    return f"{item.path}/" if item.kind == "tree" else str(item.path)


def _git_resume_offset(listing: GitListing, resume: WalkState, *, moved: bool) -> int | None:
    """Where a continued git walk goes on: the index of the first entry after the cursor in the listing of today's head. ``moved``:
    the head is not the walk's commit and the part before the cursor was brought to it, so the cursor may be a path that is gone.
    Otherwise the cursor must be an entry of the listing and the page count must fit it (a saved position that lies would skip
    files); ``None`` starts the walk again."""
    keys = [_entry_key(i) for i in listing.items]
    if moved:
        # git orders by bytes and the keys are text: a name that is not valid UTF-8 can sort elsewhere, and a search would skip files.
        if any(a > b for a, b in itertools.pairwise(keys)):
            return None
        return bisect.bisect_right(keys, resume.cursor)
    try:
        start = keys.index(resume.cursor) + 1
    except ValueError:
        return None
    if resume.page != -(-start // PAGE_SIZE) or start >= len(keys):
        return None
    return start


class WalkOutcome(Enum):
    COMPLETE = "complete"
    FAILED = "failed"
    FAILED_NOTED = "failed_noted"  # the walk noted why itself
    CUT = "cut"  # stopped at a page boundary by the run's time or call share; the position is saved and the walk noted it
    RESTART = "restart"  # the saved position could not be used (nothing was written); the caller walks from the first page


def _nested_digest(rules: LinguistExclusions | None) -> str:
    """The rules a git listing read with nested `.gitattributes` (the root's first), as a short digest; "" with none."""
    found = getattr(rules, "rules", None) or ()
    if not found:
        return ""
    text = "\n".join(f"{getattr(regex, 'pattern', regex)}:{sorted(attrs)}" for regex, attrs in found)
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()[:16]


class ReposSync:
    """Handles repository (code-file) synchronisation for ``GitLabConnector``."""

    def __init__(self, connector: "GitLabConnector") -> None:
        self.c = connector
        self.logger = connector.logger
        self._dates: GitLabDates | None = None
        self._sizes: dict[int, tuple[float, int | None]] = {}
        # Per project, loaded at the start of each run.
        self._policy = _BUILT_IN_POLICY
        # Switch off: the policy with the nested rules, which only holds back new code records (OQ-12 interim (b)).
        self._new_only: PathPolicy | None = None
        # Projects whose last complete walk was under other built-in rules (``walkedRules``): their next checkpoint write,
        # which follows a complete walk, stamps the current key.
        self._rules_stale: set[int] = set()
        # The nested-rules digest each project's git listing read this run, written with the walk stamp.
        self._nested_now: dict[int, str] = {}
        # False while a project's .gitattributes could not be read: its folders are then kept as stored.
        self._rules_known = True
        # What each project syncs this run (its pin's commit or its branch's head), and the include specs and the ref its links name.
        self._targets: dict[int, Target] = {}
        self._project_paths: dict[int, str] = {}
        self._run_include: tuple[str, ...] = ()
        self._run_link_ref: str | None = None
        self.pins = PinResolver(connector)
        # Lists and diffs a repository with git; the API path below is its fallback.
        self.git = GitLabGit(self)
        self._git_off_pending: dict[int, str] = {}  # project -> the cause git is unusable for, recorded once the API path has worked
        # The contents of code files through git (a size-filtered fetch per project at sync, batched fetches at index time).
        self.content = GitContent(self.git)
        # What this run's content step learned, by blob id; records built in the run store it. Per run of one project.
        self._facts: dict[str, BlobFact] = {}
        # Per project: (commit, blobs in its tree, filter digest) of a finished content step, written as the tip once the checkpoint is.
        self._content_done: dict[int, tuple[str, int, str]] = {}
        self._totals: dict[int, int] = {}
        self._fact_shas: dict[int, set[str]] = {}
        self._backfill_due: set[int] = set()
        self._evidence: dict[int, frozenset[str]] = {}  # the blobs a no-tip fetch sent: every other blob of that head is over the limit
        self._unsized: dict[int, int] = {}  # records queued this run with no size and no marker: each is read raw at index time

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------

    async def _load_linguist_exclusions(self, project_id: int, sha: str) -> LinguistRead:
        """The project's root ``.gitattributes`` linguist rules at ``sha`` (P-7), and whether they could be read.

        A file GitLab says is not there, or an empty one, is ``absent``: no rules. Any other answer that gives no
        file (an error, a timeout, a body that cannot be decoded) is ``failed``. The sync itself goes on without
        rules in both cases, as before; only a decision that removes records waits on ``failed``."""
        c = self.c
        try:
            res = await c.runtime.ds_call(
                c.data_source.get_file_content, project_id=project_id, file_path=".gitattributes", ref=sha,
            )
        except Exception as e:
            self.logger.warning("Could not read .gitattributes for project %s: %s", project_id, e)
            return LinguistRead("failed")
        if not res.success:
            # Only "the file is not there" is absence; "Commit Not Found" and "Project Not Found" are 404s too.
            if getattr(res, "status_code", None) == HttpStatusCode.NOT_FOUND.value and "file not found" in str(
                getattr(res, "error", "") or ""
            ).lower():
                return LinguistRead("absent")
            self.logger.warning("Could not read .gitattributes for project %s: %s", project_id, getattr(res, "error", None))
            return LinguistRead("failed")
        content = getattr(res.data, "content", None) if res.data is not None else None
        if not content:
            return LinguistRead("absent")
        try:
            text = base64.b64decode(content).decode("utf-8", errors="replace")
        except (ValueError, TypeError):
            return LinguistRead("failed")
        return LinguistRead("rules", parse_linguist_exclusions(text))

    def _link_ref(self) -> str:
        """The ref links and listings name: the pinned revision of the project being synced, else the admin's branch, else HEAD."""
        return self._run_link_ref or code_branch(self.c.sync_filters) or "HEAD"

    def forget_targets(self) -> None:
        """The saved pins apply from the next run: no earlier run's target may answer a read before each project runs."""
        self._targets.clear()
        self._run_include = ()
        self._run_link_ref = None

    def ref_for_reads(self, project_id: int, project_path: str) -> str | None:
        """The ref to read a project's history at outside its run (the timestamp backfill), or None when it must not be read.

        A pinned project is read at the commit its run synced, never at the moving branch; a pin that was not resolved this run reads nothing."""
        target = self._targets.get(project_id)
        if target is not None:
            return target.sha if target.pinned else self._link_ref_for_branch()
        if code_pin_for(self.c.sync_filters, project_id, project_path, nested=True) is not None or stored_entry_problem(
            self.c.sync_filters, project_id, project_path, only=SyncFilterKey.PINNED_REVISIONS, nested=True,
        ):
            return None
        return self._link_ref_for_branch()

    def _link_ref_for_branch(self) -> str:
        return code_branch(self.c.sync_filters) or "HEAD"

    def _pin_check_key(self, project_id: int) -> str:
        from app.config.constants.arangodb import Connectors
        from app.connectors.core.base.sync_point.sync_point import (
            generate_record_sync_point_key,
        )
        return generate_record_sync_point_key(Connectors.GITLAB.value, f"{project_id}-pin-check", "")

    async def _pinned_target(self, project_id: int, project_path: str, default_branch: str | None, entry: Any) -> Target | None:  # noqa: ANN401
        """Resolve a project's pin; None (nothing read or written, records kept, the run incomplete) when it cannot be applied."""
        c = self.c
        key = self._pin_check_key(project_id)
        try:
            verified = await c.record_sync_point.read_sync_point(key)
        except Exception:
            verified = None
        try:
            target = await self.pins.resolve(project_id, project_path, default_branch, entry, verified=verified)
        except PinError as why:
            log_skipped_part(self.logger, why, "Pin %r of %s not applied, existing records kept: %s", entry.revision, project_path, why)
            c.note_sync_problem(f"code of project {project_path}: pin {entry.revision!r} not applied ({why}); existing records kept")
            # The proof of an earlier run is no longer one (the commit may have been force-pushed off its ref).
            try:
                await c.record_sync_point.delete_sync_point(key)
            except Exception:
                self.logger.warning("Could not clear the pin proof of %s; overwriting it", project_path, exc_info=True)
                with contextlib.suppress(Exception):
                    await c.record_sync_point.update_sync_point(key, {"sha": "", "ref": "", "tip": ""})
            return None
        if target.ref_tip is not None and (
            (verified or {}).get("tip") != target.ref_tip
            or (verified or {}).get("sha") != target.sha
            or (verified or {}).get("ref") != target.ref
        ):
            await c.record_sync_point.update_sync_point(key, {"sha": target.sha, "ref": target.ref, "tip": target.ref_tip})
        return target

    async def _mark_applying(self, project_id: int) -> bool:
        """A difference sync leaves records of two commits behind one checkpoint until it ends: the marker says so, and the checkpoint
        write that ends it clears it. False when the marker could not be written (the caller then stops: nothing is half-applied unmarked)."""
        try:
            await self.c.record_sync_point.update_sync_point(_code_sync_point_key(project_id), {"applying": True})
        except Exception as e:
            self.logger.error("Could not mark the code sync of project %s as applying: %s", project_id, e)
            return False
        return True

    async def run(
        self, project_id: int, project_path: str, default_branch: str | None
    ) -> None:
        """Sync one project's code (see ``_run_project``); what the content step learned lives only as long as the run."""
        try:
            await self._run_project(project_id, project_path, default_branch)
        finally:
            for sha in self._fact_shas.pop(project_id, ()):
                self._facts.pop(sha, None)
            self._content_done.pop(project_id, None)
            self._backfill_due.discard(project_id)
            self._evidence.pop(project_id, None)
            self._unsized.pop(project_id, None)
            with contextlib.suppress(Exception):
                await self.git.close_servers()

    async def _run_project(self, project_id: int, project_path: str, default_branch: str | None) -> None:
        """One project's code: the listing opened for it (and the lease on its copy) is given back when the project is done."""
        try:
            await self._run_project_leased(project_id, project_path, default_branch)
        finally:
            self.git.release_held(self.git.key_of(project_id))

    async def _run_project_leased(
        self, project_id: int, project_path: str, default_branch: str | None
    ) -> None:
        """Sync code repository using incremental compare when a checkpoint exists,
        falling back to a full sync when the compare fails."""
        c = self.c
        # An unreadable Exclude entry stops the project before anything is read, not just before anything is written.
        generated_ok = generated_files_enabled(c.indexing_filters)
        self._policy = PathPolicy(exclude_globs=code_exclude_globs(c.sync_filters), generated_ok=generated_ok)
        self._new_only = None
        # Both are judged again below; a cut walk's leftovers must not let an API run (which reads no nested rules) stamp them.
        self._rules_stale.discard(project_id)
        self._nested_now.pop(project_id, None)
        for pattern, why in self._policy.legacy_patterns:
            self.logger.warning(
                "Exclude path %r for project %s is not matched exactly as git would (%s); it keeps its old meaning.",
                pattern, project_path, why,
            )
        if self._policy.invalid_patterns:
            # Ignoring an entry the admin wrote would index what was excluded: nothing is read or written until it is fixed.
            c.note_sync_problem(
                f"code of project {project_path}: Exclude path "
                + "; ".join(f"{pattern!r} ({why})" for pattern, why in self._policy.invalid_patterns)
                + " cannot be read; existing records kept"
            )
            await self._keep_stored_code(project_id, project_path)
            return
        self._targets.pop(project_id, None)
        self._project_paths[project_id] = project_path
        self._run_link_ref = None
        self._run_include = ()
        broken = stored_entry_problem(c.sync_filters, project_id, project_path, nested=True)
        if broken is not None:
            # Skipped: an entry that does not parse would sync its project unpinned or whole.
            self.logger.warning("Code of %s not synced, existing records kept: a stored pin or include entry cannot be read: %s", project_path, broken)
            c.note_sync_problem(f"code of project {project_path}: a stored pin or include entry cannot be read ({broken}); existing records kept")
            await self._keep_stored_code(project_id, project_path)
            return
        pin = code_pin_for(c.sync_filters, project_id, project_path, nested=True)
        include = code_include_for(c.sync_filters, project_id, project_path, nested=True)
        if pin is not None:
            target = await self._pinned_target(project_id, project_path, default_branch, pin)
            if target is None:
                await self._keep_stored_code(project_id, project_path)
                return
            self._run_link_ref = pin.revision
        else:
            head = await self._branch_head(project_id, project_path, default_branch)
            if head is None:
                return
            target = Target(label=head[0], sha=head[1])
        branch, current_sha = target.label, target.sha
        self._targets[project_id] = target
        self._run_include = include
        # Every walk reads the branch's head commit, so the walk, the empty-tree check and the
        # checkpoint describe one commit, and walked records are pinned to it like incremental ones.
        walk_ref = current_sha

        try:
            last_sha, last_path, last_branch = await self._get_code_repo_checkpoint(project_id, strict=True)
            stored_point = await self._get_code_sync_point(project_id, strict=True) if last_sha is not None else {}
        except Exception as e:
            # Read as absent, it would hide an interrupted difference sync (``applying``) or the Include entries it was synced under.
            self.logger.warning("Code of project %s not synced, existing records kept: its checkpoint could not be read: %s", project_id, e)
            c.note_sync_problem(f"code of project {project_path}: the code checkpoint could not be read; existing records kept")
            await self._keep_stored_code(project_id, project_path)
            return
        # A checkpoint from before branch selection was taken on the default branch.
        last_branch = last_branch or default_branch
        branch_changed = last_sha is not None and last_branch != branch
        if last_sha is not None and stored_point.get("included") and not include:
            # Normally saving the filters deleted the checkpoint; reaching here means the include entries vanished some other way.
            # Widening to the whole project would be a surprise.
            self.logger.warning(
                "Code of %s not synced, existing records kept: it was synced under Include paths %s and none is set now. "
                "Re-save the filters to index the whole project.", project_path, stored_point["included"],
            )
            c.note_sync_problem(
                f"code of project {project_path}: it was synced under Include paths and none is set now; existing records kept. "
                "Re-save the filters to index the whole project"
            )
            await self._keep_stored_code(project_id, project_path)
            return
        # A difference sync that did not finish leaves records of two commits behind one checkpoint: the next run lists the whole tree.
        dirty = last_sha is not None and bool(stored_point.get("applying"))
        if dirty:
            self.logger.warning("Code sync of project %s was interrupted before; syncing it in full at %s", project_id, current_sha[:8])
        if branch_changed:
            # The compare is straight (from one head to the other, not from their
            # merge base), so it is the exact delta between the two branches.
            self.logger.info(
                "Project %s synced branch changed (%s -> %s); syncing the difference",
                project_id, last_branch, branch,
            )
        if last_sha is not None and last_path != project_path:
            # Code records are keyed by the project's path. After a rename or a transfer
            # (or a checkpoint written before the path was kept) only a walk re-keys them.
            self.logger.info(
                "Project %s path is %s, code was synced as %s; walking the whole tree",
                project_id, project_path, last_path,
            )
            last_sha = None
            await self._drop_tip(project_id)
        exclude_globs = code_exclude_globs(c.sync_filters)
        # A pin or branch edit keeps the checkpoint (it is not a reason to walk everything), but a difference sync carries no guard: with Include or
        # Exclude entries set, a commit that lacks the included path would have its records deleted (a full listing refuses that). So the move is one
        # guarded listing, as a first sync is. A pinned tag moved upstream keeps its label and changes its commit: the same unguarded delete.
        # A followed branch that moves upstream is the source's doing and keeps its difference sync.
        marker_needed = False
        if (
            last_sha is not None and last_sha != current_sha and (include or exclude_globs)
            and ((branch_changed) or target.pinned)
        ):
            self.logger.info(
                "Synced ref of project %s changed (%s -> %s) under path filters; checking the filters on a full listing",
                project_id, last_branch, branch,
            )
            last_sha = None
            marker_needed = True
        if dirty:
            last_sha = None
            marker_needed = True
        if last_sha is not None and exclude_globs and exclude_meaning_stale(exclude_globs, await self._get_exclude_meaning(project_id)):
            # Saved Exclude entries are read differently than when this project was last synced: only a walk removes what they now exclude.
            self.logger.info("Exclude Paths of project %s are read differently now; walking the whole tree", project_id)
            last_sha = None
        if not await self._walked_rules_current(project_id):
            self._rules_stale.add(project_id)
            if last_sha is not None:
                # Files the rules now keep (or drop) are found only by a walk: an incremental sync looks at the files a commit touches.
                self.logger.info("Built-in path rules of project %s changed; walking the whole tree", project_id)
                last_sha = None

        # Git lists and diffs the repository when it may and can; the API path below is the fallback. A run with nothing to do
        # (the head is the checkpoint) reads nothing from git.
        session: GitSession | None = None
        self._git_off_pending.pop(project_id, None)
        if last_sha is None or last_sha != current_sha:
            opened = await self._open_git(project_id, project_path, current_sha)
            if isinstance(opened, GitDefer):
                await self._defer_code(project_id, project_path, opened.cause, known_delta=last_sha != current_sha)
                return
            if isinstance(opened, GitReady):
                session = opened.session
            else:
                self.logger.debug("Project %s: code is listed through the API (git: %s)", project_id, getattr(opened, "cause", None))
                if getattr(opened, "lasting", False):
                    self._git_off_pending[project_id] = opened.cause
        linguist_read: LinguistRead | None
        if session is not None:
            linguist_read = await self._gitattributes_from_git(session, project_path)
            if linguist_read is None:
                # Listed, but the rules cannot be read: nothing is created or pruned on a guessed policy. The same cause on three runs in a
                # row is lasting, and then the API path lists (a rule file git cannot give is no reason to stop syncing for good).
                if not await self.git.transient(project_id, "gitattributes_unreadable"):
                    await self._defer_code(project_id, project_path, "gitattributes_unreadable", known_delta=True)
                    return
                self._git_off_pending[project_id] = "gitattributes_unreadable"
                session = None
                linguist_read = await self._load_linguist_exclusions(project_id, current_sha)
            else:
                await self.git.listed_ok(project_id)
        else:
            linguist_read = await self._load_linguist_exclusions(project_id, current_sha)
        nested = getattr(linguist_read, "nested", None)
        self._policy = PathPolicy(
            linguist=(nested if generated_ok and nested is not None else getattr(linguist_read, "rules", None)) or LinguistExclusions(),
            exclude_globs=code_exclude_globs(c.sync_filters),
            include_specs=include,
            generated_ok=generated_ok,
        )
        # OQ-12 interim (b), pending the user: switch off, nested rules never remove a record; they only hold back new ones.
        self._new_only = PathPolicy(
            linguist=nested, exclude_globs=self._policy.exclude_globs, include_specs=include,
        ) if nested is not None and not generated_ok else None
        if session is not None:
            # Only a git listing reads the nested files (the API path reads the root alone), so only it compares them.
            self._nested_now[project_id] = digest = _nested_digest(nested)
            if last_sha is not None and not await self._walked_nested_current(project_id, digest):
                self._rules_stale.add(project_id)
                # A changed nested file may keep, drop or re-role files the commit does not touch: only a walk finds them.
                self.logger.info("Nested .gitattributes of project %s changed; walking the whole tree", project_id)
                last_sha = None
        # An unknown read (a mock, or a failure) never lets a folder go: only a known answer judges them.
        rules_known = getattr(linguist_read, "state", "failed") != "failed"
        self._rules_known = rules_known
        if last_sha is not None:
            await self._clean_skipped_folders(project_id, project_path, rules_known=rules_known)
        if last_sha is None:
            self.logger.debug("No code-repo checkpoint for project %s; running full sync", project_id)
            if marker_needed and not await self._mark_applying(project_id):
                c.note_sync_problem(f"code of project {project_path}: the sync could not be marked as started; existing records kept")
                await self._keep_stored_code(project_id, project_path)
                return
            outcome, walk_sha = await self._walk_with_resume(project_id, project_path, branch, current_sha, session)
            if outcome is WalkOutcome.COMPLETE:
                await self._update_code_repo_checkpoint(project_id, walk_sha, project_path, branch, stamp=True)
                # The walk removed every folder the rules do not keep, so what is stored is current.
                if rules_known:
                    await self._note_folder_policy(project_id)
                await self._note_owed_calls(project_id, git=session is not None, authoritative=True)
                if walk_sha == current_sha:
                    return
                # The walk that was left open ran at an older commit: the records are now that commit's, and the changes since
                # then are applied the way any change is.
                self.logger.debug(
                    "Project %s: the walk finished at %s; syncing the changes up to %s", project_id, walk_sha[:8], current_sha[:8],
                )
                last_sha = walk_sha
            else:
                if outcome is not WalkOutcome.CUT:
                    self.logger.warning(
                        "Full sync for project %s completed with errors; "
                        "checkpoint not advanced so the next run will retry",
                        project_id,
                    )
                if outcome is WalkOutcome.FAILED:
                    c.note_sync_problem(f"code of project {project_path}: the repository walk did not finish")
                return

        # May this run's checkpoint write carry the id-scheme stamp? Only when earned: it was valid,
        # nothing encoded is stored, or a walk completed. A failed id walk must not be stamped by
        # the incremental that follows it. Listed through git means the stored ids were proved raw.
        stamp_ok = session is not None
        id_walk_failed = False
        if session is None:
            extras = await self._get_code_sync_point(project_id)
            if extras.get("idScheme") == _id_scheme_stamp(last_sha, project_path):
                stamp_ok = True
            else:
                due = _id_walk_due(extras)
                # The marker spares the scan of every stored id on each run inside the window.
                encoded = (extras.get("idSchemeEncoded") is True and not due) or await self._stored_code_has_encoded_ids(project_id)
                if not encoded:
                    stamp_ok = True
                    await self._stamp_code_id_scheme(project_id, last_sha, project_path)
                elif due:
                    # Before the walk: a crash or cancellation mid-walk still counts as today's attempt.
                    await self._note_id_walk_attempt(project_id)
                    self.logger.info("Project %s stores percent-encoded code ids; walking to move them", project_id)
                    try:
                        outcome = await self._full_walk(project_id, project_path, walk_ref, None)
                    except Exception as e:
                        self.logger.warning("Id walk of project %s raised: %s", project_id, e, exc_info=True)
                        outcome = WalkOutcome.FAILED
                    if outcome is WalkOutcome.COMPLETE:
                        await self._update_code_repo_checkpoint(project_id, current_sha, project_path, branch, stamp=True)
                        return
                    # Never freeze the code on it: the incremental runs from last_sha, retried tomorrow.
                    self.logger.warning("Id walk of project %s did not finish; syncing changes since %s", project_id, last_sha[:8])
                    id_walk_failed = True

        if last_sha == current_sha:
            if branch_changed:
                await self._update_code_repo_checkpoint(project_id, current_sha, project_path, branch, stamp=stamp_ok)
            else:
                # A project synced before the stamp existed gets it here, without a resync.
                await self._record_synced_commit(project_id, current_sha)
            self.logger.debug(
                "Code repo unchanged for project %s (HEAD %s); skipping",
                project_id, current_sha[:8],
            )
            return

        incremental_raised = False
        # Two commits' records sit behind one checkpoint until this ends: a failure part-way must leave the marker.
        if (branch_changed or target.pinned) and not await self._mark_applying(project_id):
            c.note_sync_problem(f"code of project {project_path}: the sync could not be marked as started; existing records kept")
            await self._keep_stored_code(project_id, project_path)
            return
        try:
            if session is not None:
                incremental_ok = await self._sync_repo_incremental_git(session, project_id, project_path, last_sha, current_sha)
            else:
                incremental_ok = await self._sync_repo_incremental(project_id, project_path, last_sha, current_sha)
        except ContentDeferred as deferred:
            await self._defer_code(project_id, project_path, deferred.cause, known_delta=True)
            return
        except Exception as e:
            # e.g. a graph error in folder cleanup: fall back rather than fail every remaining project
            self.logger.warning(
                "Incremental code sync raised for project %s: %s", project_id, e, exc_info=True,
            )
            incremental_ok = False
            incremental_raised = True
        if incremental_ok:
            await self._update_code_repo_checkpoint(project_id, current_sha, project_path, branch, stamp=stamp_ok)
            return
        if id_walk_failed:
            # A second walk in the same run would repeat the one that just failed (often on throttling).
            c.note_sync_problem(f"code of project {project_path}: changes since {last_sha[:8]} are pending")
            return

        self.logger.warning("Incremental code sync failed for project %s; falling back to full sync", project_id)
        outcome = await self._full_walk(project_id, project_path, walk_ref, session)
        if outcome is not WalkOutcome.COMPLETE:
            self.logger.warning(
                "Full sync fallback for project %s completed with errors; "
                "checkpoint not advanced so the next run will retry",
                project_id,
            )
            if outcome is WalkOutcome.FAILED:
                c.note_sync_problem(f"code of project {project_path}: the repository walk did not finish")
        elif incremental_raised:
            # The walk removes what it did not meet only when it saw a tree, or when REST
            # confirms the tree is empty. Whatever the interrupted incremental pass still owed stays
            # pending, and a compare from last_sha names those paths again.
            self.logger.warning(
                "Full sync fallback for project %s succeeded, but the incremental pass raised; "
                "checkpoint left at %s so its pending deletes are retried next run",
                project_id, last_sha,
            )
            c.note_sync_problem(f"code of project {project_path}: changes since {last_sha[:8]} are pending")
        else:
            await self._update_code_repo_checkpoint(project_id, current_sha, project_path, branch, stamp=True)
            await self._note_owed_calls(project_id, git=session is not None, authoritative=False)

    async def _branch_head(self, project_id: int, project_path: str, default_branch: str | None) -> tuple[str, str] | None:
        """``(branch, head commit)`` of the branch the project follows; None (stored code kept, a problem noted where it is one) when it cannot be read."""
        c = self.c
        chosen_branch = code_branch(c.sync_filters)
        branch = chosen_branch or default_branch
        if branch is None:
            # A project whose payload carries a null default branch has no commits to read. A repository
            # that is turned off never gets here: the project's feature check removes its code first and
            # skips this step, and a payload with no default branch key at all is kept as stored.
            self.logger.debug("Project %s (%s) has an empty repository; no code to sync", project_id, project_path)
            return None
        branch_res = await c.runtime.ds_call(
            c.data_source.get_branch, project_id=project_id, branch=branch,
        )
        if not branch_res.success or not branch_res.data:
            not_found = getattr(branch_res, "status_code", None) == HttpStatusCode.NOT_FOUND.value
            if not_found and not chosen_branch:
                # An empty repository names a default branch that has no commits, and a rename answers the
                # same: neither is an error, so it is a debug line, not one ERROR per run.
                self.logger.debug(
                    "Default branch %s of project %s (%s) not found", branch, project_id, project_path,
                )
            else:
                self.logger.warning(
                    "Failed to fetch branch %s for project %s (%s): %s",
                    branch, project_id, project_path, branch_res.error,
                )
            if chosen_branch and getattr(branch_res, "status_code", None) == HttpStatusCode.NOT_FOUND.value:
                # Never fall back to the default branch: its files would replace the
                # chosen branch's in the index without the admin asking for it.
                c.note_sync_problem(
                    f"code of project {project_path}: branch {chosen_branch!r} chosen in the "
                    "connector's filters does not exist; existing records kept"
                )
            elif getattr(branch_res, "status_code", None) == HttpStatusCode.NOT_FOUND.value:
                # Empty, renamed or removed since the listing named it: the code is not known to be gone.
                await self._keep_stored_code(project_id, project_path)
            else:
                c.note_failed_read(f"branch {branch} of project {project_path}", branch_res)
            return None

        current_sha = _branch_head_commit_sha(branch_res.data)
        if not current_sha:
            self.logger.warning(
                "No commit SHA on branch %s for project %s (%s)",
                branch, project_id, project_path,
            )
            await self._keep_stored_code(project_id, project_path)
            return None
        return branch, current_sha

    # ------------------------------------------------------------------
    # Git
    # ------------------------------------------------------------------

    async def _open_git(self, project_id: int, project_path: str, head_sha: str) -> GitReady | GitDefer | GitApi:
        """May git list this project, and can it? Git lists when the scheme stamp is valid or the exact scan finds no encoded id among the
        project's stored code files; otherwise the walk through the API migrates the ids first."""
        if self.git.mode == "api":
            return GitApi("disabled")
        try:
            checkpoint = await self._get_code_sync_point(project_id, strict=True)
            scheme = await read_code_scheme(self.c.record_sync_point, project_id)
        except Exception as e:
            self.logger.warning("Could not read the stamp of project %s: %s", project_id, e)
            return GitApi("state_unreadable")
        if not stamp_valid(checkpoint, scheme) and (
            (checkpoint.get("idSchemeEncoded") is True and not _id_walk_due(checkpoint))
            or await self._stored_code_has_encoded_ids(project_id)
        ):
            return GitApi("encoded_ids")
        return await self.git.open(project_id, project_path, head_sha)

    async def _defer_code(self, project_id: int, project_path: str, cause: str, *, known_delta: bool) -> None:
        """Git could not serve this run and the API is not to list in its place: the checkpoint stays, stored code is noted kept, and a
        sync problem is recorded only when a known change is left unapplied."""
        self.logger.warning("Code of project %s deferred to the next run (git: %s)", project_id, cause)
        await self._keep_stored_code(project_id, project_path)
        if known_delta:
            self.c.note_sync_problem(f"code of project {project_path}: the repository could not be read through git ({cause}); changes are pending")

    async def _gitattributes_from_git(self, session: GitSession, project_path: str) -> LinguistRead | None:
        """The root and nested ``.gitattributes`` rules from the listing (their blob ids) and one capped fetch of each one's bytes. No
        file in the listing means no rules; one listed whose bytes cannot be had is ``None``. Past the nested caps the shallowest
        files that fit are read, with a warning: the rules are still known, and the project syncs."""
        blobs = {e.path.decode("utf-8", "surrogateescape"): e.sha.decode() for e in await session.entries() if e.kind == b"blob"}
        root = LinguistExclusions()
        found = False
        if (sha := blobs.get(GITATTRIBUTES)) is not None:
            data = await self.git.read_gitattributes(session, sha, project_path)
            if data is None:
                return None
            if data:
                found = True
                root = parse_linguist_exclusions(data.decode("utf-8", errors="replace"))
        nested_paths, _complete = nested_gitattributes_paths(blobs)
        files: dict[str, str] = {}
        for path in nested_paths:
            data = await self.git.read_gitattributes(session, blobs[path], project_path)
            if data is None:
                return None
            files[path] = data.decode("utf-8", errors="replace")
        if not found and not any(files.values()):
            return LinguistRead("absent")
        rules, complete = with_nested(root, files)
        if not complete or not _complete:
            self.logger.warning("Project %s: nested .gitattributes beyond the first ones that fit the cap are not read", project_path)
        return LinguistRead("rules", root, rules if any(files.values()) else None)

    async def _gitlab_folder_listing(self, project_path: str, ref: str, parent: str, recursive: bool = False) -> list[GlEntry] | None:  # noqa: FBT001, FBT002
        """GitLab's own listing of one folder: how it spells the names under it (``recursive``: everything below it, each entry's ``name`` its
        whole path). ``None`` when it cannot be read."""
        c = self.c
        found: list[GlEntry] = []
        cursor = ""
        while True:
            try:
                res = await c.runtime.ds_call_async(
                    c.data_source.get_repo_subtree_g, project_id=project_path, ref=ref, path=parent, after_cursor=cursor, recursive=recursive,
                )
            except Exception as e:
                self.logger.warning("Could not list folder %r of %s: %s", parent, project_path, e)
                return None
            if is_rate_limited(res) or not res.success or not res.data:
                return None
            try:
                tree = (((json.loads(res.data).get("data") or {}).get("project") or {}).get("repository") or {}).get("paginatedTree")
            except (json.JSONDecodeError, AttributeError):
                return None
            if tree is None:
                return None
            for node in tree.get("nodes") or []:
                for kind, group in (("tree", node.get("trees")), ("blob", node.get("blobs"))):
                    found.extend(
                        GlEntry(str((n.get("path") if recursive else n.get("name"))), kind, str(n.get("sha")))  # type: ignore[arg-type]
                        for n in (group or {}).get("nodes") or []
                    )
            info = tree.get("pageInfo") or {}
            if not info.get("hasNextPage") or not info.get("endCursor") or info["endCursor"] == cursor:
                return found
            cursor = str(info["endCursor"])

    async def _git_listing(self, session: GitSession, project_path: str) -> GitListing:
        entries = await session.entries()

        async def lister(parent: str, recursive: bool) -> list[GlEntry] | None:  # noqa: FBT001
            return await self._gitlab_folder_listing(project_path, session.head_sha, parent, recursive)

        resolution = await resolve_names(entries, lister)
        if resolution.collisions or resolution.unresolved:
            self.logger.warning(
                "Project %s: %s name(s) share GitLab's spelling with another and %s name(s) could not be matched",
                project_path, len(resolution.collisions), len(resolution.unresolved),
            )
            from app.connectors.core.base.connector.failure_notices import (
                notify_warning,
            )
            named = ", ".join(sorted({p for p, _ in resolution.collisions}))[:300]
            await notify_warning(
                self.c, "some file names are not stored",
                f"In {project_path}, file names that are not valid UTF-8 are spelled by GitLab like another path"
                f"{' (' + named + ')' if named else ''} or could not be matched; the other path keeps the record, and records already stored are kept.",
            )
        return GitListing(
            resolution.items, project_path=project_path, base_url=self.c._gitlab_base_url, head_sha=session.head_sha,
            # Only a listing with no entry can be of the empty tree.
            link_ref=self._link_ref(), unresolved=resolution.unresolved, proved_empty=not entries and await session.proved_empty(),
        )

    async def _nothing_stored(self, project_id: int) -> bool:
        """Whether no code record is stored for the project (a count; any doubt answers False)."""
        c = self.c
        try:
            graph = c.data_entities_processor.data_store_provider.graph_provider
            count = await graph.count_nodes_by_filters(
                CollectionNames.RECORDS.value,
                {"connectorId": c.connector_id, "externalGroupId": f"{project_id}-code-repository"},
            )
        except Exception as e:
            self.logger.warning("Could not count the stored code of project %s: %s", project_id, e)
            return False
        return isinstance(count, int) and not isinstance(count, bool) and count == 0

    async def _walk_with_resume(
        self, project_id: int, project_path: str, branch: str, current_sha: str, session: GitSession | None,
    ) -> tuple[WalkOutcome, str]:
        """The full sync of a project with no checkpoint, continuing the walk an earlier run left open when it may.

        Returns the outcome and the commit the walk ran at: an API walk continues at its own commit even when the branch head has
        moved on, and the caller then brings the records from that commit to the head with an incremental sync."""
        c = self.c
        limits = WalkLimits.from_env()
        source = SOURCE_GIT if session is not None else SOURCE_API
        fingerprint = policy_fingerprint(self._policy, EXCLUDE_MEANING_VERSION, rules_known=self._rules_known)
        if self._new_only is not None:
            # Switch off, nested rules decide which new records are stored: a walk saved under other ones would skip its earlier pages.
            fingerprint += ":n" + policy_fingerprint(self._new_only, EXCLUDE_MEANING_VERSION)[:12]
        try:
            state = await read_walk(c.record_sync_point, project_id)
        except Exception as e:
            self.logger.warning("Could not read the walk position of project %s; walking from the first page: %s", project_id, e)
            state = None
        resume = state if may_continue(
            state, source=source, path=project_path, branch=branch, policy=fingerprint, head_sha=current_sha,
        ) else None
        if state is not None and resume is None:
            self.logger.info("Project %s: the saved walk position does not fit this run; walking from the first page", project_id)

        async def plan_for(sha: str, resume_from: WalkState | None) -> WalkPlan | None:
            virgin = resume_from.virgin if resume_from is not None else (source == SOURCE_API and await self._nothing_stored(project_id))
            if source == SOURCE_API and (not virgin or self._policy.include_specs):
                # A walk that cannot be continued is neither capped nor saved: it runs as it always did. Include entries are judged by
                # what the whole API walk saw (FilterTally counts in memory), so a walk split across runs could not judge them.
                return None
            return WalkPlan(
                sha=sha, source=source, path=project_path, branch=branch, policy=fingerprint, virgin=virgin, resume=resume_from,
                limits=limits, deadline=time.monotonic() + limits.budget_s if limits.budget_s > 0 else None,
            )

        caught_up = False
        if resume is not None and session is not None and (resume.sha != current_sha or resume.moving_to):
            resume = await self._bring_walked_part_to_head(session, project_id, project_path, resume, current_sha)
            caught_up = resume is not None
        walk_sha = resume.sha if resume is not None else current_sha
        plan = await plan_for(walk_sha, resume)
        if plan is not None:
            plan.caught_up = caught_up
        outcome = await self._full_walk(project_id, project_path, walk_sha, session, plan)
        if outcome is WalkOutcome.RESTART:
            walk_sha = current_sha
            plan = await plan_for(walk_sha, None)
            caught_up = False
            outcome = await self._full_walk(project_id, project_path, walk_sha, session, plan)
        if outcome is WalkOutcome.COMPLETE and (state is not None or (plan is not None and plan.saved)):
            try:
                await clear_walk(c.record_sync_point, project_id)
            except Exception as e:
                self.logger.warning("Could not clear the walk position of project %s: %s", project_id, e)
        return outcome, walk_sha

    async def _bring_walked_part_to_head(
        self, session: GitSession, project_id: int, project_path: str, resume: WalkState, head_sha: str,
    ) -> WalkState | None:
        """A git walk left open at an older commit: bring the paths the walk already passed to ``head_sha``, then return the position at
        ``head_sha``, from which the rest is listed and written. A move the last run began and did not finish (``moving_to``) is finished
        first, to the commit it aimed at; only then does the newer head get its own step. ``None``: start the walk again (a commit is gone,
        the position does not fit the change, or the difference could not be applied)."""
        state: WalkState | None = resume
        if state.moving_to:
            state = await self._move_walked_part(session, project_id, project_path, state, state.moving_to, head_sha)
        if state is not None and state.sha != head_sha:
            state = await self._move_walked_part(session, project_id, project_path, state, head_sha, head_sha)
        if state is None:
            with contextlib.suppress(Exception):
                await clear_walk(self.c.record_sync_point, project_id)
        return state

    async def _move_walked_part(
        self, session: GitSession, project_id: int, project_path: str, resume: WalkState, target: str, head_sha: str,
    ) -> WalkState | None:
        """One step of ``_bring_walked_part_to_head``: apply the difference from ``resume.sha`` to ``target`` to the paths up to the cursor
        (as any change is applied: deletes removed, adds stored, edits updated and re-indexed). The intent (``moving_to``) is saved first,
        with the commit and cursor it starts from, so a run that dies half-way finishes this same move, not a later one that cannot see
        what the unfinished one changed (a file deleted and restored, or edited and reverted, in between). Applying it twice is harmless."""
        c = self.c
        cursor = resume.cursor

        def walked(path: str) -> bool:
            return path <= cursor  # the cursor is an entry key in git's tree order (see _entry_key)

        why = ""
        try:
            if not (await asyncio.to_thread(session.has_commit, resume.sha) and await asyncio.to_thread(session.has_commit, target)):
                why = "a commit of the open walk is gone"
        except Exception as e:
            self.logger.warning("Project %s: could not look for the open walk's commit: %s", project_id, e)
            why = "the commit could not be looked up"
        if not why:
            try:
                await save_walk(c.record_sync_point, project_id, replace(resume, moving_to=target))
                if not await self._sync_repo_incremental_git(
                    session, project_id, project_path, resume.sha, target, within=walked,
                ):
                    why = "the difference could not be applied"
            except Exception as e:
                self.logger.warning("Project %s: bringing the walked part to %s raised: %s", project_id, target[:8], e)
                why = "the difference could not be applied"
        if why:
            self.logger.warning("Project %s: the open walk cannot go on (%s); walking from the first page", project_id, why)
            return None
        moved = replace(resume, sha=target, moving_to="")
        try:
            await save_walk(c.record_sync_point, project_id, moved)
        except Exception as e:
            # The intent stays saved: the next run applies the same difference again, then goes on.
            self.logger.warning("Could not save the walk position of project %s: %s", project_id, e)
        return moved

    async def _full_walk(
        self, project_id: int, project_path: str, walk_ref: str, session: GitSession | None, plan: WalkPlan | None = None,
    ) -> WalkOutcome:
        """The full sync: from the git listing when there is one, else the GraphQL walk."""
        if session is None:
            if plan is None:
                return await self._sync_repo_full(project_id, project_path, walk_ref)
            return await self._sync_repo_full(project_id, project_path, walk_ref, plan=plan)
        listing = await self._git_listing(session, project_path)
        tally = FilterTally(self._policy)
        if tally.active:
            tally.add(listing.blob_paths())
        why = tally.refusal(project_path, walk_ref)
        if why is not None:
            self.logger.warning("%s", why)
            await self._keep_stored_code(project_id, project_path)
            self.c.note_sync_problem(f"code of project {project_path}: {why}")
            return WalkOutcome.FAILED_NOTED
        blobs = [i for i in listing.items if i.kind == "blob" and self._content_wanted(i.path, i.name)]
        try:
            await self._content_step(session, project_id, project_path, {i.sha for i in blobs}, total=len(blobs))
        except ContentDeferred as deferred:
            await self._defer_code(project_id, project_path, deferred.cause, known_delta=True)
            return WalkOutcome.FAILED_NOTED
        return await self._sync_repo_full(project_id, project_path, walk_ref, listing=listing, plan=plan)

    async def _sync_repo_incremental_git(
        self, session: GitSession, project_id: int, project_path: str, from_sha: str, to_sha: str,
        within: Callable[[str], bool] | None = None,
    ) -> bool:
        """Incremental sync from ``git diff-tree`` between the synced commit and the head: no 1,000-file cap, no API call but one Compare
        when an edited rename is to be told from a delete and an add. ``False`` leaves the work to a full listing (the old commit is not in
        the cache, or a name is not valid UTF-8 and needs GitLab's spelling). ``within`` limits the difference to the paths it accepts (the
        part of a full walk that is already done)."""
        if not await asyncio.to_thread(session.has_commit, from_sha):
            self.logger.info("Project %s: the synced commit is not in the listing; listing the whole tree", project_id)
            return False
        stream = session.diff(from_sha, to_sha)
        async with contextlib.aclosing(stream):
            entries = [entry async for entry in stream]
        raw_deletes, raw_adds, raw_modifies = map_raw_diff(entries)
        try:
            deletes_in = {p.decode(): sha for p, sha in raw_deletes.items()}
            adds_in = {p.decode(): sha for p, sha in raw_adds.items()}
            modifies_in = {p.decode(): sha for p, sha in raw_modifies.items()}
            if within is not None:
                deletes_in = {p: sha for p, sha in deletes_in.items() if within(p)}
                adds_in = {p: sha for p, sha in adds_in.items() if within(p)}
                modifies_in = {p: sha for p, sha in modifies_in.items() if within(p)}
        except UnicodeDecodeError:
            self.logger.info("Project %s: a changed name is not valid UTF-8; listing the whole tree", project_id)
            return False
        if within is None and ".gitattributes" in {*deletes_in, *adds_in, *modifies_in}:
            await self._walk_next_run(project_id)

        policy = self._policy
        deletes: dict[str, str] = {
            p: sha for p, sha in deletes_in.items() if is_sensitive_path(p) or not _should_skip_dotfile_repo_path(p, policy)
        }
        adds = {p: sha for p, sha in adds_in.items() if not _should_skip_dotfile_repo_path(p, policy)}
        modifies: dict[str, str] = {}
        for path, sha in modifies_in.items():
            if is_sensitive_path(path):
                deletes[path] = sha  # the stored record holds the old content, secret included
            elif not _should_skip_dotfile_repo_path(path, policy):
                modifies[path] = sha

        renames: list[tuple[str, str]] = []
        # A move whose old record is not stored is a plain add where the records are moved (and is not looked up here: that read would
        # leave the pair to a Compare for nothing).
        renames.extend(pair_moves(deletes, adds))
        moved_new = {n: adds[n] for _, n in renames}
        for old, new in renames:
            deletes.pop(old, None)
            adds.pop(new, None)
        if deletes and adds:
            for old, new in await self._edited_renames(project_id, from_sha, to_sha, set(deletes), set(adds)):
                moved_new[new] = adds.pop(new)
                deletes.pop(old)
                renames.append((old, new))
        self.logger.info(
            "Incremental git sync for project %s: %s deletes, %s adds, %s modifies, %s renames",
            project_id, len(deletes), len(adds), len(modifies), len(renames),
        )
        # The sizes of what is about to be written (a moved file keeps its blob, so its size too): before any record is. The step fetches
        # the head, so a move to an older commit (a replayed one) sizes nothing: a blob only that commit has would read as over the limit,
        # and an unknown size leaves the raw read to decide.
        if to_sha == session.head_sha:
            await self._content_step(
                session, project_id, project_path, {*adds.values(), *modifies.values(), *moved_new.values()}, total=None,
            )

        all_ok = True
        if deletes:
            await self._delete_code_files_by_paths(project_id, project_path, list(deletes))
        if renames:
            all_ok = await self._apply_code_renames(project_id, project_path, renames, ref=to_sha, known=moved_new) and all_ok
        upserts = {**adds, **modifies}
        if upserts:
            all_ok = await self._upsert_code_files_by_paths(project_id, project_path, list(upserts), ref=to_sha, known=upserts) and all_ok
        removed = [*deletes, *(old for old, _ in renames)]
        if removed and within is None:
            # Not for the walked part of an open walk: a folder emptied up to the cursor may still hold files after it, which are not stored
            # yet. The walk's own prune at its end removes the folders the head no longer has.
            await self._cleanup_emptied_folders(project_id, project_path, removed)
        if not all_ok:
            self.logger.warning("Incremental git sync for project %s completed with partial failures; checkpoint not advanced", project_id)
        return all_ok

    async def _edited_renames(
        self, project_id: int, from_sha: str, to_sha: str, deletes: set[str], adds: set[str],
    ) -> list[tuple[str, str]]:
        """A rename whose content changed has no shared blob id: one Compare names it. A Compare that fails or overflows leaves the pair as
        a delete and an add."""
        c = self.c
        res = await c.runtime.ds_call(c.data_source.compare_commits, project_id=project_id, from_sha=from_sha, to_sha=to_sha, straight=True)
        if not res.success or res.data is None:
            return []
        data = res.data
        diffs = (data.get("diffs") if isinstance(data, dict) else getattr(data, "diffs", None)) or []
        overflow = data.get("compare_timeout") if isinstance(data, dict) else getattr(data, "compare_timeout", None)
        if overflow or len(diffs) >= GITLAB_COMPARE_DIFF_LIMIT:
            return []
        found = _classify_compare_diffs(diffs, self._policy)[3]
        return [(old, new) for old, new in found if old in deletes and new in adds]

    # ------------------------------------------------------------------
    # Contents through git
    # ------------------------------------------------------------------

    def _content_wanted(self, path: str, name: str) -> bool:
        """A blob a record is built for (the same two tests ``build_code_file_records`` applies)."""
        return not name.startswith(".") and self._policy.keeps_file(path, name)

    def _filter_digest(self) -> str:
        c = self.c
        code_files, test_files = code_indexing_flags(c.indexing_filters)
        return filter_digest(
            excludes=code_exclude_globs(c.sync_filters), branch=code_branch(c.sync_filters), code_files=code_files, test_files=test_files,
            generated_files=generated_files_enabled(c.indexing_filters),
        )

    async def _content_step(
        self, session: GitSession, project_id: int, project_path: str, shas: set[str], *, total: int | None,
    ) -> None:
        """Reads the size of each blob about to be written (and has its bytes in the cache): one filtered fetch of the head, with the last
        completed content step's commit as the negotiation tip when there is one. What it learns goes to ``_facts``, which
        ``_build_blob_record`` stores on the record. A git rate limit raises ``ContentDeferred`` before anything is written; any other
        failure leaves the records without a size (the raw read decides each file at index time)."""
        if self.git.mode == "api":
            return
        if self._run_include:
            # The fetch takes the whole head (a size filter, not a path one): under Include that is the repository the selection
            # leaves out. The included files are read one by one when they are indexed instead.
            return
        try:
            scheme = await read_code_scheme(self.c.record_sync_point, project_id)
        except Exception as e:
            self.logger.warning("Could not read the content tip of project %s: %s", project_id, e)
            scheme = {}
        digest = self._filter_digest()
        known_total = scheme.get("contentTotal")
        tree_total = total if total is not None else (known_total if isinstance(known_total, int) and known_total > 0 else 1000)
        if not shas:
            # Nothing to size: the step is finished for this head, so it becomes the tip with the checkpoint.
            self._content_done[project_id] = (session.head_sha, tree_total, digest)
            return
        key = self.git.key_of(project_id)
        request = ContentRequest(
            key, project_path, session.head_sha, frozenset(shas), tree_total, tip=usable_tip(scheme, digest),
            members={sha: [sha] for sha in shas}, holders=self._holders,
        )
        lease = await self.git.lease(key)
        if lease is None:
            return  # the cache is not known to be this account's, or another process uses it: each file is read when it is indexed
        try:
            result = await self.content.get(request)
        finally:
            lease.release()  # before any drop of the copy: a drop leaves what is in use
        self.git.stats["fetches"] += result.fetches
        self.git.stats["bytes"] += result.bytes_received
        if result.tip_failure is not None:
            self.logger.warning(
                "gitlab.git_content.tip_failed project=%s kind=%s: the head was fetched with no tip (the attempt and the fallback are counted in the stats)",
                project_id, result.tip_failure,
            )
        if result.rate_limited:
            raise ContentDeferred("rate_limit")
        if result.failure is not None:
            self.logger.warning(
                "Contents of project %s could not be read through git (%s); each file is read when it is indexed",
                project_id, result.failure.kind,
            )
            await self.git.drop_if_refused(key, result.failure)
            return
        facts = {sha: BlobFact(size=size) for sha, size in result.sizes.items()}
        facts.update({sha: BlobFact(over=True) for sha in result.over})
        self._facts.update(facts)
        self._fact_shas.setdefault(project_id, set()).update(facts)
        self._content_done[project_id] = (session.head_sha, tree_total, digest)
        self.logger.debug(
            "Contents of project %s: %s sized, %s over the limit, %s unknown (%s fetches, %s bytes, %s)",
            project_id, len(result.sizes), len(result.over), len(result.unknown | result.uncached) if result.unknown else len(result.uncached),
            result.fetches, result.bytes_received, "no tip" if result.full else "tip",
        )
        if result.full:
            self._backfill_due.add(project_id)
            self._evidence[project_id] = result.arrived

    async def _holders(self, shas: set[str]) -> dict[str, Holder]:
        """Stored records with these blob ids that carry a size or the over-limit marker: what the host's omission of a blob already in
        the tip's tree is read against. A read that fails answers nothing (an unknown blob is fetched again, never guessed)."""
        c = self.c
        found: dict[str, Holder] = {}
        ordered = sorted(shas)
        try:
            async with c.data_store_provider.transaction() as tx_store:
                for start in range(0, len(ordered), 500):
                    chunk = ordered[start:start + 500]
                    for node in await tx_store.get_nodes_by_field_in(
                        CollectionNames.RECORDS.value, "externalRevisionId", chunk,
                        ["externalRevisionId", "sizeInBytes", "connectorId", "isDeleted"], raise_on_error=True,
                    ) or []:
                        size = node.get("sizeInBytes")
                        sha = node.get("externalRevisionId")
                        if node.get("connectorId") == c.connector_id and isinstance(size, int) and not isinstance(size, bool) and sha:
                            found[str(sha)] = Holder(size=size)
                    for node in await tx_store.get_nodes_by_field_in(
                        CollectionNames.CODE_FILES.value, "fileHash", chunk, ["fileHash", "sourceOverSizeLimit", "connectorId"],
                        raise_on_error=True,
                    ) or []:
                        if node.get("connectorId") == c.connector_id and node.get("sourceOverSizeLimit") is True and node.get("fileHash"):
                            found[str(node["fileHash"])] = Holder(over=True)
        except Exception as e:
            self.logger.warning("Could not read the stored sizes of %s blobs: %s", len(shas), e)
            return {}
        return found

    async def _backfill_sizes(self, project_id: int) -> bool:
        """After a fetch that ran with no tip every blob of the limit or less of the head is in the cache, so a stored record that has
        no size (written before sizes were kept) learns it from there, and one whose blob is not there is over the limit: metadata only,
        nothing is queued for indexing. Run once the run's records and checkpoint are stored, so a record the run replaced is not marked.
        False when it failed: the caller then leaves no tip, so the next content step fetches with none and runs it again."""
        c = self.c
        try:
            async with c.data_store_provider.transaction() as tx_store:
                nodes = await tx_store.get_nodes_by_filters(
                    collection=CollectionNames.RECORDS.value,
                    filters={"connectorId": c.connector_id, "externalGroupId": f"{project_id}-code-repository"},
                    return_fields=["_key", "externalRevisionId", "sizeInBytes", "recordType", "isDeleted"],
                    raise_on_error=True,
                )
                lacking = [
                    n for n in nodes
                    if not n.get("isDeleted") and n.get("recordType") == RecordType.CODE_FILE.value and n.get("sizeInBytes") is None
                    and n.get("externalRevisionId") and (n.get("id") or n.get("_key"))
                ]
                if not lacking:
                    return True
                # Only what the fetch itself showed: a no-tip fetch sends every blob of the limit or less, so one it sent has a size
                # (read from the cache; unreadable when the cache is gone, and then left alone) and one it did not send is over the limit.
                # "Not in the cache now" is not evidence: the cache may be gone.
                arrived = self._evidence.get(project_id)
                if arrived is None:
                    return True
                held = await self.git.content.present_sizes(
                    self.git.key_of(project_id), {str(n["externalRevisionId"]) for n in lacking} & arrived,
                )
                sized: list[dict[str, Any]] = []
                marked: list[dict[str, Any]] = []
                for node in lacking:
                    sha, key = str(node["externalRevisionId"]), node.get("id") or node.get("_key")
                    if sha == EMPTY_BLOB:
                        sized.append({"_key": key, "sizeInBytes": 0})
                    elif sha in arrived:
                        if sha in held and held[sha] <= LIMIT:
                            sized.append({"_key": key, "sizeInBytes": held[sha]})
                    else:
                        marked.append({"_key": key, "sourceOverSizeLimit": True})
                if sized:
                    await tx_store.batch_update_nodes(sized, CollectionNames.RECORDS.value)
                    await tx_store.batch_update_nodes(
                        [{"_key": n["_key"], "sourceOverSizeLimit": False} for n in sized], CollectionNames.CODE_FILES.value,
                    )
                if marked:
                    await tx_store.batch_update_nodes(marked, CollectionNames.CODE_FILES.value)
            self.logger.debug("Project %s: %s stored sizes and %s over-limit marks added to existing records", project_id, len(sized), len(marked))
        except Exception as e:
            self.logger.warning("Could not add the stored sizes to the records of project %s: %s", project_id, e)
            return False
        return True

    async def _write_tip(self, project_id: int, commit_sha: str) -> None:
        """The content step of ``commit_sha`` finished and its records and checkpoint are stored: it is the tip for the next one."""
        done = self._content_done.get(project_id)
        if done is None or done[0] != commit_sha:
            return
        try:
            await write_code_scheme(
                self.c.record_sync_point, project_id, **{FIELD_TIP: commit_sha, FIELD_TIP_DIGEST: done[2], "contentTotal": done[1]},
            )
        except Exception as e:
            self.logger.warning("Could not keep the content tip of project %s: %s", project_id, e)

    async def _drop_tip(self, project_id: int) -> None:
        """The records the tip described are gone or re-keyed: the next content step starts with no tip (a refused write is not
        ignored: a tip that outlives its records would make blobs look held)."""
        try:
            scheme = await read_code_scheme(self.c.record_sync_point, project_id)
            if scheme.get(FIELD_TIP):
                await write_code_scheme(self.c.record_sync_point, project_id, **clear_tip())
        except Exception as e:
            self.logger.warning("Could not drop the content tip of project %s: %s", project_id, e)
            self.c.note_sync_problem(f"code of project {project_id}: its content tip could not be dropped")

    async def _note_owed_calls(self, project_id: int, *, git: bool = False, authoritative: bool = True) -> None:
        """After a full sync through the API: the code records queued for indexing are calls owed on this account (one per file read at
        index time). One snapshot per project, deleted when nothing is pending; every GitLab connector on the account counts them."""
        from app.connectors.core.base.content_cache.source_choice import OwedLedger
        from app.connectors.core.base.content_cache.types import RepoKey

        from .git_sync import account_key
        c = self.c
        try:
            graph = getattr(c.data_entities_processor.data_store_provider, "graph_provider", None)
            if graph is None and not git:
                return
            if git:
                # By git a file is read raw only when its size was not learned: the records this run queued with no size and no
                # marker. An incremental run that queued none leaves an earlier snapshot to be clamped by the graph count.
                pending = self._unsized.get(project_id, 0)
                if not pending and not authoritative:
                    return
            else:
                group = await graph.get_record_group_by_external_id(c.connector_id, f"{project_id}-code-repository")
                pending = 0 if group is None else int(await graph.count_nodes_by_filters(
                    CollectionNames.RECORDS.value, {"recordGroupId": group.id, "orgId": c.data_entities_processor.org_id},
                    {"indexingStatus": ["NOT_STARTED", "QUEUED"]},
                ))
            org = str(c.data_entities_processor.org_id)
            ledger = OwedLedger(c.config_service, org_id=org, connector_id=str(c.connector_id), connector_type="gitlab")
            account = account_key(c._gitlab_base_url, c._token_account_id, str(c.connector_id))
            key = RepoKey(org, str(c.connector_id), str(project_id))
            if pending:
                await ledger.write(account, key, pending, persisted=True)
            else:
                await ledger.delete(account, key)
        except Exception as e:
            self.logger.warning("Could not record the calls owed for project %s: %s", project_id, e)

    # ------------------------------------------------------------------
    # Checkpoints
    # ------------------------------------------------------------------

    async def synced_project_path(self, project_id: int) -> str | None:
        """The ``path_with_namespace`` this project's code-file ids were last built on (its checkpoint), or None
        when its code was never synced -- then it has no code-file records to link to."""
        return (await self._get_code_repo_checkpoint(project_id))[1]

    async def _get_code_repo_checkpoint(self, project_id: int, *, strict: bool = False) -> tuple[str | None, str | None, str | None]:
        """Return the last synced head commit SHA, and the project path and branch it was synced under. ``strict``: a read that fails
        raises instead of answering "never synced"."""
        from app.config.constants.arangodb import Connectors
        from app.connectors.core.base.sync_point.sync_point import (
            generate_record_sync_point_key,
        )
        try:
            group_project_id = f"{project_id}-code-repository"
            key = generate_record_sync_point_key(Connectors.GITLAB.value, group_project_id, "")
            data = await self.c.record_sync_point.read_sync_point(key)
            if not data:
                return None, None, None
            sha = data.get(GitlabLiterals.LAST_COMMIT_SHA.value)
            return (str(sha) if sha else None), data.get("project_path"), data.get("branch")
        except Exception:
            if strict:
                raise
            return None, None, None

    async def _get_exclude_meaning(self, project_id: int) -> object:
        """The Exclude-meaning version the project's code was last synced under (None for a checkpoint written before it was kept)."""
        from app.config.constants.arangodb import Connectors
        from app.connectors.core.base.sync_point.sync_point import (
            generate_record_sync_point_key,
        )
        try:
            key = generate_record_sync_point_key(Connectors.GITLAB.value, f"{project_id}-code-repository", "")
            data = await self.c.record_sync_point.read_sync_point(key)
            return (data or {}).get("exclude_meaning")
        except Exception:
            return None

    async def _update_code_repo_checkpoint(
        self, project_id: int, commit_sha: str, project_path: str, branch: str, *, stamp: bool = False,
    ) -> None:
        """Persist the head commit SHA, and the path and branch it was synced under, after a successful sync.
        ``stamp``: the code ids are known to be raw at this commit (see ``CODE_ID_SCHEME``)."""
        # Every write carries a fresh nonce. The keep-point's scheme stamp (which says the stored ids are raw, so git may list) is
        # written after it and only when earned: a write that does not earn it leaves a nonce the stamp has never seen.
        if not self._rules_known:
            # Unread root rules left roles as stored and gave new files none: the next run walks under readable rules. Cleared before
            # the checkpoint advances (a failed write raises and the run is retried), as ``_walk_next_run`` does.
            await write_code_scheme(self.c.record_sync_point, project_id, **{FIELD_WALKED_RULES: ""})
        nonce = new_nonce()
        data: dict[str, Any] = {
            GitlabLiterals.LAST_COMMIT_SHA.value: commit_sha, "project_path": project_path, "branch": branch,
            "exclude_meaning": EXCLUDE_MEANING_VERSION, "nonce": nonce,
            "included": list(self._run_include), "applying": False,
        }
        if stamp:
            data |= {"idScheme": _id_scheme_stamp(commit_sha, project_path), "idSchemeEncoded": False}
        await self.c.record_sync_point.update_sync_point(_code_sync_point_key(project_id), data)
        if stamp:
            await write_code_scheme(
                self.c.record_sync_point, project_id, stampV=STAMP_VERSION, stampNonce=nonce, stampSha=commit_sha,
                stampPath=project_path,
            )
        if project_id in self._rules_stale and self._rules_known:
            # A run that found the stamp stale walked in full before any checkpoint write (a walk that does not complete writes none).
            stamp: dict[str, str] = {FIELD_WALKED_RULES: rules_key(self._policy)}
            if project_id in self._nested_now:
                stamp[FIELD_WALKED_NESTED] = self._nested_now[project_id]
            await write_code_scheme(self.c.record_sync_point, project_id, **stamp)
            self._rules_stale.discard(project_id)
        await self._record_synced_commit(project_id, commit_sha)
        if self._dates is not None:
            # A sync can store new records at the head already walked (a walk at the same commit): the next date pass reads them.
            self._dates.history._walked.pop(self._dates.git.key_of(project_id), None)
        cause = self._git_off_pending.pop(project_id, None)
        if cause:
            await self.git.record_lasting(project_id, cause)
        backfilled = True
        if project_id in self._backfill_due and project_id in self._content_done:
            self._backfill_due.discard(project_id)
            backfilled = await self._backfill_sizes(project_id)
        # Last: the tip is written only once the records and the checkpoint are stored (a crash before leaves the older tip, still true).
        if backfilled:
            await self._write_tip(project_id, commit_sha)
        else:
            await self._drop_tip(project_id)
        await self._evict_settled_packs(project_id)

    async def _evict_settled_packs(self, project_id: int) -> None:
        """Every run adds a pack to ``content.git`` (the head's blobs, or the changed ones); without this the directory grows by a pack
        per run. A pack goes once no record still waiting to be indexed has one of its blobs (the member ids of a pack are blob ids) and
        either none of its blobs is a stored record's content any more (an edit, a delete) or the packs held are more than the bounds allow
        (``KEEP_SETTLED_PACKS``, ``SETTLED_DISK_FACTOR``): the packs are kept by the current blobs they add. The packs of blobs still current stay while they are few: they are the delta bases the next
        incremental fetch needs (a base the cache lacks makes that fetch go on with no tip). A blob read later is fetched again by id."""
        git = self.git
        if git.mode == "api":
            return
        try:
            cache = git.content
            key = git.key_of(project_id)
            # A run that served this project from the API (the cache unchecked, unsettled, another process using the repository) leaves
            # the directory alone: nothing is read from it or removed. The lease is held until the packs are gone.
            lease = await git.lease(key)
            if lease is None:
                return
            try:
                await self._evict_under_lease(project_id, key, cache)
            finally:
                lease.release()
        except Exception as e:
            self.logger.warning("Could not evict the settled packs of project %s: %s", project_id, e)

    async def _evict_under_lease(self, project_id: int, key: RepoKey, cache: Any) -> None:  # noqa: ANN401
        git = self.git
        packs = cache.pack_members(key)
        if not packs:
            return
        state = await self._blob_state({sha for pack in packs for sha in pack.record_ids})
        if state is None:
            return
        pending, live = state
        settled = [pack for pack in packs if not pending.intersection(pack.record_ids)]
        gone = [pack.pack for pack in settled if not live.intersection(pack.record_ids)]
        kept = [pack for pack in settled if live.intersection(pack.record_ids)]
        pack_dir = cache.content_dir(key) / "objects" / "pack"

        def stat_of(pack: Any) -> tuple[float, int]:  # noqa: ANN401
            """The pack's mtime and its bytes (pack, index and the rest)."""
            stamp, size = 0.0, 0
            try:
                for entry in os.scandir(pack_dir):
                    if entry.name.startswith(f"{pack.pack}."):
                        info = entry.stat()
                        size += info.st_size
                        if entry.name.endswith(".pack"):
                            stamp = info.st_mtime
            except OSError:
                pass
            return stamp, size

        # Packs are kept by what they add: the one holding the most current blobs no kept pack holds first (the newest on a tie), so
        # a pack whose current blobs are all held elsewhere (the older whole-head pack after a newer one) goes, and every current blob
        # stays in a pack, each being the delta base of its next edit, for as long as the bound allows. The bound is the disk:
        # the packs together stay within SETTLED_DISK_FACTOR of the largest pack (about the head), and within KEEP_SETTLED_PACKS.
        stats = {pack.pack: stat_of(pack) for pack in packs}
        held = {sha for pack in packs if pack not in settled for sha in live.intersection(pack.record_ids)}
        budget = SETTLED_DISK_FACTOR * max((size for _, size in stats.values()), default=0) - sum(
            stats[pack.pack][1] for pack in packs if pack not in settled
        )
        chosen: list[Any] = []
        rest = list(kept)
        skipped: list[Any] = []
        while rest and len(chosen) < KEEP_SETTLED_PACKS:
            best = max(rest, key=lambda pk: (len(live.intersection(pk.record_ids) - held), stats[pk.pack][0]))
            rest.remove(best)
            if not live.intersection(best.record_ids) - held:
                skipped.append(best)
                break
            if stats[best.pack][1] > budget and chosen:
                skipped.append(best)  # it does not fit beside what is kept; a smaller one may
                continue
            chosen.append(best)
            budget -= stats[best.pack][1]
            held |= live.intersection(best.record_ids)
        rest.extend(skipped)
        extra = rest
        names = [*gone, *(pack.pack for pack in extra)]
        if names:
            await cache.evict_packs(key, names)
            git.stats["packs_evicted"] = git.stats.get("packs_evicted", 0) + len(names)

    async def _blob_state(self, shas: set[str]) -> tuple[set[str], set[str]] | None:
        """Of these blob ids: those of a stored record of this connector that is not yet past indexing, and those that are any stored
        record's content. ``None`` when the store cannot be read (nothing is evicted on a guess)."""
        c = self.c
        ordered = sorted(shas)
        pending: set[str] = set()
        live: set[str] = set()
        try:
            async with c.data_store_provider.transaction() as tx_store:
                for start in range(0, len(ordered), 500):
                    for node in await tx_store.get_nodes_by_field_in(
                        CollectionNames.RECORDS.value, "externalRevisionId", ordered[start:start + 500],
                        ["externalRevisionId", "indexingStatus", "connectorId", "isDeleted"], raise_on_error=True,
                    ) or []:
                        if node.get("connectorId") != c.connector_id or node.get("isDeleted"):
                            continue
                        sha = str(node["externalRevisionId"])
                        live.add(sha)
                        status = node.get("indexingStatus")
                        if getattr(status, "value", status) in PENDING_STATUSES:
                            pending.add(sha)
        except Exception as e:
            self.logger.warning("Could not read which blobs are waiting to be indexed: %s", e)
            return None
        return pending, live

    async def _get_code_sync_point(self, project_id: int, *, strict: bool = False) -> dict[str, Any]:
        """The project's code sync point as stored; empty when it is missing or cannot be read (``strict``: a failed read raises)."""
        try:
            return await self.c.record_sync_point.read_sync_point(_code_sync_point_key(project_id)) or {}
        except Exception as e:
            if strict:
                raise
            self.logger.warning("Could not read the code sync point of project %s: %s", project_id, e)
            return {}

    async def _stamp_code_id_scheme(self, project_id: int, sha: str, project_path: str) -> None:
        """Nothing stored needs moving: stamp the checkpoint as it is (one merge write, nothing else touched)."""
        await self.c.record_sync_point.update_sync_point(
            _code_sync_point_key(project_id),
            {"idScheme": _id_scheme_stamp(sha, project_path), "idSchemeEncoded": False},
        )

    async def _note_id_walk_attempt(self, project_id: int) -> None:
        from app.utils.time_conversion import get_epoch_timestamp_in_ms
        await self.c.record_sync_point.update_sync_point(
            _code_sync_point_key(project_id),
            {"idSchemeTriedAt": get_epoch_timestamp_in_ms(), "idSchemeEncoded": True},
        )

    async def _stored_code_has_encoded_ids(self, project_id: int) -> bool:
        """The exact scan: whether a live code file of the project holds an id that is not the one built from its stored path.

        Reads the project's ``codeFiles`` documents (``filePath``) and the ``records`` they belong to (``externalRecordId``). A literal ``%``
        in a name rebuilds to the same id, so it is not flagged; a project renamed since is judged by the id's own prefix. A read that
        fails answers True: the walk decides."""
        c = self.c
        try:
            async with c.data_store_provider.transaction() as tx_store:
                records = await tx_store.get_nodes_by_filters(
                    collection=CollectionNames.RECORDS.value,
                    filters={"connectorId": c.connector_id, "externalGroupId": f"{project_id}-code-repository",
                             "recordType": RecordType.CODE_FILE.value},
                    return_fields=["_key", "externalRecordId", "isDeleted"],
                    raise_on_error=True,
                )
                live = {str(n.get("id") or n.get("_key")): n for n in records
                        if not n.get("isDeleted") and "/-/blob/" in str(n.get("externalRecordId") or "")}
                if not live:
                    return False
                group = await tx_store.get_record_group_by_external_id(c.connector_id, f"{project_id}-code-repository")
                if group is None:
                    return True  # records without their group: not a state to list over
                files = await tx_store.get_nodes_by_filters(
                    collection=CollectionNames.CODE_FILES.value,
                    filters={"connectorId": c.connector_id, "recordGroupId": group.id},
                    return_fields=["_key", "filePath"],
                    raise_on_error=True,
                )
        except Exception as e:
            self.logger.warning("Could not read the stored code ids of project %s: %s", project_id, e)
            return True
        paths = {str(n.get("id") or n.get("_key")): n.get("filePath") for n in files}
        return encoded_ids((str(n.get("externalRecordId") or ""), paths.get(key)) for key, n in live.items())

    # ------------------------------------------------------------------
    # Skipped-tree clean-up (folders stored before the rules skipped them)
    # ------------------------------------------------------------------

    async def _walked_rules_current(self, project_id: int) -> bool:
        """Whether the project's last complete walk was under this run's built-in rules (``walkedRules``). A failed read is not
        current: the project is walked (a walk under the right rules costs time, a missed one leaves files out)."""
        try:
            stored = await read_code_scheme(self.c.record_sync_point, project_id)
        except Exception as e:
            self.logger.warning("Could not read the walk rules of project %s; walking it: %s", project_id, e)
            return False
        return stored.get(FIELD_WALKED_RULES) == rules_key(self._policy)

    async def _walk_next_run(self, project_id: int) -> None:
        """The diff names the root ``.gitattributes``: its rules may re-role files the commit did not touch, so the next run walks
        (``walkedRules`` cleared before the checkpoint advances; the walk stamps it again). A failed write raises: the run falls back
        to a walk."""
        self.logger.info("Root .gitattributes of project %s changed; the next run walks the whole tree", project_id)
        await write_code_scheme(self.c.record_sync_point, project_id, **{FIELD_WALKED_RULES: ""})

    async def _walked_nested_current(self, project_id: int, digest: str) -> bool:
        """Whether the project's last complete walk read these nested rules (``walkedNested``; missing reads as none). A failed
        read is not current, as for ``_walked_rules_current``."""
        try:
            stored = await read_code_scheme(self.c.record_sync_point, project_id)
        except Exception as e:
            self.logger.warning("Could not read the walk rules of project %s; walking it: %s", project_id, e)
            return False
        return (stored.get(FIELD_WALKED_NESTED) or "") == digest

    async def _note_folder_policy(self, project_id: int) -> None:
        """Record that the project's stored folders were built under this build's rules (keep-point, see code_scheme)."""
        try:
            await write_code_scheme(self.c.record_sync_point, project_id, **current_folder_policy())
        except Exception as e:
            self.logger.warning("Could not record the folder rules of project %s: %s", project_id, e)

    async def _clean_skipped_folders(self, project_id: int, project_path: str, *, rules_known: bool) -> None:
        """Remove the stored folder records this run's path rules no longer keep, once per rules version.

        Reads the project's stored records the way ``_remove_unwalked`` does and judges each folder by the
        path in its id with ``PathPolicy.keeps_folder``: no GitLab call, no walk, the incremental sync that
        follows is untouched. When the project's ``.gitattributes`` could not be read the rules are not
        known (a folder it forces in would be removed), so nothing is removed and the version is not written;
        the next run tries again. A failed read or removal does the same."""
        c = self.c
        try:
            stored = await read_code_scheme(c.record_sync_point, project_id)
        except Exception as e:
            self.logger.warning("Could not read the folder rules of project %s; clean-up waits: %s", project_id, e)
            return
        if folder_policy_current(stored):
            return
        if not rules_known:
            self.logger.warning(
                "Project %s: .gitattributes could not be read; stored folders are kept until it can be", project_id,
            )
            return
        prefix = f"/{project_path}/-/tree/HEAD/"
        try:
            async with c.data_store_provider.transaction() as tx_store:
                nodes = await tx_store.get_nodes_by_filters(
                    collection=CollectionNames.RECORDS.value,
                    filters={"connectorId": c.connector_id, "externalGroupId": f"{project_id}-code-repository"},
                    return_fields=["_key", "externalRecordId", "isDeleted"],
                    raise_on_error=True,
                )
            gone = [
                n for n in nodes
                if not n.get("isDeleted")
                and str(n.get("externalRecordId") or "").startswith(prefix)
                and not self._policy.keeps_folder(str(n["externalRecordId"])[len(prefix):])
            ]
            for node in gone:
                await c.data_entities_processor.on_record_deleted(node.get("id") or node.get("_key"))
        except Exception as e:
            log_skipped_part(self.logger, e, "Could not remove the skipped folders of project %s: %s", project_id, e)
            return
        if gone:
            self.logger.debug("Removed %s folder record(s) inside skipped trees of project %s", len(gone), project_id)
        await self._note_folder_policy(project_id)

    async def _record_synced_commit(self, project_id: int, commit_sha: str) -> None:
        await record_synced_commit(
            self.c.data_entities_processor, self.c.connector_id, f"{project_id}-code-repository", commit_sha,
        )

    # ------------------------------------------------------------------
    # Full sync
    # ------------------------------------------------------------------

    async def _sync_repo_full(
        self, project_id: int, project_path: str, walk_ref: str = "HEAD", *, listing: GitListing | None = None,
        plan: WalkPlan | None = None,
    ) -> WalkOutcome:
        """Full sync of the synced branch's folders and blobs at ``walk_ref``: one paginated GraphQL walk, or, with ``listing``, the
        pages of a git listing (no API call).

        Each page's folders and blobs are persisted immediately so only ~2 pages
        of entries are in memory at any time (the page being processed plus the
        page being pre-fetched). When a blob arrives before its parent folder
        the data-entities processor auto-creates a placeholder folder record;
        the real folder record (from the same or a later page) upgrades it in
        place — no data is lost. A record an older build stored under GitLab's
        percent-encoded id is moved to the raw id (same record key) as its entry
        is walked.

        ``COMPLETE`` when the walk saw the whole tree and removed what it did not
        meet; otherwise the caller must not advance the checkpoint, and must note
        the problem unless the outcome is ``FAILED_NOTED``.
        """
        c = self.c
        resume = plan.resume if plan is not None else None
        resumed = resume is not None
        after_cursor = resume.cursor if resume is not None and listing is None else ""
        pages_done = resume.page if resume is not None else 0
        pages_this_run = 0
        seen: set[str] = set()
        folders_walked = 0
        blobs_walked = 0
        all_ok = True
        # Entries that wait for the end of the walk (with the old id of their move, if any): their new id
        # or their folder's id holds another record. And every old id a walked entry asked for.
        deferred: list[tuple[str | None, RecordUpdate]] = []
        claimed: set[str] = set()
        # The listing path judged its tree before it got here (``_full_walk``); the API walk meets the tree page by page.
        walk_tally = FilterTally(self._policy) if listing is None else None

        def observe(page_trees: list[dict[str, Any]], page_blobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
            """What a page adds to the walk's view of the tree (no write); returns the folders to keep."""
            nonlocal all_ok, folders_walked, blobs_walked
            if any(n.get("pathMissing") for n in page_trees + page_blobs):
                # An entry that cannot be keyed is not known to be gone: nothing is removed this walk.
                self.logger.warning("Repository walk for project %s met an entry without a path", project_id)
                all_ok = False
            # What this walk writes: a blob the path policy leaves out is not kept.
            # A folder inside a skipped tree gets no record, and one stored earlier is removed with the rest;
            # with the rules unknown every folder stays (a failed read must not drop what it may force in).
            folders_walked += len(page_trees)
            if walk_tally is not None and walk_tally.active:
                walk_tally.add(str(n.get("path") or "") for n in page_blobs)
            kept = [n for n in page_trees if self._policy.keeps_folder(str(n.get("path") or ""))] if self._rules_known else list(page_trees)
            seen.update(str(n["webPath"]) for n in kept if n.get("webPath"))
            seen.update(str(n["webPath"]) for n in page_blobs if n.get("webPath")
                        and not _should_skip_dotfile_repo_path(str(n.get("path") or ""), self._policy))
            blobs_walked += len(page_blobs)
            return kept

        async def handle(page_trees: list[dict[str, Any]], page_blobs: list[dict[str, Any]]) -> None:
            nonlocal all_ok
            page_trees = observe(page_trees, page_blobs)
            if page_trees:
                all_ok = await self._persist_folder_records(
                    page_trees, project_id, deferred, claimed,
                ) and all_ok
            if page_blobs:
                all_ok = await self.build_code_file_records(
                    page_blobs, project_id, project_path, commit_sha=_commit_ref(walk_ref),
                    deferred=deferred, claimed=claimed,
                ) and all_ok

        async def save_position(page: int, cursor: str) -> bool:
            """Keep where the walk stands. Only at a clean boundary: nothing failed and no entry waits for the end of the walk."""
            if plan is None or not all_ok or deferred or claimed:
                return False
            try:
                await save_walk(c.record_sync_point, project_id, plan.state_at(page, cursor))
            except Exception as e:
                self.logger.warning("Could not save the walk position of project %s: %s", project_id, e)
                return False
            plan.saved = True
            return True

        def share_spent() -> str | None:
            if plan is None:
                return None
            if plan.deadline is not None and time.monotonic() >= plan.deadline:
                return "time"
            if listing is None and plan.limits.api_pages and pages_this_run >= plan.limits.api_pages:
                return "calls"
            return None

        async def cut(why: str, page: int, cursor: str) -> WalkOutcome | None:
            """Stop here for this run when the share is spent and the position could be kept."""
            if not await save_position(page, cursor):
                return None
            share = "time" if why == "time" else "GitLab calls"
            self.logger.info("Code walk of project %s stopped after %s page(s): this run's %s share is spent", project_id, page, share)
            c.note_planned_pause(
                f"code of project {project_path}: this run's {share} share was spent, so the sync stopped after {page} page(s); "
                "the next sync continues there"
            )
            return WalkOutcome.CUT

        if listing is not None:
            items = listing.items
            start = 0
            if resumed:
                offset = _git_resume_offset(listing, resume, moved=bool(plan and plan.caught_up))
                if offset is None:
                    self.logger.warning("Project %s: the saved walk position is not in the listing; walking from the first page", project_id)
                    await clear_walk(c.record_sync_point, project_id)
                    return WalkOutcome.RESTART
                start = offset

            def split(chunk: list[Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
                return ([listing.node(i) for i in chunk if i.kind == "tree"], [listing.node(i) for i in chunk if i.kind == "blob"])

            # What an earlier run wrote is read again without writing, so the prune stays exact.
            for lo in range(0, start, PAGE_SIZE):
                observe(*split(items[lo:min(lo + PAGE_SIZE, start)]))
            consumed = start
            while consumed < len(items):
                chunk = items[consumed:consumed + PAGE_SIZE]
                await handle(*split(chunk))
                consumed += len(chunk)
                pages_done = -(-consumed // PAGE_SIZE)
                pages_this_run += 1
                if plan is not None and consumed < len(items):
                    cursor = _entry_key(items[consumed - 1])
                    if (why := share_spent()) is not None and (outcome := await cut(why, pages_done, cursor)) is not None:
                        return outcome
                    if pages_this_run % plan.limits.save_every == 0:
                        await save_position(pages_done, cursor)
        else:
            pending: asyncio.Task[tuple[str, list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]] | None = (
                asyncio.create_task(self._fetch_entries_page(project_path, project_id, after_cursor, walk_ref))
            )
            try:
                while pending is not None:
                    kind, page_trees, page_blobs, page_info = await pending
                    pending = None
                    if resumed and pages_this_run == 0 and (kind == "empty" or (kind == "data" and not page_trees and not page_blobs)):
                        # The saved commit or cursor is not one GitLab answers for any more (a force push and a prune): nothing was
                        # written from it, so the walk starts again from the first page. A failed read (an outage, a GraphQL error)
                        # says nothing about the commit: the position stays and the run fails like any other.
                        self.logger.warning("Project %s: the saved walk position is gone; walking from the first page", project_id)
                        await clear_walk(c.record_sync_point, project_id)
                        return WalkOutcome.RESTART
                    if kind in ("abort", "limited"):
                        return WalkOutcome.FAILED
                    if kind == "empty":
                        break
                    continue_paging, next_cursor = _should_continue_repo_tree_pagination(page_info)
                    if continue_paging and next_cursor == after_cursor:
                        self.logger.warning(
                            "Repository walk for project %s stalled: cursor %r did not advance; "
                            "stopping without advancing the checkpoint.",
                            project_id, next_cursor,
                        )
                        return WalkOutcome.FAILED
                    after_cursor = next_cursor
                    if continue_paging:
                        pending = asyncio.create_task(
                            self._fetch_entries_page(project_path, project_id, after_cursor, walk_ref)
                        )
                    await handle(page_trees, page_blobs)
                    pages_done += 1
                    pages_this_run += 1
                    if plan is not None and continue_paging:
                        if (why := share_spent()) is not None and (outcome := await cut(why, pages_done, after_cursor)) is not None:
                            return outcome
                        if pages_done % plan.limits.save_every == 0:
                            await save_position(pages_done, after_cursor)
            finally:
                if pending is not None and not pending.done():
                    pending.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await pending

        if folders_walked + blobs_walked == 0:
            if listing is not None:
                # Git proves an empty branch only when the head's tree is the empty tree: any other empty answer keeps everything.
                if listing.proved_empty:
                    self.logger.debug("The branch of project %s is empty (empty tree)", project_id)
                    return WalkOutcome.COMPLETE if await self._remove_unwalked(project_id, set()) else WalkOutcome.FAILED
                await self._keep_stored_code(project_id, project_path)
                c.note_sync_problem(
                    f"code of project {project_path}: the git listing was empty for a commit that has files; existing records kept"
                )
                return WalkOutcome.FAILED_NOTED
            # GitLab answers a ref it cannot resolve with an empty tree, not an error: an empty walk
            # removes the stored code only when a second, independent read agrees the tree is empty.
            if await self._tree_has_entries(project_id, walk_ref) is not False:
                await self._keep_stored_code(project_id, project_path)
                c.note_sync_problem(
                    f"code of project {project_path}: GitLab returned an empty file tree for a commit that has "
                    "files (or it could not be checked); existing records kept"
                )
                return WalkOutcome.FAILED_NOTED
            self.logger.debug("No repository entries found for project %s", project_id)
            return WalkOutcome.COMPLETE if await self._remove_unwalked(project_id, set()) else WalkOutcome.FAILED

        all_ok = await self._replay_deferred_moves(deferred, claimed) and all_ok
        self.logger.info(
            "Full code sync for project %s: %s folder(s), %s file(s) walked%s",
            project_id, folders_walked, blobs_walked,
            "" if all_ok else " (INCOMPLETE - checkpoint withheld)",
        )
        # Checked before anything is removed: the unresolved-name pruning below removes records too.
        # A continued walk counted only this run's pages, so the tally cannot judge it (it continues only a walk with nothing stored).
        if all_ok and not resumed and walk_tally is not None and (why := walk_tally.refusal(project_path, walk_ref)) is not None:
            self.logger.warning("%s", why)
            await self._keep_stored_code(project_id, project_path)
            c.note_sync_problem(f"code of project {project_path}: {why}")
            return WalkOutcome.FAILED_NOTED
        if all_ok and listing is not None and listing.unresolved:
            # A name GitLab's listing could not be matched to may have a stored record under a spelling this run does not know: those
            # records (and their folders) are kept, everything else is pruned as usual. The checkpoint stays, so the next run looks again.
            keep = unresolved_keep_ids(project_path, listing.unresolved)
            if keep is None:
                await self._keep_stored_code(project_id, project_path)
            else:
                if not await self._remove_unwalked(project_id, seen | keep):
                    return WalkOutcome.FAILED
                await self._keep_stored_code(project_id, project_path, only=keep)
            # Reported as a notice (see _git_listing), not a sync problem: a sync problem would also stop the unlink of what GitLab deleted.
            return WalkOutcome.FAILED_NOTED
        if all_ok and resumed:
            # What an earlier run wrote is not written again: it must still count as seen by a full sync in progress.
            await self._keep_stored_code(project_id, project_path)
        # A continued API walk did not see the pages an earlier run wrote, so it cannot tell what is gone from what it did not
        # meet; it only continues a walk that began with nothing stored, which has nothing stale to remove. A git listing is read
        # whole (the skipped pages without a write), so its prune is exact.
        if all_ok and (listing is not None or not resumed):
            all_ok = await self._remove_unwalked(project_id, seen)
        return WalkOutcome.COMPLETE if all_ok else WalkOutcome.FAILED

    async def _tree_has_entries(self, project_id: int, sha: str) -> bool | None:
        """Whether REST lists anything at the root of ``sha``; None when it cannot tell (a 404 included)."""
        c = self.c
        try:
            res = await c.runtime.ds_call(
                c.data_source.list_repo_tree, project_id=project_id, ref=sha, path=None, recursive=False,
                get_all=False,
            )
        except Exception as e:
            self.logger.warning("Could not check the file tree of project %s: %s", project_id, e)
            return None
        if not res.success:
            return None
        return bool(res.data)

    async def _keep_stored_code(self, project_id: int, project_path: str, only: set[str] | None = None) -> None:
        """Note the project's stored files and folders kept for this run (``only``: those with these external ids), so the unlink after
        a full sync leaves them alone; a lookup that fails makes the run incomplete instead."""
        c = self.c
        try:
            async with c.data_store_provider.transaction() as tx_store:
                nodes = await tx_store.get_nodes_by_filters(
                    collection=CollectionNames.RECORDS.value,
                    filters={"connectorId": c.connector_id, "externalGroupId": f"{project_id}-code-repository"},
                    return_fields=["_key", "externalRecordId"],
                    raise_on_error=True,
                )
        except Exception as e:
            log_skipped_part(self.logger, e, "Could not read the stored code of project %s to keep it: %s", project_id, e)
            c.note_sync_problem(f"code of project {project_path}: stored code could not be kept: {e}")
            return
        record_ids = [rid for n in nodes if (only is None or n.get("externalRecordId") in only) and (rid := n.get("id") or n.get("_key"))]
        # Read through the project's code group, written with its members every sync: code has no grant of its own.
        c.data_entities_processor.note_kept_records(c.connector_id, record_ids, access_read=True)

    async def remove_code(self, project_id: int, before_removing: Callable[[int], Awaitable[None]]) -> int:
        """The project's repository is turned off in GitLab: remove every stored file and folder and return
        how many there were. ``before_removing(n)`` runs once the ``n`` live records are known and before the
        first one goes. A store read or delete that fails raises: an unreadable store is not an empty one."""
        c = self.c
        async with c.data_store_provider.transaction() as tx_store:
            nodes = await tx_store.get_nodes_by_filters(
                collection=CollectionNames.RECORDS.value,
                filters={"connectorId": c.connector_id, "externalGroupId": f"{project_id}-code-repository"},
                return_fields=["_key", "isDeleted"],
                raise_on_error=True,
            )
        live = [n for n in nodes if not n.get("isDeleted")]
        await before_removing(len(live))
        # A walk left open would continue over records that are gone.
        await clear_walk(c.record_sync_point, project_id)
        await self._delete_records([n.get("id") or n.get("_key") for n in live])
        await self._drop_tip(project_id)
        return len(live)

    async def _remove_unwalked(self, project_id: int, seen: set[str]) -> bool:
        """After a complete walk, remove the stored files and folders it did not meet:
        deleted, moved, renamed, now excluded, or stored under an old project path."""
        c = self.c
        try:
            async with c.data_store_provider.transaction() as tx_store:
                # Ids and paths only: a large repository has many stored records.
                nodes = await tx_store.get_nodes_by_filters(
                    collection=CollectionNames.RECORDS.value,
                    filters={"connectorId": c.connector_id, "externalGroupId": f"{project_id}-code-repository"},
                    return_fields=["_key", "externalRecordId", "isDeleted"],
                    raise_on_error=True,
                )
            gone = [n for n in nodes if not n.get("isDeleted") and n.get("externalRecordId") not in seen]
            # Deepest first, so a folder goes after what hangs under it.
            gone.sort(key=lambda n: str(n.get("externalRecordId") or "").count("/"), reverse=True)
            await self._delete_records([n.get("id") or n.get("_key") for n in gone])
        except Exception as e:
            log_skipped_part(self.logger, e, "Could not remove files the walk of project %s did not find: %s", project_id, e)
            return False
        if gone:
            self.logger.debug("Removed %s file/folder record(s) no longer in project %s", len(gone), project_id)
        return True

    async def _persist_folder_records(
        self, tree_nodes: list[dict[str, Any]], project_id: int,
        deferred: list[tuple[str | None, RecordUpdate]] | None = None, claimed: set[str] | None = None,
    ) -> bool:
        """Persist folder records from a single page in one batch."""
        external_group_id = f"{project_id}-code-repository"
        code_files_enabled = self._code_files_indexing_enabled()

        updates: list[RecordUpdate] = []
        moved_from: dict[str, str] = {}
        for item in tree_nodes:
            if item.get("type") != "tree":
                continue
            file_path = item.get("path") or ""
            file_name = item.get("name")
            external_record_id = item.get("webPath")
            if not external_record_id or not file_name:
                self.logger.warning("Skipping tree %s: missing webPath/name", file_path)
                continue
            parent_external_record_id = (
                external_record_id.rpartition("/")[0] if "/" in file_path else None
            )
            tree_record = self._build_folder_record(
                folder_name=str(file_name),
                external_record_id=external_record_id,
                weburl=item.get("webUrl"),
                folder_hash=item.get("sha"),
                external_group_id=external_group_id,
                parent_external_record_id=parent_external_record_id,
                code_files_enabled=code_files_enabled,
            )
            updates.append(RecordUpdate(
                record=tree_record, is_new=True, is_updated=False, is_deleted=False,
                metadata_changed=False, content_changed=False, permissions_changed=False,
                external_record_id=str(external_record_id), new_permissions=[], old_permissions=[],
            ))
            if item.get("movedFrom"):
                moved_from[str(external_record_id)] = str(item["movedFrom"])
        if updates:
            return await self._write_page(updates, moved_from, deferred, claimed)
        return True

    async def _write_page(
        self, updates: list[RecordUpdate], moved_from: dict[str, str],
        deferred: list[tuple[str | None, RecordUpdate]] | None, claimed: set[str] | None,
    ) -> bool:
        """Write a walked page. A live record stored under an entry's old (encoded) id that is the same
        file or folder is moved to the new id, keeping its record key, edges and vectors; the rest is
        written as usual. An entry waits for the end of the walk while its new id is held, or while its
        parent's id does not hold its parent (a look-alike folder's record can sit there until the walk
        has moved it): written then, it would hang under another folder. One store read per page."""
        if not moved_from or deferred is None or claimed is None:
            return await self._process_records(updates)
        c = self.c
        updates = sorted(updates, key=lambda u: u.external_record_id.count("/"))
        try:
            snap = await c.data_entities_processor.get_records_by_external_ids(c.connector_id, sorted(
                set(moved_from.values()) | {u.external_record_id for u in updates}
                | {p for u in updates if (p := u.record.parent_external_record_id)}))
            same = await self._same_entries([(snap.get(moved_from.get(u.external_record_id, "")), u) for u in updates])
            claimed.update(o for o in moved_from.values() if (h := snap.get(o)) is not None and is_live_record(h))
        except Exception as e:
            # Not known which old ids are stored: every one stays claimed, so no other entry takes a record this walk could not move.
            claimed.update(moved_from.values())
            log_skipped_part(self.logger, e, "Could not read the stored code records to move: %s", e)
            return False
        move = _moves_left({u.external_record_id: moved_from.get(u.external_record_id) for u in updates}, same)
        plain: list[RecordUpdate] = []
        moves: list[tuple[str, Any, list[Any]]] = []
        moved: set[str] = set()
        written: set[str] = set()
        for u in updates:
            new_id, parent = u.external_record_id, u.record.parent_external_record_id
            old_id = moved_from[new_id] if new_id in move else None
            # Plain writes go before the moves, so a plain entry cannot hang under a folder moved here.
            ready = {*moved, *written} if old_id else written
            if (parent and parent not in ready and not self._holds(snap, parent)) or (
                    old_id and (h := snap.get(new_id)) is not None and is_live_record(h)):
                deferred.append((old_id, u))
            elif old_id:
                # No grants added: code grants live on the repository's record group.
                moves.append((old_id, u.record, []))
                moved.add(new_id)
            else:
                plain.append(u)
                written.add(new_id)
        ok = await self._process_records(plain)
        try:
            await self._move(moves)
        except Exception as e:
            log_skipped_part(self.logger, e, "Error moving repo records to their raw ids: %s", e)
            return False
        return ok

    async def _move(self, ready: list[tuple[str, Any, list[Any]]]) -> None:
        """Move records to their raw ids, parents before children. A child whose parent moved in an earlier
        batch still names the parent's old id, and the store follows ancestors by id: the old storage path
        of its move would miss the parent, and its blob move would take whatever is stored at that shorter
        path. It is pointed at the parent's new id first; its storage path is unchanged, so no blob moves."""
        if not ready:
            return
        c = self.c
        ready.sort(key=lambda m: m[1].external_record_id.count("/"))
        parents = {rec.parent_external_record_id for _, rec, _ in ready if rec.parent_external_record_id}
        found = await c.data_entities_processor.get_records_by_external_ids(
            c.connector_id, sorted({old for old, _, _ in ready} | parents),
        )
        # Only when the parent's new id holds the parent itself: a look-alike folder may have moved onto
        # the old one, so a live record there proves nothing.
        patches = [{"id": stored.id, "externalParentId": rec.parent_external_record_id}
                   for old_id, rec, _ in ready
                   if (stored := found.get(old_id)) is not None
                   and stored.parent_external_record_id not in (None, rec.parent_external_record_id)
                   and self._holds(found, rec.parent_external_record_id)]
        if patches:
            async with c.data_store_provider.transaction() as tx_store:
                await tx_store.batch_update_nodes(patches, CollectionNames.RECORDS.value)
        await c.data_entities_processor.on_records_moved(ready)

    async def _replay_deferred_moves(
        self, deferred: list[tuple[str | None, RecordUpdate]], claimed: set[str],
    ) -> bool:
        """Write the entries that waited, once the walk has met every entry, in passes while one makes
        progress. The record on a move's old id is read again: an entry written in place there since
        has made it its own. A live holder of the new id is retired by the move, which hands its children
        to the moved record: this entry's twin, or a stale record no walked entry asked for. One a walked
        entry asks for as its old id waits (that entry's own move may have failed)."""
        c = self.c
        pending = deferred
        try:
            while pending:
                pending.sort(key=lambda m: m[1].external_record_id.count("/"))
                ids = {i for old_id, u in pending
                       for i in (old_id, u.external_record_id, u.record.parent_external_record_id) if i}
                snap = await c.data_entities_processor.get_records_by_external_ids(c.connector_id, sorted(ids))
                same = await self._same_entries([(snap.get(old_id) if old_id else None, u) for old_id, u in pending])
                move = _moves_left({u.external_record_id: old_id for old_id, u in pending}, same)
                held = [(h, u) for _, u in pending if u.external_record_id in move
                        and (h := snap.get(u.external_record_id)) is not None and is_live_record(h)]
                twin = await self._same_entries(held)
                moves: list[tuple[str, Any, list[Any]]] = []
                plain: list[RecordUpdate] = []
                still: list[tuple[str | None, RecordUpdate]] = []
                moved: set[str] = set()
                written: set[str] = set()
                for old_id, u in pending:
                    new_id, parent = u.external_record_id, u.record.parent_external_record_id
                    is_move = new_id in move
                    # Moves go before plain writes in a pass.
                    ready = moved if is_move else {*moved, *written}
                    if parent and parent not in ready and not self._holds(snap, parent):
                        still.append((old_id, u))
                        continue
                    if is_move and not twin.get(new_id, True) and new_id in claimed:
                        still.append((old_id, u))
                        continue
                    if is_move:
                        moves.append((str(old_id), u.record, []))
                        moved.add(new_id)
                    else:
                        plain.append(u)
                        written.add(new_id)
                if not moves and not plain:
                    break
                await self._move(moves)
                if plain and not await self._process_records(plain):
                    return False
                pending = still
        except Exception as e:
            log_skipped_part(self.logger, e, "Error moving repo records to their raw ids: %s", e)
            return False
        if pending:
            self.logger.warning("%s code record(s) could not be written: their id or their folder's is still held",
                              len(pending))
            return False
        return True

    async def _same_entries(self, pairs: list[tuple[Record | None, RecordUpdate]]) -> dict[str, bool]:
        """For each walked entry, whether the stored record paired with it is its own record. Ids, parent ids and names
        alone cannot tell ``a b/x`` stored under GitLab's encoding from a folder literally named ``a%20b/x``
        stored raw: a file is matched by its stored git path, read for every file in one call."""
        out: dict[str, bool] = {}
        files: dict[str, tuple[str, str | None]] = {}
        for rec, u in pairs:
            new_id = u.external_record_id
            out[new_id] = False
            if rec is None or not is_live_record(rec) or rec.record_name != u.record.record_name:
                continue
            if u.record.record_type == RecordType.CODE_FILE.value or isinstance(u.record, CodeFileRecord):
                files[new_id] = (rec.id, getattr(u.record, "file_path", None))
            else:
                out[new_id] = self._folder_is(rec, new_id)
        if files:
            typed = await self.c.data_entities_processor.get_typed_records_by_ids(
                sorted({rid for rid, _ in files.values()}), raise_on_error=True,
            )
            for new_id, (rid, path) in files.items():
                stored = getattr(typed.get(rid), "file_path", None)
                out[new_id] = bool(stored) and stored == path
        return out

    @staticmethod
    def _folder_is(rec: Record, raw_id: str) -> bool:
        """Whether the stored folder record ``rec`` is the folder whose raw id is ``raw_id``. A compare stores
        a folder at its raw id with no tree sha, so its id names it. A walk stores GitLab's link, which
        percent-encodes the path, so the link names it once decoded (its end: a branch name may hold
        slashes). A compare of an older build that kept the tree sha stored the link unencoded, so a
        literal ``a%20b/x`` there reads as ``a b/x``: such a record is never taken as its own folder's
        while it holds its id, and moved to its look-alike only until the walk writes in place over it."""
        marker = "/-/tree/HEAD/"
        path, own = raw_id.partition(marker)[2], rec.external_record_id.partition(marker)[2]
        if not path or not own or rec.record_name != path.rpartition("/")[2]:
            return False
        if not rec.external_revision_id:
            return own == path
        link = str(rec.weburl or "")
        if "/-/tree/" not in link:
            return False
        return unquote(link.split("/-/tree/", 1)[1]).endswith("/" + path)

    def _holds(self, snap: dict[str, Record], raw_id: str) -> bool:
        """Whether the folder ``raw_id`` is known to hold its own live record in ``snap``."""
        rec = snap.get(raw_id)
        return rec is not None and is_live_record(rec) and self._folder_is(rec, raw_id)

    async def _fetch_entries_page(
        self, project_path: str, project_id: int, after_cursor: str, walk_ref: str = "HEAD",
    ) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
        """Fetch one ``paginatedTree`` page. Returns ``(kind, trees, blobs, page_info)``.

        ``kind`` is ``"data"``, ``"empty"`` (nothing left to walk), ``"abort"``
        (the caller must not advance the checkpoint) or ``"limited"`` (a rate limit
        outlasted the runtime's wait; the caller must not advance the checkpoint
        either). A missing tree aborts, and a page with no entries that says more
        follow is retried like a failed one.

        Transport failures are retried ``_GITLAB_TREE_PAGE_MAX_ATTEMPTS`` times
        with exponential backoff before aborting: one transiently slow page must
        not throw away an otherwise-successful walk of a huge repository. A
        GraphQL ``errors`` payload aborts immediately — that is a permissions or
        query-shape problem a retry cannot change. A rate limit is not retried
        here: the runtime has already waited as long as GitLab asked, the same
        page each time (``RuntimeHelper.call_with_auth_retry``).
        """
        last_error: str | None = None
        for attempt in range(1, _GITLAB_TREE_PAGE_MAX_ATTEMPTS + 1):
            if attempt > 1:
                delay = _GITLAB_TREE_PAGE_RETRY_BACKOFF_SECONDS * (2 ** (attempt - 2))
                self.logger.warning(
                    "Retrying repository entries page for project %s "
                    "(attempt %s/%s, cursor=%r) in %.0fs: %s",
                    project_id, attempt, _GITLAB_TREE_PAGE_MAX_ATTEMPTS,
                    after_cursor, delay, last_error,
                )
                await asyncio.sleep(delay)
            kind, trees, blobs, page_info, last_error = await self._fetch_entries_page_once(
                project_path, project_id, after_cursor, walk_ref
            )
            if kind == "limited":
                self.logger.warning("gitlab.repo_walk.rate_limited", extra={"project_id": project_id})
                return kind, [], [], {}
            if kind != "retry":
                return kind, trees, blobs, page_info

        self.logger.warning(
            "Repository entries page failed after %s attempts for project %s "
            "(cursor=%r): %s",
            _GITLAB_TREE_PAGE_MAX_ATTEMPTS, project_id, after_cursor, last_error,
        )
        return "abort", [], [], {}

    async def _fetch_entries_page_once(
        self, project_path: str, project_id: int, after_cursor: str, walk_ref: str = "HEAD",
    ) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]], dict[str, Any], str | None]:
        """One attempt at a ``paginatedTree`` page.

        Returns ``(kind, trees, blobs, page_info, error)`` where ``kind`` adds
        ``"retry"`` (transient transport failure) to the caller-facing kinds.
        """
        c = self.c
        empty: list[dict[str, Any]] = []
        try:
            res = await c.runtime.ds_call_async(
                c.data_source.get_repo_entries_g,
                project_id=project_path, ref=walk_ref, after_cursor=after_cursor,
            )
        except Exception as e:
            return "retry", empty, empty, {}, f"{type(e).__name__}: {e}"
        if is_rate_limited(res):
            return "limited", empty, empty, {}, res.error
        if not res.success or not res.data:
            return "retry", empty, empty, {}, res.error or "empty response body"
        try:
            data: dict[str, Any] = json.loads(res.data)
        except json.JSONDecodeError as e:
            # A truncated body is a transport problem, not a semantic one.
            return "retry", empty, empty, {}, f"malformed JSON: {e}"
        if "errors" in data:
            self.logger.warning(
                "GraphQL errors for project %s: %s", project_id, json.dumps(data["errors"])
            )
            return "abort", empty, empty, {}, None

        project = (data.get("data") or {}).get("project")
        repository = (project or {}).get("repository")
        paginated_tree = (repository or {}).get("paginatedTree")
        if paginated_tree is None:
            # An empty repository never reaches the walk, so a missing tree cannot vouch
            # that the stored code is gone.
            self.logger.warning(
                "GitLab returned no repository tree for project %s although its branch has a commit",
                project_id,
            )
            return "abort", empty, empty, {}, None
        nodes = paginated_tree.get("nodes") or []
        page_info = paginated_tree.get("pageInfo") or {}
        if not nodes:
            # More pages are promised, with or without a cursor: the walk cannot end here.
            if page_info.get("hasNextPage"):
                return "retry", empty, empty, {}, "page carried no entries although more follow"
            return "empty", empty, empty, page_info, None
        entry: dict[str, Any] = nodes[0]
        trees = (entry.get("trees") or {}).get("nodes") or []
        blobs = (entry.get("blobs") or {}).get("nodes") or []
        trees = [self._rekey_entry(n, project_path, walk_ref, "tree") for n in trees]
        blobs = [self._rekey_entry(n, project_path, walk_ref, "blob") for n in blobs]
        return "data", trees, blobs, page_info, None

    def _rekey_entry(
        self, node: dict[str, Any], project_path: str, walk_ref: str, kind: str,
    ) -> dict[str, Any]:
        """A walked entry keyed by its raw path at HEAD, as the incremental pass keys it.

        GitLab's ``webPath`` names the walked ref and percent-encodes the path, with
        its own escaping rules; the id is never derived from it. ``movedFrom`` is the
        id an older build stored for the entry (``webPath`` with the ref replaced by
        HEAD) when it differs. A blob keeps GitLab's ``webUrl`` (pinned to the
        commit); a folder links to the branch.
        """
        raw = str(node.get("path") or "")
        if not raw:
            return {**node, "webPath": "", "pathMissing": True}
        build = _code_blob_web_path if kind == "blob" else _code_tree_web_path
        web_path = build(project_path, raw)
        gitlab_path = str(node.get("webPath") or "")
        marker = f"/-/{kind}/{walk_ref}/"
        old = gitlab_path.replace(marker, f"/-/{kind}/HEAD/", 1) if marker in gitlab_path else None
        entry = {**node, "webPath": web_path, "movedFrom": old if old and old != web_path else None}
        if kind == "tree" and walk_ref != "HEAD":
            entry["webUrl"] = _ref_web_url(self.c._gitlab_base_url, web_path, self._link_ref())
        return entry

    # ------------------------------------------------------------------
    # Incremental sync
    # ------------------------------------------------------------------

    async def _sync_repo_incremental(
        self, project_id: int, project_path: str, from_sha: str, to_sha: str
    ) -> bool:
        """Incremental sync using compare-commits; returns False on failure."""
        c = self.c
        compare_res = await c.runtime.ds_call(
            c.data_source.compare_commits,
            project_id=project_id, from_sha=from_sha, to_sha=to_sha, straight=True,
        )
        if not compare_res.success or compare_res.data is None:
            self.logger.warning("compare_commits failed for project %s: %s", project_id, compare_res.error)
            return False

        compare_data = compare_res.data
        # GitLab cuts the diff list at the instance's limits and says so with
        # ``compare_timeout``; there is no ``overflow`` field on this endpoint.
        if isinstance(compare_data, dict):
            diffs = compare_data.get("diffs") or []
            overflow = compare_data.get("compare_timeout") or compare_data.get("overflow")
        else:
            diffs = getattr(compare_data, "diffs", None) or []
            overflow = getattr(compare_data, "compare_timeout", None) or getattr(compare_data, "overflow", None)

        # shortcut: unlike GitHub (SC-11) there is no tree-diff fallback -- GitLab's tree is a
        # paginated walk, so diffing two trees costs two full walks; add one if full syncs
        # after >1000-file pushes show up in the logs as a cost.
        if overflow:
            self.logger.warning(
                "compare_commits returned overflow=true for project %s (%s diffs); falling back to full sync",
                project_id, len(diffs),
            )
            return False
        if len(diffs) >= GITLAB_COMPARE_DIFF_LIMIT:
            self.logger.warning("Too many diffs (%s) for project %s; falling back to full sync", len(diffs), project_id)
            return False

        touched = {d.get(k) if isinstance(d, dict) else getattr(d, k, None) for d in diffs for k in ("old_path", "new_path")}
        if ".gitattributes" in touched:
            await self._walk_next_run(project_id)
        deletes, adds, modifies, renames = _classify_compare_diffs(diffs, self._policy)
        self.logger.debug(
            "Incremental code sync for project %s: %s deletes, %s adds, %s modifies, %s renames (before SHA reconcile)",
            project_id, len(deletes), len(adds), len(modifies), len(renames),
        )

        deletes, adds, extra_renames = await self._reconcile_sha_moves(project_id, project_path, deletes, adds, ref=to_sha)
        renames = renames + extra_renames
        if extra_renames:
            self.logger.debug("SHA reconcile promoted %s delete+add pair(s) to rename for project %s", len(extra_renames), project_id)

        self.logger.info(
            "Incremental code sync for project %s (final): %s deletes, %s adds, %s modifies, %s renames",
            project_id, len(deletes), len(adds), len(modifies), len(renames),
        )

        all_ok = True
        if deletes:
            await self._delete_code_files_by_paths(project_id, project_path, deletes)
        if renames:
            rename_ok = await self._apply_code_renames(project_id, project_path, renames, ref=to_sha)
            all_ok = all_ok and rename_ok
        upsert_paths = list(dict.fromkeys(adds + modifies))
        if upsert_paths:
            upsert_ok = await self._upsert_code_files_by_paths(project_id, project_path, upsert_paths, ref=to_sha)
            all_ok = all_ok and upsert_ok

        removed_paths = deletes + [old_p for old_p, _ in renames]
        if removed_paths:
            await self._cleanup_emptied_folders(project_id, project_path, removed_paths)

        if not all_ok:
            self.logger.warning(
                "Incremental sync for project %s completed with partial failures; checkpoint not advanced",
                project_id,
            )
        return all_ok

    # ------------------------------------------------------------------
    # SHA reconciliation
    # ------------------------------------------------------------------

    async def _reconcile_sha_moves(
        self, project_id: int, project_path: str, deletes: list[str], adds: list[str], ref: str = "HEAD",
    ) -> tuple[list[str], list[str], list[tuple[str, str]]]:
        """Promote delete+add pairs sharing the same blob SHA into renames."""
        if not deletes or not adds:
            return deletes, adds, []
        added_sha_map, _ = await self._resolve_blob_sha_by_path(project_id, adds, ref=ref)
        sha_to_new_path: dict[str, str] = {}
        for new_path, sha in added_sha_map.items():
            sha_to_new_path.setdefault(sha, new_path)
        extra_renames: list[tuple[str, str]] = []
        promoted_deletes: set[str] = set()
        promoted_adds: set[str] = set()
        stored = await self._stored_by_external_ids([_code_blob_web_path(project_path, p) for p in deletes])
        for old_path in deletes:
            existing = stored.get(_code_blob_web_path(project_path, old_path))
            if existing is None:
                continue
            stored_sha = getattr(existing, "external_revision_id", None) or ""
            if not stored_sha:
                continue
            new_path = sha_to_new_path.get(stored_sha)
            if new_path is None or new_path in promoted_adds:
                continue
            extra_renames.append((old_path, new_path))
            promoted_deletes.add(old_path)
            promoted_adds.add(new_path)
        return (
            [p for p in deletes if p not in promoted_deletes],
            [p for p in adds if p not in promoted_adds],
            extra_renames,
        )

    async def _resolve_blob_sha_by_path(
        self, project_id: int, repo_paths: list[str], ref: str = "HEAD",
    ) -> tuple[dict[str, str], bool]:
        """Fetch blob SHAs for a list of repo-relative paths via list_repo_tree."""
        by_parent: dict[str | None, list[str]] = {}
        for repo_path in repo_paths:
            parent = repo_path.rpartition("/")[0] if "/" in repo_path else None
            by_parent.setdefault(parent, []).append(repo_path)
        sha_map: dict[str, str] = {}
        all_ok = True
        for parent, child_paths in by_parent.items():
            tree_res = await self.c.runtime.paged_list(
                self.c.data_source.list_repo_tree,
                project_id=project_id, ref=ref, path=parent, recursive=False,
                progress_label=f"resolve-sha tree {parent or '/'} project {project_id}",
            )
            if not tree_res.success or not tree_res.data:
                all_ok = False
                continue
            for entry in tree_res.data:
                entry_path = entry.get("path") if isinstance(entry, dict) else getattr(entry, "path", None)
                entry_type = entry.get("type") if isinstance(entry, dict) else getattr(entry, "type", None)
                blob_sha = entry.get("id") if isinstance(entry, dict) else getattr(entry, "id", None)
                if entry_path and entry_type == "blob" and blob_sha and str(entry_path) in child_paths:
                    sha_map[str(entry_path)] = str(blob_sha)
        return sha_map, all_ok

    # ------------------------------------------------------------------
    # Rename / upsert / delete
    # ------------------------------------------------------------------

    async def _apply_code_renames(
        self, project_id: int, project_path: str, renames: list[tuple[str, str]], ref: str = "HEAD",
        known: dict[str, str] | None = None,
    ) -> bool:
        """Apply in-place rename for a list of ``(old_path, new_path)`` pairs. ``known`` (new path -> blob id, from a git diff) spares the tree reads."""
        if not renames:
            return True
        c = self.c
        new_paths = [new_p for _, new_p in renames]
        all_ok = await self._ensure_folder_records_for_paths(project_id, project_path, new_paths, ref=ref)

        by_parent: dict[str | None, list[str]] = {}
        for repo_path in new_paths:
            parent = repo_path.rpartition("/")[0] if "/" in repo_path else None
            by_parent.setdefault(parent, []).append(repo_path)

        new_sha_map: dict[str, str] = {}
        name_map: dict[str, str] = {}
        if known is not None:
            new_sha_map = {p: known[p] for p in new_paths if p in known}
            name_map = {p: p.rsplit("/", 1)[-1] for p in new_paths if p in known}
            by_parent = {}
        for parent, child_paths in by_parent.items():
            tree_res = await c.runtime.paged_list(
                c.data_source.list_repo_tree, project_id=project_id, ref=ref, path=parent, recursive=False,
                progress_label=f"rename tree {parent or '/'} project {project_id}",
            )
            if not tree_res.success or not tree_res.data:
                all_ok = False
                continue
            for entry in tree_res.data:
                entry_path = entry.get("path") if isinstance(entry, dict) else getattr(entry, "path", None)
                entry_type = entry.get("type") if isinstance(entry, dict) else getattr(entry, "type", None)
                entry_name = entry.get("name") if isinstance(entry, dict) else getattr(entry, "name", None)
                blob_sha_e = entry.get("id") if isinstance(entry, dict) else getattr(entry, "id", None)
                if entry_path and entry_type == "blob" and str(entry_path) in child_paths:
                    if blob_sha_e:
                        new_sha_map[str(entry_path)] = str(blob_sha_e)
                    if entry_name:
                        name_map[str(entry_path)] = str(entry_name)

        external_group_id = f"{project_id}-code-repository"
        code_files_enabled = self._code_files_indexing_enabled()
        test_files_enabled = self._test_files_indexing_enabled()

        moves: list[tuple[str, Any, list[Any]]] = []
        for old_path, new_path in renames:
            blob_sha = new_sha_map.get(new_path)
            file_name = name_map.get(new_path)
            if not file_name:
                self.logger.warning("Could not resolve name for rename target %r in project %s; falling back to delete+add", new_path, project_id)
                await self._delete_code_files_by_paths(project_id, project_path, [old_path])
                await self._upsert_code_files_by_paths(project_id, project_path, [new_path], ref=ref)
                continue
            if _should_skip_dotfile_repo_path(new_path, self._policy):
                await self._delete_code_files_by_paths(project_id, project_path, [old_path])
                continue
            web_path = _code_blob_web_path(project_path, new_path)
            weburl = _ref_web_url(c._gitlab_base_url, web_path, "HEAD")
            parent_dir = new_path.rpartition("/")[0] if "/" in new_path else None
            parent_external_record_id = _code_tree_web_path(project_path, parent_dir) if parent_dir else None
            # Leave source timestamps unset — on_records_moved keeps the stored
            # Git timestamps rather than overwriting with sync time.
            new_record = self._build_blob_record(
                file_name=file_name,
                file_path=new_path,
                external_record_id=web_path,
                weburl=weburl,
                blob_sha=blob_sha,
                external_group_id=external_group_id,
                parent_external_record_id=parent_external_record_id,
                code_files_enabled=code_files_enabled,
                test_files_enabled=test_files_enabled,
                commit_sha=_commit_ref(ref),
            )
            old_external_id = _code_blob_web_path(project_path, old_path)
            moves.append((old_external_id, new_record, []))

        moves = await self._moves_without_new_nested_only(moves)
        if moves:
            await c.data_entities_processor.on_records_moved(moves)

        return all_ok

    async def _upsert_code_files_by_paths(
        self, project_id: int, project_path: str, paths: list[str], ref: str = "HEAD", known: dict[str, str] | None = None,
    ) -> bool:
        """Upsert code file records for given repo-relative paths. ``known`` (path -> blob id, from a git diff) spares the tree reads."""
        c = self.c
        unique_paths = list(dict.fromkeys(paths))
        if not unique_paths:
            return True
        all_ok = await self._ensure_folder_records_for_paths(project_id, project_path, unique_paths, ref=ref)
        nodes: list[dict[str, Any]] = []
        by_parent: dict[str | None, list[str]] = {}
        for repo_path in unique_paths:
            parent = repo_path.rpartition("/")[0] if "/" in repo_path else None
            by_parent.setdefault(parent, []).append(repo_path)

        if known is not None:
            for repo_path in unique_paths:
                blob_sha = known.get(repo_path)
                if not blob_sha:
                    all_ok = False
                    continue
                web_path = _code_blob_web_path(project_path, repo_path)
                nodes.append({"path": repo_path, "name": repo_path.rsplit("/", 1)[-1], "sha": blob_sha, "type": "blob",
                              "webPath": web_path, "webUrl": _ref_web_url(c._gitlab_base_url, web_path, "HEAD")})
            by_parent = {}

        for parent, child_paths in by_parent.items():
            tree_res = await c.runtime.paged_list(
                c.data_source.list_repo_tree, project_id=project_id, ref=ref, path=parent, recursive=False,
                progress_label=f"upsert tree {parent or '/'} project {project_id}",
            )
            if not tree_res.success or not tree_res.data:
                self.logger.warning("list_repo_tree failed for project %s path %r: %s", project_id, parent, tree_res.error)
                all_ok = False
                continue
            entries_by_path: dict[str, Any] = {
                str(e.get("path") if isinstance(e, dict) else getattr(e, "path", None)): e
                for e in tree_res.data
                if (e.get("path") if isinstance(e, dict) else getattr(e, "path", None))
            }
            for repo_path in child_paths:
                entry = entries_by_path.get(repo_path)
                if entry is None:
                    self.logger.warning("Blob %r not found under parent %r for project %s", repo_path, parent, project_id)
                    all_ok = False
                    continue
                entry_type = entry.get("type") if isinstance(entry, dict) else getattr(entry, "type", None)
                if entry_type != "blob":
                    continue
                blob_sha = entry.get("id") if isinstance(entry, dict) else getattr(entry, "id", None)
                name = entry.get("name") if isinstance(entry, dict) else getattr(entry, "name", None)
                if not blob_sha or not name:
                    continue
                web_path = _code_blob_web_path(project_path, repo_path)
                nodes.append({"path": repo_path, "name": name, "sha": str(blob_sha), "type": "blob",
                               "webPath": web_path, "webUrl": _ref_web_url(c._gitlab_base_url, web_path, "HEAD")})

        for start in range(0, len(nodes), _DELTA_CHUNK):
            all_ok = await self.build_code_file_records(
                nodes[start:start + _DELTA_CHUNK], project_id, project_path, commit_sha=_commit_ref(ref),
            ) and all_ok
        return all_ok

    async def _stored_by_external_ids(self, external_ids: list[str]) -> dict[str, Record]:
        """The stored records for ``external_ids``, read in chunks of ``_DELTA_CHUNK`` (one store read per chunk, not one per path)."""
        c = self.c
        found: dict[str, Record] = {}
        for start in range(0, len(external_ids), _DELTA_CHUNK):
            found.update(await c.data_entities_processor.get_records_by_external_ids(
                c.connector_id, external_ids[start:start + _DELTA_CHUNK],
            ))
        return found

    async def _delete_records(self, record_ids: list[str]) -> None:
        """Delete records in chunks of ``_DELTA_CHUNK``, each chunk in one transaction. A record under a deleted one is kept and
        re-pointed (as a single delete does); one already in the trash goes too, as the source no longer has it. Raises when a chunk
        could not be deleted."""
        c = self.c
        for start in range(0, len(record_ids), _DELTA_CHUNK):
            chunk = record_ids[start:start + _DELTA_CHUNK]
            result = await c.data_entities_processor.on_records_deleted_cascade(
                chunk, c.connector_id, cascade_children=False, include_trashed_roots=True,
            )
            if not (result or {}).get("success", False):
                raise RuntimeError(f"Deleting {len(chunk)} code record(s) failed: {(result or {}).get('reason')}")

    async def _delete_code_files_by_paths(
        self, project_id: int, project_path: str, paths: list[str]
    ) -> None:
        """Delete code file records by repo-relative paths: one read and one delete per chunk of paths."""
        external_ids = [_code_blob_web_path(project_path, p) for p in dict.fromkeys(paths)]
        stored = await self._stored_by_external_ids(external_ids)
        await self._delete_records([stored[e].id for e in external_ids if e in stored])

    # ------------------------------------------------------------------
    # Folder management
    # ------------------------------------------------------------------

    async def _ensure_folder_records_for_paths(
        self, project_id: int, project_path: str, file_paths: list[str], ref: str = "HEAD"
    ) -> bool:
        """Create missing folder records for parent directories of changed files; False when they could not be saved.

        No API call is needed: a file at ``a/b/c.py`` implies ``a`` and ``a/b``
        exist in the tree, and the folder's name and web paths are derivable
        from the path string. Only the DB existence check needs a lookup. The
        previous version issued one ``list_repo_tree`` call per prefix purely to
        read back a name it already had.

        The folder's tree SHA is left unset for the same reason: it is not
        needed to address the record, and fetching it was the whole cost.
        """
        c = self.c
        prefixes: set[str] = set()
        for repo_path in file_paths:
            parts = repo_path.split("/")
            for i in range(1, len(parts)):
                prefixes.add("/".join(parts[:i]))
        if not prefixes:
            return True

        external_group_id = f"{project_id}-code-repository"
        code_files_enabled = self._code_files_indexing_enabled()
        record_updates: list[RecordUpdate] = []

        ordered = sorted(prefixes, key=lambda p: p.count("/"))
        stored = await self._stored_by_external_ids([_code_tree_web_path(project_path, p) for p in ordered])
        for prefix in ordered:
            web_path = _code_tree_web_path(project_path, prefix)
            # One emptied earlier is in the trash (_cleanup_emptied_folders); it holds a file again, so it comes back.
            if web_path in stored and not in_connector_trash(stored[web_path]):
                continue
            parent_prefix = prefix.rpartition("/")[0] if "/" in prefix else None
            tree_record = self._build_folder_record(
                folder_name=prefix.rsplit("/", 1)[-1],
                external_record_id=web_path,
                weburl=_ref_web_url(c._gitlab_base_url, web_path, self._link_ref()),
                folder_hash=None,
                external_group_id=external_group_id,
                parent_external_record_id=(
                    _code_tree_web_path(project_path, parent_prefix) if parent_prefix else None
                ),
                code_files_enabled=code_files_enabled,
            )
            record_updates.append(RecordUpdate(
                record=tree_record, is_new=True, is_updated=False, is_deleted=False,
                metadata_changed=False, content_changed=False, permissions_changed=False,
                external_record_id=web_path, new_permissions=[], old_permissions=[],
            ))

        return await self._process_records(record_updates)

    async def _cleanup_emptied_folders(
        self, project_id: int, project_path: str, removed_paths: list[str]
    ) -> None:
        """Delete folder records that became empty after file deletes/renames."""
        c = self.c
        candidate_dirs: set[str] = set()
        for repo_path in removed_paths:
            parts = repo_path.split("/")
            for i in range(1, len(parts)):
                candidate_dirs.add("/".join(parts[:i]))
        if not candidate_dirs:
            return
        sorted_dirs = sorted(candidate_dirs, key=lambda p: p.count("/"), reverse=True)
        ids = {d: _code_tree_web_path(project_path, d) for d in sorted_dirs}
        folders = await self._stored_by_external_ids(list(ids.values()))
        if not folders:
            return
        # Which stored folders still hold a live record: one read per chunk of folders, for all of them.
        held: dict[str, set[str]] = {}
        async with c.data_store_provider.transaction() as tx_store:
            parents = list(folders)
            for start in range(0, len(parents), _DELTA_CHUNK):
                rows = await tx_store.get_nodes_by_field_in(
                    CollectionNames.RECORDS.value, "externalParentId", parents[start:start + _DELTA_CHUNK],
                    return_fields=["_key", "externalRecordId", "externalParentId", "connectorId", "isDeleted"],
                    raise_on_error=True,
                )
                for row in rows:
                    if row.get("connectorId") == c.connector_id and is_live_record(row):
                        held.setdefault(str(row.get("externalParentId")), set()).add(str(row.get("externalRecordId")))
        # Deepest first: a folder whose only live children are folders emptied in this pass is empty too.
        gone: set[str] = set()
        doomed: list[str] = []
        for dir_prefix in sorted_dirs:
            external_id = ids[dir_prefix]
            folder = folders.get(external_id)
            if folder is None:
                continue
            if held.get(external_id, set()) - gone:
                self.logger.debug("Folder %r still has child(ren) in project %s; keeping", dir_prefix, project_id)
                continue
            gone.add(external_id)
            doomed.append(folder.id)
        if doomed:
            await self._delete_records(doomed)
            self.logger.debug("Folder cleanup removed %d emptied folder record(s) for project %s", len(doomed), project_id)

    # ------------------------------------------------------------------
    # Code file record building
    # ------------------------------------------------------------------

    def _build_folder_record(
        self,
        *,
        folder_name: str,
        external_record_id: str,
        weburl: str | None,
        folder_hash: str | None,
        external_group_id: str,
        parent_external_record_id: str | None,
        code_files_enabled: bool,
    ) -> FileRecord:
        """Build the record for one repository folder.

        Stamped with the same indexing flag as the code files it contains:
        folders hold no content, so publishing indexing events for them while
        their files are AUTO_INDEX_OFF is pure waste — one Kafka message, one
        consumer dispatch and two status writes per folder, for a filter the
        user explicitly turned off.
        """
        c = self.c
        record = FileRecord(
            id=str(uuid.uuid4()),
            org_id=c.data_entities_processor.org_id,
            record_name=folder_name,
            record_type=RecordType.FILE.value,
            connector_name=c.connector_name,
            connector_id=c.connector_id,
            external_record_id=external_record_id,
            version=0,
            origin=OriginTypes.CONNECTOR.value,
            record_group_type=RecordGroupType.PROJECT.value,
            external_record_group_id=external_group_id,
            mime_type=MimeTypes.FOLDER.value,
            external_revision_id=str(folder_hash) if folder_hash else "",
            preview_renderable=False,
            parent_external_record_id=parent_external_record_id,
            parent_record_type=(RecordType.FILE if parent_external_record_id else None),
            is_file=False,
            inherit_permissions=True,
            weburl=weburl,
        )
        if not code_files_enabled:
            record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
        return record

    def _build_blob_record(
        self,
        *,
        file_name: str,
        file_path: str,
        external_record_id: str,
        weburl: str | None,
        blob_sha: str | None,
        external_group_id: str,
        parent_external_record_id: str | None,
        code_files_enabled: bool,
        test_files_enabled: bool,
        source_created_at: int | None = None,
        source_updated_at: int | None = None,
        commit_sha: str | None = None,
    ) -> CodeFileRecord:
        """Build the record for one repository blob.

        Every blob is a CODE_FILE regardless of extension. What decides whether
        it indexes, and through which parser, is the mime type and the filename
        extension — not the record type (see the gate in
        ``services/messaging/kafka/handlers/record.py`` and the dispatch in
        ``events.py``). Typing non-source blobs as FILE instead would change the
        record's type collection on a rename across the source/non-source line,
        which leaves a second isOfType edge behind and no way to tell which one
        a read will pick.

        ``version`` is always 0 here; ``_process_record`` carries the stored
        version forward, where the existing record is already loaded.
        """

        c = self.c
        extension = _blob_extension(file_name)
        file_role = self._policy.role(file_path, file_name)
        if commit_sha and weburl:
            # A citation keeps pointing at the lines it quoted (P-8, A-12).
            weburl = weburl.replace("/-/blob/HEAD/", f"/-/blob/{commit_sha}/", 1)
        record = CodeFileRecord(
            language=detect_language(file_name),
            # Unread root rules would store a marked file as source and hide a later mark removal: keep the stored role.
            file_role=file_role.value if self._rules_known else None,
            id=str(uuid.uuid4()),
            org_id=c.data_entities_processor.org_id,
            record_name=file_name,
            record_type=RecordType.CODE_FILE.value,
            connector_name=c.connector_name,
            connector_id=c.connector_id,
            external_record_id=external_record_id,
            version=0,
            origin=OriginTypes.CONNECTOR.value,
            record_group_type=RecordGroupType.PROJECT.value,
            external_record_group_id=external_group_id,
            mime_type=_blob_mime_type(file_name, extension),
            extension=extension,
            external_revision_id=str(blob_sha) if blob_sha else "",
            preview_renderable=extension in PREVIEW_RENDERABLE_EXTENSIONS if extension else True,
            file_path=file_path,
            file_hash=blob_sha,
            inherit_permissions=True,
            parent_external_record_id=parent_external_record_id,
            parent_record_type=(RecordType.FILE if parent_external_record_id else None),
            weburl=weburl,
            source_created_at=source_created_at,
            source_updated_at=source_updated_at,
            commit_sha=commit_sha,
        )
        # The save re-indexes a file whose generated outcome changed; under unread root rules the rule says nothing.
        record._generated_ok = self._policy.generated_ok if self._rules_known else None  # pyright: ignore[reportPrivateUsage]

        if not code_files_enabled:
            record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
        elif (
            file_role is FileRole.TEST or (file_role is FileRole.GENERATED and is_test_location(file_path, file_name))
        ) and not test_files_enabled:
            record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
        else:
            refused = sync_time_refusal(file_name, file_path)
            if refused is not None:
                # The indexer would refuse it the same way once it reached it: record the outcome now and
                # the file never enters the indexing queue.
                record.indexing_status = ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value
                record.extraction_status = ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value
                record.reason = refused
        fact = self._facts.get(str(blob_sha)) if blob_sha else None
        if fact is not None:
            # Stored whatever the status: a record can be switched off or refused by type and over the limit at once.
            if fact.over:
                record.source_over_size_limit = True
                if record.indexing_status not in (
                    ProgressStatus.AUTO_INDEX_OFF.value, ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value,
                ):
                    record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
                    record.reason = too_large_reason()
            else:
                record.source_over_size_limit = False
                record.size_in_bytes = fact.size
        else:
            # No fact: the stores merge a code-file write, so an earlier marker would stay on a file rewritten without one. The field is
            # written explicitly (cleared), and the size with it (``size_in_bytes`` None is written as null).
            record.source_over_size_limit = None
            record.size_in_bytes = None
            if self.git.mode != "api" and external_group_id and record.indexing_status not in (
                ProgressStatus.AUTO_INDEX_OFF.value, ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value,
            ):
                pid = external_group_id.split("-")[0]
                if pid.isdigit():
                    self._unsized[int(pid)] = self._unsized.get(int(pid), 0) + 1
        return record

    async def build_code_file_records(
        self, code_file_list: list[dict[str, Any]], project_id: int, project_path: str,
        commit_sha: str | None = None, *,
        deferred: list[tuple[str | None, RecordUpdate]] | None = None, claimed: set[str] | None = None,
    ) -> bool:
        """Build and persist repository blob records from a blob list."""
        list_records_new: list[RecordUpdate] = []
        moved_from: dict[str, str] = {}
        files_skipped = 0
        external_group_id = f"{project_id}-code-repository"
        code_files_enabled = self._code_files_indexing_enabled()
        test_files_enabled = self._test_files_indexing_enabled()

        for file in code_file_list:
            file_path = file.get("path") or ""
            file_name = file.get("name")
            file_hash = file.get("sha")
            external_record_id = file.get("webPath")
            weburl = file.get("webUrl")
            if not external_record_id or not file_name:
                files_skipped += 1
                self.logger.warning("Skipping blob %s: missing webPath/name", file_path)
                continue
            if file_name.startswith("."):
                files_skipped += 1
                continue
            if not self._policy.keeps_file(file_path, str(file_name)):
                files_skipped += 1
                continue
            if "/" in file_path:
                parent_blob_path = external_record_id.rpartition("/")[0]
                parent_external_record_id = parent_blob_path.replace("/-/blob/", "/-/tree/", 1)
            else:
                parent_external_record_id = None
            blob_record = self._build_blob_record(
                file_name=str(file_name),
                file_path=file_path,
                external_record_id=external_record_id,
                weburl=weburl,
                blob_sha=file_hash,
                external_group_id=external_group_id,
                parent_external_record_id=parent_external_record_id,
                code_files_enabled=code_files_enabled,
                test_files_enabled=test_files_enabled,
                commit_sha=commit_sha,
            )
            list_records_new.append(RecordUpdate(
                record=blob_record, is_new=True, is_updated=False, is_deleted=False,
                metadata_changed=False, content_changed=False, permissions_changed=False,
                external_record_id=external_record_id, new_permissions=[], old_permissions=[],
            ))
            if file.get("movedFrom"):
                moved_from[str(external_record_id)] = str(file["movedFrom"])

        if list_records_new:
            ok = await self._write_page(list_records_new, moved_from, deferred, claimed)
            if files_skipped:
                self.logger.debug("Processed %s code file records; %s skipped (non-indexable/missing metadata)", len(list_records_new), files_skipped)
            return ok
        return True

    # ------------------------------------------------------------------
    # Content streaming
    # ------------------------------------------------------------------

    def _git_paused(self, wait: float) -> HTTPException:
        """A git rate limit at index time holds the whole connector's indexing for ``wait`` seconds; it never becomes raw API calls."""
        return mark_connector_paused(map_source_status(
            HttpStatusCode.TOO_MANY_REQUESTS.value, connector=self.c.display_name, retry_after=str(max(1, math.ceil(wait))),
        ))

    async def _synced_info(self, project_id: int) -> tuple[str | None, int]:
        """The commit the stored records were built from (the checkpoint's) and the size of its tree, for a batch of misses."""
        sha = (await self._get_code_repo_checkpoint(project_id))[0]
        total = self._totals.get(project_id)
        if total is None:
            try:
                kept = (await read_code_scheme(self.c.record_sync_point, project_id)).get("contentTotal")
            except Exception:
                kept = None
            total = kept if isinstance(kept, int) and kept > 0 else 1000
        return sha, total

    async def _code_from_git(self, record: CodeFileRecord, project_id: str) -> bytes | None:
        """The file's bytes from the cache; on a miss, fetched by id in a batch when its stored size says that is safe. ``None``: the
        raw read decides (no stored size, git off or refusing)."""
        git = self.git
        sha = getattr(record, "file_hash", None)
        if git.mode == "api" or not sha or not await git.enabled():
            return None
        try:
            pid = int(project_id)
        except ValueError:
            return None
        key = git.key_of(pid)
        project_path = git.path_of(key) or await self.synced_project_path(pid)
        if not project_path:
            return None
        wait = git.rate_limit_wait()
        if wait > 0:
            raise self._git_paused(wait)
        try:
            await git.destination.check()
        except GitDestinationRefused:
            return None  # not an address git may reach: the raw read, whose client checks it
        try:
            data = await self._read_leased(key, project_path, sha)
            if data is not None:
                return data
            size = getattr(record, "size_in_bytes", None)
            if not isinstance(size, int) or isinstance(size, bool) or not 0 <= size <= LIMIT:
                return None  # no recorded size: an explicit want of it could be any size
            lease = await git.lease(key)
            if lease is None:
                return None  # the cache is not known to be this account's (or another process uses it): the raw read decides
            # The batch owns the lease from here: it holds it until its last chunk is fetched, whether or not this caller still waits.
            if not await self.content.batcher.want(key, project_path, sha, size=size, synced=lambda: self._synced_info(pid), lease=lease):
                failure = self.content.batcher.failures.get(key)  # shared by every waiter of the batch: read, never removed
                if (failure is not None and verdict_for(failure).rate_limited) or git.rate_limit_wait() > 0:
                    raise self._git_paused(max(git.rate_limit_wait(), 1.0))
                return None
            return await self._read_leased(key, project_path, sha)
        except BlobTooLarge as e:
            raise oversized_file(e.size) from None

    async def _read_leased(self, key: RepoKey, project_path: str, sha: str) -> bytes | None:
        """One read of a blob from the cache, with a lease on the copy held for the read (``None``: no lease, or not in the cache)."""
        lease = await self.git.lease(key)
        if lease is None:
            return None
        try:
            return await self.content.read(key, project_path, sha)
        finally:
            lease.release()
            with contextlib.suppress(Exception):
                await self.git.trim_servers(key)

    async def _fetch_code_file_content(
        self, record: CodeFileRecord
    ) -> AsyncGenerator[bytes, None]:
        """Stream code file content from GitLab."""
        c = self.c
        # The stored git path first: a URL decode misreads a name with a literal "%20" in it.
        file_path = record.file_path or _repo_path_from_blob_web_url(record.weburl)
        if not file_path:
            file_path = await c.data_entities_processor.get_record_path(record.id)
        if not file_path:
            raise HTTPException(
                HttpStatusCode.BAD_REQUEST.value,
                f"Cannot resolve repo path for record {record.id}: "
                f"weburl={record.weburl!r}, file_path={record.file_path!r}",
            )
        external_group_id = getattr(record, "external_record_group_id", None)
        if not external_group_id:
            raise HTTPException(HttpStatusCode.BAD_REQUEST.value, "Project id not found.")
        project_id = external_group_id.split("-")[0]
        # The size limit is indexing's: a person opening a file gets it whole, through the raw read below.
        for_indexing = is_streaming_for_indexing()
        if for_indexing and getattr(record, "source_over_size_limit", None) is True:
            # Found over the limit at sync without being downloaded: never fetched (the marker, not the status, decides).
            raise oversized_file()
        held = await self._code_from_git(record, project_id) if for_indexing else None
        if held is not None:
            yield held
            return
        # No size recorded, or git cannot serve it: the raw read, which stops at the size header above the limit.
        self.git.stats["raw_reads"] = self.git.stats.get("raw_reads", 0) + 1
        # At the synced commit when the record has one, so the content indexed
        # is the content the record describes (P-8).
        limit = CODE_FILE_MAX_SIZE_BYTES if for_indexing else None
        file_res = await c.runtime.ds_call_async(
            c.data_source.get_raw_file, project_id=project_id, file_path=file_path,
            ref=getattr(record, "commit_sha", None) or "HEAD", max_bytes=limit,
        )
        if limit is not None and file_res.status_code == HttpStatusCode.PAYLOAD_TOO_LARGE.value:
            # Refused from the answer's size, before the body: stored as not indexed, with the reason GitHub gives.
            # The size is None when GitLab sent none and the count stopped the read.
            raise oversized_file(file_res.data if isinstance(file_res.data, int) else None)
        if not file_res.success:
            raise_for_stream_fetch(
                success=False,
                has_payload=False,
                connector=c.display_name,
                status=file_res.status_code,
                message=file_res.error,
                # A rate limit the runtime would not wait out for a stream: the indexer holds until then.
                retry_after=_retry_after_header(file_res),
            )
        yield file_res.data or b""

    # ------------------------------------------------------------------
    # Timestamp backfill
    # ------------------------------------------------------------------

    async def cancel_timestamp_backfill(self) -> None:
        """Stop the in-flight backfill task before starting a new sync."""
        task = self.c._code_file_timestamp_backfill_task
        self.c._code_file_timestamp_backfill_task = None
        if task is None or task.done():
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    def schedule_timestamp_backfill(self) -> None:
        """Schedule the post-sync commit-history timestamp backfill."""
        c = self.c
        existing = c._code_file_timestamp_backfill_task
        if existing is not None and not existing.done():
            return
        c._code_file_timestamp_backfill_task = asyncio.create_task(
            self._backfill_code_file_timestamps_after_sync(),
            name=f"gitlab_code_file_ts_backfill_{c.connector_id}",
        )

    async def _backfill_code_file_timestamps_after_sync(self) -> None:
        """Background task: backfill commit-history timestamps for all synced projects."""
        c = self.c
        try:
            await c.runtime.refresh_token_if_needed()
            projects = await c.projects._resolve_projects_with_filters()
            for project in projects:
                await self._run_code_file_timestamp_backfill(project.id)
        except Exception as e:
            log_skipped_part(
                self.logger, e, "Code file timestamp backfill failed for connector %s: %s",
                c.connector_id, e,
            )
        finally:
            c._code_file_timestamp_backfill_task = None

    @property
    def dates(self) -> GitLabDates:
        """The project file dates machinery (history walk, per-file fallback), built on first use."""
        if self._dates is None:
            self._dates = GitLabDates(self)
        return self._dates

    def raw_path_map(self, project_id: int) -> Callable[[bytes], str | None] | None:
        """Git's raw path bytes -> the spelling a record was stored under, for names that are not valid UTF-8 (the listing's id
        map). None: only valid UTF-8 names are matched."""
        return None

    async def _repository_size(self, project_id: int) -> int | None:
        """``statistics.repository_size`` in bytes, one call per project per ``_SIZE_TTL_S`` (it only prices a history fetch); None
        when GitLab does not give it."""
        import time

        c = self.c
        held = self._sizes.get(project_id)
        if held is not None and time.monotonic() - held[0] < _SIZE_TTL_S:
            return held[1]
        try:
            res = await c.runtime.ds_call(c.data_source.get_project_repository_size, project_id)
        except Exception:
            return None
        data = getattr(res, "data", None)
        size = data if getattr(res, "success", False) and isinstance(data, int) and not isinstance(data, bool) else None
        if getattr(res, "success", False):
            self._sizes[project_id] = (time.monotonic(), size)
        return size

    async def _run_code_file_timestamp_backfill(self, project_id: int) -> None:
        """Write the source dates of a project's code files.

        The project's own history gives them (one blobless fetch, one ``git log`` walk, no call per file) and rewrites every record
        whose dates differ. Only when git cannot be used does the per-file API path date the files that have none, under a call
        budget; what stays undated is retried with backoff. A head already walked is not read again: nothing is read from the graph.

        Never fabricates Record objects from raw graph nodes: only record ids and paths are taken from the node dicts, and the dates
        are written by ``batch_update_nodes`` (a partial merge that touches only the named properties).
        """
        c = self.c
        try:
            await c.runtime.refresh_token_if_needed()
            git = await self._history_target(project_id)
            if git is not None and self.dates.history._walked.get(self.dates.git.key_of(project_id)) == git[0]:
                return  # this head's dates are written; what the walk could not date stays undated, with no call per file
            external_group_id = f"{project_id}-code-repository"
            async with c.data_store_provider.transaction() as tx_store:
                group = await tx_store.get_record_group_by_external_id(c.connector_id, external_group_id)
                files = [] if group is None else await tx_store.get_nodes_by_filters(
                    collection=CollectionNames.CODE_FILES.value,
                    filters={"connectorId": c.connector_id, "recordGroupId": group.id},
                    return_fields=["_key", "filePath"],
                    # A failed read is not "no stored paths": the fallback would ask the history for encoded paths.
                    raise_on_error=True,
                )
                nodes = await tx_store.get_nodes_by_filters(
                    collection=CollectionNames.RECORDS.value,
                    filters={"connectorId": c.connector_id, "recordType": RecordType.CODE_FILE.value, "externalGroupId": external_group_id},
                    return_fields=_DATE_FIELDS,
                    raise_on_error=True,
                )
            stored_paths = {str(n.get("id") or n.get("_key")): n.get("filePath") for n in files or []}

            path_to_record_ids: dict[str, list[str]] = {}
            stored: dict[str, tuple[int | None, int | None]] = {}  # record id -> its stored (created, updated)
            pending: set[str] = set()
            for node in nodes:
                if node.get("isDeleted"):
                    continue
                record_id = node.get("id") or node.get("_key")
                external_id = node.get("externalRecordId") or ""
                if not record_id:
                    continue
                # The stored path is the raw one. Without it: a raw id ends in the file's name and is read as it is; an encoded one
                # (stored by an older build until its walk moves it) does not, and GitLab's own webUrl is decoded instead.
                file_path = stored_paths.get(str(record_id))
                if not file_path:
                    file_path = _repo_path_from_blob_web_url(external_id, decode=False)
                    if not file_path or file_path.rsplit("/", 1)[-1] != node.get("recordName"):
                        file_path = _repo_path_from_blob_web_url(node.get("webUrl"))
                if not file_path:
                    continue
                path_to_record_ids.setdefault(file_path, []).append(record_id)
                created, updated = node.get("sourceCreatedAtTimestamp"), node.get("sourceLastModifiedTimestamp")
                stored[record_id] = (created, updated)
                if created is None and updated is None:
                    pending.add(file_path)

            if not path_to_record_ids:
                return
            walked = await self._dates_from_history(project_id, git, path_to_record_ids, stored)
            if walked is not None:
                pending -= walked  # git ran: a file it did not date waits for the next run, no per-file call
                if pending:
                    self.logger.debug("Project %s: %s code file(s) not dated by the history.", project_id, len(pending))
                return
            await self._backfill_by_api(project_id, sorted(pending), path_to_record_ids)
        except Exception as e:
            log_skipped_part(
                self.logger, e, "Code file timestamp backfill failed for project %s: %s", project_id, e,
            )

    async def _history_target(self, project_id: int) -> tuple[str, str] | None:
        """``(synced head, project path)`` when the project's history may date its files now, else None (no checkpoint, git off)."""
        sha, project_path, _branch = await self._get_code_repo_checkpoint(project_id)
        if not isinstance(sha, str) or not _SHA_40.fullmatch(sha) or not isinstance(project_path, str) or not project_path:
            return None
        if not await self.dates.git.enabled():
            return None  # git is off: no size call, no history
        return sha, project_path

    async def _dates_from_history(
        self, project_id: int, git: tuple[str, str] | None, path_to_record_ids: dict[str, list[str]],
        stored: dict[str, tuple[int | None, int | None]],
    ) -> set[str] | None:
        """Dates from the project's history at the synced commit, written for every record whose dates differ. The paths dated,
        or None when git cannot date them now and the per-file path may (a deferral dates nothing: the empty set)."""
        if git is None:
            return None
        sha, project_path = git
        dates = self.dates
        size = await self._repository_size(project_id)
        outcome = await dates.dates_for(
            project_id, project_path, sha, list(path_to_record_ids), size_bytes=size, to_stored=self.raw_path_map(project_id),
        )
        # A refused history fetch is a refusal of the project: its cached blobs go as a refused listing's do, not only its dates.
        await self.git.drop_if_refused(self.git.key_of(project_id), outcome.failure)
        if outcome.action == "defer":
            self.logger.debug("Project %s: file dates wait for the next run (%s).", project_id, outcome.reason)
            return set()
        if outcome.action == "api":
            return None
        if outcome.reason == "already_walked":
            return set(path_to_record_ids)
        patches = self._date_patches(outcome.dates, path_to_record_ids, stored)
        if patches and not await self._write_date_patches(project_id, patches):
            return set(outcome.dates)  # a failed write: the next run walks again
        dates.mark_walked(project_id, project_path, sha)
        return set(outcome.dates)

    @staticmethod
    def _date_patches(
        walked: dict[str, tuple[int, int]], path_to_record_ids: dict[str, list[str]], stored: dict[str, tuple[int | None, int | None]],
    ) -> list[dict[str, Any]]:
        """One patch per record whose own stored dates differ from the walk's for its path: every record of a path is compared."""
        from app.utils.time_conversion import get_epoch_timestamp_in_ms

        patches: list[dict[str, Any]] = []
        now = get_epoch_timestamp_in_ms()
        for path, (created_ms, updated_ms) in walked.items():
            patches.extend(
                {"id": rid, "updatedAtTimestamp": now, "sourceCreatedAtTimestamp": created_ms, "sourceLastModifiedTimestamp": updated_ms}
                for rid in path_to_record_ids.get(path, ())
                if stored.get(rid) != (created_ms, updated_ms)
            )
        return patches

    async def _write_date_patches(self, project_id: int, patches: list[dict[str, Any]], batch_size: int = 500) -> bool:
        c = self.c
        ok = True
        for offset in range(0, len(patches), batch_size):
            chunk = patches[offset:offset + batch_size]
            try:
                # Indexing writes these records right after the sync saved them; execute_in_transaction runs the patch again on a conflict.
                written = await c.data_store_provider.execute_in_transaction(
                    lambda tx_store, chunk: tx_store.batch_update_nodes(chunk, CollectionNames.RECORDS.value), chunk,
                )
            except Exception as e:
                ok = False
                self.logger.warning("Failed to patch %s timestamp(s) for project %s: %s", len(chunk), project_id, e)
                continue
            if written is False:
                # Not every record was there to update (one removed since it was read): the next backfill reads them again.
                ok = False
                self.logger.warning("Patched only some of %s timestamp(s) for project %s", len(chunk), project_id)
        return ok

    async def _backfill_by_api(self, project_id: int, file_paths: list[str], path_to_record_ids: dict[str, list[str]]) -> None:
        """The per-file path (git cannot be used): files with no dates, one path at a time under the call budget; those it does not
        reach or that are past the page cap stay undated and are tried again after a growing number of runs."""
        from app.utils.time_conversion import get_epoch_timestamp_in_ms

        c = self.c
        batch_size = 100
        if not file_paths or not self.dates.backoff.due(project_id):
            return
        self.logger.debug("Timestamp backfill for project %s: %s file(s) pending.", project_id, len(file_paths))
        self.dates.budget.new_run()
        left = 0
        for offset in range(0, len(file_paths), batch_size):
            await c.runtime.refresh_token_if_needed()
            batch_paths = file_paths[offset:offset + batch_size]
            try:
                timestamp_by_path = await self._fetch_code_file_timestamps_batch(project_id, batch_paths)
            except Exception as e:
                self.logger.warning("Failed to fetch timestamps for project %s: %s", project_id, e)
                left += len(batch_paths)
                continue
            patches: list[dict[str, Any]] = []
            for file_path in batch_paths:
                created_ms, updated_ms = timestamp_by_path.get(file_path, (None, None))
                if created_ms is None and updated_ms is None:
                    left += 1
                    continue
                for record_id in path_to_record_ids[file_path]:
                    patch: dict[str, Any] = {"id": record_id, "updatedAtTimestamp": get_epoch_timestamp_in_ms()}
                    if created_ms is not None:
                        patch["sourceCreatedAtTimestamp"] = created_ms
                    if updated_ms is not None:
                        patch["sourceLastModifiedTimestamp"] = updated_ms
                    patches.append(patch)
            if patches:
                await self._write_date_patches(project_id, patches)
        self.dates.backoff.record(project_id, left)

    async def _code_file_source_timestamps(self, project_id: int, file_path: str, ref: str = "HEAD") -> tuple[int | None, int | None]:
        """Created/updated dates of one path from GitLab's commit list, at most ``FALLBACK_PAGE_CAP`` pages of it. A path whose
        list is longer has no known oldest commit and stays undated."""
        c = self.c
        if not file_path:
            return (None, None)
        res = await c.runtime.ds_call(
            c.data_source.commit_dates_for_path, project_id=project_id, path=file_path, ref_name=ref, max_pages=FALLBACK_PAGE_CAP,
        )
        if not res.success or not res.data:
            return (None, None)
        data = res.data
        extra = data.get("calls")
        if isinstance(extra, int) and extra > 1:
            self.dates.budget.spend(extra - 1)
        if data.get("capped"):
            self.logger.debug("gitlab.file_dates.page_cap project=%s cap=%s", project_id, FALLBACK_PAGE_CAP)
            return (None, None)
        return (_gitlab_timestamp_to_ms(data.get("oldest_committed_date")), _gitlab_timestamp_to_ms(data.get("newest_committed_date")))

    async def _fetch_code_file_timestamps_batch(self, project_id: int, paths: list[str]) -> dict[str, tuple[int | None, int | None]]:
        """Fetch commit-history timestamps for many paths (bounded concurrency, under the per-file call budget)."""
        semaphore = asyncio.Semaphore(_GITLAB_BACKFILL_CONCURRENCY)
        results: dict[str, tuple[int | None, int | None]] = {}
        ref = self.ref_for_reads(project_id, self._project_paths.get(project_id, "")) or None
        if ref is None:
            # A pinned project's dates are read at the pinned commit or not at all, never from the moving branch.
            self.logger.warning("Commit dates of project %s not backfilled: its pin was not applied this run", project_id)
            return {}
        budget = self.dates.budget
        spent = asyncio.Event()

        async def fetch_one(path: str) -> None:
            async with semaphore:
                if spent.is_set():
                    results[path] = (None, None)
                    return
                paused = getattr(self.c.runtime, "paused_for", None)
                if callable(paused) and isinstance(p := paused(), (int, float)) and not isinstance(p, bool) and p > 0:
                    spent.set()  # the account's quota is spent: nothing more this run
                    results[path] = (None, None)
                    return
                if not await budget.take(1):
                    spent.set()  # the budget is gone for this run: the rest stays undated
                    results[path] = (None, None)
                    return
                try:
                    results[path] = await self._code_file_source_timestamps(project_id, path, ref)
                except Exception as e:
                    self.logger.warning("Failed to fetch timestamps for %s in project %s: %s", path, project_id, e)
                    results[path] = (None, None)

        await asyncio.gather(*(fetch_one(path) for path in paths))
        return results

    # ------------------------------------------------------------------
    # Indexing flag
    # ------------------------------------------------------------------

    async def _without_new_nested_only(self, records: list[RecordUpdate]) -> list[RecordUpdate]:
        """Drop the code files only a nested `.gitattributes` refuses (switch off, OQ-12 interim (b)) that have no record yet: a
        stored one is kept and updated, as before nested rules were read. A failed lookup raises (the batch is not written)."""
        if self._new_only is None:
            return records
        held = {
            ru.record.external_record_id for ru in records
            if isinstance(ru.record, CodeFileRecord) and ru.record.file_path and not self._new_only.keeps_file(ru.record.file_path)
        }
        if not held:
            return records
        stored = await self.c.data_entities_processor.get_records_by_external_ids(self.c.connector_id, sorted(held))
        return [ru for ru in records if ru.record.external_record_id not in held or ru.record.external_record_id in stored]

    async def _moves_without_new_nested_only(self, moves: list[tuple[str, Any, list[Any]]]) -> list[tuple[str, Any, list[Any]]]:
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
    # Record persistence helper
    # ------------------------------------------------------------------

    async def _process_records(self, records: list[RecordUpdate]) -> bool:
        """Persist a batch of RecordUpdate objects; ``False`` if the write failed.

        Callers walking a repository must fold this into their return value: a
        swallowed failure that still advances the code-repo checkpoint sends the
        next run down the incremental path, so the records that were never
        written are never retried.
        """
        if not records:
            return True
        try:
            records = await self._without_new_nested_only(records)
            await self.c.data_entities_processor.on_new_records([(ru.record, ru.new_permissions) for ru in records])
        except Exception as e:
            log_skipped_part(self.logger, e, "Error persisting repo records: %s", e)
            return False
        return True


# ------------------------------------------------------------------
# Module-level static helpers
# ------------------------------------------------------------------

def _retry_after_header(response: object) -> int | None:
    """Whole seconds to send as ``Retry-After`` for a rate-limited answer, else None."""
    wait = getattr(response, "retry_after", None)
    if isinstance(wait, bool) or not isinstance(wait, (int, float)) or not is_rate_limited(response):
        return None
    # A header can say anything (1e20): never more than a window can last.
    return max(1, math.ceil(min(wait, _GITLAB_RATE_LIMIT_WINDOW_MAX_SECONDS)))


def _branch_head_commit_sha(branch_data: Any) -> str | None:
    """Extract commit id from a python-gitlab branch or REST dict."""
    commit = getattr(branch_data, "commit", None)
    if commit is None and isinstance(branch_data, dict):
        commit = branch_data.get("commit")
    if commit is None:
        return None
    if isinstance(commit, dict):
        sha = commit.get("id")
        return str(sha) if sha else None
    sha = getattr(commit, "id", None)
    return str(sha) if sha else None


def _moves_left(old_ids: dict[str, str | None], same: dict[str, bool]) -> set[str]:
    """The entries (new id -> old id) whose stored record on the old id may be moved to them: it reads as
    theirs, and no entry written in place takes that id. A record there is that entry's (or becomes it):
    moved away, it would leave a walked entry without its record."""
    move = {new_id for new_id, old_id in old_ids.items() if old_id and same.get(new_id)}
    while taken := {new_id for new_id in move if old_ids[new_id] in old_ids.keys() - move}:
        move -= taken
    return move


def _should_continue_repo_tree_pagination(page_info: dict[str, Any]) -> tuple[bool, str]:
    """Whether to fetch another ``paginatedTree`` page, and the next cursor.

    ``hasNextPage`` is the only safe terminator. An earlier version also
    stopped when a page yielded no nodes of the type being collected, but
    ``paginatedTree`` returns folders and files interleaved in one stream: a
    directory holding 100+ files produces a page with zero folders, which is
    ordinary mid-walk output, not the end of the repository.
    """
    has_next = bool(page_info.get("hasNextPage"))
    end_cursor = page_info.get("endCursor") or ""
    if not has_next or not end_cursor:
        return False, ""
    return True, end_cursor


def _should_skip_dotfile_repo_path(repo_path: str, policy: PathPolicy = _BUILT_IN_POLICY) -> bool:
    """True when a repo path should not become a record at all.

    Dotfiles, plus dependency/build-output/cache trees and generated code. This
    runs off the git tree listing, so a rejected file is never fetched, never
    queued and never streamed — the whole cost is avoided, not just the parse.
    """
    basename = repo_path.rsplit("/", 1)[-1]
    if basename.startswith("."):
        return True
    return not policy.keeps_file(repo_path, basename)


def sync_time_refusal(file_name: str, file_path: str) -> str | None:
    """The reason the indexer gives for a code file whose type it refuses, or None when it would read the file.

    The decision is the indexer's own function (``file_types.gate_decision``, called by the record handler with
    the same inputs for a CODE_FILE: judged on the extension of the file name alone). No size is known on the API
    path, and the types an admin turned off are left to the indexer, which reads that setting."""
    code_file_extension = file_name.rsplit(".", 1)[-1].lower() if "." in file_name else None
    extension = _blob_extension(file_name)
    decision = file_types.gate_decision(
        mime=_blob_mime_type(file_name, extension),
        extension=extension or "unknown",
        record_name=file_name,
        is_code_file=True,
        code_file_extension=code_file_extension,
        file_path=file_path,
        size_bytes=None,
        disabled=frozenset(),
    )
    return None if decision.supported else unsupported_file_type(decision.judged_extension)


def _blob_extension(file_name: str) -> str | None:
    """Lower-cased filename extension, or None when the blob has none.

    Returns None rather than the whole name for extension-less blobs
    (``LICENSE``, ``Dockerfile``, ``Makefile``); ``name.split(".")[-1]`` would
    otherwise hand back "Dockerfile" as the extension.
    """
    base = file_name.rsplit("/", 1)[-1]
    if "." not in base:
        return None
    return base.rsplit(".", 1)[-1].lower()


def _blob_mime_type(file_name: str, extension: str | None) -> str:
    """Best-effort MIME type for a repository blob.

    Unrecognised extensions fall back to ``application/octet-stream`` rather than
    ``text/plain`` — a text default would let the indexer feed binaries (``.mp4``,
    ``.zip``) through the text parser. Known code extensions with no MIME of their
    own (``.css``, ``.lua``) still get ``text/plain``, which is what they are.
    """
    if extension is None:
        # Extension-less repo blobs are conventionally text (LICENSE, Dockerfile).
        return MimeTypes.PLAIN_TEXT.value

    named = MimeTypes.__members__.get(extension.upper())
    if named is not None:
        return named.value

    guessed, _ = mimetypes.guess_type(file_name)
    if guessed:
        try:
            return MimeTypes(guessed).value
        except ValueError:
            pass

    if extension in SUPPORTED_CODE_FILE_EXTENSIONS:
        return MimeTypes.PLAIN_TEXT.value
    return MimeTypes.BIN.value


def _commit_ref(ref: str | None) -> str | None:
    """A ref that names a commit, or None for a moving one.

    shortcut: a full sync lists files at HEAD and stamps no commit, so those
    records read the branch head until the file changes; pass the branch's
    head sha through the full sync to pin them too.
    """
    return ref if ref and ref != "HEAD" else None


def _code_blob_web_path(project_path: str, repo_path: str, ref: str = "HEAD") -> str:
    return f"/{project_path}/-/blob/{ref}/{repo_path}"


def _code_tree_web_path(project_path: str, repo_path: str, ref: str = "HEAD") -> str:
    return f"/{project_path}/-/tree/{ref}/{repo_path}"


def _ref_web_url(base_url: str, web_path: str, ref: str) -> str:
    """A link at ``ref`` for a record id, which always names HEAD. Ids hold raw paths; links encode them."""
    for kind in ("blob", "tree"):
        marker = f"/-/{kind}/HEAD/"
        if marker in web_path:
            return base_url + escape_path(web_path.replace(marker, f"/-/{kind}/{ref}/", 1))
    return base_url + escape_path(web_path)


def _code_sync_point_key(project_id: int) -> str:
    from app.config.constants.arangodb import Connectors
    from app.connectors.core.base.sync_point.sync_point import (
        generate_record_sync_point_key,
    )
    return generate_record_sync_point_key(Connectors.GITLAB.value, f"{project_id}-code-repository", "")


def _id_scheme_stamp(sha: str, project_path: str) -> str:
    return f"{CODE_ID_SCHEME}:{sha}:{project_path}"


def _id_walk_due(sync_point: dict[str, Any]) -> bool:
    from app.utils.time_conversion import get_epoch_timestamp_in_ms
    tried_at = sync_point.get("idSchemeTriedAt")
    return not isinstance(tried_at, (int, float)) or get_epoch_timestamp_in_ms() - tried_at >= _ID_SCHEME_RETRY_MS


def _repo_path_from_blob_web_url(web_url: str | None, *, decode: bool = True) -> str | None:
    """Extract repo-relative path from a GitLab blob webUrl (or, ``decode=False``, a record id)."""
    if not web_url:
        return None
    marker = "/-/blob/"
    idx = web_url.find(marker)
    if idx < 0:
        return None
    after = web_url[idx + len(marker):]
    ref_sep = after.find("/")
    if ref_sep < 0:
        return None
    path = after[ref_sep + 1:]
    return unquote(path) if decode else path


def _classify_compare_diffs(
    diffs: list[Any], policy: PathPolicy = _BUILT_IN_POLICY,
) -> tuple[list[str], list[str], list[str], list[tuple[str, str]]]:
    """Classify compare-API diffs into (deletes, adds, modifies, renames)."""
    deletes: list[str] = []
    adds: list[str] = []
    modifies: list[str] = []
    renames: list[tuple[str, str]] = []
    seen_delete: set[str] = set()
    seen_add: set[str] = set()
    seen_modify: set[str] = set()
    seen_rename_old: set[str] = set()

    # A credential file's delete always goes through: its record may predate the rule that now excludes it.
    def _add_delete(path: str) -> None:
        if path and path not in seen_delete and (
            is_sensitive_path(path) or not _should_skip_dotfile_repo_path(path, policy)
        ):
            deletes.append(path)
            seen_delete.add(path)

    def _add_add(path: str) -> None:
        if path and path not in seen_add and not _should_skip_dotfile_repo_path(path, policy):
            adds.append(path)
            seen_add.add(path)

    def _add_modify(path: str) -> None:
        if is_sensitive_path(path):
            _add_delete(path)  # the stored record holds the old content, secret included
            return
        if path and path not in seen_modify and not _should_skip_dotfile_repo_path(path, policy):
            modifies.append(path)
            seen_modify.add(path)

    for diff in diffs:
        old_path = (diff.get("old_path") if isinstance(diff, dict) else getattr(diff, "old_path", None)) or ""
        new_path = (diff.get("new_path") if isinstance(diff, dict) else getattr(diff, "new_path", None)) or ""
        is_deleted = bool(diff.get("deleted_file") if isinstance(diff, dict) else getattr(diff, "deleted_file", False))
        is_renamed = bool(diff.get("renamed_file") if isinstance(diff, dict) else getattr(diff, "renamed_file", False))
        is_new = bool(diff.get("new_file") if isinstance(diff, dict) else getattr(diff, "new_file", False))

        if is_deleted:
            _add_delete(old_path)
            continue
        if is_renamed:
            effective_old = old_path
            effective_new = new_path or old_path
            if _should_skip_dotfile_repo_path(effective_new, policy):
                _add_delete(effective_old)
                continue
            if _should_skip_dotfile_repo_path(effective_old, policy):
                _add_delete(effective_old)
                _add_add(effective_new)
                continue
            if effective_old and effective_old not in seen_rename_old:
                renames.append((effective_old, effective_new))
                seen_rename_old.add(effective_old)
            continue
        target = new_path or old_path
        if is_new:
            _add_add(target)
        else:
            _add_modify(target)

    return deletes, adds, modifies, renames


def _gitlab_timestamp_to_ms(value: Any) -> int | None:
    """Normalise GitLab commit date strings or datetimes to epoch ms."""
    from app.utils.time_conversion import parse_timestamp
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return int(value.timestamp() * 1000)
    if isinstance(value, str) and value.strip():
        try:
            return parse_timestamp(value)
        except (ValueError, TypeError):
            return None
    return None
