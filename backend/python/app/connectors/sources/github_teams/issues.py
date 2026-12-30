"""
Issue synchronisation for the GitHub Teams connector.

GitHub's ``/issues`` endpoint returns pull requests too, but those stubs lack
head refs and reviewers — recovering them cost a ``get_pull`` per PR, so PR
items are skipped here and ``PullRequestsSync`` pages ``/pulls`` instead.

Responsibilities:
- ``fetch_issues_batched``: fetch + batch-process a repo's issues.
- ``_process_issue_to_ticket``: map a single GitHub issue to a ``TicketRecord``.
- ``process_new_records``: persist a batch and advance the issues/PRs checkpoint.
- ``build_ticket_blocks``: stream/index ticket content as ``BlocksContainer``.
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from app.config.constants.arangodb import (
    Connectors,
    MimeTypes,
    OriginTypes,
    ProgressStatus,
    RecordRelations,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.data_processor.record_links import (
    markdown_prose,
    mentions_in,
)
from app.connectors.core.base.error.stream_errors import (
    not_found_at_source,
    raise_for_stream_fetch,
)
from app.connectors.core.base.sync_point.sync_point import (
    generate_record_sync_point_key,
)
from app.connectors.core.registry.filters import IndexingFilterKey
from app.connectors.utils.value_mapper import map_priority, map_type
from app.models.blocks import (
    BlockGroup,
    BlocksContainer,
    DataFormat,
    GroupSubType,
    GroupType,
    wire_block_group_parent_children,
)
from app.models.entities import (
    ItemType,
    Priority,
    Record,
    RecordGroupType,
    RecordType,
    RelatedExternalRecord,
    Status,
    TicketRecord,
)
from app.models.work_state import StateCategory
from app.sources.external.github.github_async import GhObject
from app.utils import error_class
from app.utils.error_class import log_skipped_part
from app.utils.logging_fields import log_event
from app.utils.time_conversion import datetime_to_epoch_ms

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
from .constants import ISSUE_PAGE_SIZE, REINDEX_SKIP, ReindexSkip
from .issue_reconciler import issue_moved
from .models import GitHubLiterals, RecordUpdate

if TYPE_CHECKING:
    from app.connectors.sources.github_teams.connector import GitHubTeamsConnector


def _item_type_from_issue_type(issue_type: Any) -> str | None:
    """GitHub issue type -> ``ItemType`` via the shared ``ValueMapper``.

    Issue types are org-defined and only the built-in three (Bug/Task/Feature)
    are guaranteed; the mapper preserves an unrecognised custom type verbatim
    rather than dropping it.
    """
    if isinstance(issue_type, dict):
        name = issue_type.get("name")
    else:
        name = getattr(issue_type, "name", None)
    if not name:
        return None
    mapped = map_type(str(name))
    return mapped.value if isinstance(mapped, ItemType) else mapped


# https://api.github.com/repos/{owner}/{repo}/issues/{number}
_PARENT_ISSUE_URL_RE = re.compile(r"^https://[^/]+/repos/([^/]+)/([^/]+)/issues/(\d+)$")

def _priority_from_issue_field_values(field_values: Any) -> str | None:
    """Structured Priority from the ``issue_field_values`` inlined on the
    listing payload, or ``None``.

    GitHub inlines org-level issue-field values on the issues listing as an
    additive field (verified against the live API: present with no version
    header, so not version-gated) — zero extra calls, unlike the per-issue
    ``issue-field-values`` endpoint. Absent entirely on orgs without issue
    fields, which resolves to ``None`` and the label fallback.
    """
    if not isinstance(field_values, list):
        return None
    for field_value in field_values:
        if not isinstance(field_value, dict):
            continue
        if (field_value.get("issue_field_name") or "").strip().lower() != "priority":
            continue
        option = field_value.get("single_select_option") or {}
        name = option.get("name") or (
            field_value.get("value") if isinstance(field_value.get("value"), str) else None
        )
        if name:
            # Shared ValueMapper conventions (High -> HIGH, Urgent -> HIGHEST,
            # matching Jira/Linear/Zammad); an unrecognised custom option is
            # preserved verbatim, mirroring the issue-type policy.
            mapped = map_priority(str(name))
            return mapped.value if isinstance(mapped, Priority) else mapped
    return None


def _second(value: datetime | None) -> int | None:
    if not isinstance(value, datetime):
        return None
    aware = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return int(aware.timestamp())


def _after(a: datetime | None, b: datetime | None) -> bool:
    sa, sb = _second(a), _second(b)
    return sa is not None and sb is not None and sa > sb


def _status_from_issue(issue: Any) -> str:
    """GitHub state (+ ``state_reason``) -> ``Status``.

    GitHub only has open/closed; ``state_reason`` is what distinguishes work
    that was finished from work that was abandoned, and collapsing both to
    "closed" loses that.
    """
    state = (getattr(issue, "state", None) or "").lower()
    reason = (getattr(issue, "state_reason", None) or "").lower()
    if state != "closed":
        # GitHub's states are only open and closed; a reopened issue is open with the reason ``reopened``.
        return Status.REOPENED.value if "reopened" in (state, reason) else Status.OPEN.value
    if reason == "not_planned":
        return Status.CANCELLED.value
    if reason == "duplicate":
        return Status.CANCELLED.value
    return Status.DONE.value


# GitHub's own words for each close reason, as its issue page shows them.
_CLOSED_AS = {"completed": "Closed as completed", "not_planned": "Closed as not planned",
              "duplicate": "Closed as duplicate"}


def _source_status_from_issue(issue: object) -> str | None:
    """The issue's state with its reason, as GitHub names them; the normalised status folds not planned and duplicate
    into one. A reason GitHub adds later is kept in its own words."""
    state = (getattr(issue, "state", None) or "").lower()
    reason = (getattr(issue, "state_reason", None) or "").lower()
    if state in ("open", "reopened"):
        return "Reopened" if "reopened" in (state, reason) else "Open"
    if state == "closed":
        return _CLOSED_AS.get(reason) or (f"Closed as {reason.replace('_', ' ')}" if reason else "Closed")
    return None


# GitHub's close reasons; a reason it adds later is left to the normalised status.
_CATEGORY_BY_CLOSE_REASON = {
    "completed": StateCategory.DONE,
    "not_planned": StateCategory.CANCELLED,
    "duplicate": StateCategory.CANCELLED,
}


def _state_category_from_issue(issue: object) -> StateCategory | None:
    state = (getattr(issue, "state", None) or "").lower()
    if state != "closed":
        return StateCategory.OPEN
    reason = (getattr(issue, "state_reason", None) or "").lower()
    return _CATEGORY_BY_CLOSE_REASON.get(reason)


def _updated_before(item: object, bound: datetime | None) -> bool:
    """Whether ``item`` was last updated before ``bound`` (never, without one)."""
    updated_at = getattr(item, "updated_at", None)
    if bound is None or not isinstance(updated_at, datetime):
        return False
    if updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=timezone.utc)
    return updated_at < bound


class IssuesSync:
    """Handles issue (ticket) synchronisation for ``GitHubTeamsConnector``."""

    def __init__(self, connector: "GitHubTeamsConnector") -> None:
        self.c = connector
        self.logger = connector.logger
        # owner/name -> repo id (or None for a failed lookup, cached so one
        # unreachable parent repo costs one call per sync, not one per sub-issue).
        self._parent_repo_ids: dict[str, int | None] = {}
        self._app_user_emails: dict[str, str] | None = None

    async def get_app_user_emails(self) -> dict[str, str]:
        """AppUser source id (numeric GitHub id) -> email, for bound users only.

        GitHub never exposes other users' emails, but user sync already bound
        some principals to PipesHub identities — one DB read per repo recovers
        those emails for ticket/PR people fields. Reset per repo in
        ``fetch_issues_batched`` so users bound mid-run are picked up.
        """
        if self._app_user_emails is None:
            try:
                users = await self.c.data_entities_processor.get_all_app_users(self.c.connector_id)
            except Exception as e:
                self.logger.warning("Could not load AppUsers for email resolution: %s", e)
                users = []
            self._app_user_emails = {
                u.source_user_id: u.email for u in (users or []) if u.source_user_id and u.email
            }
        return self._app_user_emails

    # ------------------------------------------------------------------
    # Sync entry point
    # ------------------------------------------------------------------

    async def fetch_issues_batched(self, repo: GhObject) -> bool:
        """Sync a repo's issues, one page at a time; return False if it did not complete.

        Each page of 100 is fetched, mapped and persisted before the next is
        requested, so records start landing after the first page instead of
        after the last, and memory never holds more than a page. The page IS
        the batch — one build, one persist call, one transaction.

        The listing is sorted ``updated desc``, so the most recently changed
        issues are stored, and so indexed, first. It starts at the later of the
        checkpoint and the "updated since" window (GitHub's ``since``), so an
        issue outside the window is never listed and nothing is fetched for it.

        On a page failure the checkpoint is left untouched and the sweep stops.
        The checkpoint is committed only once the sweep completes, so a failure
        part-way is re-read from the old checkpoint next sync whatever the
        order. What it saves is the page it stopped at, so the next sync reads
        on from there instead of from the first page: a listing longer than
        one hour's rate limit would otherwise start over every hour and never
        finish. Issues changed in between move to the front, past that place,
        and are newer than the watermark, so the sync after picks them up. A
        place without a cursor is a page number, so reading on starts a page
        early: an issue removed from the pages already read would otherwise
        move one onto them unread.
        """
        c = self.c
        owner, repo_name = repo.owner.login, repo.name
        group_id = f"{repo.id}-work-items"
        self._app_user_emails = None  # refresh per repo; user sync may have bound new users

        if getattr(repo, "has_issues", True) is False:
            # GitHub answers 410 for the listing and hides every issue. Mirror that, and
            # drop the watermark so turning issues back on reads them all again. The
            # total (0, as GitHub shows) marks the pull requests' files as settled.
            await c.issue_reconciler.remove_all(repo, group_id)
            stored = await self._read_checkpoint(group_id)
            if stored.get(GitHubLiterals.ISSUE_TOTAL.value) is None:
                await c.comments.settle_stored_attachments(f"{repo.id}-pull-requests")
            # A saved listing place goes too: its earlier pages were just removed.
            await self._write_checkpoint(
                group_id, {GitHubLiterals.ISSUE_TOTAL.value: 0, **resume_fields_to_clear(stored)},
            )
            return True

        # Only the issues watermark: PRs page their own listing against their
        # own checkpoint, so taking the min of both would re-fetch issues from
        # further back than necessary whenever the PR side lagged.
        checkpoint = await self._read_checkpoint(group_id)
        last_sync_time = checkpoint.get(GitHubLiterals.LAST_SYNC_TIME.value)
        checkpoint_dt = (
            datetime.fromtimestamp(last_sync_time / 1000, tz=timezone.utc)
            if last_sync_time is not None else None
        )
        window_dt = sync_window_start(c.sync_filters)
        since_dt = listing_since(checkpoint_dt, window_dt)
        # GitHub's ``since`` means updated *after*, to the second. That suits
        # the checkpoint, the last issue already stored. A window start is a
        # date the admin chose and includes issues updated at it, so ask from
        # a second earlier and drop anything older here.
        window_floor = (
            window_dt if since_dt is not None and since_dt == window_dt and since_dt != checkpoint_dt
            else None
        )
        request_since = window_floor - timedelta(seconds=1) if window_floor else since_dt
        since_ms = datetime_to_epoch_ms(request_since) if request_since else None
        rolling = relative_window(c.sync_filters) if window_floor else None

        page = 1
        cursor: str | None = None
        created: set[int] = set()  # issues created since the last sync
        created_before = 0  # counted by the interrupted listing this one reads on from
        stored_top = checkpoint.get(GitHubLiterals.ISSUE_TOP.value)
        stored_top = stored_top if isinstance(stored_top, int) else None
        top_seen = stored_top or 0
        processed = 0
        links_unread = False  # an issue left as stored: the watermark stays, so the next sync lists it again
        watermarks: dict[str, int] = {}
        stored_page = 0  # the place this listing reads on from, if any
        resume = resume_point(checkpoint, since_ms, rolling)
        if resume is not None:
            if resume.get(GitHubLiterals.RESUME_SINCE.value) != since_ms:
                # A rolling window has moved on since the stop: read on with the start the
                # listing began with, which GitHub's cursor and page offsets belong to.
                since_ms = resume.get(GitHubLiterals.RESUME_SINCE.value)
                request_since = datetime.fromtimestamp(since_ms / 1000, tz=timezone.utc)
                window_dt = since_dt = window_floor = request_since + timedelta(seconds=1)
            page = stored_page = resume[GitHubLiterals.RESUME_PAGE.value]
            cursor = resume.get(GitHubLiterals.RESUME_CURSOR.value)
            if cursor is None and page > 1:
                # A page number is an offset: an issue removed from a page already read
                # moves a later one onto it. Reading the page before again covers that.
                page -= 1
            created_before = resume.get(GitHubLiterals.RESUME_CREATED.value) or 0
            resumed_top = resume.get(GitHubLiterals.RESUME_TOP.value)
            top_seen = max(top_seen, resumed_top if isinstance(resumed_top, int) else 0)
            if resume.get(GitHubLiterals.RESUME_WATERMARK.value):
                watermarks[group_id] = resume[GitHubLiterals.RESUME_WATERMARK.value]
            self.logger.info("Reading on with the issues of %s from page %s, where the last sync stopped",
                             repo.full_name, page)
        resumed_page = page if resume is not None else None

        saved_place: dict[str, Any] = {}  # the place this run stored, cleared with the old one

        async def save_place() -> None:
            # Never behind the stored place: a failure while re-reading the page before it
            # would otherwise step the next sync back a page each time, towards page 1.
            if (place := max(page, stored_page)) > 1:
                saved_place.update({
                    GitHubLiterals.RESUME_PAGE.value: place,
                    GitHubLiterals.RESUME_CURSOR.value: cursor,
                    GitHubLiterals.RESUME_SINCE.value: since_ms,
                    GitHubLiterals.RESUME_WATERMARK.value: watermarks.get(group_id),
                    GitHubLiterals.RESUME_CREATED.value: created_before + len(created),
                    GitHubLiterals.RESUME_TOP.value: top_seen or None,
                    GitHubLiterals.RESUME_WINDOW.value: rolling,
                })
                await self._write_checkpoint(group_id, dict(saved_place))

        async def forget_place() -> None:
            if cleared := resume_fields_to_clear({**checkpoint, **saved_place}):
                await self._write_checkpoint(group_id, cleared)

        while True:
            issues_res = await c.runtime.ds_call(
                c.data_source.list_issues, owner, repo_name,
                state="all", since=request_since, sort="updated", direction="desc",
                per_page=ISSUE_PAGE_SIZE, page=page, after=cursor,
            )
            if not issues_res.success:
                self.logger.warning(
                    "Error fetching issues for %s (page %s): %s; not advancing the checkpoint "
                    "so this page is retried next sync.", repo.full_name, page, issues_res.error,
                )
                if page == resumed_page and issues_res.status_code in STALE_RESUME_STATUSES:
                    self.logger.warning("GitHub no longer reads the saved place in the issues of %s; "
                                        "the next sync lists them from the start.", repo.full_name)
                    await forget_place()
                else:
                    await save_place()
                return False
            listed = issues_res.data or []
            if not listed:
                break
            # Newest first, so the first issue older than the window means
            # every later one is older too.
            items = [i for i in listed if not _updated_before(i, window_floor)]

            # The page IS the batch: one build, one persist call, one
            # transaction. Re-chunking by a constant only split it into a
            # full batch plus an under-filled one.
            record_updates, unread = await self._build_issue_records(repo, items)
            links_unread = links_unread or unread
            if not await self.process_new_records(record_updates, watermarks):
                self.logger.warning(
                    "Issue batch failed for %s (page %s); stopping here so the checkpoint "
                    "stays behind the failure instead of skipping past it.",
                    repo.full_name, page,
                )
                await save_place()
                return False
            processed += len(items)
            # GitHub's `since` is inclusive: the issue updated at the checkpoint's own second is
            # listed again, and it was already in the stored total. A new issue, or one
            # transferred in, takes the next number (one sequence for issues and PRs), so count
            # the issues numbered above the stored top. Without one (a checkpoint from before
            # it was kept), count those created at or after the checkpoint's second: that
            # overcounts the issue listed again, which only costs one sweep.
            created.update(
                i.number for i in items
                if "/pull/" not in (getattr(i, "html_url", "") or "")
                and (i.number > stored_top if stored_top is not None
                     else since_dt is None or not _after(since_dt, i.created_at))
            )
            top_seen = max([top_seen, *(i.number for i in items)])
            # PR stubs are read from the PR listing, but the issues listing returns them too.
            # Move the watermark past them, or each sync lists every PR updated after the
            # newest issue again.
            for i in items:
                if "/pull/" in (getattr(i, "html_url", "") or "") and isinstance(i.updated_at, datetime):
                    watermarks[group_id] = max(watermarks.get(group_id, 0), datetime_to_epoch_ms(i.updated_at))

            if len(items) < len(listed) or len(listed) < ISSUE_PAGE_SIZE:
                break
            # GitHub refuses page numbers past 10,000 items on this listing, and
            # pull requests count towards them, so a busy repository could never
            # be read further back. Follow the cursor GitHub hands out instead;
            # the page number is the fallback where it offers none.
            next_cursor = issues_res.next_cursor
            if cursor is not None and next_cursor is None:
                # A cursor page that holds the rest of the listing is full and
                # has no next link. Asking for a page number now would be refused.
                break
            if next_cursor is not None and next_cursor == cursor:
                self.logger.warning(
                    "GitHub returned the same issues cursor twice for %s (page %s); stopping "
                    "without advancing the checkpoint.", repo.full_name, page,
                )
                await forget_place()  # a place that leads here would lead here again
                return False
            cursor = next_cursor
            page += 1
            # Kept per page, so a sync stopped by anything (a restart while it waits out a
            # rate limit) reads on from here rather than from page 1.
            await save_place()

        if processed:
            self.logger.info(
                "Synced %s issue(s) for %s across %s page(s)", processed, repo.full_name, page,
            )
        if links_unread:
            self.logger.warning(
                "Blocking links of some issues in %s could not be read; they were left as stored and the "
                "checkpoint was not advanced, so the next sync reads them again.", repo.full_name,
            )
        if checkpoint.get(GitHubLiterals.ISSUE_TOTAL.value) is None:
            # A full sync (its sync points are gone) or the first sync of this version.
            await c.comments.settle_stored_attachments(group_id)
            await c.comments.settle_stored_attachments(f"{repo.id}-pull-requests")
        new_checkpoint = dict(checkpoint)
        # The count shortcut needs every issue created since the last total listed, so
        # it holds only when the listing started at the checkpoint. A window start past
        # it (a relative window moves on its own) hides some: check by number instead.
        # Nor can a listing of more than one page, resumed or not: an issue changed while it
        # was read sorts onto a page already read, so a deletion would hide it. Sweep instead.
        previous_total = (checkpoint.get(GitHubLiterals.ISSUE_TOTAL.value)
                          if since_dt == checkpoint_dt and resume is None and page == 1 else None)
        ok, total, swept_top = await self._reconcile_removed_issues(
            repo, group_id, previous_total, created_before + len(created), datetime_to_epoch_ms(window_dt),
        )
        # The watermark moves only with the total: the next count check adds the issues
        # created since the watermark to the stored total, so the two must stay paired.
        if ok and not links_unread and watermarks.get(group_id):
            new_checkpoint[GitHubLiterals.LAST_SYNC_TIME.value] = watermarks[group_id]
        if total is not None:
            new_checkpoint[GitHubLiterals.ISSUE_TOTAL.value] = total
            # Only a bound known to cover every number: the stored one moved on by this listing,
            # or a sweep's. A listing alone (no stored top yet) shows only the issues it read.
            if (top := max(top_seen, swept_top or 0)) and (stored_top is not None or swept_top is not None):
                new_checkpoint[GitHubLiterals.ISSUE_TOP.value] = top
        if ok:
            # With the watermark. A failed check leaves the old watermark, so the next
            # sync reads on from the saved place and checks again, not from page 1.
            new_checkpoint.update(resume_fields_to_clear({**checkpoint, **saved_place}))
        # Also when nothing else moved: a store that keeps null fields (ArangoDB) already holds the
        # cleared place in ``checkpoint``, so the equality alone would leave this run's place behind.
        if new_checkpoint != checkpoint or (ok and saved_place):
            await self._write_checkpoint(group_id, new_checkpoint)
        return ok and not links_unread

    async def _reconcile_removed_issues(
        self, repo: GhObject, group_id: str, previous_total: int | None, created: int,
        window_ms: int | None,
    ) -> tuple[bool, int | None, int | None]:
        """Remove issues deleted from or transferred out of the repository, and
        re-read any the listing missed.

        Returns ``(ok, total to remember, highest issue number if a sweep ran)``. GitHub's issue total equal to the last
        one plus the issues created since means nothing left, and costs one query.
        """
        reconciler = self.c.issue_reconciler
        total = await reconciler.source_total(repo.owner.login, repo.name)
        if total is None:
            self.logger.warning("Could not read the issue total of %s; removed issues are not checked "
                                "this sync.", repo.full_name)
            return False, None, None
        if previous_total is not None and total == previous_total + created:
            return True, total, None
        swept = await reconciler.reconcile(
            repo, group_id, lambda issues: self._store_missed_issues(repo, issues), window_ms,
        )
        if swept is None:
            return False, None, None
        return True, *swept

    async def _store_missed_issues(self, repo: GhObject, issues: list[Any]) -> bool:
        """Store issues the listing skipped. The checkpoint is not moved: these are
        older than what the listing already committed."""
        updates, unread = await self._build_issue_records(repo, issues)
        return await self.process_new_records(updates, {}) and not unread

    # ------------------------------------------------------------------
    # Record building (split issues vs PRs)
    # ------------------------------------------------------------------

    async def _build_issue_records(
        self, repo: GhObject, issue_batch: list[Any]
    ) -> tuple[list[RecordUpdate], bool]:
        """The batch's records, and whether an issue was left out because its blocking links could not be read.

        Such an issue is left as stored, attachments included: saving it would stamp it current, so neither the
        next listing (its checkpoint) nor the removed-issue check (its update time) would read it again.
        """
        c = self.c
        record_updates: list[RecordUpdate] = []
        links_unread = False
        issues_enabled = self._issues_indexing_enabled()

        for issue in issue_batch:
            # `html_url` is always on the listing payload; the `pull_request`
            # key only appears on PR stubs, so its absence is not proof.
            if "/pull/" in (getattr(issue, "html_url", "") or ""):
                # PRs come from their own listing, which carries head refs and
                # reviewers this stub lacks. Recovering those here cost one
                # get_pull per PR — the single largest expense in a sync.
                continue
            record_update = await self._process_issue_to_ticket(repo, issue)
            if record_update and not issues_enabled:
                record_update.record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value

            if not record_update:
                continue
            if record_update.record.related_external_records is None:
                links_unread = True
                continue
            record_updates.append(record_update)

            markdown_raw: str = getattr(issue, "body", "") or ""
            _, attachments = await c.comments.clean_github_content(markdown_raw)
            if attachments:
                # Attachment records inherit the issues indexing filter inside
                # _attachment_file_update — the single construction point that
                # also covers the stream-time comment-attachment path.
                file_updates = await c.comments.make_file_records_from_list(attachments, record_update.record)
                record_updates.extend(file_updates)

        return record_updates, links_unread

    # ------------------------------------------------------------------
    # Issue -> TicketRecord
    # ------------------------------------------------------------------

    async def _process_issue_to_ticket(self, repo: GhObject, issue: Any) -> RecordUpdate | None:
        """Map a single GitHub issue to a TicketRecord RecordUpdate.

        Deliberately does NOT look up the existing record. ``_process_record``
        already queries the same ``(connector_id, external_record_id)`` key and
        then overwrites ``record.id`` with what it finds, derives the version
        from ``external_revision_id``, and carries weburl/indexing status
        forward — so a lookup here is the same query run twice. It cost one
        Neo4j transaction per issue (~0.68s each, ~33 min on a 3k-item repo)
        to produce an id the processor discards and RecordUpdate flags nothing
        reads.
        """
        c = self.c
        external_id = f"{repo.id}/issues/{issue.number}"
        try:
            label_names: list[str] = [getattr(label, "name", str(label)) for label in (issue.labels or [])]
            assignees = [a for a in (issue.assignees or []) if getattr(a, "login", None)]
            # Numeric ids, not logins: AppUser.source_user_id is the numeric
            # GitHub id, and these fields exist to join against it.
            assignee_ids: list[str] = [
                str(a.id) for a in assignees if getattr(a, "id", None) is not None
            ]
            creator = getattr(issue, "user", None)
            creator_login = getattr(creator, "login", None) if creator else None
            creator_id = (
                str(creator.id) if creator and getattr(creator, "id", None) is not None else None
            )
            emails = await self.get_app_user_emails()
            creator_email = emails.get(creator_id) if creator_id else None
            # GitHub allows up to 10 assignees, but TicketRecord.assignee_email is
            # single-valued and the processor feeds it straight to a user lookup to
            # build the ASSIGNED_TO edge — a joined string matches no user, so
            # co-assigned tickets would get NO edge at all. Carry GitHub's own
            # primary (first) assignee in the paired name/email fields and the
            # complete set in assignee_source_id, which is a list for this reason.
            # Name and email must describe the SAME person, so the email is the
            # primary's or nothing — never the first co-assignee that happens to
            # have resolved.
            primary_assignee = assignees[0] if assignees else None
            primary_assignee_email = (
                emails.get(str(primary_assignee.id))
                if primary_assignee is not None and getattr(primary_assignee, "id", None) is not None
                else None
            )
            # Read type and sub-issue parentage off the raw listing payload —
            # neither field is surfaced as an attribute worth modelling.
            raw_payload: dict[str, Any] = listing_payload(issue)
            issue_type = _item_type_from_issue_type(raw_payload.get("type"))
            parent_external_id = await self._parent_ticket_external_id(
                repo, raw_payload.get("parent_issue_url")
            )
            if parent_external_id and not issue_type:
                issue_type = ItemType.SUBTASK.value
            related_records = await self._related_from_dependencies(
                repo, issue.number, raw_payload.get("issue_dependencies_summary")
            )
            if related_records is not None:
                # Only beside the dependency links: the record's links are replaced as a whole, so mentions
                # alone (dependencies unread) would drop the stored ones.
                related_records += mentions_in(issue.title or "", markdown_prose(getattr(issue, "body", "") or ""))

            ticket_record = TicketRecord(
                id=str(uuid.uuid4()),
                record_name=issue.title,
                external_record_id=external_id,
                record_type=RecordType.TICKET.value,
                connector_name=c.connector_name,
                connector_id=c.connector_id,
                origin=OriginTypes.CONNECTOR.value,
                source_updated_at=epoch_ms_or_now(issue.updated_at),
                source_created_at=epoch_ms_or_now(issue.created_at),
                version=0,
                external_record_group_id=f"{repo.id}-work-items",
                org_id=c.data_entities_processor.org_id,
                record_group_type=RecordGroupType.PROJECT.value,
                mime_type=MimeTypes.BLOCKS.value,
                weburl=issue.html_url,
                status=_status_from_issue(issue),
                source_status=_source_status_from_issue(issue),
                state_category=_state_category_from_issue(issue),
                external_revision_id=str(epoch_ms_or_now(issue.updated_at)),
                preview_renderable=False,
                type=issue_type,
                priority=_priority_from_issue_field_values(raw_payload.get("issue_field_values")),
                parent_external_record_id=parent_external_id,
                parent_record_type=RecordType.TICKET.value if parent_external_id else None,
                related_external_records=related_records,
                labels=label_names,
                milestone=milestone_title(raw_payload),
                assignee=(primary_assignee.login if primary_assignee is not None else None),
                assignee_source_id=assignee_ids,
                assignee_email=primary_assignee_email,
                creator_name=creator_login,
                creator_email=creator_email,
                reporter_name=creator_login,
                reporter_email=creator_email,
                reporter_source_id=creator_id,
                creator_source_timestamp=epoch_ms_or_now(issue.created_at),
                resolved_at=datetime_to_epoch_ms(getattr(issue, "closed_at", None)),
                # GitHub names whoever opened an issue its author; the reporter edge above is the same person.
                authored_by=github_person(creator, emails),
                is_email_hidden=True,
                inherit_permissions=True,
            )
            return RecordUpdate(
                record=ticket_record,
                is_new=True, is_updated=False, is_deleted=False,
                metadata_changed=False, content_changed=False, permissions_changed=False,
                old_permissions=[], new_permissions=[], external_record_id=external_id,
            )
        except Exception as e:
            log_skipped_part(self.logger, e, "Error processing issue #%s to ticket: %s", getattr(issue, "number", "?"), e)
            return None

    async def _related_from_dependencies(
        self, repo: GhObject, issue_number: int, summary: Any
    ) -> list[RelatedExternalRecord] | None:
        """Blocked-by / blocking links as ``RelatedExternalRecord``s.

        Only the ``blocking`` side is read. GitHub stores one dependency but
        reports it from both ends (the blocker's ``blocking`` and the blocked
        issue's ``blocked_by``), so fetching both would write two inverse edges
        for a single user-visible link — and cost twice the calls. The blocker's
        side alone covers every link whose blocker is in sync scope.

        Gated for free by ``issue_dependencies_summary`` on the listing payload:
        an issue that blocks nothing (the overwhelming majority) costs zero calls.
        The gate is ``total_blocking``: "Total count of issues this issue is
        blocking (open and closed)", while ``blocking`` counts open ones only
        (https://docs.github.com/public/fpt/schema.docs.graphql,
        IssueDependenciesSummary), so a link to a closed issue is still read.
        Each returned item embeds ``repository.id``, so cross-repo targets map
        to ``{repo_id}/issues/{n}`` with no extra lookup. A failed read returns
        ``None``: the issue is then left as stored (links included), and the
        checkpoint does not pass it.
        """
        if not isinstance(summary, dict) or not (summary.get("total_blocking") or summary.get("blocking")):
            return []
        try:
            res = await self.c.runtime.ds_call(
                self.c.data_source.list_issue_blocking, repo.owner.login, repo.name, issue_number
            )
        except Exception as e:
            self.logger.warning(
                "Could not list blocking dependencies for %s#%s: %s",
                repo.full_name, issue_number, e,
            )
            return None
        if res.success is not True:
            self.logger.warning(
                "Could not list blocking dependencies for %s#%s: %s",
                repo.full_name, issue_number, getattr(res, "error", "unknown"),
            )
            return None
        related: list[RelatedExternalRecord] = []
        for item in res.data or []:
            if not isinstance(item, dict) or not item.get("number"):
                continue
            explicit_repo_id = (item.get("repository") or {}).get("id")
            target_repo_id = explicit_repo_id or repo.id
            # Another repository's title is not ours to copy: its stub can end up
            # in this repository's group. Cross-repo links fall back to the id.
            # An unknown target repository counts as foreign.
            if explicit_repo_id:
                same_repo = str(explicit_repo_id) == str(repo.id)
            else:
                same_repo = str(item.get("repository_url") or "").lower().endswith(
                    f"/repos/{repo.full_name}".lower()
                )
            related.append(RelatedExternalRecord(
                external_record_id=f"{target_repo_id}/issues/{item['number']}",
                record_type=RecordType.TICKET,
                record_name=item.get("title") if same_repo else None,
                relation_type=RecordRelations.BLOCKS,
            ))
        return related

    async def _parent_ticket_external_id(
        self, repo: GhObject, parent_issue_url: str | None
    ) -> str | None:
        """Sub-issue parent URL -> the parent ticket's external id, or ``None``.

        The payload gives an API URL keyed by owner/name; ticket external ids
        are keyed by numeric repo id so they survive renames. Same-repo parents
        (the common case) convert for free; a cross-repo parent needs one
        ``get_repo`` lookup per distinct repo per sync, cached including
        failures so an unreachable repo cannot turn into a per-issue call.
        """
        if not parent_issue_url:
            return None
        match = _PARENT_ISSUE_URL_RE.match(parent_issue_url)
        if not match:
            self.logger.debug("Unrecognised parent_issue_url shape: %s", parent_issue_url)
            return None
        owner, name, number = match.group(1), match.group(2), int(match.group(3))
        if f"{owner}/{name}".lower() == (getattr(repo, "full_name", "") or "").lower():
            return f"{repo.id}/issues/{number}"

        c = self.c
        key = f"{owner}/{name}".lower()
        if key not in self._parent_repo_ids:
            res = await c.runtime.ds_call(c.data_source.get_repo, owner, name)
            self._parent_repo_ids[key] = (
                int(res.data.id) if res.success and res.data else None
            )
            if self._parent_repo_ids[key] is None:
                self.logger.warning(
                    "Could not resolve repo %s for cross-repo sub-issue parents: %s",
                    key, getattr(res, "error", "unknown"),
                )
        parent_repo_id = self._parent_repo_ids[key]
        return f"{parent_repo_id}/issues/{number}" if parent_repo_id is not None else None

    # ------------------------------------------------------------------
    # Record persistence + checkpoint advancement
    # ------------------------------------------------------------------

    async def process_new_records(
        self, batch_records: list[RecordUpdate], watermarks: dict[str, int] | None = None,
    ) -> bool:
        """Persist one page's records in a single call, returning success.

        Deliberately does NOT re-chunk. ``on_new_records`` opens one
        transaction and loops the list inside it, so the caller's page already
        defines the unit; splitting it again by a constant produced a full
        batch plus an under-filled one — two transactions where one would do.
        The list mixes tickets/PRs with their attachment FileRecords, which
        ``_process_record`` dispatches on by type.

        When ``watermarks`` is supplied the caller owns checkpoint
        advancement: the highest ``source_updated_at`` per record group is
        accumulated there and committed once the sweep completes. Advancing
        per page is unsafe: the first page carries the newest timestamps, so
        committing it would skip every older page left unread after a failure.
        """
        c = self.c
        if not batch_records:
            return True
        batch_sent = [(ru.record, ru.new_permissions) for ru in batch_records]
        try:
            await c.data_entities_processor.on_new_records(batch_sent)
        except Exception as e:
            log_skipped_part(self.logger, e, "Error processing batch of GitHub issue/PR records: %s", e)
            return False

        for record_update in batch_records:
            if record_update.record.record_type not in (RecordType.TICKET.value, RecordType.PULL_REQUEST.value):
                continue
            last_sync_time = record_update.record.source_updated_at
            group_id = record_update.record.external_record_group_id
            if not (group_id and last_sync_time):
                continue
            if watermarks is None:
                await self._update_sync_checkpoint(group_id, last_sync_time)
            else:
                watermarks[group_id] = max(watermarks.get(group_id, 0), last_sync_time)
        return True

    # ------------------------------------------------------------------
    # Content streaming (block building)
    # ------------------------------------------------------------------

    async def build_ticket_blocks(self, record: Record) -> bytes:
        """Build BlocksContainer JSON bytes for a ticket record."""
        c = self.c
        external_group_id: str = getattr(record, "external_record_group_id", None) or ""
        if not external_group_id:
            raise HTTPException(
                HttpStatusCode.BAD_REQUEST.value, "Repository id not found on ticket record."
            )
        repo_id = int(external_group_id.split("-")[0])
        issue_number = int(str(record.external_record_id).rsplit("/", 1)[-1])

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

        issue_res = await c.runtime.ds_call(c.data_source.get_issue, owner, repo_name, issue_number)
        if not issue_res.success or not issue_res.data:
            raise_for_stream_fetch(
                success=issue_res.success,
                has_payload=bool(issue_res.data),
                connector=c.display_name,
                status=issue_res.status_code,
                retry_after=issue_res.retry_after_seconds,
                message=issue_res.error,
            )
        here = await self._confirmed_here(repo_id, repo_res.data, issue_res.data, issue_number)
        if here is None:
            raise not_found_at_source(c.display_name)
        repo, issue = here
        owner, repo_name = repo.owner.login, repo.name

        markdown_raw: str = getattr(issue, "body", "") or ""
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
            data=f"{issue.title}\n\n{body_with_images}",
            source_modified_date=getattr(issue, "updated_at", None),
            requires_processing=True,
            children_records=child_records,
        )
        block_groups: list[BlockGroup] = [bg_0]

        # The issue carries its comment count. About a fifth of issues have none,
        # and asking for their comments spends a GitHub call to learn that. A
        # count that is missing or not a number still asks.
        if getattr(issue, "comments", None) != 0:
            comment_bgs, comment_remaining = await c.comments.build_issue_comment_blocks(
                owner, repo_name, issue_number, parent_index=0, record=record, seen_keys=linked,
            )
            block_groups.extend(comment_bgs)
            remaining.extend(comment_remaining)

        await self.process_new_records(remaining)
        await c.comments.remove_unlinked_attachments(record, linked)
        wire_block_group_parent_children(block_groups)
        blocks_container = BlocksContainer(blocks=[], block_groups=block_groups)
        return blocks_container.model_dump_json(indent=2).encode(GitHubLiterals.UTF_8.value)

    async def _confirmed_here(self, repo_id: int, repo: object, issue: object, number: int) -> tuple[Any, Any] | None:
        """``(repository, issue)`` to build this record from, or None when the issue now lives in
        another repository, so its content is not this record's.

        ``repo`` is the lookup the issue was fetched with; a match there is final. A repository
        renamed since that lookup was cached redirects too, so on a mismatch the repository is
        looked up again and the issue fetched again under it, and that pair is what is returned:
        both come from after the lookup, so a rename between the first fetch and the lookup does
        not read as a move, and the first answer (which may be another repository's issue) is
        never used. A failed lookup or refetch raises the source error (rate limit, 5xx) instead
        of reading as moved, so the caller retries rather than reports the issue gone.
        """
        if not issue_moved(issue, repo.owner.login, repo.name, number):
            return repo, issue
        c = self.c
        await c.runtime.forget_repo_lookup(repo_id)
        res = await c.runtime.get_repo_by_id(repo_id)
        if not res.success or res.data is None:
            raise_for_stream_fetch(
                success=res.success,
                has_payload=res.data is not None,
                connector=c.display_name,
                status=res.status_code,
                retry_after=res.retry_after_seconds,
                message=res.error,
            )
        fresh = res.data
        again = await c.runtime.ds_call(c.data_source.get_issue, fresh.owner.login, fresh.name, number)
        if not again.success or again.data is None:
            raise_for_stream_fetch(
                success=again.success,
                has_payload=again.data is not None,
                connector=c.display_name,
                status=again.status_code,
                retry_after=again.retry_after_seconds,
                message=again.error,
            )
        if issue_moved(again.data, fresh.owner.login, fresh.name, number):
            return None
        return fresh, again.data

    # ------------------------------------------------------------------
    # Reindex helpers
    # ------------------------------------------------------------------

    def parse_repo_id_and_number_from_record(self, record: Record) -> tuple[int, int] | None:
        """Resolve ``(repo_id, issue_or_pr_number)`` from a synced record's external id."""
        external_group_id = getattr(record, "external_record_group_id", None) or ""
        if not external_group_id:
            return None
        try:
            repo_id = int(external_group_id.split("-")[0])
            number = int(str(record.external_record_id).rsplit("/", 1)[-1])
            return (repo_id, number)
        except (ValueError, IndexError):
            return None

    async def check_and_fetch_updated_ticket_for_reindex(
        self, record: Record
    ) -> tuple[Record, list[Any]] | ReindexSkip | None:
        """Fetch a TICKET from GitHub; return updated data if source revision changed.

        ``REINDEX_SKIP`` when the record must not be re-queued this round (its issue moved
        to another repository, or that could not be confirmed); ``None`` when unchanged."""
        c = self.c
        parsed = self.parse_repo_id_and_number_from_record(record)
        if not parsed:
            self.logger.warning("Cannot reindex-check GitHub ticket %s: missing/malformed external ids", record.id)
            return None
        repo_id, number = parsed
        repo_res = await c.runtime.get_repo_by_id(repo_id)
        if not repo_res.success or not repo_res.data:
            self.logger.warning("Failed to resolve repo id=%s for reindex %s: %s", repo_id, record.id, repo_res.error)
            return None
        repo = repo_res.data
        issue_res = await c.runtime.ds_call(c.data_source.get_issue, repo.owner.login, repo.name, number)
        if not issue_res.success or not issue_res.data:
            self.logger.warning("Failed to fetch GitHub issue for reindex %s: %s", record.id, issue_res.error)
            return None
        try:
            here = await self._confirmed_here(repo_id, repo, issue_res.data, number)
        except Exception as e:  # a failed lookup: skip this round, the next check retries
            error_class.log_failure(
                self.logger, "github_teams.reindex.repo_confirm_failed", e,
                level=logging.WARNING, include_error_text=False, record_id=record.id,
            )
            return REINDEX_SKIP
        if here is None:
            log_event(self.logger, "github_teams.reindex.issue_moved", record_id=record.id)
            return REINDEX_SKIP
        repo, issue = here
        new_rev = str(epoch_ms_or_now(issue.updated_at))
        if getattr(record, "external_revision_id", None) == new_rev:
            return None
        ru = await self._process_issue_to_ticket(repo, issue)
        if not ru:
            return None
        return (ru.record, ru.new_permissions)

    # ------------------------------------------------------------------
    # Checkpoints
    # ------------------------------------------------------------------

    @staticmethod
    def _checkpoint_key(external_record_group_id: str) -> str:
        return generate_record_sync_point_key(Connectors.GITHUB_TEAMS.value, external_record_group_id, "")

    async def _read_checkpoint(self, external_record_group_id: str) -> dict[str, Any]:
        try:
            return dict(await self.c.record_sync_point.read_sync_point(self._checkpoint_key(external_record_group_id)) or {})
        except Exception:
            return {}

    async def _write_checkpoint(self, external_record_group_id: str, data: dict[str, Any]) -> None:
        await self.c.record_sync_point.update_sync_point(self._checkpoint_key(external_record_group_id), data)

    async def _get_sync_checkpoint(self, external_record_group_id: str) -> int | None:
        try:
            key = generate_record_sync_point_key(Connectors.GITHUB_TEAMS.value, external_record_group_id, "")
            data = await self.c.record_sync_point.read_sync_point(key)
            return data.get(GitHubLiterals.LAST_SYNC_TIME.value) if data else None
        except Exception:
            return None

    async def _update_sync_checkpoint(self, external_record_group_id: str, last_sync_time: Any) -> None:
        key = generate_record_sync_point_key(Connectors.GITHUB_TEAMS.value, external_record_group_id, "")
        await self.c.record_sync_point.update_sync_point(key, {GitHubLiterals.LAST_SYNC_TIME.value: last_sync_time})

    # ------------------------------------------------------------------
    # Indexing flags
    # ------------------------------------------------------------------

    def _issues_indexing_enabled(self) -> bool:
        c = self.c
        if not c.indexing_filters:
            return True
        return c.indexing_filters.is_enabled(IndexingFilterKey.ISSUES)
