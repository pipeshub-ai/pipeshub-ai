"""Build expected Jira graph entities for integration tests (mirrors ``jira_cloud`` connector mapping)."""

from __future__ import annotations

from typing import Any

from app.config.constants.arangodb import (
    AccessRule,
    Connectors,
    MimeTypes,
    OriginTypes,
    PermissionModel,
)
from app.connectors.sources.atlassian.jira.work_fields import work_field_ids, work_fields_of
from app.connectors.sources.atlassian.jira_cloud.connector import (
    PLACEHOLDER_REVISION_PREFIX,
)
from app.connectors.utils.value_mapper import ValueMapper
from app.models.entities import (
    AppMetadata,
    AppRole,
    AppUserGroup,
    FileRecord,
    RecordGroup,
    RecordGroupType,
    RecordType,
    TicketRecord,
)
from app.models.work_state import StateCategory, state_category_of
from app.utils.time_conversion import datetime_to_epoch_ms, get_epoch_timestamp_in_ms
from connectors.jira.constants import connector_base_url
from connectors.jira.jira_test_utils import parse_jira_timestamp


# Jira's own category of a status, by its key.
_STATE_CATEGORIES = {
    "new": StateCategory.NOT_STARTED,
    "indeterminate": StateCategory.IN_PROGRESS,
    "done": StateCategory.DONE,
}
# A done issue closed with one of these was not carried out.
_CANCELLED_RESOLUTIONS = {"Won't Do", "Won't Fix", "Duplicate", "Cannot Reproduce", "Declined"}


class JiraExpected:
    """Expected graph entities for Jira connector integration tests.

    Add new entity builders here as ``@staticmethod`` methods (sync or async).
    """

    @staticmethod
    def app_metadata_for_full_sync_baseline(
        jira_connector: dict[str, Any],
    ) -> AppMetadata:
        """Expected apps document for TC-SYNC-001: independently set all required fields from fixture."""
        return AppMetadata(
            connector_id=jira_connector["connector_id"],
            name=jira_connector["connector_name"],
            type="Jira",
            app_group="Atlassian",
            scope="team",
            created_at_timestamp=0,
            updated_at_timestamp=0,
            permission_model=PermissionModel.RECORD_LEVEL.value,
            vector_membership_backfilled=True,
        )

    @staticmethod
    async def ticket_record(
        issue_key: str,
        *,
        connector_id: str,
        datasource: Any,
        site_base_url: str | None = None,
        value_mapper: ValueMapper | None = None,
        connector_enum: Connectors | None = None,
        overrides: dict[str, Any] | None = None,
    ) -> TicketRecord:
        """Build a ``TicketRecord`` from live Jira issue JSON (mirrors connector issue mapping)."""
        record, _unsettled = await JiraExpected.ticket_record_and_unsettled(
            issue_key,
            connector_id=connector_id,
            datasource=datasource,
            site_base_url=site_base_url,
            value_mapper=value_mapper,
            connector_enum=connector_enum,
            overrides=overrides,
        )
        return record

    @staticmethod
    async def ticket_record_and_unsettled(
        issue_key: str,
        *,
        connector_id: str,
        datasource: Any,
        site_base_url: str | None = None,
        value_mapper: ValueMapper | None = None,
        connector_enum: Connectors | None = None,
        overrides: dict[str, Any] | None = None,
    ) -> tuple[TicketRecord, frozenset[str]]:
        """``ticket_record``, plus the fields the issue JSON cannot settle, for ``skip_compare``."""
        vm = value_mapper or ValueMapper()
        ov = overrides or {}

        resp = await datasource.get_issue(issueIdOrKey=issue_key)
        assert resp.status == 200, f"get_issue({issue_key!r}) failed: HTTP {resp.status}"
        issue: dict[str, Any] = resp.json()
        fields = issue.get("fields", {}) or {}

        issue_id = str(issue.get("id", "") or "")
        key = issue.get("key", issue_key)
        issue_summary = fields.get("summary") or f"Issue {key}"
        issue_name = f"[{key}] {issue_summary}" if key else issue_summary

        issue_type_obj = fields.get("issuetype", {}) or {}
        raw_issue_type = issue_type_obj.get("name") if issue_type_obj else None
        issue_type = vm.map_type(raw_issue_type)
        hierarchy_level = issue_type_obj.get("hierarchyLevel") if issue_type_obj else None
        is_epic = hierarchy_level == 1
        is_subtask = hierarchy_level == -1

        parent_obj = fields.get("parent")
        parent_external_id = str(parent_obj.get("id")) if parent_obj and parent_obj.get("id") else None
        parent_record_type: RecordType | None = None
        if parent_external_id and (is_subtask or not is_epic):
            parent_record_type = RecordType.TICKET

        status_obj = fields.get("status", {}) or {}
        source_status = status_obj.get("name") if status_obj else None
        status = vm.map_status(source_status)
        category = _STATE_CATEGORIES.get(((status_obj or {}).get("statusCategory") or {}).get("key"))
        if category is StateCategory.DONE and (fields.get("resolution") or {}).get("name") in _CANCELLED_RESOLUTIONS:
            category = StateCategory.CANCELLED

        priority_obj = fields.get("priority", {}) or {}
        priority = vm.map_priority(priority_obj.get("name") if priority_obj else None)

        creator = fields.get("creator") or {}
        creator_name = creator.get("displayName")
        creator_email = creator.get("emailAddress")
        reporter = fields.get("reporter") or {}
        reporter_name = reporter.get("displayName")
        reporter_email = reporter.get("emailAddress")
        assignee = fields.get("assignee") or {}
        assignee_name = assignee.get("displayName") if assignee else None
        assignee_email = assignee.get("emailAddress") if assignee else None

        created_at = parse_jira_timestamp(fields.get("created"))
        updated_at = parse_jira_timestamp(fields.get("updated"))
        # As the connector maps them: resolved until reopened; the due date is a calendar day.
        resolved_at = parse_jira_timestamp(fields.get("resolutiondate")) or None
        due_date = datetime_to_epoch_ms(fields.get("duedate"), "%Y-%m-%d")

        base_url = (
            site_base_url
            or connector_base_url()
        ).rstrip("/")
        weburl = f"{base_url}/browse/{key}" if base_url and key else None

        # Sprints and story points are custom fields with ids of their own on every site.
        site_fields = await datasource.get_fields()
        assert site_fields.status == 200, f"get_fields() failed: HTTP {site_fields.status}"
        custom = work_fields_of(fields, work_field_ids(site_fields.json()))

        # As apply_issue_access_settled writes it for a team connector: an issue with
        # a security level is limited to the level's members, and an explicit null
        # level is open to its project and no further. A missing field depends on
        # what the connector knows of the project's security scheme, which this JSON
        # doesn't say, so the rule is left out of the comparison.
        unsettled: frozenset[str] = frozenset()
        security = fields.get("security")
        has_level = isinstance(security, dict) and security.get("id") not in (None, "")
        access_rule = AccessRule.RESTRICTED if has_level else AccessRule.STRICT
        if "security" not in fields:
            unsettled = frozenset({"access_rule"})

        external_group = ov.get("external_record_group_id")
        if external_group is None:
            project = fields.get("project") or {}
            pid = project.get("id")
            external_group = str(pid) if pid is not None else None

        record = TicketRecord(
            id="",
            org_id="",
            record_name=issue_name,
            record_type=RecordType.TICKET,
            external_record_id=issue_id,
            external_revision_id=str(updated_at) if updated_at else None,
            external_record_group_id=str(external_group) if external_group is not None else None,
            parent_external_record_id=parent_external_id,
            parent_record_type=parent_record_type,
            version=0,
            origin=OriginTypes.CONNECTOR,
            connector_name=connector_enum or Connectors.JIRA,
            connector_id=connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            weburl=weburl,
            source_created_at=created_at,
            source_updated_at=updated_at,
            created_at=created_at,
            updated_at=updated_at,
            inherit_permissions=True,
            access_rule=access_rule,
            preview_renderable=False,
            is_dependent_node=False,
            parent_node_id=None,
            status=status,
            source_status=source_status,
            state_category=state_category_of(status, category),
            labels=fields.get("labels") or [],
            components=[c["name"] for c in fields.get("components") or []],
            fix_versions=[v["name"] for v in fields.get("fixVersions") or []],
            iterations=custom.get("iterations", []),
            iteration_ids=custom.get("iteration_ids", []),
            story_points=custom.get("story_points"),
            resolved_at=resolved_at,
            due_date=due_date,
            priority=priority,
            type=issue_type,
            assignee=assignee_name,
            reporter_name=reporter_name,
            creator_name=creator_name,
            reporter_email=reporter_email,
            assignee_email=assignee_email,
            creator_email=creator_email,
        )
        return record, unsettled

    @staticmethod
    async def placeholder_stub(
        issue_key: str,
        *,
        connector_id: str,
        datasource: Any,
        site_base_url: str | None = None,
    ) -> TicketRecord:
        """The stub the sweep should have left behind (mirrors ``_build_ancestor_stub``)."""
        rec = await JiraExpected.ticket_record(
            issue_key,
            connector_id=connector_id,
            datasource=datasource,
            site_base_url=site_base_url,
        )
        rec.external_revision_id = f"{PLACEHOLDER_REVISION_PREFIX}{rec.source_updated_at}"
        rec.mime_type = MimeTypes.UNKNOWN.value
        rec.is_placeholder = True
        # A stub is kept for its place in the hierarchy: of the work fields it holds the category only.
        rec.labels, rec.components, rec.fix_versions, rec.iterations, rec.iteration_ids = [], [], [], [], []
        rec.story_points = None
        return rec

    @staticmethod
    def user_group(
        *,
        name: str,
        source_user_group_id: str,
        connector_id: str,
    ) -> AppUserGroup:
        """Build an ``AppUserGroup`` for a Jira site group (mirrors ``_sync_user_groups``)."""
        return AppUserGroup(
            id="",
            org_id="",
            app_name=Connectors.JIRA,
            connector_id=connector_id,
            source_user_group_id=str(source_user_group_id),
            name=name,
            description=None,
            created_at=0,
            updated_at=0,
            source_created_at=None,
            source_updated_at=None,
        )

    @staticmethod
    def app_role(
        *,
        name: str,
        source_role_id: str,
        connector_id: str,
    ) -> AppRole:
        """Build an ``AppRole`` for a Jira project role or the synthetic project-lead role.

        Mirrors ``_sync_project_roles`` (``source_role_id = "{key}_{roleId}"``,
        ``name = "{key} - {roleName}"``) and ``_sync_project_lead_roles``
        (``source_role_id = "{key}_projectLead"``, ``name = "{key} - Project Lead"``).
        """
        return AppRole(
            id="",
            org_id="",
            app_name=Connectors.JIRA,
            connector_id=connector_id,
            source_role_id=source_role_id,
            name=name,
            created_at=0,
            updated_at=0,
            source_created_at=None,
            source_updated_at=None,
        )

    @staticmethod
    def record_group(
        proj_data: dict[str, Any],
        *,
        connector_id: str,
        project_key: str,
    ) -> RecordGroup:
        """Build a project ``RecordGroup`` from Jira ``get_project`` JSON."""
        project_id = proj_data.get("id")
        project_name = proj_data.get("name") or ""
        return RecordGroup(
            id="",
            org_id="",
            external_group_id=str(project_id) if project_id is not None else None,
            connector_id=connector_id,
            connector_name=Connectors.JIRA,
            name=project_name,
            short_name=project_key,
            group_type=RecordGroupType.PROJECT,
            web_url=proj_data.get("url") or proj_data.get("self"),
        )

    @staticmethod
    def file_record(
        *,
        attachment_id: str,
        filename: str,
        mime_type: str,
        file_size: int,
        created_at: int,
        issue_id: str,
        issue_key: str,
        project_id: str,
        connector_id: str,
        site_base_url: str | None = None,
        version: int = 0,
        parent_node_id: str | None = None,
    ) -> FileRecord:
        """Build a ``FileRecord`` for an issue attachment (mirrors ``_create_attachment_file_record``).

        ``parent_node_id`` is the graph ``Record.id`` of the parent TICKET (after sync).
        """
        extension = None
        if "." in filename:
            extension = filename.split(".")[-1].lower()

        base = (site_base_url or connector_base_url()).rstrip("/")
        weburl = f"{base}/browse/{issue_key}" if base and issue_key else None

        ts = created_at or get_epoch_timestamp_in_ms()

        return FileRecord(
            id="",
            org_id="",
            record_name=filename,
            record_type=RecordType.FILE,
            external_record_id=f"attachment_{attachment_id}",
            external_revision_id=str(created_at) if created_at else None,
            parent_external_record_id=issue_id,
            connector_name=Connectors.JIRA,
            connector_id=connector_id,
            origin=OriginTypes.CONNECTOR,
            version=version,
            mime_type=mime_type,
            extension=extension,
            size_in_bytes=file_size,
            external_record_group_id=project_id,
            created_at=ts,
            updated_at=ts,
            source_created_at=created_at,
            source_updated_at=created_at,
            weburl=weburl,
            inherit_permissions=True,
            is_file=True,
            is_dependent_node=True,
            parent_node_id=parent_node_id,
        )

    @staticmethod
    def attachment_metadata(
        issue_fields: dict[str, Any], attachment_id: str
    ) -> tuple[str, str, int, int] | None:
        """Return ``(filename, mime_type, file_size, created_ms)`` for ``attachment_id`` in issue ``fields``."""
        for att in issue_fields.get("attachment") or []:
            if str(att.get("id", "")) != str(attachment_id):
                continue
            filename = att.get("filename", "unknown")
            file_size = int(att.get("size", 0) or 0)
            mime_type = att.get("mimeType", MimeTypes.UNKNOWN.value)
            created_str = att.get("created")
            created_ms = parse_jira_timestamp(created_str) if created_str else 0
            return (filename, mime_type, file_size, created_ms)
        return None
