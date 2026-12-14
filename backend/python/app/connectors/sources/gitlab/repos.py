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
import json
import math
import mimetypes
import uuid
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import unquote

from fastapi import HTTPException

from app.config.constants.arangodb import (
    SUPPORTED_CODE_FILE_EXTENSIONS,
    CollectionNames,
    MimeTypes,
    OriginTypes,
    ProgressStatus,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.error.stream_errors import raise_for_stream_fetch
from app.connectors.core.constants import (
    IconPaths,
)
from app.connectors.core.registry.code_indexing_flags import (
    code_branch,
    code_exclude_globs,
    code_indexing_flags,
)
from app.models.entities import CodeFileRecord, FileRecord, RecordGroupType, RecordType
from app.modules.code_graph.synced_commit import record_synced_commit
from app.modules.parsers.code_parser.file_role import (
    FileRole,
    classify_file_role,
    is_sensitive_path,
)
from app.modules.parsers.code_parser.gitattributes import (
    LinguistExclusions,
    parse_linguist_exclusions,
)
from app.modules.parsers.code_parser.lang_config import detect_language
from app.modules.parsers.code_parser.path_policy import (
    EXCLUDE_MEANING_VERSION,
    PathPolicy,
    exclude_meaning_stale,
)
from harness_core.contracts.canonical_json import canonical_sha256

from .constants import (
    _GITLAB_BACKFILL_CONCURRENCY,
    _GITLAB_TREE_PAGE_MAX_ATTEMPTS,
    _GITLAB_TREE_PAGE_RETRY_BACKOFF_SECONDS,
    GITLAB_COMPARE_DIFF_LIMIT,
    PREVIEW_RENDERABLE_EXTENSIONS,
)
from .models import GitlabLiterals, RecordUpdate
from .runtime import is_rate_limited

if TYPE_CHECKING:
    from app.connectors.sources.gitlab.connector import GitLabConnector


# Rules alone, before a project's .gitattributes and filters are loaded.
_BUILT_IN_POLICY = PathPolicy()

# Fields of the project's code checkpoint that hold the place of a first walk that has not finished.
_WALK_PLACE_FIELDS = ("walk_cursor", "walk_sha", "walk_branch", "walk_path", "walk_exclude_meaning", "walk_excludes")
_NO_WALK_PLACE: dict[str, None] = dict.fromkeys(_WALK_PLACE_FIELDS)


class KeepPlace(Protocol):
    """Saves the cursor of the next page of a first walk, once the pages before it are stored."""

    async def __call__(self, cursor: str) -> None: ...


@dataclass(frozen=True)
class WalkPlace:
    """Where a first walk of a project's tree stopped: the cursor of the next page, at the commit it walks."""

    cursor: str
    sha: str


def _excludes_key(globs: tuple[str, ...]) -> str:
    """A short stand-in for the Exclude entries a walk was read under (a changed entry starts the walk over)."""
    return canonical_sha256(list(globs))[:16]


class ReposSync:
    """Handles repository (code-file) synchronisation for ``GitLabConnector``."""

    def __init__(self, connector: "GitLabConnector") -> None:
        self.c = connector
        self.logger = connector.logger
        # Per project, loaded at the start of each run.
        self._policy = _BUILT_IN_POLICY

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------

    async def _load_linguist_exclusions(self, project_id: int, sha: str) -> LinguistExclusions:
        """The project's root ``.gitattributes`` linguist rules at ``sha``; none when absent (P-7)."""
        c = self.c
        try:
            res = await c.runtime.ds_call(
                c.data_source.get_file_content, project_id=project_id, file_path=".gitattributes", ref=sha,
            )
        except Exception as e:
            self.logger.warning("Could not read .gitattributes for project %s: %s", project_id, e)
            return LinguistExclusions()
        content = getattr(res.data, "content", None) if res.success and res.data is not None else None
        if not content:
            return LinguistExclusions()
        try:
            text = base64.b64decode(content).decode("utf-8", errors="replace")
        except (ValueError, TypeError):
            return LinguistExclusions()
        return parse_linguist_exclusions(text)

    def _link_ref(self) -> str:
        """The ref links and listings name: the admin's branch, else HEAD (the default branch)."""
        return code_branch(self.c.sync_filters) or "HEAD"

    async def run(
        self, project_id: int, project_path: str, default_branch: str | None
    ) -> None:
        """Sync code repository using incremental compare when a checkpoint exists,
        falling back to a full sync when the compare fails."""
        c = self.c
        # An unreadable Exclude entry stops the project before anything is read, not just before anything is written.
        self._policy = PathPolicy(exclude_globs=code_exclude_globs(c.sync_filters))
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
        chosen_branch = code_branch(c.sync_filters)
        branch = chosen_branch or default_branch
        if branch is None:
            # GitLab names no default branch only for an empty repository: no code is left,
            # so nothing is written and the runner unlinks what was stored.
            self.logger.info("Project %s (%s) has an empty repository; no code to sync", project_id, project_path)
            return
        branch_res = await c.runtime.ds_call(
            c.data_source.get_branch, project_id=project_id, branch=branch,
        )
        if not branch_res.success or not branch_res.data:
            self.logger.error(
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
                # Renamed or removed since the listing named it: the code is not known to be gone.
                self.logger.warning(
                    "Default branch %s of project %s (%s) not found; its code stays as stored",
                    branch, project_id, project_path,
                )
                await self._keep_stored_code(project_id, project_path)
            else:
                c.note_failed_read(f"branch {branch} of project {project_path}", branch_res)
            return

        current_sha = _branch_head_commit_sha(branch_res.data)
        if not current_sha:
            self.logger.error(
                "No commit SHA on branch %s for project %s (%s)",
                branch, project_id, project_path,
            )
            await self._keep_stored_code(project_id, project_path)
            return
        # A chosen branch is walked at its head commit and its records pinned to it, so
        # content streams from that branch; the default branch keeps walking HEAD.
        walk_ref = current_sha if chosen_branch else "HEAD"

        self._policy = PathPolicy(
            linguist=await self._load_linguist_exclusions(project_id, current_sha),
            exclude_globs=code_exclude_globs(c.sync_filters),
        )
        last_sha, last_path, last_branch = await self._get_code_repo_checkpoint(project_id)
        # Never synced: no walk has finished, so the records stored are only what an unfinished walk wrote.
        first_walk = last_sha is None
        # A checkpoint from before branch selection was taken on the default branch.
        last_branch = last_branch or default_branch
        branch_changed = last_sha is not None and last_branch != branch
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
        exclude_globs = code_exclude_globs(c.sync_filters)
        if last_sha is not None and exclude_globs and exclude_meaning_stale(exclude_globs, await self._get_exclude_meaning(project_id)):
            # Saved Exclude entries are read differently than when this project was last synced: only a walk removes what they now exclude.
            self.logger.info("Exclude Paths of project %s are read differently now; walking the whole tree", project_id)
            last_sha = None
        if last_sha is None:
            self.logger.info("No code-repo checkpoint for project %s; running full sync", project_id)
            place = await self._walk_place(project_id, project_path, branch) if first_walk else None
            walked_sha = place.sha if place else current_sha
            if place:
                # At the commit the walk started on, so the cursor names the same tree; a compare covers what came after.
                self.logger.info(
                    "gitlab.repo_walk.resume",
                    extra={"project_id": project_id, "walk_sha": place.sha[:12], "head_sha": current_sha[:12]},
                )
                head_policy = self._policy
                self._policy = PathPolicy(
                    linguist=await self._load_linguist_exclusions(project_id, place.sha),
                    exclude_globs=code_exclude_globs(c.sync_filters),
                )
                full_ok = await self._sync_repo_full(
                    project_id, project_path, place.sha, resume_cursor=place.cursor,
                    keep_place=self._place_keeper(project_id, project_path, branch, place.sha),
                )
                self._policy = head_policy
            else:
                full_ok = await self._sync_repo_full(
                    project_id, project_path, walk_ref,
                    keep_place=self._place_keeper(project_id, project_path, branch, current_sha) if first_walk else None,
                )
            if not full_ok:
                self.logger.warning(
                    "Full sync for project %s completed with errors; "
                    "checkpoint not advanced so the next run will retry",
                    project_id,
                )
                c.note_sync_problem(f"code of project {project_path}: the repository walk did not finish")
                return
            await self._update_code_repo_checkpoint(project_id, walked_sha, project_path, branch)
            if walked_sha != current_sha:
                await self._catch_up_after_resumed_walk(project_id, project_path, branch, walked_sha, current_sha)
            return

        if last_sha == current_sha:
            if branch_changed:
                await self._update_code_repo_checkpoint(project_id, current_sha, project_path, branch)
            else:
                # A project synced before the stamp existed gets it here, without a resync.
                await self._record_synced_commit(project_id, current_sha)
            self.logger.info(
                "Code repo unchanged for project %s (HEAD %s); skipping",
                project_id, current_sha[:8],
            )
            return

        incremental_raised = False
        try:
            incremental_ok = await self._sync_repo_incremental(project_id, project_path, last_sha, current_sha)
        except Exception as e:
            # e.g. a graph error in folder cleanup: fall back rather than fail every remaining project
            self.logger.warning(
                "Incremental code sync raised for project %s: %s", project_id, e, exc_info=True,
            )
            incremental_ok = False
            incremental_raised = True
        if incremental_ok:
            await self._update_code_repo_checkpoint(project_id, current_sha, project_path, branch)
            return

        self.logger.warning("Incremental code sync failed for project %s; falling back to full sync", project_id)
        full_ok = await self._sync_repo_full(project_id, project_path, walk_ref)
        if not full_ok:
            self.logger.warning(
                "Full sync fallback for project %s completed with errors; "
                "checkpoint not advanced so the next run will retry",
                project_id,
            )
            c.note_sync_problem(f"code of project {project_path}: the repository walk did not finish")
        elif incremental_raised:
            # The walk removes what it did not meet only when it saw a tree; an empty one
            # removes nothing. Whatever the interrupted incremental pass still owed stays
            # pending, and a compare from last_sha names those paths again.
            self.logger.warning(
                "Full sync fallback for project %s succeeded, but the incremental pass raised; "
                "checkpoint left at %s so its pending deletes are retried next run",
                project_id, last_sha,
            )
            c.note_sync_problem(f"code of project {project_path}: changes since {last_sha[:8]} are pending")
        else:
            await self._update_code_repo_checkpoint(project_id, current_sha, project_path, branch)

    # ------------------------------------------------------------------
    # Checkpoints
    # ------------------------------------------------------------------

    async def synced_project_path(self, project_id: int) -> str | None:
        """The ``path_with_namespace`` this project's code-file ids were last built on (its checkpoint), or None
        when its code was never synced -- then it has no code-file records to link to."""
        return (await self._get_code_repo_checkpoint(project_id))[1]

    async def _get_code_repo_checkpoint(self, project_id: int) -> tuple[str | None, str | None, str | None]:
        """Return the last synced head commit SHA, and the project path and branch it was synced under."""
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
        self, project_id: int, commit_sha: str, project_path: str, branch: str,
    ) -> None:
        """Persist the head commit SHA, and the path and branch it was synced under, after a successful sync."""
        from app.config.constants.arangodb import Connectors
        from app.connectors.core.base.sync_point.sync_point import (
            generate_record_sync_point_key,
        )
        key = generate_record_sync_point_key(
            Connectors.GITLAB.value, f"{project_id}-code-repository", ""
        )
        await self.c.record_sync_point.update_sync_point(
            key, {
                GitlabLiterals.LAST_COMMIT_SHA.value: commit_sha, "project_path": project_path, "branch": branch,
                "exclude_meaning": EXCLUDE_MEANING_VERSION,
                # A finished walk leaves no place behind (a null field reads as absent on every store).
                **_NO_WALK_PLACE,
            }
        )
        await self._record_synced_commit(project_id, commit_sha)

    def _walk_place_key(self, project_id: int) -> str:
        from app.config.constants.arangodb import Connectors
        from app.connectors.core.base.sync_point.sync_point import (
            generate_record_sync_point_key,
        )
        return generate_record_sync_point_key(Connectors.GITLAB.value, f"{project_id}-code-repository", "")

    async def _walk_place(self, project_id: int, project_path: str, branch: str) -> WalkPlace | None:
        """The place an unfinished first walk kept, when it still applies: same branch, project path and Exclude
        entries read the same way. Any other place is not resumed; the new walk overwrites it."""
        try:
            data = await self.c.record_sync_point.read_sync_point(self._walk_place_key(project_id)) or {}
        except Exception as e:
            self.logger.warning("Could not read the repository walk place of project %s: %s", project_id, type(e).__name__)
            return None
        cursor, sha = data.get("walk_cursor"), data.get("walk_sha")
        if not (isinstance(cursor, str) and cursor and isinstance(sha, str) and sha):
            return None
        if (
            data.get("walk_branch") != branch
            or data.get("walk_path") != project_path
            or data.get("walk_exclude_meaning") != EXCLUDE_MEANING_VERSION
            or data.get("walk_excludes") != _excludes_key(code_exclude_globs(self.c.sync_filters))
        ):
            self.logger.info("gitlab.repo_walk.place_stale", extra={"project_id": project_id})
            return None
        return WalkPlace(cursor=cursor, sha=sha)

    def _place_keeper(
        self, project_id: int, project_path: str, branch: str, sha: str,
    ) -> KeepPlace:
        """Keeps where a first walk is (the cursor of its next page), so a run cut short (a rate limit that
        outlasts its wait, a restart) is resumed by the next one instead of walking from the first page again."""
        async def keep(cursor: str) -> None:
            await self.c.record_sync_point.update_sync_point(self._walk_place_key(project_id), {
                "walk_cursor": cursor, "walk_sha": sha, "walk_branch": branch,
                "walk_path": project_path, "walk_exclude_meaning": EXCLUDE_MEANING_VERSION,
                "walk_excludes": _excludes_key(code_exclude_globs(self.c.sync_filters)),
            })
        return keep

    async def _forget_walk_place(self, project_id: int) -> None:
        await self.c.record_sync_point.update_sync_point(self._walk_place_key(project_id), dict(_NO_WALK_PLACE))

    async def _catch_up_after_resumed_walk(
        self, project_id: int, project_path: str, branch: str, walked_sha: str, current_sha: str,
    ) -> None:
        """A resumed walk read the tree at the commit it started on; apply what changed since, as an incremental
        sync would. On failure the checkpoint stays at the walked commit and the next run compares from there."""
        try:
            ok = await self._sync_repo_incremental(project_id, project_path, walked_sha, current_sha)
        except Exception as e:
            self.logger.warning(
                "Incremental code sync after a resumed walk raised for project %s: %s", project_id, e, exc_info=True,
            )
            ok = False
        if ok:
            await self._update_code_repo_checkpoint(project_id, current_sha, project_path, branch)
        else:
            self.c.note_sync_problem(f"code of project {project_path}: changes since {walked_sha[:8]} are pending")

    async def _record_synced_commit(self, project_id: int, commit_sha: str) -> None:
        await record_synced_commit(
            self.c.data_entities_processor, self.c.connector_id, f"{project_id}-code-repository", commit_sha,
        )

    # ------------------------------------------------------------------
    # Full sync
    # ------------------------------------------------------------------

    async def _sync_repo_full(
        self, project_id: int, project_path: str, walk_ref: str = "HEAD", *,
        resume_cursor: str = "", keep_place: KeepPlace | None = None,
    ) -> bool:
        """Full sync of the synced branch's folders and blobs via one paginated GraphQL walk at ``walk_ref``.

        Each page's folders and blobs are persisted immediately so only ~2 pages
        of entries are in memory at any time (the page being processed plus the
        page being pre-fetched). When a blob arrives before its parent folder
        the data-entities processor auto-creates a placeholder folder record;
        the real folder record (from the same or a later page) upgrades it in
        place — no data is lost.

        Returns ``True`` when sync completed without API errors, ``False`` on
        recoverable error (caller must not advance checkpoint).

        ``keep_place`` is called with the cursor of the next page after every page
        written in full, until a write fails. ``resume_cursor`` starts the walk there:
        the pages before it were written by an earlier run, so their records are kept
        rather than removed as unwalked. A resumed walk whose first page cannot be read,
        or that stalls, forgets its place so the next run starts over.
        """
        after_cursor = resume_cursor
        resumed = bool(resume_cursor)
        pages = 0
        seen: set[str] = set()
        folders_walked = 0
        blobs_walked = 0
        any_data = False
        all_ok = True

        pending: asyncio.Task[tuple[str, list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]] | None = (
            asyncio.create_task(self._fetch_entries_page(project_path, project_id, after_cursor, walk_ref))
        )
        try:
            while pending is not None:
                kind, page_trees, page_blobs, page_info = await pending
                pending = None
                if kind == "abort":
                    if resumed and pages == 0:
                        await self._forget_walk_place(project_id)
                    return False
                if kind == "limited":
                    # The place stays: the next run resumes from this page once the limit has passed.
                    return False
                pages += 1
                if kind == "empty":
                    break
                any_data = True
                continue_paging, next_cursor = _should_continue_repo_tree_pagination(page_info)
                if continue_paging and next_cursor == after_cursor:
                    self.logger.error(
                        "Repository walk for project %s stalled: cursor %r did not advance; "
                        "stopping without advancing the checkpoint.",
                        project_id, next_cursor,
                    )
                    if resumed:
                        await self._forget_walk_place(project_id)
                    return False
                after_cursor = next_cursor
                if continue_paging:
                    pending = asyncio.create_task(
                        self._fetch_entries_page(project_path, project_id, after_cursor, walk_ref)
                    )
                # What this walk writes: a blob the path policy leaves out is not kept.
                seen.update(str(n["webPath"]) for n in page_trees if n.get("webPath"))
                seen.update(str(n["webPath"]) for n in page_blobs if n.get("webPath")
                            and not _should_skip_dotfile_repo_path(str(n.get("path") or ""), self._policy))
                if page_trees:
                    all_ok = await self._persist_folder_records(page_trees, project_id) and all_ok
                    folders_walked += len(page_trees)
                if page_blobs:
                    all_ok = await self.build_code_file_records(
                        page_blobs, project_id, project_path, commit_sha=_commit_ref(walk_ref),
                    ) and all_ok
                    blobs_walked += len(page_blobs)
                if keep_place is not None and all_ok and continue_paging:
                    await keep_place(next_cursor)
        finally:
            if pending is not None and not pending.done():
                pending.cancel()
                try:
                    await pending
                except (asyncio.CancelledError, Exception):
                    pass

        if not any_data and not resumed:
            self.logger.info("No repository entries found for project %s", project_id)
            return True

        self.logger.info(
            "Full code sync for project %s: %s folder(s), %s file(s) walked%s",
            project_id, folders_walked, blobs_walked,
            "" if all_ok else " (INCOMPLETE - checkpoint withheld)",
        )
        if all_ok and resumed:
            # ``seen`` holds only this run's pages: the earlier pages' records are kept, not removed.
            await self._keep_stored_code(project_id, project_path)
        elif all_ok:
            all_ok = await self._remove_unwalked(project_id, seen)
        return all_ok

    async def _keep_stored_code(self, project_id: int, project_path: str) -> None:
        """Note the project's stored files and folders kept for this run, so the unlink after
        a full sync leaves them alone; a lookup that fails makes the run incomplete instead."""
        c = self.c
        try:
            async with c.data_store_provider.transaction() as tx_store:
                nodes = await tx_store.get_nodes_by_filters(
                    collection=CollectionNames.RECORDS.value,
                    filters={"connectorId": c.connector_id, "externalGroupId": f"{project_id}-code-repository"},
                    return_fields=["_key"],
                    raise_on_error=True,
                )
        except Exception as e:
            self.logger.error("Could not read the stored code of project %s to keep it: %s", project_id, e)
            c.note_sync_problem(f"code of project {project_path}: stored code could not be kept: {e}")
            return
        record_ids = [rid for n in nodes if (rid := n.get("id") or n.get("_key"))]
        c.data_entities_processor.note_kept_records(c.connector_id, record_ids)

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
                )
            gone = [n for n in nodes if not n.get("isDeleted") and n.get("externalRecordId") not in seen]
            for node in gone:
                await c.data_entities_processor.on_record_deleted(node.get("id") or node.get("_key"))
        except Exception as e:
            self.logger.error("Could not remove files the walk of project %s did not find: %s", project_id, e)
            return False
        if gone:
            self.logger.info("Removed %s file/folder record(s) no longer in project %s", len(gone), project_id)
        return True

    async def _persist_folder_records(
        self, tree_nodes: list[dict[str, Any]], project_id: int
    ) -> bool:
        """Persist folder records from a single page in one batch."""
        external_group_id = f"{project_id}-code-repository"
        code_files_enabled = self._code_files_indexing_enabled()

        updates: list[RecordUpdate] = []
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
        if updates:
            return await self._process_records(updates)
        return True

    async def _fetch_entries_page(
        self, project_path: str, project_id: int, after_cursor: str, walk_ref: str = "HEAD",
    ) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
        """Fetch one ``paginatedTree`` page. Returns ``(kind, trees, blobs, page_info)``.

        ``kind`` is ``"data"``, ``"empty"`` (nothing left to walk), ``"abort"``
        (the caller must not advance the checkpoint) or ``"limited"`` (a rate limit
        outlasted the runtime's wait; the caller must not advance the checkpoint, and
        the walk's place stays). A missing tree aborts, and a page with no entries that
        says more follow is retried like a failed one.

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

        self.logger.error(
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
            self.logger.error(
                "GraphQL errors for project %s: %s", project_id, json.dumps(data["errors"])
            )
            return "abort", empty, empty, {}, None

        project = (data.get("data") or {}).get("project")
        repository = (project or {}).get("repository")
        paginated_tree = (repository or {}).get("paginatedTree")
        if paginated_tree is None:
            # An empty repository never reaches the walk, so a missing tree cannot vouch
            # that the stored code is gone.
            self.logger.error(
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
        if walk_ref != "HEAD":
            trees = [self._as_head_entry(n, project_path, walk_ref, "tree") for n in trees]
            blobs = [self._as_head_entry(n, project_path, walk_ref, "blob") for n in blobs]
        return "data", trees, blobs, page_info, None

    def _as_head_entry(
        self, node: dict[str, Any], project_path: str, walk_ref: str, kind: str,
    ) -> dict[str, Any]:
        """A walked entry re-keyed as if walked at HEAD.

        GitLab names the walked ref in ``webPath``, which is the record's id. Ids
        always name HEAD, so a walk at a commit updates the records a HEAD walk or
        an incremental pass wrote instead of creating a second set. A blob keeps
        GitLab's ``webUrl`` (pinned to the commit); a folder links to the branch.
        """
        marker = f"/-/{kind}/{walk_ref}/"
        web_path = str(node.get("webPath") or "")
        if marker in web_path:
            web_path = web_path.replace(marker, f"/-/{kind}/HEAD/", 1)
        else:
            build = _code_blob_web_path if kind == "blob" else _code_tree_web_path
            web_path = build(project_path, str(node.get("path") or ""))
        entry = {**node, "webPath": web_path}
        if kind == "tree":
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

        deletes, adds, modifies, renames = _classify_compare_diffs(diffs, self._policy)
        self.logger.info(
            "Incremental code sync for project %s: %s deletes, %s adds, %s modifies, %s renames (before SHA reconcile)",
            project_id, len(deletes), len(adds), len(modifies), len(renames),
        )

        deletes, adds, extra_renames = await self._reconcile_sha_moves(project_id, project_path, deletes, adds, ref=to_sha)
        renames = renames + extra_renames
        if extra_renames:
            self.logger.info("SHA reconcile promoted %s delete+add pair(s) to rename for project %s", len(extra_renames), project_id)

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
        for old_path in deletes:
            old_external_id = _code_blob_web_path(project_path, old_path)
            existing = await self.c.data_entities_processor.get_record_by_external_id(self.c.connector_id, old_external_id)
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
    ) -> bool:
        """Apply in-place rename for a list of ``(old_path, new_path)`` pairs."""
        if not renames:
            return True
        c = self.c
        new_paths = [new_p for _, new_p in renames]
        await self._ensure_folder_records_for_paths(project_id, project_path, new_paths, ref=ref)

        all_ok = True
        by_parent: dict[str | None, list[str]] = {}
        for repo_path in new_paths:
            parent = repo_path.rpartition("/")[0] if "/" in repo_path else None
            by_parent.setdefault(parent, []).append(repo_path)

        new_sha_map: dict[str, str] = {}
        name_map: dict[str, str] = {}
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
            weburl = f"{c._gitlab_base_url}{web_path}"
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

        if moves:
            await c.data_entities_processor.on_records_moved(moves)

        return all_ok

    async def _upsert_code_files_by_paths(
        self, project_id: int, project_path: str, paths: list[str], ref: str = "HEAD"
    ) -> bool:
        """Upsert code file records for given repo-relative paths."""
        c = self.c
        unique_paths = list(dict.fromkeys(paths))
        if not unique_paths:
            return True
        await self._ensure_folder_records_for_paths(project_id, project_path, unique_paths, ref=ref)
        all_ok = True
        nodes: list[dict[str, Any]] = []
        by_parent: dict[str | None, list[str]] = {}
        for repo_path in unique_paths:
            parent = repo_path.rpartition("/")[0] if "/" in repo_path else None
            by_parent.setdefault(parent, []).append(repo_path)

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
                               "webPath": web_path, "webUrl": f"{c._gitlab_base_url}{web_path}"})

        if nodes:
            all_ok = await self.build_code_file_records(
                nodes, project_id, project_path, commit_sha=_commit_ref(ref),
            ) and all_ok
        return all_ok

    async def _delete_code_files_by_paths(
        self, project_id: int, project_path: str, paths: list[str]
    ) -> None:
        """Delete code file records by repo-relative paths."""
        c = self.c
        for repo_path in paths:
            external_id = _code_blob_web_path(project_path, repo_path)
            record = await c.data_entities_processor.get_record_by_external_id(c.connector_id, external_id)
            if record:
                await c.data_entities_processor.on_record_deleted(record.id)

    # ------------------------------------------------------------------
    # Folder management
    # ------------------------------------------------------------------

    async def _ensure_folder_records_for_paths(
        self, project_id: int, project_path: str, file_paths: list[str], ref: str = "HEAD"
    ) -> None:
        """Create missing folder records for parent directories of changed files.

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
            return

        external_group_id = f"{project_id}-code-repository"
        code_files_enabled = self._code_files_indexing_enabled()
        record_updates: list[RecordUpdate] = []

        for prefix in sorted(prefixes, key=lambda p: p.count("/")):
            web_path = _code_tree_web_path(project_path, prefix)
            existing = await c.data_entities_processor.get_record_by_external_id(
                c.connector_id, web_path
            )
            if existing:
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

        if record_updates:
            await self._process_records(record_updates)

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
        deleted_count = 0
        for dir_prefix in sorted_dirs:
            tree_external_id = _code_tree_web_path(project_path, dir_prefix)
            folder = await c.data_entities_processor.get_record_by_external_id(c.connector_id, tree_external_id)
            if folder is None:
                continue
            children = await c.data_entities_processor.get_records_by_parent(c.connector_id, tree_external_id)
            if children:
                self.logger.debug("Folder %r still has %d child(ren) in project %s; keeping", dir_prefix, len(children), project_id)
                continue
            self.logger.info("Deleting emptied folder record %r (id=%s) for project %s", dir_prefix, folder.id, project_id)
            await c.data_entities_processor.on_record_deleted(folder.id)
            deleted_count += 1
        if deleted_count:
            self.logger.info("Folder cleanup removed %d emptied folder record(s) for project %s", deleted_count, project_id)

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
        file_role = classify_file_role(file_path, file_name)
        if commit_sha and weburl:
            # A citation keeps pointing at the lines it quoted (P-8, A-12).
            weburl = weburl.replace("/-/blob/HEAD/", f"/-/blob/{commit_sha}/", 1)
        record = CodeFileRecord(
            language=detect_language(file_name),
            file_role=file_role.value,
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

        if not code_files_enabled:
            record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
        elif file_role is FileRole.TEST and not test_files_enabled:
            record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
        return record

    async def build_code_file_records(
        self, code_file_list: list[dict[str, Any]], project_id: int, project_path: str,
        commit_sha: str | None = None,
    ) -> None:
        """Build and persist repository blob records from a blob list."""
        list_records_new: list[RecordUpdate] = []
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

        if list_records_new:
            ok = await self._process_records(list_records_new)
            if files_skipped:
                self.logger.info("Processed %s code file records; %s skipped (non-indexable/missing metadata)", len(list_records_new), files_skipped)
            return ok
        return True

    # ------------------------------------------------------------------
    # Content streaming
    # ------------------------------------------------------------------

    async def _fetch_code_file_content(
        self, record: CodeFileRecord
    ) -> AsyncGenerator[bytes, None]:
        """Stream code file content from GitLab."""
        c = self.c
        file_path = (
            _repo_path_from_blob_web_url(record.weburl)
            or record.file_path
        )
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
        # At the synced commit when the record has one, so the content indexed
        # is the content the record describes (P-8).
        file_res = await c.runtime.ds_call(
            c.data_source.get_file_content, project_id=project_id, file_path=file_path,
            ref=getattr(record, "commit_sha", None) or "HEAD",
        )
        if not file_res.success or not file_res.data:
            raise_for_stream_fetch(
                success=file_res.success,
                has_payload=bool(file_res.data),
                connector=c.display_name,
                status=file_res.status_code,
                message=file_res.error,
                # A rate limit the runtime would not wait out for a stream: the indexer holds until then.
                retry_after=_retry_after_header(file_res),
            )
        content_b64 = getattr(file_res.data, "content", None)
        if content_b64 is None:
            yield b""
            return
        decoded_bytes = await asyncio.to_thread(base64.b64decode, content_b64)
        yield decoded_bytes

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
            self.logger.error(
                "Code file timestamp backfill failed for connector %s: %s",
                c.connector_id, e, exc_info=True,
            )
        finally:
            c._code_file_timestamp_backfill_task = None

    async def _run_code_file_timestamp_backfill(self, project_id: int) -> None:
        """Backfill timestamps for code files with null created/updated timestamps.

        Never fabricates Record objects from raw graph nodes — that drops
        type-document fields (file_path, extension, file_hash) and corrupts
        the stored record on write-back. Instead, only record IDs and paths
        are extracted from the node dicts, and timestamps are written via
        ``batch_update_nodes`` (a partial merge that touches only the named
        properties).
        """
        from app.utils.time_conversion import get_epoch_timestamp_in_ms

        c = self.c
        batch_size = 100
        try:
            await c.runtime.refresh_token_if_needed()
            external_group_id = f"{project_id}-code-repository"
            async with c.data_store_provider.transaction() as tx_store:
                nodes = await tx_store.get_nodes_by_filters(
                    collection=CollectionNames.RECORDS.value,
                    filters={
                        "connectorId": c.connector_id, "recordType": RecordType.CODE_FILE.value,
                        "externalGroupId": external_group_id,
                        "sourceCreatedAtTimestamp": None, "sourceLastModifiedTimestamp": None,
                    },
                )

            path_to_record_ids: dict[str, list[str]] = {}
            for node in nodes:
                if node.get("isDeleted"):
                    continue
                record_id = node.get("id") or node.get("_key")
                external_id = node.get("externalRecordId") or ""
                if not record_id:
                    continue
                file_path = _repo_path_from_blob_web_url(external_id)
                if not file_path:
                    file_path = _repo_path_from_blob_web_url(node.get("webUrl"))
                if not file_path:
                    continue
                path_to_record_ids.setdefault(file_path, []).append(record_id)

            file_paths = list(path_to_record_ids.keys())
            if file_paths:
                self.logger.info(
                    "Timestamp backfill for project %s: %s file(s) pending.",
                    project_id, len(file_paths),
                )
            for offset in range(0, len(file_paths), batch_size):
                await c.runtime.refresh_token_if_needed()
                batch_paths = file_paths[offset:offset + batch_size]
                try:
                    timestamp_by_path = await self._fetch_code_file_timestamps_batch(project_id, batch_paths)
                except Exception as e:
                    self.logger.warning("Failed to fetch timestamps for project %s: %s", project_id, e)
                    continue
                patches: list[dict[str, Any]] = []
                for file_path in batch_paths:
                    created_ms, updated_ms = timestamp_by_path.get(file_path, (None, None))
                    if created_ms is None and updated_ms is None:
                        continue
                    for record_id in path_to_record_ids[file_path]:
                        patch: dict[str, Any] = {"id": record_id, "updatedAtTimestamp": get_epoch_timestamp_in_ms()}
                        if created_ms is not None:
                            patch["sourceCreatedAtTimestamp"] = created_ms
                        if updated_ms is not None:
                            patch["sourceLastModifiedTimestamp"] = updated_ms
                        patches.append(patch)
                if patches:
                    try:
                        # Indexing writes these records right after the sync saved them;
                        # execute_in_transaction runs the patch again on a write conflict.
                        await c.data_store_provider.execute_in_transaction(
                            lambda tx_store, patches: tx_store.batch_update_nodes(patches, CollectionNames.RECORDS.value),
                            patches,
                        )
                    except Exception as e:
                        self.logger.warning(
                            "Failed to patch %s timestamp(s) for project %s: %s",
                            len(patches), project_id, e,
                        )
        except Exception as e:
            self.logger.error(
                "Code file timestamp backfill failed for project %s: %s", project_id, e, exc_info=True,
            )

    async def _code_file_source_timestamps(self, project_id: int, file_path: str, ref: str = "HEAD") -> tuple[int | None, int | None]:
        """Fetch created/updated timestamps from GitLab commit history for one path."""
        c = self.c
        if not file_path:
            return (None, None)
        res = await c.runtime.ds_call(c.data_source.list_commits_for_path, project_id=project_id, path=file_path, ref_name=ref)
        if not res.success or not res.data:
            return (None, None)
        data = res.data
        created_ms = _gitlab_timestamp_to_ms(data.get("oldest_committed_date"))
        updated_ms = _gitlab_timestamp_to_ms(data.get("newest_committed_date"))
        return (created_ms, updated_ms)

    async def _fetch_code_file_timestamps_batch(self, project_id: int, paths: list[str]) -> dict[str, tuple[int | None, int | None]]:
        """Fetch commit-history timestamps for many paths (bounded concurrency)."""
        semaphore = asyncio.Semaphore(_GITLAB_BACKFILL_CONCURRENCY)
        results: dict[str, tuple[int | None, int | None]] = {}
        ref = self._link_ref()

        async def fetch_one(path: str) -> None:
            async with semaphore:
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
        batch_sent = [(ru.record, ru.new_permissions) for ru in records]
        try:
            await self.c.data_entities_processor.on_new_records(batch_sent)
        except Exception as e:
            self.logger.error("Error persisting repo records: %s", e, exc_info=True)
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
    return max(1, math.ceil(wait))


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
    """A link at ``ref`` for a record id, which always names HEAD."""
    for kind in ("blob", "tree"):
        marker = f"/-/{kind}/HEAD/"
        if marker in web_path:
            return base_url + web_path.replace(marker, f"/-/{kind}/{ref}/", 1)
    return base_url + web_path


def _repo_path_from_blob_web_url(web_url: str | None) -> str | None:
    """Extract repo-relative path from a GitLab blob webUrl."""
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
    return unquote(after[ref_sep + 1:])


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
