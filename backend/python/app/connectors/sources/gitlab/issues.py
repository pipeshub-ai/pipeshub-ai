"""
Issue synchronisation for the GitLab connector.

Responsibilities:
- ``_fetch_issues_batched``: fetch and batch-process all issues for a project.
- ``_build_issue_records``: build ``TicketRecord`` + attachment records from a batch.
- ``_process_issue_incident_task_to_ticket``: map a single GitLab issue to a ``TicketRecord``.
- ``_process_new_records``: persist a batch and advance the issues sync checkpoint.
- ``_build_ticket_blocks``: stream/index ticket content as ``BlocksContainer``.
- Sync checkpoint helpers for issues.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from app.config.constants.arangodb import (
    MimeTypes,
    OriginTypes,
    ProgressStatus,
    Connectors,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.error.stream_errors import raise_for_stream_fetch
from app.connectors.core.base.sync_point.sync_point import FailedItems
from app.connectors.core.registry.connector_builder import ConnectorScope
from app.models.entities import Record, RecordGroupType, RecordType, Status, TicketRecord, ItemType
from app.models.permission import EntityType, Permission, PermissionType
from app.models.work_state import StateCategory
from app.models.blocks import (
    BlockGroup,
    BlocksContainer,
    DataFormat,
    GroupSubType,
    GroupType,
)
from app.utils.time_conversion import datetime_to_epoch_ms, parse_timestamp, string_to_datetime

from app.models.blocks import wire_block_group_parent_children

from .common.utils import parse_item_id_from_url
from .projects import project_reader_ids
from .models import GitlabLiterals, RecordUpdate

# Work items split across two ACL groups: GitLab hides confidential issues from
# Guests, so they cannot share a record group with the ordinary ones.
_WORK_ITEMS_SUFFIX = "-work-items"
_CONFIDENTIAL_SUFFIX = "-confidential-work-items"
# GitLab's issue.state words. Any other state is kept as GitLab spells it.
_ISSUE_STATUS = {"opened": Status.OPEN, "closed": Status.CLOSED}
# The REST API gives no close reason, so a closed issue is done.
_ISSUE_CATEGORY = {"opened": StateCategory.OPEN, "closed": StateCategory.DONE}


def _title_of(value: object) -> str | None:
    """A milestone's or iteration's title; None when absent (an iteration from a
    cadence has none)."""
    title = value.get("title") if isinstance(value, dict) else None
    return title.strip() or None if isinstance(title, str) else None


def _people(value: object) -> list[dict[str, Any]]:
    """The people on an issue that carry a GitLab user id."""
    found = value if isinstance(value, list) else [value]
    return [p for p in found if isinstance(p, dict) and p.get("id") is not None]

if TYPE_CHECKING:
    from app.connectors.sources.gitlab.connector import GitLabConnector


class IssuesSync:
    """Handles issue (work-item) synchronisation for ``GitLabConnector``."""

    def __init__(self, connector: "GitLabConnector") -> None:
        self.c = connector
        self.logger = connector.logger

    # ------------------------------------------------------------------
    # Sync entry point
    # ------------------------------------------------------------------

    async def fetch_issues_batched(self, project_id: int) -> None:
        """Fetch and batch-process all issues for a project using sync checkpoint."""
        c = self.c
        last_sync_time: int | None = await self._get_issues_sync_checkpoint(project_id)
        since_dt = (
            datetime.fromtimestamp(last_sync_time / 1000, tz=timezone.utc)
            if last_sync_time is not None
            else None
        )
        filter_after, filter_before = c.datetime_range_from_sync_filter("modified")
        if filter_after is not None:
            since_dt = filter_after if since_dt is None else max(since_dt, filter_after)
        updated_before = filter_before
        created_after, created_before = c.datetime_range_from_sync_filter("created")

        issues_res = await c.listing.list(
            c.data_source.list_issues,
            project_id=project_id,
            updated_after=since_dt,
            updated_before=updated_before,
            created_after=created_after,
            created_before=created_before,
        )
        if not issues_res.success:
            self.logger.error("Error fetching issues for project %s: %s", project_id, issues_res.error)
            c.note_failed_read(f"issues of project {project_id}", issues_res)
            return

        all_issues = issues_res.data or []
        self.logger.info("Fetched %s issues for project %s; processing in batches", len(all_issues), project_id)

        # The sweep owns checkpoint advancement. The listing is sorted
        # ``updated asc``, so committing a later batch's timestamp after an
        # earlier batch failed would move the checkpoint past the failed
        # items and they would never be re-fetched.
        watermarks: dict[str, int] = {}
        failed = FailedItems()
        for i in range(0, len(all_issues), c.batch_size):
            batch_records = await self._build_issue_records(all_issues[i : i + c.batch_size], failed)
            if not await self.process_new_records(batch_records, watermarks):
                self.logger.warning(
                    "Issue batch failed for project %s at offset %s; stopping so the "
                    "checkpoint stays behind the failure instead of skipping past it.",
                    project_id, i,
                )
                c.note_sync_problem(f"issues of project {project_id}: a batch could not be stored")
                return
        if failed.count:
            self.logger.warning(
                "%s issue(s) in project %s could not be fully synced; the checkpoint stays "
                "before the earliest one so the next sync retries them.",
                failed.count, project_id,
            )
            c.note_sync_problem(f"{failed.count} issue(s) of project {project_id} could not be synced")
        for group_id, last_sync_time in watermarks.items():
            await self._update_sync_checkpoint(group_id, failed.checkpoint(last_sync_time))
        await c.deleted_issues.reconcile(
            project_id, listed=all_issues,
            listed_everything=since_dt is None and updated_before is None,
            created_after=created_after, created_before=created_before,
        )

    # ------------------------------------------------------------------
    # Record building
    # ------------------------------------------------------------------

    async def _build_issue_records(
        self, issue_batch: list[Any], failed: FailedItems | None = None
    ) -> list[RecordUpdate]:
        """Build TicketRecord + attachment records from a batch of GitLab issues.

        An issue that cannot be built is counted in ``failed`` so the caller keeps
        the checkpoint before it; the rest of the batch still syncs.
        """
        record_updates_batch: list[RecordUpdate] = []
        attachment_records_cnt = 0
        issues_enabled = self._issues_indexing_enabled()

        for issue in issue_batch:
            record_update = await self._process_issue_incident_task_to_ticket(issue)
            if not record_update:
                count_failed_work_item(failed, issue)
                continue
            if not issues_enabled:
                record_update.record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
            record_updates_batch.append(record_update)

            try:
                attachment_records = await self._issue_attachment_records(issue, record_update.record)
            except Exception as e:
                self.logger.warning(
                    "Could not collect attachments of issue %s in project %s; it will be retried: %s",
                    getattr(issue, "iid", "?"), getattr(issue, "project_id", "?"), e,
                )
                count_failed_work_item(failed, issue)
                continue
            # Attachments follow the parent issue's indexing flag
            if not issues_enabled:
                for ru in attachment_records:
                    ru.record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
            record_updates_batch.extend(attachment_records)
            attachment_records_cnt += len(attachment_records)

        if attachment_records_cnt:
            self.logger.debug("Added %s attachments for issues batch", attachment_records_cnt)
        return record_updates_batch

    async def _issue_attachment_records(self, issue: object, record: Record) -> list[RecordUpdate]:
        """File records for uploads linked from an issue's description and its comments."""
        c = self.c
        records: list[RecordUpdate] = []
        markdown_content_raw: str = getattr(issue, "description", "") or ""
        attachments, _ = await c.attachments.parse_gitlab_uploads(markdown_content_raw)
        if attachments:
            records.extend(
                await c.attachments.make_file_records_from_list(attachments=attachments, record=record)
                or []
            )
        records.extend(await c.attachments.make_files_records_from_notes(issue, record) or [])
        return records

    async def _process_issue_incident_task_to_ticket(self, issue: Any) -> RecordUpdate | None:
        """Map a single GitLab work-item to a TicketRecord RecordUpdate."""
        c = self.c
        try:
            existing_record = await c.data_entities_processor.get_record_by_external_id(
                c.connector_id, str(issue.id)
            )
            is_new = existing_record is None
            is_updated = False
            metadata_changed = False
            content_changed = False
            if existing_record:
                if existing_record.record_name != issue.title:
                    metadata_changed = True
                    is_updated = True
                content_changed = True
                is_updated = True

            issue_type = ItemType.ISSUE.value
            if issue.issue_type == ItemType.INCIDENT.value.lower():
                issue_type = ItemType.INCIDENT.value
            elif issue.issue_type == ItemType.TASK.value.lower():
                issue_type = ItemType.TASK.value

            # GitLab hides a confidential issue from Guests; the connector reads as
            # the token owner and sees it regardless, so the restriction has to be
            # re-imposed here or every Guest inherits it through the work-items group.
            is_confidential = bool(getattr(issue, "confidential", False))
            # self.scope is a ScopeHelper. The install scope is connector_scope.
            personal = (
                getattr(c, "connector_scope", None) == ConnectorScope.PERSONAL.value
                or c.connector_name in (
                    Connectors.GITLAB_PERSONAL,
                    Connectors.GITLAB_PERSONAL.value,
                )
            )
            # Ids, not emails: AppUser.source_user_id is the GitLab user id, and
            # record_people resolves ASSIGNED_TO and REPORTED_BY edges against it.
            assignees = _people(getattr(issue, "assignees", None))
            author = next(iter(_people(getattr(issue, "author", None))), None)
            iteration = _title_of(getattr(issue, "iteration", None))
            weight = getattr(issue, "weight", None)
            suffix = _WORK_ITEMS_SUFFIX if personal or not is_confidential else _CONFIDENTIAL_SUFFIX
            external_group_id = f"{issue.project_id}{suffix}"
            ticket_record = TicketRecord(
                id=existing_record.id if existing_record else str(uuid.uuid4()),
                record_name=issue.title,
                external_record_id=str(issue.id),
                record_type=RecordType.TICKET.value,
                connector_name=c.connector_name,
                connector_id=c.connector_id,
                origin=OriginTypes.CONNECTOR.value,
                source_updated_at=parse_timestamp(issue.updated_at),
                source_created_at=parse_timestamp(issue.created_at),
                version=0,
                external_record_group_id=external_group_id,
                org_id=c.data_entities_processor.org_id,
                record_group_type=RecordGroupType.PROJECT.value,
                mime_type=MimeTypes.BLOCKS.value,
                weburl=issue.web_url,
                status=_ISSUE_STATUS.get(issue.state, issue.state),
                external_revision_id=str(parse_timestamp(issue.updated_at)),
                preview_renderable=False,
                type=issue_type,
                state_category=_ISSUE_CATEGORY.get(issue.state),
                labels=list(issue.labels),
                milestone=_title_of(getattr(issue, "milestone", None)),
                iterations=[iteration] if iteration else [],
                story_points=weight if isinstance(weight, (int, float)) and not isinstance(weight, bool) else None,
                is_email_hidden=True,
                assignee_source_id=[str(a["id"]) for a in assignees],
                assignee=(assignees[0].get("name") or assignees[0].get("username")) if assignees else None,
                reporter_source_id=str(author["id"]) if author else None,
                reporter_name=(author.get("name") or author.get("username")) if author else None,
                creator_name=(author.get("name") or author.get("username")) if author else None,
                inherit_permissions=True,
                resolved_at=datetime_to_epoch_ms(getattr(issue, "closed_at", None)),
                # A calendar date, "2026-06-10": stored as midnight UTC.
                due_date=datetime_to_epoch_ms(getattr(issue, "due_date", None), "%Y-%m-%d"),
            )
            # Author and assignees keep access whatever their role. Additive on top
            # of the restricted group, which is the direction the union-with-no-deny
            # model can express.
            exceptions = [] if personal else (
                await self._confidential_exception_permissions(issue)
                if is_confidential else []
            )
            group_changed = (
                existing_record is not None
                and existing_record.external_record_group_id != external_group_id
            )
            # Replacing grants (not only adding) is what drops author and assignee
            # edges after an issue leaves the confidential group.
            if personal or is_confidential or group_changed:
                ticket_record.rewrite_permissions = True
            return RecordUpdate(
                record=ticket_record,
                is_new=is_new,
                is_updated=is_updated,
                is_deleted=False,
                metadata_changed=metadata_changed,
                content_changed=content_changed,
                permissions_changed=personal or is_confidential or group_changed or bool(exceptions),
                old_permissions=[],
                new_permissions=exceptions,
                external_record_id=str(issue.id),
            )
        except Exception as e:
            self.logger.error("Error processing issue/task/incident to ticket: %s", e, exc_info=True)
            return None

    async def _confidential_exception_permissions(self, issue: Any) -> list[Permission]:
        """Principals who see a confidential issue regardless of their project role.

        Resolved through the same path as member permissions, so an author without a
        resolvable identity is parked on a pseudo-group rather than dropped. A lookup that
        fails raises, so the issue is retried instead of rewritten without that grant.
        """
        c = self.c
        candidates: list[int] = []
        author = getattr(issue, "author", None) or {}
        people = [author, *(getattr(issue, "assignees", None) or [])]
        # A blocked or banned author or assignee reads nothing on GitLab.
        candidates.extend(
            int(person["id"]) for person in people
            if isinstance(person, dict) and person.get("id") is not None
            and (person.get("state") or "active") == "active"
        )
        # The exception sits on top of reading the project: an author removed from it, or one
        # who filed it while the project was public, reads nothing there on GitLab. The grant
        # is direct, so it would outlive the project membership it depends on.
        readers = await self._project_readers(issue.project_id)
        if readers is None:
            self.logger.warning(
                "Members of project %s unreadable; confidential issue %s gets no author or assignee grant",
                issue.project_id, getattr(issue, "iid", issue.id),
            )
            return []
        candidates = [user_id for user_id in candidates if user_id in readers]

        permissions: list[Permission] = []
        seen: set[int] = set()
        for user_id in candidates:
            if user_id in seen:
                continue
            seen.add(user_id)
            permission = await c.projects._create_permission_from_principal(
                EntityType.USER.value,
                str(user_id),
                PermissionType.OWNER.value,
                create_pseudo_group_if_missing=True,
            )
            if permission:
                permissions.append(permission)
        return permissions

    async def _project_readers(self, project_id: int | str) -> set[int] | None:
        """This run's reader ids of the project; read now when a reindex comes outside a sync. None if unknown."""
        c = self.c
        readers = c._project_reader_ids.get(int(project_id))
        if readers is not None:
            return readers
        res = await c.runtime.ds_call(c.data_source.list_project_members_all, project_id=int(project_id), get_all=True)
        if not res.success or not res.data:
            return None
        return project_reader_ids(res.data)

    # ------------------------------------------------------------------
    # Record persistence + checkpoint advancement
    # ------------------------------------------------------------------

    async def process_new_records(
        self, batch_records: list[RecordUpdate], watermarks: dict[str, int] | None = None
    ) -> bool:
        """Persist records; return ``False`` on the first failed write.

        When ``watermarks`` is supplied the caller owns checkpoint advancement:
        the highest ``source_updated_at`` per record group accumulates there and
        is committed once the whole sweep succeeds. Without it (stream-time
        attachment persists, whose records are FILEs) the checkpoint is written
        inline — which is only safe for callers not walking an ``updated asc``
        listing.
        """
        c = self.c
        if not batch_records:
            return True
        for i in range(0, len(batch_records), c.batch_size):
            batch = batch_records[i : i + c.batch_size]
            batch_sent = [(ru.record, ru.new_permissions) for ru in batch]
            try:
                await c.data_entities_processor.on_new_records(batch_sent)
            except Exception as e:
                self.logger.error("Error processing batch of records: %s", e, exc_info=True)
                return False
            for record_update in batch:
                if record_update.record.record_type not in (
                    RecordType.TICKET.value, RecordType.PULL_REQUEST.value
                ):
                    continue
                last_sync_time = record_update.record.source_updated_at
                group_id = record_update.record.external_record_group_id
                if not (group_id and last_sync_time):
                    continue
                # Confidential issues sit in their own ACL group but come from the
                # same listing stream, and the checkpoint is only ever read back
                # under the work-items key — so they must advance that key rather
                # than a parallel one nothing reads.
                if group_id.endswith(_CONFIDENTIAL_SUFFIX):
                    group_id = group_id[: -len(_CONFIDENTIAL_SUFFIX)] + _WORK_ITEMS_SUFFIX
                if watermarks is None:
                    await self._update_sync_checkpoint(group_id, last_sync_time)
                else:
                    watermarks[group_id] = max(watermarks.get(group_id, 0), last_sync_time)

        self.logger.info("Processed %s records", len(batch_records))
        return True

    # ------------------------------------------------------------------
    # Content streaming (block building)
    # ------------------------------------------------------------------

    async def build_ticket_blocks(self, record: Record) -> bytes:
        """Build BlocksContainer JSON bytes for a ticket record."""
        c = self.c
        raw_url = getattr(record, "weburl", "") or ""
        if not raw_url:
            raise HTTPException(
                HttpStatusCode.BAD_REQUEST.value, "Web URL is required for indexing ticket"
            )
        issue_number = parse_item_id_from_url(raw_url)
        external_group_id: str = getattr(record, "external_record_group_id")
        if not external_group_id:
            raise HTTPException(HttpStatusCode.BAD_REQUEST.value, "Project id not found.")
        project_id = external_group_id.split("-")[0]

        issue_res = await c.runtime.ds_call(c.data_source.get_issue, project_id=project_id, issue_iid=issue_number)
        if not issue_res.success or not issue_res.data:
            raise_for_stream_fetch(
                success=issue_res.success,
                has_payload=bool(issue_res.data),
                connector=c.display_name,
                status=issue_res.status_code,
                message=issue_res.error,
            )

        base_project_url = f"{c._gitlab_base_url}/api/v4/projects/{project_id}"
        block_group_number = 0
        block_groups: list[BlockGroup] = []
        issue = issue_res.data

        markdown_content_raw: str = getattr(issue, "description", "") or ""
        markdown_content_with_images_base64 = await c.attachments.embed_images_as_base64(markdown_content_raw, base_project_url)
        markdown_content_with_images_base64 = f"# {issue.title}\n\n{markdown_content_with_images_base64}"

        list_remaining_records: list[RecordUpdate] = []
        child_records, remaining_records = await c.attachments.make_child_records_of_attachments(
            markdown_raw=markdown_content_raw, record=record
        )
        list_remaining_records.extend(remaining_records)

        bg_0 = BlockGroup(
            index=block_group_number,
            name=record.record_name,
            type=GroupType.TEXT_SECTION.value,
            format=DataFormat.MARKDOWN.value,
            sub_type=GroupSubType.CONTENT.value,
            source_group_id=record.weburl,
            data=markdown_content_with_images_base64,
            source_modified_date=string_to_datetime(issue.updated_at),
            requires_processing=True,
            children_records=child_records,
        )
        block_groups.append(bg_0)
        block_group_number += 1

        comments_bg, remaining_records = await c.comments.build_comment_blocks(
            issue_url=record.weburl, parent_index=bg_0.index, record=record
        )
        block_groups.extend(comments_bg)
        block_group_number += len(comments_bg)
        list_remaining_records.extend(remaining_records)

        wire_block_group_parent_children(block_groups)
        blocks_container = BlocksContainer(blocks=[], block_groups=block_groups)
        await self.process_new_records(list_remaining_records)
        return blocks_container.model_dump_json(indent=2).encode(GitlabLiterals.UTF_8.value)

    # ------------------------------------------------------------------
    # Checkpoints
    # ------------------------------------------------------------------

    async def _get_issues_sync_checkpoint(self, project_id: int) -> int | None:
        """Return epoch-ms of last issues sync for a project."""
        from app.config.constants.arangodb import Connectors
        from app.connectors.core.base.sync_point.sync_point import generate_record_sync_point_key
        try:
            key = generate_record_sync_point_key(
                Connectors.GITLAB.value, f"{project_id}-work-items", ""
            )
            data = await self.c.record_sync_point.read_sync_point(key)
            return data.get(GitlabLiterals.LAST_SYNC_TIME.value) if data else None
        except Exception:
            return None

    async def _update_sync_checkpoint(self, external_record_group_id: str, last_sync_time: Any) -> None:
        """Update the sync checkpoint for a project entity group (issues or MRs).

        ``external_record_group_id`` is the value stored on the record, e.g.
        ``"123-work-items"`` or ``"123-merge-requests"``, which naturally
        produces distinct DB documents for each entity type.
        """
        from app.config.constants.arangodb import Connectors
        from app.connectors.core.base.sync_point.sync_point import generate_record_sync_point_key
        key = generate_record_sync_point_key(Connectors.GITLAB.value, external_record_group_id, "")
        await self.c.record_sync_point.update_sync_point(key, {GitlabLiterals.LAST_SYNC_TIME.value: last_sync_time})

    # ------------------------------------------------------------------
    # Indexing flags
    # ------------------------------------------------------------------

    def _issues_indexing_enabled(self) -> bool:
        c = self.c
        if not c.indexing_filters:
            return True
        from app.connectors.core.registry.filters import IndexingFilterKey
        return c.indexing_filters.is_enabled(IndexingFilterKey.ISSUES)


def count_failed_work_item(failed: FailedItems | None, item: object) -> None:
    """Record a work item that did not sync, holding the checkpoint before its update time."""
    if failed is None:
        return
    updated_at = getattr(item, "updated_at", None)
    try:
        cutoff = parse_timestamp(updated_at) if updated_at else None
    except (TypeError, ValueError):
        cutoff = None
    failed.add(cutoff)

