"""
Pull-request synchronisation for the GitHub Teams connector.

Owns:
- ``fetch_prs_batched``: page the ``/pulls`` listing newest-updated-first,
  stopping at the checkpoint. Each page is one API call and one batch.
- ``process_pull_request``: map a listing entry to a ``PullRequestRecord``.
- ``build_pull_request_blocks``: stream/index full PR content (description,
  commits, file diffs, review comments) as a ``BlocksContainer``.
- Reindex-check helper mirroring ``IssuesSync``'s.

PRs are NOT taken from the shared ``/issues`` listing: those stubs lack head
refs and reviewers, so each one cost a ``get_pull`` — the single largest expense
in a sync of a busy repo.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from app.config.constants.arangodb import MimeTypes, OriginTypes, ProgressStatus
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.data_processor.record_links import mentions_in
from app.connectors.core.base.error.stream_errors import raise_for_stream_fetch
from app.connectors.core.registry.filters import IndexingFilterKey
from app.models.blocks import (
    BlockGroup,
    BlocksContainer,
    DataFormat,
    GroupSubType,
    GroupType,
    wire_block_group_parent_children,
)
from app.models.entities import (
    PullRequestRecord,
    Record,
    RecordGroupType,
    RecordType,
    Status,
)
from app.models.work_state import StateCategory
from app.sources.external.github.github_async import GhObject
from app.utils.error_class import log_skipped_part
from app.utils.logging_fields import log_event
from app.utils.time_conversion import datetime_to_epoch_ms, get_epoch_timestamp_in_ms

from .common.utils import (
    STALE_RESUME_STATUSES,
    epoch_ms_or_now,
    github_person,
    listing_payload,
    listing_since,
    milestone_title,
    relative_window,
    resume_fields_to_clear,
    resume_point,
    sync_window_start,
)
from .constants import ISSUE_PAGE_SIZE, PR_PAGE_SIZE
from .models import GitHubLiterals, RecordUpdate
from .review_state import ReviewState, ReviewStateReader

if TYPE_CHECKING:
    from app.connectors.sources.github_teams.connector import GitHubTeamsConnector


def _status_from_pr(pr: Any) -> str:
    """GitHub PR state -> ``Status``, matching the ticket mapping.

    Tickets store normalised ``Status`` values, so PRs must too — one connector
    emitting ``'OPEN'`` for issues and ``'open'``/``'merged'`` for PRs breaks
    anything that filters on status. Merged -> DONE and closed-unmerged ->
    CANCELLED keeps the distinction the raw ``'merged'`` marker carried.

    Merge state comes from ``merged_at``, never ``merged``: the LIST payload
    omits ``merged``, while ``merged_at`` is on both list and single-PR payloads.
    """
    if getattr(pr, "merged_at", None) is not None:
        return Status.DONE.value
    state = (getattr(pr, "state", None) or "").lower()
    if state == "closed":
        return Status.CANCELLED.value
    return Status.OPEN.value


def _team_names(teams: Any) -> list[str] | None:  # noqa: ANN401 - the payload's value, as GitHub sent it
    """The names of the teams a pull request still asks to review; None when the payload holds no list of teams. A
    team without a name is named by its slug, which GitHub always sends."""
    if not isinstance(teams, list):
        return None
    names = [str(t.get("name") or t.get("slug") or "").strip() for t in teams if isinstance(t, dict)]
    return [n for n in names if n]


# The normalised status already says merged, dropped or open (a draft is open).
_CATEGORY_BY_PR_STATUS = {
    Status.DONE.value: StateCategory.DONE,
    Status.CANCELLED.value: StateCategory.CANCELLED,
    Status.OPEN.value: StateCategory.OPEN,
}


class PullRequestsSync:
    """Handles pull-request synchronisation for ``GitHubTeamsConnector``."""

    def __init__(self, connector: "GitHubTeamsConnector") -> None:
        self.c = connector
        self.logger = connector.logger
        self.review_state = ReviewStateReader(connector)

    # ------------------------------------------------------------------
    # PR stub -> PullRequestRecord (invoked from IssuesSync's shared batch)
    # ------------------------------------------------------------------

    async def fetch_prs_batched(self, repo: GhObject) -> bool:
        """Sync a repo's pull requests from the PR listing, one page at a time.

        PRs used to ride the shared ``/issues`` listing and then pay one
        ``get_pull`` each to recover head refs and reviewers — 2,950 sequential
        calls on a repo this size, ~90 minutes, most of an hourly rate budget.
        The list endpoint carries every field we store except ``mergeable`` and
        ``merged_by``, so paging it costs one call per 100 PRs instead.

        ``/pulls`` has no ``since`` parameter, hence ``sort=updated`` +
        ``direction=desc`` with an early break at the checkpoint, or at the
        "updated since" window when that starts later: the first PR older than
        the bound means every later one is too. A PR outside the window is
        never stored, so its commits, reviews and files are never fetched.

        The fetched page IS the batch — no re-chunking. The checkpoint is
        committed once after the sweep; any page or batch failure returns
        False before that write so already-done pages are retried next sync.

        The checkpoint itself is read again (``>=``): timestamps have one-second
        resolution, so a PR changed in the same second as the newest one seen,
        after the listing was read, carries the checkpoint's exact value.

        A failure past the first page saves the page it stopped at, and the
        next sync reads on from the page before it, which it reads again in
        case a pull request removed meanwhile moved one onto it.
        """
        c = self.c
        owner, repo_name = repo.owner.login, repo.name
        group_id = f"{repo.id}-pull-requests"
        if getattr(repo, "has_pull_requests", True) is False:
            # GitHub answers 404 for the listing and hides every pull request. Mirror that
            # as the issues step does, and drop the watermark and any saved listing place so
            # turning pull requests back on reads them all again.
            # Unconditional: an unreadable checkpoint reads as {} and must not keep the watermark or a saved place.
            # Written before the removal, so a removal that fails part way still leaves a run that lists every PR.
            await c.issues._write_checkpoint(group_id, {
                GitHubLiterals.LAST_SYNC_TIME.value: None, **resume_fields_to_clear(None),
            })
            await c.issue_reconciler.remove_all(repo, group_id, "pull")
            return True
        checkpoint_dt = await self._checkpoint_datetime(group_id)
        window_dt = sync_window_start(c.sync_filters)
        since_dt = listing_since(checkpoint_dt, window_dt)
        since_ms = datetime_to_epoch_ms(since_dt) if since_dt else None
        from_window = since_dt is not None and since_dt == window_dt and since_dt != checkpoint_dt
        rolling = relative_window(c.sync_filters) if from_window else None

        page = 1
        watermark = 0
        processed = 0
        stored_page = 0  # the place this listing reads on from, if any
        saved = await c.issues._read_checkpoint(group_id)
        resume = resume_point(saved, since_ms, rolling)
        if resume is not None:
            if resume.get(GitHubLiterals.RESUME_SINCE.value) != since_ms:
                # A rolling window has moved on since the stop: keep the start the listing
                # began with, so it stops at the same pull request.
                since_ms = resume.get(GitHubLiterals.RESUME_SINCE.value)
                since_dt = datetime.fromtimestamp(since_ms / 1000, tz=timezone.utc)
            stored_page = resume[GitHubLiterals.RESUME_PAGE.value]
            # A page number is an offset: a pull request removed from a page already
            # read moves a later one onto it. Reading the page before again covers that.
            page = max(1, stored_page - 1)
            watermark = resume.get(GitHubLiterals.RESUME_WATERMARK.value) or 0
            self.logger.info("Reading on with the pull requests of %s from page %s, where the last "
                             "sync stopped", repo.full_name, page)
        resumed_page = page if resume is not None else None

        saved_place: dict[str, Any] = {}  # the place this run stored, cleared with the old one

        async def save_place() -> None:
            # Never behind the stored place: a failure while re-reading the page before it
            # would otherwise step the next sync back a page each time, towards page 1.
            if (place := max(page, stored_page)) > 1:
                saved_place.update({
                    GitHubLiterals.RESUME_PAGE.value: place,
                    GitHubLiterals.RESUME_SINCE.value: since_ms,
                    GitHubLiterals.RESUME_WATERMARK.value: watermark or None,
                    GitHubLiterals.RESUME_WINDOW.value: rolling,
                })
                await c.issues._write_checkpoint(group_id, dict(saved_place))

        while True:
            res = await c.runtime.ds_call(
                c.data_source.list_pulls, owner, repo_name,
                state="all", sort="updated", direction="desc",
                per_page=PR_PAGE_SIZE, page=page,
            )
            if not res.success:
                self.logger.warning(
                    "Error fetching pull requests for %s (page %s): %s; not advancing the "
                    "checkpoint so this page is retried next sync.",
                    repo.full_name, page, res.error,
                )
                if page == resumed_page and res.status_code in STALE_RESUME_STATUSES:
                    self.logger.warning("GitHub no longer reads the saved place in the pull requests of "
                                        "%s; the next sync lists them from the start.", repo.full_name)
                    await c.issues._write_checkpoint(group_id, resume_fields_to_clear({**saved, **saved_place}))
                else:
                    await save_place()
                return False
            prs = res.data or []
            if not prs:
                break

            fresh = [p for p in prs if self._is_after(p, since_dt)]
            if fresh:
                record_updates = await self._build_pr_records(repo, fresh)
                if not await c.issues.process_new_records(record_updates, {}):
                    self.logger.warning(
                        "Pull-request batch failed for %s (page %s); stopping here so the "
                        "checkpoint stays behind the failure rather than skipping past it.",
                        repo.full_name, page,
                    )
                    await save_place()
                    return False
                processed += len(fresh)
                watermark = max(watermark, *(epoch_ms_or_now(p.updated_at) for p in fresh))

            # Two independent stop conditions: a filtered-out PR means we
            # crossed the checkpoint or the window start (descending order, so
            # everything after is older too), and a short page means the
            # listing is exhausted.
            if len(fresh) < len(prs) or len(prs) < PR_PAGE_SIZE:
                break
            page += 1
            # Kept per page, so a sync stopped by anything (a restart while it waits out a
            # rate limit) reads on from here rather than from page 1.
            await save_place()

        if processed:
            self.logger.info(
                "Synced %s pull request(s) for %s across %s page(s)", processed, repo.full_name, page,
            )
        reread = await self._reread_commented(repo, since_dt, window_dt)
        if reread is None:
            return False  # the checkpoint stays put, so the next sync looks again
        watermark = max(watermark, reread)
        if watermark:
            # Also when the pages read since a saved place held nothing new:
            # the watermark then comes from the pages read before it.
            await c.issues._update_sync_checkpoint(group_id, watermark)
        if cleared := resume_fields_to_clear({**saved, **saved_place}):
            await c.issues._write_checkpoint(group_id, cleared)
        return True

    async def _reread_commented(
        self, repo: GhObject, since_dt: datetime | None, window_dt: datetime | None = None,
    ) -> int | None:
        """Re-read the pull requests the ``/pulls`` walk stopped before; return the newest
        ``updated_at`` (ms) among them (0 for none), or None when it could not finish.

        A new comment moves a pull request's ``updated_at`` but not its place in the
        ``/pulls`` order, so the early stop can pass it and the checkpoint then moves past
        its change. ``/issues`` is filtered and ordered by ``updated_at`` and lists pull
        requests too: one call on a quiet repository. Each stub newer than the stored
        revision (or not stored) costs one ``get_pull``. A pull request updated before the
        sync window start (``window_dt``) is skipped, as the ``/pulls`` walk skips it.
        """
        c = self.c
        # No bound: the walk read every pull request. No issues: GitHub answers 410 to the listing.
        if since_dt is None or getattr(repo, "has_issues", True) is False:
            return 0
        owner, name = repo.owner.login, repo.name
        # The listing starts a second early to recover the checkpoint's own second; the window start is a hard bound.
        floor_ms = datetime_to_epoch_ms(window_dt) if window_dt else None
        stubs: dict[int, int] = {}  # pull request number -> updated_at in ms
        page, cursor = 1, None
        while True:
            res = await c.runtime.ds_call(
                c.data_source.list_issues, owner, name, state="all",
                since=since_dt - timedelta(seconds=1), sort="updated", direction="desc",
                per_page=ISSUE_PAGE_SIZE, page=page, after=cursor,
            )
            if not res.success:
                if res.status_code == HttpStatusCode.GONE.value:
                    return 0
                # res.error carries GitHub's response text: only its status and type are logged.
                log_event(self.logger, "github_teams.pr_reread.listing_failed", level=logging.WARNING,
                          repo_id=repo.id, status_code=res.status_code, error_type=res.exception_type)
                return None
            listed = res.data or []
            for item in listed:
                if "/pull/" in (getattr(item, "html_url", "") or ""):
                    updated_ms = epoch_ms_or_now(item.updated_at)
                    if floor_ms is None or updated_ms >= floor_ms:
                        stubs[item.number] = updated_ms
            if len(listed) < ISSUE_PAGE_SIZE or (cursor is not None and res.next_cursor is None):
                break
            if res.next_cursor is not None and res.next_cursor == cursor:
                self.logger.warning("GitHub returned the same issues cursor twice for %s; not advancing the "
                                  "checkpoint.", repo.full_name)
                return None
            cursor, page = res.next_cursor, page + 1
        if not stubs:
            return 0
        ids = {f"{repo.id}/pull/{n}": n for n in stubs}
        stored = await c.data_entities_processor.get_records_by_external_ids(c.connector_id, list(ids))
        newest = 0
        for external_id, number in ids.items():
            record = stored.get(external_id)
            stored_rev = str(getattr(record, "external_revision_id", None) or "")
            if stored_rev.isdigit() and int(stored_rev) >= stubs[number]:
                continue
            got = await c.runtime.ds_call(c.data_source.get_pull, owner, name, number)
            if not got.success or got.data is None:
                log_event(self.logger, "github_teams.pr_reread.get_pull_failed", level=logging.WARNING,
                          repo_id=repo.id, pr_number=number, status_code=got.status_code, error_type=got.exception_type)
                return None
            # No record means its mapping failed: keep the checkpoint so the next run reads it again.
            records = await self._build_pr_records(repo, [got.data])
            if not records or not await c.issues.process_new_records(records, {}):
                return None
            newest = max(newest, stubs[number])  # the listing time: get_pull may already show a later change
        return newest

    def _is_after(self, pr: Any, since_dt: datetime | None) -> bool:
        if since_dt is None:
            return True
        updated_at = getattr(pr, "updated_at", None)
        if updated_at is None:
            return True
        if updated_at.tzinfo is None:
            updated_at = updated_at.replace(tzinfo=timezone.utc)
        return updated_at >= since_dt

    async def _checkpoint_datetime(self, group_id: str) -> datetime | None:
        last_ms = await self.c.issues._get_sync_checkpoint(group_id)
        if last_ms is None:
            return None
        return datetime.fromtimestamp(last_ms / 1000, tz=timezone.utc)

    async def _build_pr_records(self, repo: GhObject, prs: list[Any]) -> list[RecordUpdate]:
        c = self.c
        record_updates: list[RecordUpdate] = []
        # One GraphQL call for the page: the review decision and closing issues the REST listing does not carry.
        reviews = await self.review_state.read(repo, [pr.number for pr in prs])
        for pr in prs:
            record_update = await self.process_pull_request(repo, pr, reviews.get(pr.number))
            if not record_update:
                continue
            record_updates.append(record_update)

            markdown_raw: str = getattr(pr, "body", "") or ""
            _, attachments = await c.comments.clean_github_content(markdown_raw)
            if attachments:
                # Attachment records inherit the PRs indexing filter inside
                # _attachment_file_update — the single construction point that
                # also covers the stream-time comment-attachment path.
                file_updates = await c.comments.make_file_records_from_list(
                    attachments, record_update.record
                )
                record_updates.extend(file_updates)
        return record_updates

    async def process_pull_request(
        self, repo: GhObject, pr: Any, review: ReviewState | None = None,
    ) -> RecordUpdate | None:
        """Map a ``PullRequest`` to a ``PullRequestRecord``.

        ``review`` is what the page's GraphQL read gave for it. None (not read) leaves its review decision not known
        and its links as stored: the save rewrites a record's links only when they are given, so a missed read never
        drops a closing link.

        No existing-record lookup here — see the note in
        ``IssuesSync._process_issue_to_ticket``: ``_process_record`` runs the
        same query and overwrites ``record.id`` with the result.
        """
        c = self.c
        try:
            external_id = f"{repo.id}/pull/{pr.number}"
            # Merge state lives only on the single-PR payload, so a PR from the
            # listing leaves these empty rather than paying a GET each to fill
            # them; the reindex path fetches the full PR and does get them.
            raw: dict[str, Any] = listing_payload(pr)
            mergeable_raw = raw.get("mergeable")
            merged_by_raw = raw.get("merged_by")

            label_names: list[str] = [getattr(label, "name", str(label)) for label in (pr.labels or [])]
            assignees = [a for a in (pr.assignees or []) if getattr(a, "login", None)]
            assignee_logins: list[str] = [a.login for a in assignees]
            # Every field below is on the `/pulls` listing payload, so none of
            # these reads can complete the object. GitHub exposes logins, not
            # emails — but user sync bound some principals to PipesHub
            # identities, and that map recovers their emails by numeric id.
            author = getattr(pr, "user", None)
            author_login = getattr(author, "login", None) if author else None
            author_id = (
                str(author.id) if author and getattr(author, "id", None) is not None else None
            )
            reviewers = [
                r for r in (getattr(pr, "requested_reviewers", None) or [])
                if getattr(r, "login", None)
            ]
            reviewer_logins: list[str] = [r.login for r in reviewers]
            emails = await c.issues.get_app_user_emails()
            assignee_emails = [
                emails[str(a.id)] for a in assignees
                if getattr(a, "id", None) is not None and str(a.id) in emails
            ]
            reviewer_emails = [
                emails[str(r.id)] for r in reviewers
                if getattr(r, "id", None) is not None and str(r.id) in emails
            ]
            status = _status_from_pr(pr)
            # By numeric id: GitHub shows no emails, so the email lists alone link only members user sync bound.
            author_person = github_person(author, emails)
            assignee_people = [p for p in (github_person(a, emails) for a in assignees) if p is not None]
            reviewer_people = [p for p in (github_person(r, emails) for r in reviewers) if p is not None]

            pr_record = PullRequestRecord(
                id=str(uuid.uuid4()),
                record_name=pr.title,
                external_record_id=external_id,
                record_type=RecordType.PULL_REQUEST.value,
                connector_name=c.connector_name,
                connector_id=c.connector_id,
                origin=OriginTypes.CONNECTOR.value,
                source_updated_at=epoch_ms_or_now(pr.updated_at),
                source_created_at=epoch_ms_or_now(pr.created_at),
                version=0,
                external_record_group_id=f"{repo.id}-pull-requests",
                org_id=c.data_entities_processor.org_id,
                record_group_type=RecordGroupType.PROJECT.value,
                mime_type=MimeTypes.BLOCKS.value,
                weburl=pr.html_url,
                status=status,
                state_category=_CATEGORY_BY_PR_STATUS[status],
                mergeable=str(mergeable_raw) if mergeable_raw is not None else None,
                merged_by=merged_by_raw.get("login") if isinstance(merged_by_raw, dict) else None,
                external_revision_id=str(epoch_ms_or_now(pr.updated_at)),
                preview_renderable=False,
                labels=label_names,
                milestone=milestone_title(raw),
                assignee=assignee_logins,
                assignee_email=assignee_emails,
                creator_name=author_login,
                creator_email=emails.get(author_id) if author_id else None,
                review_name=reviewer_logins,
                review_email=reviewer_emails,
                author_person=author_person,
                assignee_people=assignee_people,
                reviewer_people=reviewer_people,
                # GitHub names whoever opened a pull request its author.
                authored_by=author_person,
                last_commit_sha=getattr(pr.head, "sha", None) if getattr(pr, "head", None) else None,
                # Both are on the listing payload, unlike `merged_by`.
                merged_at=datetime_to_epoch_ms(getattr(pr, "merged_at", None)),
                closed_at=datetime_to_epoch_ms(getattr(pr, "closed_at", None)),
                # Both on the listing payload too; a payload without them (or of another shape) leaves them unknown.
                is_draft=raw.get("draft") if isinstance(raw.get("draft"), bool) else None,
                requested_teams=_team_names(raw.get("requested_teams")),
                review_decision=review.decision if review else None,
                review_read_at=get_epoch_timestamp_in_ms() if review else None,
                inherit_permissions=True,
                # Jira keys and addresses in the title and description join the PR
                # to those records, in whichever connector holds them.
                related_external_records=(
                    [*mentions_in(pr.title or "", getattr(pr, "body", "") or ""), *review.closes] if review else None
                ),
            )
            if not self._prs_indexing_enabled():
                pr_record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value

            return RecordUpdate(
                record=pr_record,
                is_new=True, is_updated=False, is_deleted=False,
                metadata_changed=False, content_changed=False, permissions_changed=False,
                old_permissions=[], new_permissions=[], external_record_id=external_id,
            )
        except Exception as e:
            log_skipped_part(
                self.logger, e, "Error processing PR #%s for %s: %s", getattr(pr, "number", "?"), repo.full_name, e
            )
            return None

    # ------------------------------------------------------------------
    # Content streaming (block building)
    # ------------------------------------------------------------------

    async def build_pull_request_blocks(self, record: Record) -> bytes:
        """Build BlocksContainer JSON bytes for a PR record: description, commits,
        file diffs (with review comment threads attached), and conversation comments."""
        c = self.c
        external_group_id: str = getattr(record, "external_record_group_id", None) or ""
        if not external_group_id:
            raise HTTPException(
                HttpStatusCode.BAD_REQUEST.value,
                "Repository id not found on pull request record.",
            )
        repo_id = int(external_group_id.split("-")[0])
        pr_number = int(str(record.external_record_id).rsplit("/", 1)[-1])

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
        owner, repo_name = repo_res.data.owner.login, repo_res.data.name

        pr_res = await c.runtime.ds_call(c.data_source.get_pull, owner, repo_name, pr_number)
        if not pr_res.success or not pr_res.data:
            raise_for_stream_fetch(
                success=pr_res.success,
                has_payload=bool(pr_res.data),
                connector=c.display_name,
                status=pr_res.status_code,
                retry_after=pr_res.retry_after_seconds,
                message=pr_res.error,
            )
        pull_request = pr_res.data

        markdown_raw: str = getattr(pull_request, "body", "") or ""
        body_with_images = await c.comments.embed_images_as_base64(markdown_raw, record)
        linked: set[str] = set()
        child_records, remaining = await c.comments.make_child_records_of_attachments(markdown_raw, record, linked)

        bg_0 = BlockGroup(
            index=0,
            name=record.record_name,
            type=GroupType.TEXT_SECTION.value,
            format=DataFormat.MARKDOWN.value,
            sub_type=GroupSubType.CONTENT.value,
            source_group_id=record.weburl,
            data=f"{pull_request.title}\n\n{body_with_images}",
            source_modified_date=getattr(pull_request, "updated_at", None),
            requires_processing=True,
            children_records=child_records,
        )
        block_groups: list[BlockGroup] = [bg_0]
        next_index = 1

        commit_blocks, commits_bg = await c.comments.build_pr_commit_blocks(
            owner, repo_name, pr_number, index=next_index, parent_index=0,
        )
        blocks = []
        if commits_bg is not None:
            block_groups.append(commits_bg)
            blocks.extend(commit_blocks)
            next_index += 1

        # parent_index=0 keeps these under bg_0; start_index avoids colliding
        # with the commits BlockGroup allocated above.
        comment_bgs, comment_remaining = await c.comments.build_pr_comment_and_diff_blocks(
            owner, repo_name, pr_number, pull_request, parent_index=0, record=record,
            start_index=next_index, seen_keys=linked,
        )
        block_groups.extend(comment_bgs)
        remaining.extend(comment_remaining)

        await c.issues.process_new_records(remaining)
        await c.comments.remove_unlinked_attachments(record, linked)
        wire_block_group_parent_children(block_groups)
        blocks_container = BlocksContainer(blocks=blocks, block_groups=block_groups)
        return blocks_container.model_dump_json(indent=2).encode(GitHubLiterals.UTF_8.value)

    # ------------------------------------------------------------------
    # Reindex helpers
    # ------------------------------------------------------------------

    async def check_and_fetch_updated_pr_for_reindex(self, record: Record) -> tuple[Record, list[Any]] | None:
        """Fetch a PULL_REQUEST from GitHub; return updated data if source revision changed."""
        c = self.c
        external_group_id = getattr(record, "external_record_group_id", None) or ""
        if not external_group_id:
            self.logger.warning("Cannot reindex-check GitHub PR %s: missing external_record_group_id", record.id)
            return None
        try:
            repo_id = int(external_group_id.split("-")[0])
            number = int(str(record.external_record_id).rsplit("/", 1)[-1])
        except (ValueError, IndexError):
            self.logger.warning("Cannot reindex-check GitHub PR %s: malformed external ids", record.id)
            return None

        repo_res = await c.runtime.get_repo_by_id(repo_id)
        if not repo_res.success or not repo_res.data:
            self.logger.warning("Failed to resolve repo id=%s for reindex %s: %s", repo_id, record.id, repo_res.error)
            return None
        repo = repo_res.data
        pr_res = await c.runtime.ds_call(c.data_source.get_pull, repo.owner.login, repo.name, number)
        if not pr_res.success or not pr_res.data:
            self.logger.warning("Failed to fetch GitHub PR for reindex %s: %s", record.id, pr_res.error)
            return None
        pr = pr_res.data
        new_rev = str(epoch_ms_or_now(pr.updated_at))
        if getattr(record, "external_revision_id", None) == new_rev:
            return None

        reviews = await self.review_state.read(repo, [pr.number])
        ru = await self.process_pull_request(repo, pr, reviews.get(pr.number))
        if not ru:
            return None
        return (ru.record, ru.new_permissions)

    # ------------------------------------------------------------------
    # Indexing flags
    # ------------------------------------------------------------------

    def _prs_indexing_enabled(self) -> bool:
        c = self.c
        if not c.indexing_filters:
            return True
        return c.indexing_filters.is_enabled(IndexingFilterKey.MERGE_REQUESTS)
